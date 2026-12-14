"""Check every output frame against the intended source and verify the soundtrack."""
from array import array
from sample_render import portrait_filter
import json
import math
import subprocess


def decode(args):
    return subprocess.check_output(['ffmpeg','-nostdin','-v','error','-xerror',*args],timeout=180)


def inspect(output, assets, plan, soundtrack):
    issues=[]
    raw=decode(['-i',str(output),'-an','-vf','scale=24:40','-fps_mode','passthrough','-pix_fmt','rgb24','-f','rawvideo','-'])
    size=24*40*3
    frames=[raw[i:i+size] for i in range(0,len(raw),size)]
    offset=0
    for shot in plan['shots']:
        span=shot['out']-shot['in']
        limit = f",trim=end_frame={int(shot['frames'])}" if 'frames' in shot else ''
        transform=f'{portrait_filter(shot)},fps=30{limit},setpts=PTS-STARTPTS'
        video_filter=['-vf',transform+',scale=24:40']
        if shot.get('caption_png'):
            video_filter=['-i',str(shot['caption_png']),'-filter_complex',
                          f'[0:v]{transform}[base];[base][1:v]overlay=0:0:format=yuv420,scale=24:40']
        reference=decode(['-ss',str(shot['in']),'-t',str(span),'-i',str(assets[shot['asset']]),'-an',
            *video_filter,
            '-fps_mode','passthrough','-pix_fmt','rgb24','-f','rawvideo','-'])
        count=len(reference)//size
        bad=[]
        for j in range(count):
            if offset+j>=len(frames):
                bad.append(j)
                continue
            observed=frames[offset+j]
            expected=reference[j*size:(j+1)*size]
            if sum(abs(a-b) for a,b in zip(observed,expected))/size>12:
                bad.append(j)
        if bad:
            issues.append({'start':(offset+bad[0])/30,'end':(offset+bad[-1]+1)/30,'role':shot['role'],
                           'fix':'用方案中记录的源素材起止时间重建此段。'})
        offset+=count
    if abs(len(frames)-offset)>1:
        issues.append({'start':min(offset,len(frames))/30,'end':max(offset,len(frames))/30,'fix':'校正导出帧数。'})
    def audio(path,seconds):
        samples=array('h')
        samples.frombytes(decode(['-i',str(path),'-t',str(seconds),'-vn','-ar','8000','-ac','1','-f','s16le','-']))
        return samples
    length=sum(s['out']-s['in'] for s in plan['shots'])
    a,b=audio(output,length),audio(soundtrack,length)
    norm=math.sqrt(sum(x*x for x in a)*sum(x*x for x in b))
    similarity=sum(x*y for x,y in zip(a,b))/norm if norm else 0
    if abs(len(a)-len(b))>800 or similarity<.93:
        issues.append({'start':0,'end':length,'fix':'从指定的无独白音轨重新混音。'})
    return {'frames_checked':len(frames),'audio_similarity':round(similarity,4),'issues':issues}


def render_checked(render,assets,plan,folder,task_id,soundtrack,check_actions=None,reselect=None):
    history=[]
    for attempt in range(4):
        output=render(assets,plan,folder,task_id)
        report=inspect(output,assets,plan,soundtrack)
        if check_actions:
            report['issues'].extend(check_actions(output,plan))
        history.append({'timeline':list(plan['shots']),'round':attempt,'file':output.name,**report})
        (folder/f'review-{task_id}.json').write_text(json.dumps(history,ensure_ascii=False,indent=2))
        if not report['issues']:
            return output
        actions=[issue for issue in report['issues'] if issue.get('kind')=='action']
        if actions and attempt<3 and reselect:
            plan['shots']=reselect(plan,actions)
    raise ValueError(f'3 轮重建后仍未通过技术复审，请查看 review-{task_id}.json')
