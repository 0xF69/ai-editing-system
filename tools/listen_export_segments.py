"""Blindly transcribe consecutive windows of an exported MP4 with a local Qwen Omni server."""
import argparse
import base64
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path
import subprocess
import time
from urllib.request import build_opener, ProxyHandler, Request
from urllib.parse import urlsplit
import wave


PROMPT = ('只听录音，用原语言逐字转写听清的说话。不要推测未听清的字。'
          '只有音乐、噪音或静音时填空字符串。只填 transcript。')
SCHEMA = {'type': 'object', 'properties': {'transcript': {'type': 'string'}},
          'required': ['transcript'], 'additionalProperties': False}


class MissingAudioWindow(Exception):
    """An actual inference is needed to complete this recording."""


def wave_payload(raw, rate):
    stream = io.BytesIO()
    with wave.open(stream, 'wb') as wav:
        wav.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        wav.writeframes(raw)
    return stream.getvalue()


def export_pcm(video, duration, rate=16000):
    # AAC edits can leave a PTS gap. Concatenating decoded samples silently shifts later words.
    filters = (f'aresample={rate}:async=1:min_hard_comp=0.001:first_pts=0,'
               f'atrim=end={duration},apad=whole_dur={duration}')
    return subprocess.check_output(['ffmpeg', '-nostdin', '-xerror', '-v', 'error', '-i', str(video),
        '-map','0:a:0','-af', filters, '-ac','1','-ar',str(rate),'-c:a','pcm_s16le','-f','s16le','-'], timeout=900)


def listen_export(video, output, url, model, window, reuse=None):
    if url is not None and urlsplit(url).hostname not in ('127.0.0.1', 'localhost', '::1'):
        raise ValueError('内部盲听服务须运行在本机回环地址')
    if not 1 <= window <= 30:
        raise ValueError('分段长度应在 1 至 30 秒之间')
    with video.open('rb') as f:
        digest = hashlib.file_digest(f, 'sha256').hexdigest()
    duration = float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries',
        'format=duration', '-of', 'csv=p=0', str(video)]))
    rate = 16000
    pcm = export_pcm(video, duration, rate)
    samples = len(pcm) // 2
    if not samples or len(pcm) % 2:
        raise ValueError('没有可读的完整 PCM 音频样本')
    signature = {'export_sha256': digest, 'model': model, 'prompt': PROMPT, 'window_seconds': window,
                 'pcm_sha256': hashlib.sha256(pcm).hexdigest(), 'sample_rate': rate,
                 'actual_samples': samples, 'container_duration': duration, 'clock': 'audio_pts'}
    report = dict(signature, endpoint=url, source=str(video.resolve()), segments=[])
    if output.exists():
        previous = json.loads(output.read_text())
        if any(previous.get(k) != v for k, v in signature.items()):
            raise ValueError('已有回执的成片、分段、模型或提示不匹配，请改用新输出文件')
        report = previous
    reusable = []
    if reuse is not None:
        prior = json.loads(reuse.read_text())
        if any(prior.get(k) != signature[k] for k in ('export_sha256','model','prompt','window_seconds','sample_rate')):
            raise ValueError('复用回执的成片、模型或分段不一致')
        reusable = prior['segments']
        report['reused_from'] = str(reuse.resolve())
    if url is not None:
        report['endpoint'] = url
    existing = {(r['first_sample'], r['past_last_sample']): r for r in reusable + report['segments']}
    verified = []
    def save():
        report['segments'] = list(verified)
        report['captured_at'] = datetime.now().astimezone().isoformat(timespec='seconds')
        temp = output.with_suffix('.partial')
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
        temp.replace(output)
    opener = build_opener(ProxyHandler({}))
    for begin in range(0, samples, window * rate):
        end = min(begin + window * rate, samples)
        payload = wave_payload(pcm[begin * 2:end * 2], rate)
        wav_sha = hashlib.sha256(payload).hexdigest()
        prior = existing.get((begin, end))
        if prior and prior.get('input_wav_sha256') == wav_sha and prior.get('finish_reason') == 'stop':
            verified.append(prior)
            continue
        if url is None:
            raise MissingAudioWindow(f'{begin / rate:g} 秒处仍需盲听')
        message = {'model': model, 'temperature': 0, 'max_tokens': 320, 'cache_prompt': False,
                   'messages': [{'role': 'user', 'content': [
                       {'type': 'input_audio', 'input_audio': {'format': 'wav', 'data': base64.b64encode(payload).decode()}},
                       {'type': 'text', 'text': PROMPT}]}],
                   'response_format': {'type': 'json_schema', 'json_schema': {
                       'name': 'blind_transcription', 'strict': True, 'schema': SCHEMA}}}
        req = Request(url, data=json.dumps(message).encode(), headers={'Content-Type': 'application/json'})
        started = time.monotonic()
        with opener.open(req, timeout=300) as response:
            answer = json.load(response)['choices'][0]
        raw = answer['message']['content']
        text = json.loads(raw)['transcript']
        if not isinstance(text, str) or answer.get('finish_reason') != 'stop':
            raise ValueError(f'{begin / rate:g} 秒处的盲听回答不完整')
        verified.append(dict(first_sample=begin, past_last_sample=end, start=begin / rate,
            end=end / rate, input_wav_sha256=wav_sha, heard=text, raw=raw,
            finish_reason=answer['finish_reason'], elapsed_seconds=round(time.monotonic() - started, 3)))
        save()
        print(f'{end/rate:.2f}/{samples/rate:.2f} 秒', flush=True)
    save()
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('video', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--endpoint', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--window-seconds', type=int, default=12)
    parser.add_argument('--reuse', type=Path)
    args = parser.parse_args()
    listen_export(args.video, args.output, args.endpoint, args.model, args.window_seconds, args.reuse)
