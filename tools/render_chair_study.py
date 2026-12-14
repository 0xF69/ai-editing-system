"""Render this editorial study from its shot list, word-aligned voice takes and source.

Usage: data/rea-env/bin/python tools/render_chair_study.py
Source/rights and the file layout are described in data/chair-demo-v1/来源.md.
"""
import csv
import hashlib
import json
import math
import re
import subprocess as sp
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT=Path(__file__).resolve().parents[1]/'data/chair-demo-v1'
EDIT=ROOT/'edit'
BUILD=EDIT/'render'
SOURCE=ROOT/'source/snowys.mp4'
FPS=25
RATE=24000
W,H=1080,1920
PICTURE=1376
BOOK={'手边':'杯子放哪儿？','坐姿':'看人怎么坐，也看怎么起','椅面':'翻过来，看椅架','随手放':'哪些东西得放手边？','出门':'打开以后占多宽？','收走':'宽椅子，怎么装回长袋？','怎么选':'适不适合你？'}
FONT='/System/Library/Fonts/STHeiti Medium.ttc'
LIGHT='/System/Library/Fonts/STHeiti Light.ttc'
LATIN='/System/Library/Fonts/Supplemental/Arial.ttf'
PUNCT='，。、；：？！,.!?；'
def command(args,**kw):return sp.run(args,check=True,**kw)
def ff(args,**kw):return command(['ffmpeg','-hide_banner','-loglevel','error','-nostdin','-y',*map(str,args)],**kw)
def write_json(p,v):p.write_text(json.dumps(v,ensure_ascii=False,indent=2))
def stamp(t):
 ms=round(t*1000)
 return f'{ms//3600000:02d}:{ms//60000%60:02d}:{ms//1000%60:02d},{ms%1000:03d}'

def take(line):
 stem=hashlib.sha256(line.encode()).hexdigest()[:12]
 file=EDIT/'audio'/(stem+'.mp3')
 words=[json.loads(s) for s in file.with_suffix('.vtt').read_text().splitlines()]
 # Derive lines from actual word events; keep Chinese punctuation and natural breaks.
 raw=''.join(w['text'] for w in words)
 assert raw==re.sub('['+PUNCT+']','',line),(raw,line)
 pos=0; group=''; at=0; groups=[]
 for i,w in enumerate(words):
  part=w['text'];assert line[pos:].startswith(part);pos+=len(part)
  while pos<len(line) and line[pos] in PUNCT:part+=line[pos];pos+=1
  if not group:at=w['offset']/1e7
  group+=part
  nxt=len(words[i+1]['text']) if i+1<len(words) else 0
  if i+1==len(words) or len(group)+nxt>27 or (part[-1] in PUNCT and (len(group)>=9 or part[-1] in '。？！')):
   groups.append((at,group));group=''
 dur=(words[-1]['offset']+words[-1]['duration'])/1e7+.25
 pcm=np.frombuffer(ff(['-i',file,'-f','s16le','-ar',RATE,'-ac',1,'-'],capture_output=True).stdout,dtype='<i2')
 pcm=pcm[:round(dur*RATE)];pcm=np.pad(pcm,(0,max(0,round(dur*RATE)-len(pcm))))
 return pcm,groups

def wrapped(t,limit=16):
 if len(t)<=limit:return [t]
 locs=[i+1 for i,c in enumerate(t) if c in PUNCT and 5<=i+1<=limit and len(t)-(i+1)<=limit]
 cut=min(locs,key=lambda i:abs(i-len(t)/2)) if locs else min(limit,(len(t)+1)//2)
 if t[cut:cut+1] in PUNCT:cut+=1
 return [t[:cut],t[cut:]]

def card(path,r,cap):
 im=Image.new('RGB',(W,H-PICTURE),'#182123');d=ImageDraw.Draw(im)
 font=lambda name,size:ImageFont.truetype(name,size)
 # Small chapter cue stays below the footage, so the action is never covered.
 d.rectangle((68,59,99,63),fill='#d7ae78')
 d.text((116,39),BOOK[r['章节']],font=font(LIGHT,31),fill='#e3bd8b')
 for j,line in enumerate(wrapped(cap)):
  d.text((66,128+j*72),line,font=font(FONT,58),fill='#faf8f0')
 d.text((68,353),'OZTRAIL   /   MOON CHAIR SINGLE WITH ARMS',font=font(LATIN,22),fill='#aab6b5')
 im.save(path)

def render():
 BUILD.mkdir(exist_ok=True)
 rows=list(csv.DictReader((EDIT/'分镜.tsv').open(),delimiter='\t'));timeline=[];srt=[];pieces=[];all_pcm=[];clock=0
 for i,r in enumerate(rows):
  ms=[]; cues=[]
  for line in r['配音'].split('|'):
   pcm,groups=take(line); start=sum(map(len,ms))/RATE
   cues.extend((start+t,cap) for t,cap in groups);ms.append(pcm)
  pcm=np.concatenate(ms);frames=math.ceil((len(pcm)/RATE+.16)*FPS);dur=frames/FPS
  all_pcm.append(np.pad(pcm,(0,round(dur*RATE)-len(pcm))))
  name=f'shot-{i+1:02}';chunks=[];clip=BUILD/(name+'.mp4')
  for j,(at,cap) in enumerate(cues):
   first=0 if j==0 else round(at*FPS)
   end=round(cues[j+1][0]*FPS) if j+1<len(cues) else frames
   if end<=first:raise ValueError('Zero-length caption')
   img=BUILD/f'{name}-{j:02}.png';card(img,r,cap)
   chunks+=['file '+img.name,'option framerate 25',f'duration {(end-first)/FPS:.8f}']
   srt.append((clock+first/FPS,clock+end/FPS,cap))
  chunks+=['file '+img.name,'option framerate 25']
  cp=BUILD/(name+'.txt');cp.write_text('\n'.join(chunks)+'\n')
  # Crop around each action, not around the geometric centre of the shop.
  anchor=float(r['主体横向中心']);inside=round(1080*W/PICTURE)//2*2
  x=max(0,min(1920-inside,round((1920*anchor-inside/2)/2)*2))
  vf=f'[0:v]fps={FPS},crop={inside}:1080:{x}:0,scale={W}:{PICTURE}:flags=lanczos,setsar=1,eq=saturation=0.94:contrast=1.018[v];[1:v]fps={FPS},format=yuv420p[p];[v][p]vstack=inputs=2,format=yuv420p[out]'
  # For scale-sensitive actions keep the entire chair and person in the top view.
  # The lower view follows the same instant at the point of contact.
  details={4:(.51,.63),8:(.48,.61),15:(.50,.55),17:(.52,.64),18:(.54,.53),19:(.48,.53),24:(.52,.67)}
  if i+1 in details:
   cx,cy=details[i+1];cw,ch=1200,846
   dx=max(0,min(1920-cw,round(cx*1920-cw/2)));dy=max(0,min(1080-ch,round(cy*1080-ch/2)))
   vf=(f'[0:v]fps={FPS},split[a][b];[a]scale=1080:608,setsar=1[top];'
       f'[b]crop={cw}:{ch}:{dx}:{dy},scale=1080:762,setsar=1[bot];'
       f'[top]pad=1080:614:0:0:color=0x182123[t];[1:v]fps={FPS},format=yuv420p[p];'
       '[t][bot][p]vstack=inputs=3,format=yuv420p[out]')
  ff(['-ss',r['源入点'],'-t',dur+.25,'-i',SOURCE,'-f','concat','-safe','0','-i',cp,'-filter_complex',vf,'-map','[out]','-frames:v',frames,'-an','-c:v','h264_videotoolbox','-b:v','11M','-profile:v','high','-color_primaries','bt709','-colorspace','bt709','-color_trc','bt709',clip])
  pieces.append('file '+clip.name);timeline.append(dict(start=clock,end=clock+dur,**{'in':float(r['源入点']),'out':float(r['源入点'])+dur},role=r['观察点'],caption=r['配音'].replace('|',''),chapter=r['章节'],crop_x=x,layout=('wide_and_detail' if i+1 in details else 'portrait'),source_video=SOURCE.name))
  clock+=dur;print(f'{i+1}/{len(rows)} {clock:.2f}s',flush=True)
 parts=BUILD/'master.txt';parts.write_text('\n'.join(pieces)+'\n')
 narr=EDIT/'普通话配音.wav'
 with wave.open(str(narr),'wb') as f:
  f.setparams((1,2,RATE,0,'NONE','not compressed'));f.writeframes(np.concatenate(all_pcm).astype('<i2').tobytes())
 (EDIT/'中文字幕.srt').write_text('\n\n'.join(f'{i}\n{stamp(a)} --> {stamp(b)}\n{t}' for i,(a,b,t) in enumerate(srt,1))+'\n')
 ff(['-f','concat','-safe','0','-i',parts,'-i',narr,'-map','0:v','-map','1:a','-c:v','copy','-af','loudnorm=I=-16:TP=-1.5:LRA=9','-ar','48000','-c:a','aac','-b:a','160k','-movflags','+faststart',BUILD/'master.tmp.mp4'])
 (BUILD/'master.tmp.mp4').replace(ROOT/'月亮椅-三分钟试坐.mp4')
 write_json(EDIT/'时间线.json',dict(shots=timeline,caption_count=len(srt),duration=clock,voice='zh-CN-XiaoxiaoNeural',source=SOURCE.name))
if __name__=='__main__':render()
