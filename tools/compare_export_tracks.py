"""Join independent, hash-bound hearing and picture receipts on the actual export timeline."""
import argparse
from collections import Counter
from difflib import SequenceMatcher
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import unicodedata

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from production_render import dialogue_lines
from tools.listen_export_segments import export_pcm, wave_payload


RATE = 16000


def read(path):
    return json.loads(path.read_text())


def sha(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def pcm(path, duration=None):
    limit = ['-t', str(duration)] if duration is not None else []
    return np.frombuffer(subprocess.check_output(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i',
        str(path), '-map', '0:a:0', *limit, '-ac', '1', '-ar', str(RATE), '-c:a', 'pcm_s16le',
        '-f', 's16le', '-'], timeout=900), dtype='<i2')


def overlap_seconds(intervals, start, end):
    total, cursor = 0.0, start
    for a, b in sorted(intervals):
        left, right = max(a, cursor), min(b, end)
        if right > left:
            total += right - left
            cursor = right
    return round(total, 3)


def letters(s):
    return ''.join(c for c in unicodedata.normalize('NFKC', s).casefold() if c.isalnum())


def best_heard(line, text):
    needle, haystack = letters(line), letters(text)
    if not needle or not haystack:
        return '', 0.
    if needle in haystack:
        return needle, 1.
    # The cue window can include neighbouring words. Report the matching substring too.
    a, b, size = SequenceMatcher(None, needle, haystack, autojunk=False).find_longest_match()
    if not size:
        return '', 0.
    candidate = haystack[max(0, b-a): min(len(haystack), b+len(needle)-a)]
    return candidate, round(SequenceMatcher(None, needle, candidate, autojunk=False).ratio(), 3)


def measure_wave(mix, plan):
    ref = None
    track = plan.get('bgm')
    if track and Path(track['path']).is_file() and sha(Path(track['path'])) == track['sha256']:
        ref = pcm(track['path'])
    measurements = []
    # Quantised digital zero is authoritative even when a language model hears speech in it.
    for begin in range(0, len(mix), RATE // 4):
        stop = min(begin + RATE // 4, len(mix))
        y = mix[begin:stop].astype(np.float64)
        nonzero = int(np.count_nonzero(y))
        rms = float(np.sqrt(np.mean(y ** 2))) / 32768
        correlation = None
        if ref is not None:
            offset = begin + round((track.get('start',0)-track.get('final_start',0)) * RATE)
            if offset >= 0 and offset+len(y) <= min(len(ref), round(track['end'] * RATE)):
                reference = ref[offset:offset+len(y)].astype(np.float64)
                reference -= reference.mean()
                signal = y - y.mean()
                norm = np.linalg.norm(reference) * np.linalg.norm(signal)
                if norm:
                    correlation = round(float(np.dot(reference, signal) / norm), 4)
        measurements.append(dict(start=begin/RATE, end=stop/RATE, nonzero=nonzero,
            samples=len(y), rms_dbfs=round(20*math.log10(rms),2) if rms else None,
            music_reference_correlation=correlation))
    return measurements


def audio_pts(video, duration):
    args = ['ffprobe', '-v', 'error', '-select_streams','a:0', '-show_frames', '-show_streams',
            '-show_entries','stream=sample_rate:frame=pts_time,nb_samples','-of','json', str(video)]
    data = json.loads(subprocess.check_output(args, timeout=180))
    frequency = int(data['streams'][0]['sample_rate'])
    ranges, cursor = [], 0.
    for frame in data['frames']:
        at = float(frame['pts_time'])
        if at - cursor > 2 / frequency:
            ranges.append([round(cursor,6),round(at,6)])
        cursor = max(cursor, at + int(frame['nb_samples']) / frequency)
    if duration - cursor > 2 / frequency:
        ranges.append([round(cursor,6),round(duration,6)])
    return ranges


def source_correlations(mix, plan):
    """Use independently decoded original audio to check the identity and start time of each spoken cue."""
    originals = {}
    results = []
    for start, finish, track, cue in dialogue_lines(plan):
        source = track['sha256']
        if source not in originals:
            path = Path(track['path'])
            if sha(path) != source:
                raise ValueError('登记原声音轨的文件已改变')
            duration = float(subprocess.check_output(['ffprobe','-v','error','-show_entries',
                'format=duration','-of','csv=p=0',str(path)]))
            originals[source] = np.frombuffer(export_pcm(path,duration),dtype='<i2').astype(np.float32)
        original = originals[source]
        begin = round(start*RATE)
        at = round((track['start']+cue['start'])*RATE)
        width = min(round((finish-start)*RATE), len(original)-at, len(mix)-begin) - 80
        best = shift = at_registered = None
        if width >= 120:
            actual = mix[begin+40:begin+40+width].astype(np.float32)
            actual -= actual.mean()
            norm = np.linalg.norm(actual)
            candidates = []
            for lag in range(-22,23):
                reference = original[at+40+lag:at+40+lag+width].copy()
                reference -= reference.mean()
                score = float(reference @ actual / max(1., np.linalg.norm(reference)*norm))
                candidates.append((score,lag))
            best, shift = max(candidates)
            at_registered = best
            if best < .96 and norm > 0:
                # Locate genuine original audio arriving early/late, including one-frame PTS holes.
                left = max(0,at+40-round(.12*RATE))
                right = min(len(original),at+40+width+round(.12*RATE))
                search = original[left:right].astype(np.float64)
                size = 1 << (len(search)+width-2).bit_length()
                energy = np.r_[0.,np.cumsum(search*search)]
                integrals = np.r_[0.,np.cumsum(search)]
                variance = energy[width:]-energy[:-width]-(integrals[width:]-integrals[:-width])**2/width
                dots = np.fft.irfft(np.fft.rfft(search,size)*np.fft.rfft(actual[::-1],size),size)[width-1:len(search)]
                scores = dots/np.maximum(1.,norm*np.sqrt(np.maximum(0.,variance)))
                k = int(np.argmax(scores))
                if scores[k] > best:
                    best,shift = float(scores[k]), left+k-at-40
        results.append(dict(start=round(start,3),end=round(finish,3),registered=cue['text'],
                            source_sha256=source,correlation=round(best,5) if best is not None else None,
                            correlation_at_registered_time=round(at_registered,5) if at_registered is not None else None,
                            playback_delay_ms=round(-shift*1000/RATE,2) if shift is not None else None))
    return results


def contiguous(ranges):
    merged=[]
    for start,end in ranges:
        if merged and abs(merged[-1][1]-start)<1e-5:
            merged[-1][1]=end
        else:
            merged.append([start,end])
    return merged


def compare(video, manifest, asr, visual, audio, output):
    digest = sha(video)
    plan, speech, sight, heard = map(read, (manifest, asr, visual, audio))
    for val in (plan['sha256'], speech['media_sha256'], sight['export_sha256'], heard['export_sha256']):
        if val != digest:
            raise ValueError('一份回执对应另一版成片')
    if heard['sample_rate'] != RATE:
        raise ValueError('盲听回执采样率不匹配')
    mix = np.frombuffer(export_pcm(video, heard['container_duration'], RATE), dtype='<i2')
    if hashlib.sha256(mix.tobytes()).hexdigest() != heard['pcm_sha256']:
        raise ValueError('盲听送入的整轨音频与导出片无法对上')
    if 'pcm_sha256' in speech and speech['pcm_sha256'] != heard['pcm_sha256']:
        raise ValueError('逐词转写与分段盲听使用了不同的音频时钟')
    cursor = 0
    for part in heard['segments']:
        if part['first_sample'] != cursor or part['past_last_sample'] <= cursor or part['finish_reason'] != 'stop':
            raise ValueError('盲听窗口缺失、重叠或回答被截断')
        stop = part['past_last_sample']
        if stop > len(mix) or (part['start'], part['end']) != (cursor/RATE, stop/RATE):
            raise ValueError('盲听窗口时间与采样位置不匹配')
        sent_digest = hashlib.sha256(wave_payload(mix[cursor:stop].tobytes(), RATE)).hexdigest()
        if sent_digest != part['input_wav_sha256']:
            raise ValueError('该窗口的实际声音与送审 WAV 不匹配')
        cursor = part['past_last_sample']
    if cursor != len(mix) or cursor != heard['actual_samples']:
        raise ValueError('盲听尚未覆盖整个文件')
    end = len(mix) / RATE
    wave_grid = measure_wave(mix, plan)
    words = [word for s in speech['segments'] for word in s['words'] if word['end'] > word['start']]
    spoken = [(w['start'], w['end']) for w in words]
    bgm = [(x['start'], x['end']) for x in wave_grid if (x['music_reference_correlation'] or 0) >= .90]
    zeros = [(x['start'], x['end']) for x in wave_grid if not x['nonzero']]
    registered = []
    cue_rows = []
    shot_bounds = [(n,s['timeline_start'],s['timeline_end']) for n,s in enumerate(plan['shots'],1)]
    def matching_shots(a,b):
        return [n for n,start,finish in shot_bounds if a+1e-5 < finish and b-1e-5 > start]
    for start, finish, track, cue in dialogue_lines(plan):
        registered.append((start, finish))
        context = ''.join(w['word'] for w in words if w['start'] < finish+.25 and w['end'] > start-.25)
        qwen_context = ''.join(r['heard'] for r in heard['segments'] if r['start'] < finish and r['end'] > start)
        close, sim = best_heard(cue['text'], context)
        qwen_close, qwen_sim = best_heard(cue['text'], qwen_context)
        cue_rows.append(dict(start=round(start,3), end=round(finish,3), shots=matching_shots(start,finish),registered=cue['text'],
            whisper_local=context, whisper_best=close, whisper_similarity=sim,
            qwen_window_best=qwen_close, qwen_similarity=qwen_sim,
            status='两路文字相符' if sim == 1 and qwen_sim == 1 else
                   '一路文字相符' if sim == 1 or qwen_sim == 1 else '原话待核'))
    shot_rows = []
    for n, s in enumerate(plan['shots'], 1):
        a, b = s['timeline_start'], s['timeline_end']
        observed = sight['visual_review']['shots_by_id'].get(f'S{n:02}')
        if not observed:
            raise ValueError(f'第 {n} 镜缺少画面独立观察')
        shot_rows.append(dict(shot=n, start=round(a,3), end=round(b,3),
            seen=observed['action'], picture_evidence=[observed['before'],observed['after']],
            continuity=observed['continuity'], repeat=observed['repeat'],
            blind_words=''.join(w['word'] for w in words if a <= (w['start']+w['end'])/2 < b),
            word_span_seconds=overlap_seconds(spoken,a,b), music_dominant_seconds=overlap_seconds(bgm,a,b),
            digital_zero_seconds=overlap_seconds(zeros,a,b)))
    # Whisper can stretch its word timestamps across a music interlude. Count that overlap explicitly.
    music_with_words = sum(overlap_seconds(spoken,a,b) for a,b in bgm)
    music_only = contiguous((a,b) for a,b in bgm if overlap_seconds(registered,a,b)==0 and overlap_seconds(spoken,a,b)==0)
    gaps = audio_pts(video,end)
    timing = source_correlations(mix,plan)
    for r in timing:
        r['shots']=matching_shots(r['start'],r['end'])
    report = dict(export_sha256=digest, source=str(video), duration=end, scopes='internal_diagnostics',
        input_receipts={k:{'path':str(p.resolve()),'sha256':sha(p)} for k,p in
                        [('manifest',manifest),('blind_whisper',asr),('independent_picture',visual),('blind_qwen',audio)]},
        coverage=dict(actual_audio_seconds=end, blind_windows=len(heard['segments']), actual_audio_samples=len(mix),
            registered_cue_span_seconds=overlap_seconds(registered,0,end), blind_word_span_seconds=overlap_seconds(spoken,0,end),
            word_span_overlapping_music_dominant=round(music_with_words,3),
            music_dominant_seconds=overlap_seconds(bgm,0,end), digital_zero_seconds=overlap_seconds(zeros,0,end),
            last_second_nonzero_pcm_samples=int(np.count_nonzero(mix[-RATE:])),
            last_second_pcm_samples=min(RATE,len(mix)), visual_shots=len(shot_rows)),
        original_audio_timestamp_gaps=gaps,
        music_dominant_ranges=contiguous(bgm), music_with_no_recognized_or_registered_voice=[
            dict(start=a,end=b,seconds=round(b-a,3),shots=matching_shots(a,b)) for a,b in music_only],
        source_audio_correlations=timing, source_timing_exceptions=[r for r in timing
            if r['correlation'] is None or r['correlation'] < .90 or abs(r['playback_delay_ms'] or 0)>10 or
            any(r['start']<b and r['end']>a for a,b in gaps)],
        unresolved_words=[r for r in cue_rows if r['status']=='原话待核'],
        word_checks=dict(count=len(cue_rows), status_counts=dict(Counter(x['status'] for x in cue_rows)), cues=cue_rows),
        last_heard_word=words[-1] if words else None, timeline=shot_rows, wave_grid=wave_grid,
        visual_decision=sight['visual_review']['decision'], visual_issues=sight['visual_review']['issues'],
        visual_followup=sight.get('visual_followup'),
        interpretation='每个 0.25 秒区间直接测量实际声音，与登记配乐同一时刻的归一化相关度达到 0.90 才计为配乐主导。'
            '较低相关度无法排除人声下还有配乐。盲听完整覆盖时长与实际说话时长分开。Whisper 用逐词时间，Qwen 用固定长度连续分段，'
            '分段内的同一句只有区间位置。去标点和全半角后逐字相符才标记相符；两路识别均有异文时交人听校。'
            '画面复用与同一成片哈希绑定的逐镜独立观察。此报告仅作内部诊断。')
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('video','manifest','asr','visual','audio','output'):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compare(**vars(args))
