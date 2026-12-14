"""Render an approved source timeline using separate licensed picture, voice and music sources."""
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from jacket_workflow import digest

ROOT = Path(__file__).resolve().parent
MODEL = ROOT/'data/production-voice'
PYTHON = ROOT/'data/rea-env/bin/python'
FPS = 25
TITLE_COLORS = dict(red='#ff4444',yellow='#ffdf24',blue='#46adff',green='#49e469')
CAPTION_Y = dict(top=220,middle=650,bottom=1020,lower=1120)


def display_size(video):
    w,h = video['width'],video['height']
    if any(abs(s.get('rotation',0)) % 180 == 90 for s in video.get('side_data_list', [])):
        return h,w
    return w,h


def portrait_asset(asset):
    # Older indexes stored coded dimensions, before applying the phone's display matrix.
    if asset['width'] < asset['height']:
        return True
    w,h,_ = media(asset['path'])
    return w<h


def media(path):
    meta = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams',
        '-show_format', '-of', 'json', str(path)], timeout=60))
    video = next((s for s in meta['streams'] if s['codec_type']=='video'), None)
    if not video:
        raise ValueError('文件没有视频画面')
    w,h = display_size(video)
    return w,h,float(video.get('duration') or meta['format']['duration'])


def require_evidence(row, keys, label):
    unknown = {'','unknown','未知','待核','待确认','未授权','无','pending','none'}
    for key in keys:
        value = row.get(key)
        if not isinstance(value,str) or value.strip().lower() in unknown:
            raise ValueError(f'{label}缺少 {key}')


def require_publish_rights(row, label):
    if not isinstance(row,dict):
        raise ValueError(f'{label}需要来源和授权记录')
    require_evidence(row,('rights_evidence',),label)
    if re.search(r'仅(?:供)?内部|内部试剪|未(?:获)?授权|仅参考|(?:授权|许可|发布权限).{0,4}(?:待核|待确认|未知)',row['rights_evidence']):
        raise ValueError(f'{label}未包含已确认的发布授权')


def audio_duration(path):
    data = json.loads(subprocess.check_output(['ffprobe','-v','error','-select_streams','a:0',
        '-show_entries','stream=duration:format=duration','-of','json',str(path)],timeout=60))
    if not data['streams']:
        raise ValueError('选择的独立声音素材没有音轨')
    return float(data['streams'][0].get('duration') or data['format']['duration'])


def recorded_cues(shot):
    track = shot['narration']
    duration = track['end']-track['start']
    cues = track.get('cues')
    if cues is None:
        cues = [dict(text=shot['copy'],start=0,end=duration)]
    if not isinstance(cues,list) or not cues or any(not isinstance(c,dict) for c in cues):
        raise ValueError('旁白字幕需要文字和本段内起止秒数')
    cursor=0
    for cue in cues:
        line=cue.get('text')
        if not isinstance(line,str) or not 0<len(line.strip())<=28:
            raise ValueError('请为超过 28 字的外部独白提供分句字幕和时码')
        if (any(type(cue.get(k)) not in (int,float) for k in ('start','end'))
                or not cursor<=cue['start']<cue['end']<=duration+.001):
            raise ValueError('外部旁白字幕重叠或超出所选片段')
        cursor=cue['end']
    if ''.join(c['text'] for c in cues).replace(' ','') != shot['copy'].replace(' ',''):
        raise ValueError('旁白字幕与对应文案不符')
    return cues


def registered_voice_excerpt(source, requested):
    """Resolve a shorter sequence of whole, previously timed lines to its actual audio range."""
    cues=source.get('cues')
    if not isinstance(cues,list) or not isinstance(requested,list) or not 0<len(requested)<len(cues):
        return None
    cues=recorded_cues(dict(narration=source,copy=source['transcript']))
    if not all(isinstance(c,dict) and isinstance(c.get('text'),str) for c in requested):
        return None
    words=[c['text'] for c in requested]
    matches=[cues[i:i+len(words)] for i in range(len(cues)-len(words)+1)
             if [c['text'] for c in cues[i:i+len(words)]]==words]
    if len(matches)!=1:
        return None
    selected=matches[0]
    offset=selected[0]['start']
    return dict(source,start=round(source['start']+offset,6),end=round(source['start']+selected[-1]['end'],6),
                transcript=''.join(words),cues=[dict(c,start=round(c['start']-offset,6),end=round(c['end']-offset,6)) for c in selected])


def portrait_declared(row):
    if row.get('native_vertical') is True:
        return True
    return row.get('visual_role')=='scene' and row.get('orientation_source')=='publisher_vertical_reframe'


def sku_matches(row, sku):
    role=row.get('visual_role','product')
    if role=='scene':
        return not row.get('sku')
    return role=='product' and row.get('sku')==sku


def checked_audio(track, role, sounds):
    if not isinstance(track,dict):
        raise ValueError(f'{role} 须是一段已授权本地声音')
    require_evidence(track,('path','sha256','source','rights_evidence'),role)
    path = Path(track['path'])
    if not path.is_file():
        raise ValueError(f'{role} 声音文件缺失')
    if path not in sounds:
        sounds[path]=(digest(path),audio_duration(path))
    fingerprint,duration=sounds[path]
    start,end=track.get('start'),track.get('end')
    if (fingerprint!=track['sha256'] or type(start) not in (int,float) or type(end) not in (int,float)
            or not 0<=start<end<=duration+.002):
        raise ValueError(f'{role} 文件指纹或音源时码无效')


def frame_ranges(shots):
    """Quantize source cuts once, preserving the frame count of a previously approved cut."""
    elapsed=0.0
    first=0
    ranges=[]
    for shot in shots:
        seconds=shot['end']-shot['start']
        frames=shot.get('retained_frames')
        if frames is None:
            elapsed+=seconds
        else:
            if type(frames) is not int or frames<=0 or abs(frames-seconds*FPS)>1.000001:
                raise ValueError('保留镜头的帧数与原片剪点不一致')
            elapsed=(first+frames)/FPS
        last=round(elapsed*FPS)
        ranges.append((first,last))
        first=last
    return ranges


def dialogue_lines(plan):
    """Yield (final in, final out, source track, source offset) for each registered line."""
    tracks = [(v['final_start'], v, v['transcript']) for v in plan.get('voice_timeline', [])]
    if not tracks:
        for (first,last),shot in zip(frame_ranges(plan['shots']),plan['shots'],strict=True):
            if shot.get('narration'):
                for cue in recorded_cues(shot):
                    end=min(first/FPS+cue['end'],last/FPS)
                    if first/FPS+cue['start']<end:
                        yield first/FPS+cue['start'],end,shot['narration'],cue
        return
    for offset, track, line in tracks:
        for cue in recorded_cues(dict(narration=track, copy=line)):
            yield offset+cue['start'], offset+cue['end'], track, cue


def check_dialogue_spacing(plan, length):
    limit = plan.get('short_dialogue_gap_seconds')
    if limit is None or length > 30:
        return
    cursor = 0
    intervals=[(start,end) for start,end,_,_ in dialogue_lines(plan)]
    if not intervals:
        raise ValueError('短对白版缺少已登记的原声')
    for start, end in intervals + [(length,length)]:
        if start-cursor > limit+.000001:
            raise ValueError(f'短片 {cursor:.2f}–{start:.2f} 秒没有对白，超过本批 {limit:g} 秒。请先排原声，再按句子配画面。')
        cursor=max(cursor,end)


def validate_timeline(plan):
    length=frame_ranges(plan['shots'])[-1][1]/FPS if plan['shots'] else 0
    voices=plan.get('voice_timeline',[])
    if not isinstance(voices,list) or ('voice_timeline' in plan and not voices):
        raise ValueError('voice_timeline 需要至少一段原声')
    if voices and any(s.get('narration') is not None for s in plan['shots']):
        raise ValueError('已有全片独白时间线，请移除重复的逐镜旁白')
    for number,shot in enumerate(plan['shots'],1):
        if shot.get('sync_source_audio') is not True:
            continue
        voice=shot.get('narration') or {}
        start,end=voice.get('start'),voice.get('end')
        if (not shot.get('sha256') or voice.get('sha256')!=shot['sha256']
                or type(start) not in (int,float) or type(end) not in (int,float)
                or not (abs(start-shot['start'])<=1e-6 and start<end<=shot['end']+1e-6)):
            raise ValueError(f'第 {number} 镜须保留同期原声：画面和录音需来自同一原件、从同一时码开始，并保留整句。')
    if 'bgm' in plan and any(s.get('music') is not None for s in plan['shots']):
        raise ValueError('已有全片配乐，请移除重复的逐镜音乐')
    cursor=0
    for role,track in [('旁白',v) for v in voices]+([('配乐',plan['bgm'])] if 'bgm' in plan else []):
        if not isinstance(track,dict):
            raise ValueError(f'{role} 需要声音记录')
        require_evidence(track,('path','sha256','source','rights_evidence'),role)
        start,end=track.get('start'),track.get('end')
        offset=track.get('final_start',0 if role=='配乐' else None)
        gain=track.get('volume',1)
        attack,release=track.get('fade_in',0),track.get('fade_out',0)
        if any(type(n) not in (float,int) or n<0 or not math.isfinite(n) for n in (start,end,offset,gain,attack,release)):
            raise ValueError(f'{role} 音量和时码须为非负有限数值')
        span=end-start
        if span<=0 or attack+release>span+.000001 or gain<=0:
            raise ValueError(f'{role} 音源长度、音量或淡化时间无效')
        if role=='配乐':
            if offset!=0 or abs(length-span)>.5/FPS+.000001:
                raise ValueError('全片 BGM 从成片 0 秒起，须覆盖全片时长')
        else:
            if offset<cursor-.000001 or offset+span>length+.5/FPS+.000001:
                raise ValueError('独白时间线重叠、顺序错误或超出成片')
            require_evidence(track,('transcript',),role)
            recorded_cues(dict(narration=track,copy=track['transcript']))
            cursor=offset+span
    check_dialogue_spacing(plan,length)


def needs_tts(plan):
    return plan.get('narration_mode')!='none' and not plan.get('voice_timeline') and any(
        s.get('narration') is None and s.get('copy')!='' for s in plan['shots'])


def subtitle_cues(shot):
    cues=shot.get('subtitle_cues')
    if not isinstance(cues,list) or not cues:
        raise ValueError('无独白镜头需提供 subtitle_cues 分句时码')
    return recorded_cues(dict(copy=shot['copy'],narration=dict(start=0,end=shot['end']-shot['start'],cues=cues)))


def caption_key(text):
    return re.sub(r'[^\w]','',text).casefold()


def caption_overlays(cues, confirmed, continued=False):
    """Draw the registered dialogue except on frames where the source already shows that complete line."""
    if (continued and len(cues)>=2 and cues[0]['start']==0 and cues[0]['end']<.5/FPS
            and cues[1]['start']<=.5/FPS<cues[1]['end'] and any(
                n['start']==0 and caption_key(n['text'])==caption_key(cues[1]['text']) for n in confirmed)):
        # A sub-frame remnant already shown in the preceding shot would cover the incoming native line.
        cues=cues[1:]
    overlays=[]
    for cue in cues:
        spans=[(cue['start'],cue['end'])]
        key=caption_key(cue['text'])
        for native in confirmed:
            if not key or key!=caption_key(native['text']):
                continue
            # Both endpoints are independently observed frames, not the next OCR sample.
            lo=math.ceil(native['start']*FPS-1e-8)/FPS
            hi=(math.floor(native['end']*FPS+1e-8)+1)/FPS
            if lo>=hi:
                continue
            spans=[(x,y) for a,b in spans for x,y in ((a,min(b,lo)),(max(a,hi),b)) if x<y]
        overlays.extend(dict(cue,start=a,end=b) for a,b in spans)
    return overlays


def check_action_title(shot):
    if 'action_title' not in shot:
        return
    cue=shot['action_title']
    if not isinstance(cue,dict):
        raise ValueError('动作大字需要文字、颜色、位置和镜头内时码')
    text=cue.get('text')
    if not isinstance(text,str) or not text.strip() or len(text)>8 or not text.isprintable():
        raise ValueError('动作大字限单行 1–8 字')
    caption_position=shot.get('subtitle_position','bottom')
    if (not isinstance(cue.get('color'),str) or cue['color'] not in TITLE_COLORS or
            cue.get('position') not in ('top','middle','bottom') or cue['position']==('bottom' if caption_position=='lower' else caption_position)):
        raise ValueError('动作大字需选可用颜色与位置，并避开口播字幕')
    start,end=cue.get('start'),cue.get('end')
    if (any(type(n) not in (float,int) or not math.isfinite(n) for n in (start,end)) or
            not 0<=start<end<=shot['end']-shot['start']+.000001 or end-start<1/FPS-.000001):
        raise ValueError('动作大字须在镜头内至少显示一帧')


def checked_sources(plan):
    cache = {}
    sounds = {}
    if not plan.get('sku') or not plan.get('shots'):
        raise ValueError('缺少货号或剪辑镜头')
    if not any(s.get('visual_role','product')=='product' for s in plan['shots']):
        raise ValueError('正式带货片缺少同款商品画面')
    has_recording=bool(plan.get('voice_timeline') or any(s.get('narration') for s in plan['shots']))
    for i,s in enumerate(plan['shots'],1):
        internal=plan.get('scope')=='internal'
        if not sku_matches(s,plan['sku']):
            raise ValueError(f'第 {i} 镜须核实同款商品或明确登记环境镜头')
        fields=('source','visual') if has_recording and s.get('copy')=='' else ('source','visual','copy')
        require_evidence(s,fields,f'第 {i} 镜')
        if not internal:
            require_publish_rights(s,f'第 {i} 镜')
        if not internal and s.get('ai_generated') is True:
            require_evidence(s,('ai_evidence',),f'第 {i} 镜 AI 画面')
        if s.get('subtitle_position','bottom') not in tuple(CAPTION_Y):
            raise ValueError(f'第 {i} 镜字幕位置无效')
        native=s.get('confirmed_source_captions',[])
        if not isinstance(native,list) or any(not isinstance(c,dict) or not isinstance(c.get('text'),str)
                or not caption_key(c['text']) or any(type(c.get(k)) not in (int,float) or not math.isfinite(c[k])
                for k in ('start','end')) or not 0<=c['start']<=c['end']<=s['end']-s['start']+1e-6 for c in native):
            raise ValueError(f'第 {i} 镜原片字幕须有已识别文字和镜内阳性时码')
        check_action_title(s)
        path = Path(s['path'])
        if path not in cache:
            cache[path] = (digest(path),*media(path))
        sha,w,h,span = cache[path]
        if sha != s.get('sha256') or not 0 <= s['start'] < s['end'] <= span+.05:
            raise ValueError(f'第 {i} 镜的文件指纹、方向或时码不符')
        if s.get('framing') is not None:
            frame=s['framing']
            if not isinstance(frame,dict) or any(type(frame.get(k)) is not int for k in ('x','y','width','height')):
                raise ValueError('重构图需填写整数裁剪框')
            if not (0<=frame['x']<frame['x']+frame['width']<=w and 0<=frame['y']<frame['y']+frame['height']<=h):
                raise ValueError('裁剪框超出源画面')
        if plan.get('narration_mode')=='none':
            if s.get('narration') is not None or plan.get('voice_timeline'):
                raise ValueError('无独白任务不能混入旁白')
            subtitle_cues(s)
        for role in ('narration','music'):
            track = s.get(role)
            if track is None:
                continue
            if not internal:
                require_publish_rights(track,role)
            checked_audio(track,role,sounds)
            if track['end']-track['start']>s['end']-s['start']+.001:
                raise ValueError(f'第 {i} 镜 {role} 音源超过镜长')
            if role=='narration':
                recorded_cues(s)
    validate_timeline(plan)
    for track in plan.get('voice_timeline',[]):
        if plan.get('scope')!='internal':
            require_publish_rights(track,'旁白')
        checked_audio(track,'旁白',sounds)
    if 'bgm' in plan:
        if plan.get('scope')!='internal':
            require_publish_rights(plan['bgm'],'配乐')
        checked_audio(plan['bgm'],'配乐',sounds)


def render_item(plan, folder, item_id):
    """Use the project's existing media environment; keep the HTTP process stdlib-only."""
    checked_sources(plan)
    if not PYTHON.is_file():
        raise ValueError('缺少媒体处理环境')
    if needs_tts(plan) and not (MODEL/'model.int8.onnx').is_file():
        raise ValueError('缺少本地中文配音环境，请安装 production-voice 模型')
    result = subprocess.run([str(PYTHON),str(Path(__file__).resolve()),str(folder),str(int(item_id))],
        input=json.dumps(plan,ensure_ascii=False),text=True,capture_output=True,timeout=1800)
    if result.returncode:
        raise ValueError('制作失败：'+result.stderr.strip().split('\n')[-1][:400])
    return json.loads(result.stdout)


def ff(*args):
    subprocess.run(['ffmpeg','-v','error','-nostdin','-xerror',*map(str,args)],check=True,timeout=600)


def speaker():
    import sherpa_onnx as so
    vits = so.OfflineTtsVitsModelConfig(model=str(MODEL/'model.int8.onnx'),
        tokens=str(MODEL/'tokens.txt'),lexicon=str(MODEL/'lexicon.txt'),dict_dir=str(MODEL/'dict'))
    model = so.OfflineTtsModelConfig(vits=vits,num_threads=3)
    config = so.OfflineTtsConfig(model=model,rule_fsts=','.join(str(MODEL/f) for f in ('phone.fst','date.fst','number.fst')))
    return so.OfflineTts(config)


def phrases(copy):
    # Cap at two subtitle lines and prefer a spoken pause over a mid-word break.
    result, current = [], ''
    for clause in re.findall(r'[^，。！？；、,.!?;]+[，。！？；、,.!?;]*',copy):
        if len(current)+len(clause)>28 and current:
            result.append(current)
            current=''
        while len(clause)>28:
            result.append(clause[:28])
            clause=clause[28:]
        current+=clause
    if current:
        result.append(current)
    if not result:
        raise ValueError('镜头文案缺少可朗读的内容')
    return result


def caption(path, text, position='bottom'):
    from PIL import Image, ImageDraw, ImageFont
    image = Image.new('RGBA',(720,1280))
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype('/System/Library/Fonts/STHeiti Medium.ttc',38)
    lines = [text] if len(text)<=15 else [text[:math.ceil(len(text)/2)],text[math.ceil(len(text)/2):]]
    baseline=CAPTION_Y[position]
    for i,line in enumerate(lines):
        draw.text((360,baseline+(1-len(lines)+i)*55),line,font=font,anchor='mm',
                  fill='white',stroke_width=3,stroke_fill='#171515')
    image.save(path)


def draw_action_title(path, cue):
    from PIL import Image, ImageDraw, ImageFont
    image=Image.new('RGBA',(720,1280))
    draw=ImageDraw.Draw(image)
    font=ImageFont.truetype('/System/Library/Fonts/STHeiti Medium.ttc',90)
    text=cue['text']
    width=draw.textlength(text,font=font)
    if width>620:
        font=font.font_variant(size=int(90*620/width))
    y={'top':216,'middle':620,'bottom':994}[cue['position']]
    draw.text((360,y+4),text,font=font,anchor='mm',fill='white',stroke_width=8,stroke_fill='#241718')
    draw.text((360,y),text,font=font,anchor='mm',fill=TITLE_COLORS[cue['color']],stroke_width=3,stroke_fill='white')
    image.save(path)


def original_music(count, rate, offset=0):
    import numpy as np
    t = offset + np.arange(count,dtype='float64') / rate
    # Quiet plucked arpeggio with a continuous clock across edits.
    beat = .52
    notes = np.array([50,57,62,66,47,54,59,62,43,50,55,59,45,52,57,61])
    frequency = 440*np.exp2((notes[(t/beat).astype(int)%len(notes)]-69)/12)
    phase = t % beat
    return .035 * np.minimum(1,phase/.018) * np.exp(-phase*8) * np.sin(2*np.pi*frequency*phase)


def clip_sound(track, rate):
    import numpy as np
    raw=subprocess.check_output(['ffmpeg','-nostdin','-v','error','-xerror','-ss',str(track['start']),
        '-i',track['path'],'-t',str(track['end']-track['start']),'-map','0:a:0','-ar',str(rate),
        '-ac','1','-f','f32le','-'],timeout=180)
    pcm=np.frombuffer(raw,dtype='<f4')
    expected=round((track['end']-track['start'])*rate)
    if abs(len(pcm)-expected)>.03*rate or not len(pcm) or np.max(np.abs(pcm))<.0001:
        raise ValueError('源音轨所选区间不足或静音')
    return pcm


def check_exported_dialogue(final, plan):
    """Match each registered line against the decoded final mix, including its timing."""
    import numpy as np
    rate=8000
    raw=subprocess.check_output(['ffmpeg','-v','error','-xerror','-i',str(final),'-map','0:a:0',
        '-ac','1','-ar',str(rate),'-f','f32le','-'],timeout=180)
    mix=np.frombuffer(raw,dtype='<f4')
    checks=[]
    for start,end,track,cue in dialogue_lines(plan):
        source=clip_sound(dict(track,start=track['start']+cue['start'],end=track['start']+cue['end']),rate)
        segment=mix[round(start*rate):round(end*rate)]
        n=min(len(source),len(segment))
        trim=min(80,n//4)
        if trim < 2:
            raise ValueError(f'{start:.2f} 秒的对白太短，无法核验')
        signal=segment[trim:n-trim].astype(float)
        signal-=signal.mean()
        norm=np.linalg.norm(signal)
        best=0.
        for lag in range(-min(12,trim),min(12,trim)+1):
            ref=source[trim+lag:n-trim+lag].astype(float)
            ref-=ref.mean()
            score=float(np.dot(signal,ref)/max(norm*np.linalg.norm(ref),1e-12))
            best=max(best,score)
        if norm/math.sqrt(len(signal))<.01:
            raise ValueError(f'导出片 {start:.2f}–{end:.2f} 秒的对白音量过低，请检查混音')
        if best<.75:
            raise ValueError(f'导出片 {start:.2f}–{end:.2f} 秒的声音与登记对白不符（{best:.2f}），请检查混音和入点')
        checks.append(dict(start=round(start,3),end=round(end,3),text=cue['text'],correlation=round(best,3)))
    return checks


def level_and_fade(pcm, rate, target, fade):
    import numpy as np
    energy=float(np.sqrt(np.mean(np.square(pcm))))
    gain=min(target/max(.00001,energy),.85/max(.00001,float(np.max(np.abs(pcm)))))
    out=pcm*gain
    count=min(len(out)//2, round(rate*fade))
    if count:
        ramp=np.linspace(0,1,count)
        out[:count]*=ramp
        out[-count:]*=ramp[::-1]
    return out


def lay_track(mix, track, rate, target):
    import numpy as np
    offset=round(track.get('final_start',0)*rate)
    pcm=level_and_fade(clip_sound(track,rate),rate,target,0)
    pcm=pcm[:len(mix)-offset]*track.get('volume',1)
    for key in ('fade_in','fade_out'):
        count=min(len(pcm),round(track.get(key,0)*rate))
        if count:
            ramp=np.linspace(0,1,count)
            if key=='fade_in':
                pcm[:count]*=ramp
            else:
                pcm[-count:]*=ramp[::-1]
    mix[offset:offset+len(pcm)]+=pcm


def write_audio(path, segments, rate, *, mixed=False):
    import numpy as np
    import wave
    mix=np.concatenate(segments)
    if not mixed:
        t=np.arange(len(mix))/rate
        mix=mix+original_music(len(mix),rate)*np.clip((len(t)/rate-t)/.8,0,1)
    with wave.open(str(path),'wb') as wav:
        wav.setparams((1,2,rate,0,'NONE','not compressed'))
        wav.writeframes((np.clip(mix,-.98,.98)*32767).astype('<i2').tobytes())


def normalize_mix(path):
    # Measure the complete mix first so that quiet speech is lifted consistently across cuts.
    target = 'loudnorm=I=-16:TP=-1.5:LRA=11'
    measured = subprocess.run(['ffmpeg','-hide_banner','-nostdin','-i',str(path),
        '-af',target+':print_format=json','-f','null','-'],capture_output=True,text=True,check=True,timeout=120)
    stats = json.loads(measured.stderr[measured.stderr.rfind('{'):measured.stderr.rfind('}')+1])
    settings = ':'.join(f'measured_{k}={stats["input_"+k]}' for k in ('i','tp','lra','thresh'))
    return f'{target}:{settings}:offset={stats["target_offset"]}:linear=true'


def build(plan,folder,item_id):
    import numpy as np
    tts = speaker() if needs_tts(plan) else None
    rate = tts.sample_rate if tts else 44100
    folder.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=folder) as staging:
        work=Path(staging)
        parts, audio, log = [], [], []
        clock = 0
        ranges=frame_ranges(plan['shots'])
        voices=plan.get('voice_timeline',[])
        timed_cues=[]
        for track in voices:
            for cue in recorded_cues(dict(narration=track,copy=track['transcript'])):
                timed_cues.append(dict(cue,start=track['final_start']+cue['start'],end=track['final_start']+cue['end']))
        for i,shot in enumerate(plan['shots']):
            first,last=ranges[i]
            frames=last-first
            length = frames/FPS
            samples = round(length*rate)
            if samples<=0:
                raise ValueError(f'第 {i+1} 镜不足一帧')
            if plan.get('narration_mode')=='none':
                cues=subtitle_cues(shot)
                voice=None
            elif voices:
                cues=[dict(c,start=max(0,c['start']-clock),end=min(length,c['end']-clock))
                      for c in timed_cues if c['start']<clock+length and c['end']>clock]
                voice=None
            elif shot.get('narration') is not None:
                cues=recorded_cues(shot)
                voice=clip_sound(shot['narration'],rate)
            elif shot['copy']=='':
                cues=[]
                voice=None
            else:
                lines=phrases(shot['copy'])
                takes=[np.asarray(tts.generate(line,sid=0,speed=1.05).samples,dtype=np.float32) for line in lines]
                if sum(map(len,takes))>samples:
                    takes=[np.asarray(tts.generate(line,sid=0,speed=1.22).samples,dtype=np.float32) for line in lines]
                if any(not len(t) or np.max(np.abs(t))<.001 for t in takes):
                    raise ValueError(f'第 {i+1} 镜配音为空，请核对文案')
                voice=np.concatenate(takes)
                if len(voice)>samples:
                    raise ValueError(f'第 {i+1} 镜有 {length:.2f} 秒，口播需要 {len(voice)/rate:.2f} 秒。请缩短该句或延长镜头')
                cues=[]
                cursor=0
                for line,take in zip(lines,takes):
                    cues.append(dict(text=line,start=cursor/rate,end=(cursor+len(take))/rate))
                    cursor+=len(take)
            mix=np.zeros(samples,dtype=np.float32)
            if voice is not None:
                voice=level_and_fade(voice[:samples],rate,.12,.009)
                mix[:len(voice)]+=voice
            if 'bgm' not in plan and plan.get('narration_mode')!='none':
                bed=(clip_sound(shot['music'],rate)[:samples] if shot.get('music') is not None
                     else original_music(samples,rate,clock))
                bed=level_and_fade(bed,rate,.019,.065)
                mix[:len(bed)]+=bed
            args=['-ss',shot['start'],'-t',shot['end']-shot['start'],'-i',shot['path']]
            frame=shot.get('framing')
            crop=f"crop={frame['width']}:{frame['height']}:{frame['x']}:{frame['y']}," if frame else ''
            color='0x182122' if plan.get('scope')=='internal' else 'black'
            filters=['[0:v]'+crop+f'scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2:color={color},setsar=1,fps=25,tpad=stop_mode=clone:stop_duration=0.04,format=yuv420p[v0]']
            position=shot.get('subtitle_position','bottom')
            continued=bool(voices) and any(c['start']<clock<c['end'] for c in timed_cues)
            overlays=caption_overlays(cues,shot.get('confirmed_source_captions',[]),continued)
            for j,cue in enumerate(overlays):
                png=work/f'sub-{i}-{j}.png'
                caption(png,cue['text'],position)
                args.extend(['-i',png])
                start,end=cue['start'],cue['end']
                filters.append(f"[v{j}][{j+1}:v]overlay=enable='gte(t,{start})*lt(t,{end})'[v{j+1}]")
            layer=len(overlays)
            title=shot.get('action_title')
            if title:
                png=work/f'title-{i}.png'
                draw_action_title(png,title)
                args.extend(['-i',png])
                start,end=title['start'],title['end']
                filters.append(f"[v{layer}][{layer+1}:v]overlay=y='-14*max(0,1-(t-{start})/0.12)':enable='gte(t,{start})*lt(t,{end})'[v{layer+1}]")
                layer+=1
            part=work/f'part{i}.mp4'
            ff(*args,'-filter_complex',';'.join(filters),'-map',f'[v{layer}]','-frames:v',frames,
               '-an','-c:v','libx264','-preset','veryfast','-crf','19','-pix_fmt','yuv420p',part)
            parts.append(part)
            audio.append(mix)
            absolute=[dict(c,start=c['start']+clock,end=min(c['end'],length)+clock) for c in cues]
            log.append(dict(shot,timeline_start=clock,timeline_end=clock+length,cues=absolute,
                subtitle_position=position,narration_mode='none' if plan.get('narration_mode')=='none' else 'timeline' if voices else 'source' if shot.get('narration') else 'picture_only' if shot['copy']=='' else 'tts',
                music_mode='timeline' if 'bgm' in plan else 'source' if shot.get('music') else 'original'))
            if title:
                log[-1]['action_title_timeline']=dict(title,start=clock+title['start'],end=clock+min(length,title['end']))
            clock+=length
        mix=np.concatenate(audio)
        if plan.get('narration_mode')=='none' and 'bgm' not in plan:
            mix+=original_music(len(mix),rate)*np.clip(np.arange(len(mix))/rate/.15,0,1)*np.clip((len(mix)-np.arange(len(mix)))/rate,0,1)
        for track in voices:
            lay_track(mix,track,rate,.12)
        if 'bgm' in plan:
            lay_track(mix,plan['bgm'],rate,.019)
        write_audio(work/'mix.wav',[mix],rate,mixed=True)
        (work/'concat.txt').write_text(''.join(f"file '{p.name}'\n" for p in parts))
        final=work/'video.mp4'
        ff('-f','concat','-safe','1','-i',work/'concat.txt','-i',work/'mix.wav','-map','0:v:0','-map','1:a:0',
           '-c:v','copy','-af',normalize_mix(work/'mix.wav'),'-ar','48000','-c:a','aac','-b:a','160k',
           '-t',f'{clock:.8f}','-movflags','+faststart',final)
        w,h,span=media(final)
        if (w,h)!=(720,1280) or abs(span-clock)>.1:
            raise ValueError('导出尺寸或时长校验失败')
        ff('-i',final,'-f','null','-')
        dialogue_checks=None
        if (plan.get('short_dialogue_gap_seconds') is not None and clock<=30.000001
                or any(s.get('sync_source_audio') for s in plan['shots'])):
            dialogue_checks=check_exported_dialogue(final,plan)
        version=folder/f'item-{item_id}-{uuid4().hex}'
        delivery=work/'version'
        delivery.mkdir()
        final.rename(delivery/'video.mp4')
        sha=digest(delivery/'video.mp4')
        report=dict(plan,shots=log,duration=span,sha256=sha,
                    voice_model='MeloTTS Chinese (MyShell.ai), MIT' if tts else None,
                    voice_model_sha256=digest(MODEL/'model.int8.onnx') if tts else None,
                    technical_checks=['全片可解码','画幅与时长核对'],review='待逐片复审')
        if dialogue_checks is not None:
            report['exported_dialogue']=dialogue_checks
            report['technical_checks'].append('已核对成片逐句原声与入点')
        (delivery/'manifest.json').write_text(json.dumps(report,indent=2,ensure_ascii=False))
        delivery.rename(version)
        return dict(output_path=str(version/'video.mp4'),manifest_path=str(version/'manifest.json'),
                    duration=span,sha256=sha,shots=log)


if __name__=='__main__':
    print(json.dumps(build(json.load(sys.stdin),Path(sys.argv[1]).resolve(),int(sys.argv[2])),ensure_ascii=False))
