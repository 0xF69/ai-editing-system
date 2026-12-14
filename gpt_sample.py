"""One local, silent internal cut. Production approval stays in the production workflow."""
import json
import re
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from local_gpt import filmstrips, request
from production import MAX_VERSIONS, digest
from sample_render import render


def review_movie(path, topic, folder, model):
    from app import probe
    duration, width, height = probe(path)
    images = filmstrips(path,0,duration,4,folder,'export')
    prompt = f"""你是独立审片人。仅按附件实际导出的静音内部短片判断。主题为 {json.dumps(topic,ensure_ascii=False)}。
共 {duration:.3f} 秒，每页4×4，每格0.25秒，先横后纵；片尾多余空格不属于视频。
检查开头到结尾的动作、颜色和结构是否混款、黑屏、冻结、错误裁切、脸部横条、字幕残字。
已有字幕也必须逐句检查。任何无依据的材质、填充、参数、价格或效果说法都要退回。此次没有提供上述证明。
不推断销售货号或商用授权。给出实际看见的内容。只返回 {{"decision":"pass|rework|hold","notes":"具体观察",
"issues":[{{"start":0,"end":1,"problem":"问题和具体改法"}}]}}。pass 问题列表必须为空。"""
    result=request(prompt,images,model)
    if not isinstance(result,dict) or result.get('decision') not in ('pass','rework','hold') or not isinstance(result.get('notes'),str) or not result['notes'].strip():
        raise ValueError('审片结论不完整')
    issues=result.get('issues')
    if not isinstance(issues,list) or (result['decision']=='pass') != (len(issues)==0):
        raise ValueError('审片结论与问题记录不一致')
    for issue in issues:
        if not isinstance(issue,dict) or not issue.get('problem') or not (0<=issue['start']<issue['end']<=duration+.001):
            raise ValueError('复审未提供片内有效的问题区间')
    if width*16!=height*9:
        raise ValueError('内部短片画幅异常')
    decoded=subprocess.run(['ffmpeg','-v','info','-nostdin','-xerror','-i',str(path),'-map','0:v:0',
                    '-vf','blackdetect=d=0.12:pix_th=0.04','-f','null','-'],
                   capture_output=True,check=True,timeout=120,text=True)
    pcm=subprocess.check_output(['ffmpeg','-v','error','-xerror','-i',str(path),'-map','0:a:0',
                                 '-f','s16le','-'],timeout=120)
    if not pcm or any(pcm):
        raise ValueError('内部静音试剪的音轨含可听信号或无法确认静音')
    for start,end in re.findall(r'black_start:([\d.]+) black_end:([\d.]+)',decoded.stderr):
        issues.append(dict(start=float(start),end=float(end),problem='替换或剪掉连续黑屏'))
        result['decision']='rework'
    return result


def timeline(result,assets):
    if not isinstance(result,dict) or result.get('decision') not in ('cut','hold'):
        raise ValueError('剪辑模型未返回有效决定')
    if result['decision']=='hold':
        raise ValueError(str(result.get('reason') or '现有素材不足'))
    shots=result.get('shots')
    if not isinstance(shots,list) or not 1<=len(shots)<=10:
        raise ValueError('试剪需要 1–10 段有效镜头')
    plan=[];intervals={}
    for s in shots:
        if not isinstance(s,dict) or type(s.get('asset')) is not int or any(
                type(s.get(field)) not in (float,int) for field in ('in','out')):
            raise ValueError('镜头必须包含素材编号和有效起止秒数')
        k=s['asset']; a,b=s['in'],s['out']
        if k not in assets or not 0<=a<b<=assets[k]['span'] or any(a<y and b>x for x,y in intervals.get(k,[])):
            raise ValueError('选镜超出了观察区间或重复使用同一时段')
        intervals.setdefault(k,[]).append((a,b))
        shot={'asset':k,'in':a,'out':b}
        if 'detail' in s:
            from sample_render import portrait_filter
            shot['detail']=s['detail']
            portrait_filter(shot)
        plan.append(shot)
    if not 3<=sum(s['out']-s['in'] for s in plan)<=30:
        raise ValueError('内部短样片须在 3–30 秒内')
    return plan


def register_pass(db, task, entry, folder):
    from knowledge import record
    review=entry['review']
    name=entry['file']
    if (review['decision']!='pass' or review['issues'] or Path(name).name!=name
            or not name.startswith(f'task-{task}-') or digest(folder/name)!=entry['sha256']):
        raise ValueError('内部样片与通过复审的文件不一致')
    db.execute('INSERT INTO sample_outputs VALUES(?,?)',(task,name))
    db.execute("UPDATE tasks SET status='sample',reason=? WHERE id=?",
               (f"GPT 已独立复审静音内部样片，第 {entry['version']} 版通过。"+review['notes'],task))
    record(db,task,folder.parent)


def recover(connect, data):
    """Reconcile a completed review if the server stopped before recording delivery."""
    folder=data/'samples'
    with connect() as db:
        rows=db.execute("SELECT id FROM tasks WHERE status='rendering' AND brief='GPT 静音内部试剪'").fetchall()
        for row in rows:
            task=row['id']
            try:
                report=json.loads((folder/f'review-{task}.json').read_text())
                entry=report['attempts'][-1]
                if report['task_id']!=task or entry.get('review',{}).get('decision')!='pass':
                    raise ValueError('未完成复审')
                register_pass(db,task,entry,folder)
            except (OSError,ValueError,IndexError,KeyError,TypeError):
                db.execute("UPDATE tasks SET status='pending',reason='试剪中断，已保留原有导出和审片记录' WHERE id=?",(task,))


def make(task_id,batch_id,topic,data,connect,model):
    from knowledge import record, flush
    folder=data/'samples';folder.mkdir(exist_ok=True)
    history=[]
    def save():
        target=folder/f'review-{task_id}.json'
        tmp=target.with_suffix('.tmp')
        tmp.write_text(json.dumps(dict(task_id=task_id,topic=topic,model=model,attempts=history),ensure_ascii=False,indent=2))
        tmp.replace(target)
    try:
        with connect() as db:
            rows=db.execute("""SELECT id,path,duration FROM assets WHERE batch_id=? AND status='ready'
                ORDER BY id LIMIT 8""",(batch_id,)).fetchall()
        with TemporaryDirectory() as tmp:
            work=Path(tmp);assets={};images=[];labels=[]
            for r in rows:
                span=min(r['duration'],32)
                if span<1:continue
                key=r['id'];path=Path(r['path'])
                # The first scouting pass covers at most 32 seconds per file at one frame per second.
                sheets=filmstrips(path,0,span,1,work,f'asset{key}')
                labels.append(dict(asset=key,seconds=span,pages=len(sheets)))
                images.extend(sheets); assets[key]=dict(path=path,span=span,sha=digest(path))
            if not images:
                raise ValueError('本批没有可读的候选画面')
            silence=work/'silence.wav'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','anullsrc=r=48000:cl=stereo','-t','31',str(silence)],check=True)
            for attempt in range(1,MAX_VERSIONS+1):
                prompt=f"""为内部静音试剪选真实动作。主题 {json.dumps(topic,ensure_ascii=False)}。素材说明 {json.dumps(labels)}，附件依次对应每条素材的页数。
每页4×4，先横后纵，每格一秒，片尾空格忽略。挑 3–30 秒的完整展示，优先两到三个连贯镜头。避免混款或没证据的烧录字幕。
选择能清楚交代动作的镜头。必要时用 detail:[x中心,y中心,大小] 对竖屏画面特写，值为归一化坐标，大小范围0.25–1。避开残字、眼部横条。
同一素材时段不能重叠，时间须在上面列出的秒数以内。返工时参考上次实际成片和问题记录。无法完成则hold。
只返回 {{"decision":"cut|hold","reason":"理由","shots":[{{"asset":整数编号,"in":起秒,"out":止秒}}]}}。此前记录 {json.dumps(history,ensure_ascii=False)}"""
                answer=request(prompt,images,model)
                shots=timeline(answer,assets)
                for k in {s['asset'] for s in shots}:
                    if digest(assets[k]['path'])!=assets[k]['sha']:
                        raise ValueError('原片在选镜后已改变')
                output=render({**{k:v['path'] for k,v in assets.items()},'silent':silence},
                              dict(shots=shots,audio_asset='silent',audio_start=0),folder,task_id)
                entry=dict(version=attempt,file=output.name,sha256=digest(output),shots=shots,
                           sources={str(k):assets[k]['sha'] for k in {s['asset'] for s in shots}})
                history.append(entry);save()
                with TemporaryDirectory(dir=work) as stage:
                    decision=review_movie(output,topic,Path(stage),model)
                entry['review']=decision;save()
                if decision['decision']=='pass':
                    with connect() as db:
                        register_pass(db,task_id,entry,folder)
                    break
                if decision['decision']=='hold' or attempt==MAX_VERSIONS:
                    raise ValueError('；'.join(i['problem'] for i in decision['issues']))
    except Exception as exc:
        with connect() as db:
            db.execute("UPDATE tasks SET status='pending',reason=? WHERE id=?",('GPT 试剪待处理：'+str(exc)[:650],task_id))
            record(db,task_id,data)
    flush(connect)
