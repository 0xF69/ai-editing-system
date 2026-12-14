"""Resolve uncertain edges of an already OCR-matched source subtitle on the output frame clock."""
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from production_render import FPS, caption_key


OCR=Path(__file__).resolve().parent/'tools'/'package_text.swift'


def extend_edges(confirmed,readings,frame_count):
    result=[]
    for old in confirmed:
        key=caption_key(old['text'])
        first=math.ceil(old['start']*FPS-1e-8)
        last=math.floor(old['end']*FPS+1e-8)
        while first>0 and key in readings.get(first-1,set()):
            first-=1
        while last<frame_count-1 and key in readings.get(last+1,set()):
            last+=1
        result.append(dict(old,start=min(old['start'],first/FPS),end=max(old['end'],last/FPS)))
    return result


def _read_edges(shot,confirmed,frame_count):
    # The initial source OCR is sampled every 0.25 s. Probe contiguous native output frames
    # on either side, and include the known-positive frames to locate the text's actual band.
    indices=set()
    radius=math.ceil(.3*FPS)
    for row in confirmed:
        for at in (row['start'],row['end']):
            center=round(at*FPS)
            indices.update(range(max(0,center-radius),min(frame_count,center+radius+1)))
    indices=sorted(indices)
    if not indices:
        return {}
    frame=shot.get('framing')
    crop=f"crop={frame['width']}:{frame['height']}:{frame['x']}:{frame['y']}," if frame else ''
    chosen='+'.join(f'eq(n\\,{n})' for n in indices)
    vf=crop+'scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25,tpad=stop_mode=clone:stop_duration=0.04,'
    vf+=f'select={chosen},settb=1/1000,setpts=N*250'
    readings={f:set() for f in indices}
    targets={caption_key(r['text']) for r in confirmed}
    with TemporaryDirectory(prefix='original-caption-edge-') as tmp:
        folder=Path(tmp)
        proxy=folder/'samples.mp4'
        subprocess.run(['ffmpeg','-v','error','-nostdin','-ss',str(shot['start']),'-t',str(shot['end']-shot['start']),
            '-i',str(shot['path']),'-map','0:v:0','-an','-vf',vf,'-r','4','-frames:v',str(len(indices)),
            '-c:v','libx264','-crf','12',str(proxy)],check=True,timeout=120)
        def read(video):
            ocr=json.loads(subprocess.check_output(['swift',str(OCR),str(video),'--edit'],timeout=180))
            bands=set()
            for row in ocr:
                i=round(row['time']*4)
                if not 0<=i<len(indices):
                    continue
                for line in row['lines']:
                    key=caption_key(line['text'])
                    if key in targets:
                        readings[indices[i]].add(key)
                        bands.add(round((line['y']+line['h']/2)*1280/80)*80)
            return bands
        bands=read(proxy)
        # Use the complete row width so a longer phrase cannot be truncated into an exact match.
        for n,center in enumerate(sorted(bands)):
            band=folder/f'band-{n}.mp4'
            y=max(0,min(1120,center-80))
            subprocess.run(['ffmpeg','-v','error','-nostdin','-i',str(proxy),'-vf',f'crop=iw:160:0:{y}',
                '-an','-c:v','libx264','-crf','12',str(band)],check=True,timeout=60)
            read(band)
    return readings


def refine(shot,confirmed,frame_count,evidence=None):
    if not confirmed:
        return confirmed
    if evidence is None:
        evidence={}
    evidence.update(initial=confirmed,policy='只延伸到连续读对同一句的画格。边缘辨不清时保留常规字幕并由成片复审核对。')
    if sys.platform!='darwin' or not shutil.which('swift'):
        evidence['status']='本机逐帧文字识别未配置，沿用已有阳性区间'
        return confirmed
    try:
        readings=_read_edges(shot,confirmed,frame_count)
    except (OSError,subprocess.SubprocessError,ValueError) as exc:
        evidence['status']=f'边界文字识别未完成（{type(exc).__name__}），沿用已有阳性区间'
        return confirmed
    result=extend_edges(confirmed,readings,frame_count)
    evidence.update(status='已按导出帧时钟读取边缘',sampled_frames=sorted(readings),
                    positive={k:sorted(v) for k,v in readings.items() if v},confirmed=result)
    return result
