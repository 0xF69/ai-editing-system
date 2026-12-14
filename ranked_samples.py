"""Make two internal packaging previews from ranked candidates and a local source batch."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
from statistics import median
import subprocess
from tempfile import TemporaryDirectory

import app
import knowledge
from jacket_workflow import digest
from render_review import render_checked
from sample_render import render


def clean(text):
    return re.sub(r'\s+', '', text).lower()


def match_candidate(candidates, sources):
    groups = defaultdict(dict)
    for asset, source in sources.items():
        if not all(source.get(k) for k in ('item','series_name','video_id','author','sha256','spec')):
            continue
        group = groups[(clean(source['series_name']), source['item'], json.dumps(source['spec'],sort_keys=True))]
        if not any(source[k]==v[k] for v in group.values() for k in ('video_id','author','sha256')):
            group[asset] = source
    choices = []
    for candidate in candidates:
        ranks = [w['rank'] for w in candidate.get('works',[]) if type(w.get('rank')) is int and w['rank']>0]
        if not ranks or candidate.get('scope')!='video_product':
            continue
        for (series,_,_), group in groups.items():
            if len(group)>=2 and series in clean(candidate['name']):
                choices.append((min(ranks),-len(group),candidate['id'],candidate,group))
    if not choices:
        raise ValueError('榜单商品与本批素材没有可核对系列、相同包装及两位作者的组合')
    choice = min(choices,key=lambda row:row[:3])
    return choice[3],choice[4]


def read_text(path, hash_value):
    tool = app.ROOT/'tools/package_text.swift'
    cache = app.DATA/'package-text'/digest(tool)
    cache.mkdir(parents=True,exist_ok=True)
    output = cache/(hash_value+'.json')
    if not output.exists():
        raw = subprocess.check_output(['swift',str(tool),str(path)],timeout=600)
        with TemporaryDirectory(dir=cache) as tmp:
            temp=Path(tmp)/'frames.json'
            temp.write_bytes(raw)
            json.loads(raw)
            temp.replace(output)
    return json.loads(output.read_text())


def windows(asset, frames, series, quantity, mark):
    names = re.findall(r'[\u4e00-\u9fff]{4,}',series)
    if not names: return []
    def by_orientation(flipped):
        return [r for r in frames if r['flipped']==flipped]
    def weight_hits(seq):
        return sum(any(quantity in clean(l['text']) for l in r['lines']) for r in seq)
    # Baked-in speech captions can be upright while the package itself is mirrored.
    seq=max((by_orientation(False),by_orientation(True)),key=weight_hits)
    windows=[]
    for role in ('外观','标识','净含量'):
        for idx in range(len(seq)-2):
            hits=[]
            for frame in seq[idx:idx+6]:
                lines=[]
                for line in frame['lines']:
                    text=clean(line['text'])
                    match = (text in names if role=='外观' else
                             mark in text if role=='标识' else quantity in text)
                    if match:lines.append(line)
                if not lines: break
                hits.append(max(lines,key=lambda l:l['w']))
            if len(hits)<3: continue
            x=median(l['x']+l['w']/2 for l in hits)
            y=median(l['y']+l['h']/2 for l in hits)
            w=median(l['w'] for l in hits)
            shot=dict(asset=asset,flip=seq[idx]['flipped'],role=role)
            shot.update({'in':seq[idx]['time'],'out':seq[idx+len(hits)-1]['time']+.15})
            if role!='外观':
                size=max(.27,min(.42,1.4*max(l['w'] for l in hits)))
                if shot['flip'] and role=='净含量':
                    size = max(.25,min(size,1.10*max(l['w'] for l in hits)))
                def center(line):
                    cx=line['x']+line['w']/2
                    cy=line['y']+line['h']/2
                    if shot['flip']:
                        # Keep the opposite-reading speech captions outside the detail crop.
                        cy += (-.32 if role=='标识' else .27)*size
                    return [min(1,max(0,cx)),min(1,max(0,cy))]
                shot['detail']=[*center(hits[0]),size]
                shot['track_to']=center(hits[-1])
            drift=max(abs(l['x']+l['w']/2-x)+abs(l['y']+l['h']/2-y) for l in hits)
            score=len(hits)-8*drift+(w if role!='外观' else -w)
            windows.append((score,shot))
    return windows


def plans(group, assets):
    pool=[]
    for asset,src in group.items():
        qty=next((clean(s['value']) for s in src['spec'] if s['name']=='净含量'),None)
        pack=' '.join(s['value'] for s in src['spec'] if s['name']=='包装')
        mark=re.search(r'\d+周年纪念款',pack)
        if not qty or not mark:continue
        frames=read_text(assets[asset],src['sha256'])
        pool.extend(windows(asset,frames,src['series_name'],qty,mark[0]))
    pool.sort(key=lambda p:-p[0])
    def separate(s,t):
        return s['out']+.25<=t['in'] or t['out']+.25<=s['in']
    wide=[s for _,s in pool if s['role']=='外观' and not s['flip']]
    marks=[s for _,s in pool if s['role']=='标识']
    weights=[s for _,s in pool if s['role']=='净含量']
    for a in wide:
        for b in marks:
            if b['asset']==a['asset']:continue
            c=next((s for s in weights if s['asset']==b['asset'] and separate(s,b)),None)
            d=next((s for s in weights if s['asset']==a['asset'] and separate(s,a)),None)
            if c and d: return [[dict(a),dict(b)],[dict(c),dict(d)]]
    raise ValueError('包装品名、纪念标识及净含量缺少连续可读、可以互换角度的镜头')


def caption_png(path, text):
    from PIL import Image,ImageDraw,ImageFont
    layer=Image.new('RGBA',(720,1280))
    font=ImageFont.truetype('/System/Library/Fonts/STHeiti Medium.ttc',34)
    draw=ImageDraw.Draw(layer)
    draw.text((35,73),text,font=font,fill='white',stroke_width=2,stroke_fill=(20,20,20,215))
    layer.save(path)


def review_labels(output, shots, source, weight):
    frames = [r for r in read_text(output,digest(output)) if not r['flipped']]
    name = max(re.findall(r'[\u4e00-\u9fff]{4,}',source['series_name']),key=len)
    mark = re.search(r'\d+周年纪念款',' '.join(s['value'] for s in source['spec'] if s['name']=='包装'))[0]
    expected = {'外观':name,'净含量':clean(weight),'标识':mark}
    checks=[]
    start=0
    for shot in shots:
        end=start+shot['out']-shot['in']
        times=[r for r in frames if start<=r['time']<end]
        token=expected[shot['role']]
        hits=[r['time'] for r in times if any(token in clean(line['text'])
              for line in r['lines'] if line['y']>.15)]
        checks.append(dict(start=start,end=end,expected=token,sampled=len(times),readable_at=hits,
                           passed=len(hits)>=2 and len(hits)*2>=len(times)))
        start=end
    return checks


def recipe_scripts(body, weight):
    block=re.search(r'```json\s+(.*?)\s*```',body,re.S)
    spec=json.loads(block[1]) if block else {}
    rows=spec.get('scripts')
    if spec.get('recipe')!='packaging-pair-v1' or not isinstance(rows,list) or len(rows)!=2 or any(
        not isinstance(r,list) or len(r)!=3 or not all(isinstance(t,str) and t.strip() for t in r) for r in rows):
        raise ValueError('包装模板需要两组版本名及双镜字幕，请核对知识库中的执行表')
    return [(r[0],[t.replace('{weight}',weight) for t in r[1:]]) for r in rows]


def make_pair(batch_id, request=None):
    request=request or {}
    with app.connect() as db:
        assets={r['id']:Path(r['path']) for r in db.execute("SELECT id,path FROM assets WHERE batch_id=? AND status='ready'",(batch_id,))}
        candidates=app.list_candidates(db,only=int(request['candidate_id']) if request.get('candidate_id') else None)
        context=knowledge.capture(db,request)
        context['recipe']=knowledge.read(knowledge.PACK,'制作模板')
    sources={}
    for asset,path in assets.items():
        sidecar=path.with_name(path.name+'.source.json')
        if not sidecar.is_file() and path.name=='original.mp4':sidecar=path.parent/'source.json'
        if sidecar.is_file():
            source=json.loads(sidecar.read_text())
            if source.get('sha256') and digest(path)==source['sha256']:sources[asset]=source
    candidate,group=match_candidate(candidates,sources)
    pair=plans(group,assets)
    source=next(iter(group.values()))
    weight=next(s['value'] for s in source['spec'] if s['name']=='净含量')
    scripts=recipe_scripts(context['recipe']['body'],weight)
    folder=app.DATA/'samples'
    folder.mkdir(exist_ok=True)
    music=app.DATA/'shell-motion/pulse.wav'
    assets[0]=music
    ids=[]
    with app.connect() as db:
        for label,lines in scripts:
            cursor=db.execute("INSERT INTO tasks(batch_id,title,brief,versions,status,reason) VALUES(?,?,?,1,'rendering','正在制作榜单商品包装试剪')",
                              (batch_id,source['item']+' · '+label,' / '.join(lines)))
            ids.append(cursor.lastrowid)
            app.link_candidate(db,cursor.lastrowid,candidate['id'])
            knowledge.attach(db,cursor.lastrowid,context)
            knowledge.record(db,cursor.lastrowid,app.DATA)
    knowledge.flush(app.connect)
    outputs=[]
    try:
        for task,shots,(_,captions) in zip(ids,pair,scripts):
            for idx,(shot,caption) in enumerate(zip(shots,captions)):
                png=folder/f'caption-{task}-{idx}.png'
                caption_png(png,caption)
                shot.update(caption_png=str(png),caption=caption,source_video=group[shot['asset']]['video_id'])
            plan=dict(shots=shots,audio_asset=0,audio_start=0,soundtrack=str(music),candidate_id=candidate['id'],
                      source_scope='榜单按系列匹配；实拍按包装标注、作者、文件指纹及画中文字选段')
            plan['knowledge']={k:{'id':v['id'],'hash':v['hash']} for k,v in context.items() if k in (*knowledge.FIELDS,'recipe')}
            plan['reference']=context.get('reference')
            output=render_checked(render,assets,plan,folder,task,music)
            checks=review_labels(output,shots,source,weight)
            report=folder/f'review-{task}.json'
            history=json.loads(report.read_text())
            history[-1]['package_text_checks']=checks
            report.write_text(json.dumps(history,ensure_ascii=False,indent=2))
            if not all(check['passed'] for check in checks):
                raise ValueError(f'任务 {task} 的成片未能读出指定包装文字，请查看复审记录。')
            output.with_suffix('.json').write_text(json.dumps(plan,ensure_ascii=False,indent=2))
            (folder/f'product-{task}.json').write_text(json.dumps(dict(candidate=candidate,sources=group),ensure_ascii=False,indent=2))
            outputs.append(output)
        with app.connect() as db:
            for task,out in zip(ids,outputs):
                db.execute('INSERT INTO sample_outputs(task_id,filename) VALUES(?,?)',(task,out.name))
                db.execute("UPDATE tasks SET status='sample',reason='内部试剪 · 来源包装与导出帧已核对，商用许可待确认' WHERE id=?",(task,))
    except Exception as exc:
        with app.connect() as db:
            db.executemany("UPDATE tasks SET status='pending',reason=? WHERE id=?",[(str(exc)[:500],task) for task in ids])
        raise
    finally:
        with app.connect() as db:
            for task in ids:
                knowledge.record(db,task,app.DATA)
        knowledge.flush(app.connect)
    return outputs


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batch',type=int)
    parser.add_argument('--request-stdin',action='store_true')
    args=parser.parse_args()
    import sys
    app.initialize()
    for output in make_pair(args.batch,json.load(sys.stdin) if args.request_stdin else None):
        print(output)
