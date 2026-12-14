"""Read the shared Obsidian notes and append immutable, retryable task records."""
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from tempfile import NamedTemporaryFile
from urllib.parse import quote, unquote, urlsplit

VAULT = Path(os.environ.get('VIDEO_KNOWLEDGE_DIR', Path.home()/'Documents/视频号二创知识库')).expanduser()
GROUPS = ('商品', '制作模板', '案例', '制作经验')
PACK = '制作模板/包装双版 整袋与净含量'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS note_index(id TEXT PRIMARY KEY,grp TEXT NOT NULL,rev TEXT NOT NULL,
    reference TEXT NOT NULL,search TEXT NOT NULL,meta TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS note_group ON note_index(grp,id);
CREATE INDEX IF NOT EXISTS note_source ON note_index(reference);
CREATE TABLE IF NOT EXISTS note_versions(hash TEXT PRIMARY KEY,body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_context(task_id INTEGER PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS knowledge_events(id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL, note TEXT NOT NULL, content TEXT NOT NULL, synced INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '', UNIQUE(task_id,fingerprint));
CREATE INDEX IF NOT EXISTS events_to_sync ON knowledge_events(synced,id);
CREATE TABLE IF NOT EXISTS ref_cases(sha TEXT PRIMARY KEY, path TEXT NOT NULL, shots INTEGER NOT NULL,
    duration REAL NOT NULL, note TEXT NOT NULL);
'''
FIELDS = {'product':'商品', 'template':'制作模板', 'case':'案例'}


def uri(note):
    return 'obsidian://open?path='+quote(str(VAULT/(note+'.md')), safe='')


def read(note, group=None):
    parts = str(note).split('/')
    if len(parts)!=2 or parts[0] not in GROUPS or (group and parts[0]!=group) or not parts[1] or parts[1].startswith('.') or '\\' in parts[1]:
        raise ValueError('知识笔记标识无效')
    path = VAULT/(note+'.md')
    if not path.is_file() or not path.resolve().is_relative_to(VAULT.resolve()):
        raise ValueError('知识笔记不存在或不在视频号知识库内')
    body = path.read_text()
    links = re.findall(r'\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]',body)
    ref = re.search(r'\[原片\]\((file:///[^)]+)\)',body)
    return dict(id=note,title=parts[1],group=parts[0],body=body,links=list(dict.fromkeys(links)),
                hash=hashlib.sha256(body.encode()).hexdigest(),url=uri(note),
                reference=unquote(urlsplit(ref[1]).path) if ref else '')


_index_lock=threading.Lock()


def index_row(note, stamp=None):
    p=VAULT/(note+'.md')
    if stamp is None:
        stat=p.stat();stamp=f'{stat.st_mtime_ns}:{stat.st_size}'
    item=read(note)
    item.pop('body')
    return (note,item['group'],stamp,item['reference'],(note+' '+' '.join(item['links'])).lower(),json.dumps(item,ensure_ascii=False))


def index_one(db,note):
    db.execute('INSERT OR REPLACE INTO note_index VALUES(?,?,?,?,?,?)',index_row(note))


def reindex(connect):
    if not VAULT.is_dir():
        return {'changed':0,'offline':True}
    with _index_lock:
        with connect() as db:
            previous=dict(db.execute('SELECT id,rev FROM note_index'))
        changed=0
        batch=[]
        def save():
            if batch:
                with connect() as db:db.executemany('INSERT OR REPLACE INTO note_index VALUES(?,?,?,?,?,?)',batch)
                batch.clear()
        for g in GROUPS:
            for p in (VAULT/g).glob('*.md'):
                if p.is_symlink(): continue
                try:
                    st=p.stat();note=g+'/'+p.stem;stamp=f'{st.st_mtime_ns}:{st.st_size}'
                    if previous.pop(note,None)!=stamp:
                        batch.append(index_row(note,stamp));changed+=1
                        if len(batch)>=128:save()
                except FileNotFoundError:continue
        save()
        if previous:
            with connect() as db:
                db.executemany('DELETE FROM note_index WHERE id=?',[(n,) for n in previous if not (VAULT/(n+'.md')).is_file()])
        return {'changed':changed}


def catalog(db, query=''):
    return [json.loads(r[0]) for g in GROUPS for r in db.execute(
        "SELECT meta FROM note_index WHERE grp=? AND id NOT GLOB '制作经验/工作台任务 *' AND instr(search,?)>0 ORDER BY id LIMIT 40",(g,query.lower()))]


def capture(db, data):
    selected = {k:read(data[k],g) for k,g in FIELDS.items() if data.get(k)}
    ref = selected.get('case',{}).get('reference','') or str(data.get('reference','')).strip()
    if ref:
        path=Path(ref).expanduser().resolve()
        if not path.is_file() or path.suffix.lower() not in {'.mp4','.mov','.mkv','.webm','.avi','.m4v'}:
            raise ValueError('参考片无法读取')
        if data.get('reference') and Path(data['reference']).expanduser().resolve()!=path:
            raise ValueError('所填参考路径和案例原片不同，请选择其中一个')
        with path.open('rb') as stream:
            sha=hashlib.file_digest(stream,'sha256').hexdigest()
        registered=db.execute('SELECT note FROM ref_cases WHERE sha=?',(sha,)).fetchone()
        selected['reference']={'path':str(path),'sha':sha,'note':registered[0] if registered else None}
    if data.get('lead_id'):
        row = db.execute('SELECT video_id,title FROM source_leads WHERE candidate_id=? AND video_id=?',
                         (data.get('candidate_id'),str(data['lead_id']))).fetchone()
        if not row:
            raise ValueError('该素材线索不属于所选候选商品')
        selected['lead'] = dict(row)
    return selected


def attach(db, task, selected):
    compact={}
    for key,value in selected.items():
        if isinstance(value,dict) and 'body' in value:
            db.execute('INSERT OR IGNORE INTO note_versions VALUES(?,?)',(value['hash'],value['body']))
            compact[key]={k:v for k,v in value.items() if k!='body'}
        else:compact[key]=value
    db.execute('INSERT INTO task_context VALUES(?,?)',(task,json.dumps(compact,ensure_ascii=False)))


def expand(db, context):
    for n in context.values():
        if isinstance(n,dict) and 'hash' in n and 'body' not in n:
            n['body']=db.execute('SELECT body FROM note_versions WHERE hash=?',(n['hash'],)).fetchone()[0]
    return context


def local_link(label, path):
    return f'[{label}]({path.resolve().as_uri()})'


def create_note(note, body):
    if not VAULT.is_dir():
        raise OSError('找不到视频号知识库')
    path = VAULT/(note+'.md')
    if not path.resolve().is_relative_to(VAULT.resolve()):
        raise ValueError('笔记路径超出知识库')
    if path.is_file():return
    path.parent.mkdir(exist_ok=True)
    # Publish a complete file in one operation. Never truncate a human-edited note.
    with NamedTemporaryFile(dir=path.parent,mode='w',encoding='utf-8',delete=False) as tmp:
        tmp.write(body)
    try:
        os.link(tmp.name,path)
    except FileExistsError:
        pass
    finally:
        os.unlink(tmp.name)


def record(db, task, data):
    t=dict(db.execute("""SELECT t.*,c.name candidate,c.url,o.filename FROM tasks t
        LEFT JOIN candidate_tasks ct ON ct.task_id=t.id LEFT JOIN candidates c ON c.id=ct.candidate_id
        LEFT JOIN sample_outputs o ON o.task_id=t.id WHERE t.id=?""",(task,)).fetchone())
    row=db.execute('SELECT content FROM task_context WHERE task_id=?',(task,)).fetchone()
    context=json.loads(row['content']) if row else {}
    title=f'工作台任务 {task}'
    notes=[f'# {title} · 制作记录',f"主题：{t['title']}　批次：{t['batch_id']}　申请版本数：{t['versions']}",
           f"状态：{ {'waiting':'草稿','rendering':'制作中','pending':'待处理','sample':'内部样片'}.get(t['status'],t['status'])}。{t['reason']}",
           '创作要求：'+t['brief']]
    if t['candidate']:
        notes += [f"候选商品：{t['candidate']}（{t['url']}）"]
    if context.get('lead'):
        notes += [f"待核素材线索：{context['lead']['title']}（作品 {context['lead']['video_id']}）。"]
    if context.get('reference'):
        ref=context['reference']
        notes.append(local_link('参考原片',Path(ref['path']))+' · '+ref['sha']+(f" · [[{ref['note']}]]" if ref['note'] else ''))
    for key in (*FIELDS,'recipe'):
        if key in context:
            n=context[key]
            notes.append(f"引用 [[{n['id']}]] · 创建任务时的版本 {n['hash'][:12]}")
            if key in ('template','recipe'):
                notes.append('模板快照：[[模板快照/修订 '+n['hash']+']]')
    folder=data/'samples'
    if t['filename']:
        out=folder/t['filename']
        notes.append(local_link('内部样片',out))
        if out.with_suffix('.json').is_file():
            notes.append(local_link('实际剪辑时间线',out.with_suffix('.json')))
    for prefix,label in [('review','技术复审'),('product','商品来源')]:
        file=folder/f'{prefix}-{task}.json'
        if file.is_file():
            notes.append(local_link(label,file))
            if prefix=='review':
                report=json.loads(file.read_text())
                if isinstance(report,dict) and 'attempts' in report:
                    for attempt in report['attempts']:
                        review=attempt.get('review')
                        if review:
                            notes.append(f"第 {attempt['version']} 版 GPT 画面复审 {review['decision']} · {review['notes']} · {json.dumps(review['issues'],ensure_ascii=False)}")
                    continue
                for r in report:
                    notes.append(f"第 {r['round']+1} 次复审，核对 {r['frames_checked']} 帧；问题：{json.dumps(r['issues'],ensure_ascii=False)}。")
                    for c in r.get('package_text_checks',[]):
                        notes.append(f"{c['start']:.2f}–{c['end']:.2f} 秒：{c['expected']}，识别 {len(c['readable_at'])}/{c['sampled']} 处。")
    notes += ['未登记发布或经营结果。']
    body='\n\n'.join(notes)+'\n'
    fp=hashlib.sha256(body.encode()).hexdigest()
    group='制作经验' if t['status']=='pending' else '版本'
    note=f'{group}/{title} {t["status"]} {fp[:12]}'
    previous=db.execute('SELECT note FROM knowledge_events WHERE task_id=? ORDER BY id DESC LIMIT 1',(task,)).fetchone()
    if previous:
        body+='\n上一条记录：[['+previous['note']+']]\n'
    db.execute('INSERT OR IGNORE INTO knowledge_events(task_id,fingerprint,note,content) VALUES(?,?,?,?)',(task,fp,note,body))


def flush(connect):
    after=0
    while True:
        with connect() as db:
            rows=db.execute('SELECT id,note,content,task_id FROM knowledge_events WHERE synced=0 AND id>? ORDER BY id LIMIT 32',(after,)).fetchall()
        if not rows:break
        for row in rows:
            sync_one(connect,row)
        after=rows[-1]['id']


def sync_one(connect,row):
    try:
        for sha in set(re.findall(r'\[\[模板快照/修订 ([0-9a-f]{64})\]\]',row['content'])):
            with connect() as db:
                revision=db.execute('SELECT body FROM note_versions WHERE hash=?',(sha,)).fetchone()
            if revision:create_note('模板快照/修订 '+sha,revision[0])
        create_note(row['note'],row['content'])
        with connect() as db:
            if row['note'].startswith('制作经验/'):index_one(db,row['note'])
            db.execute("UPDATE knowledge_events SET synced=1,error='' WHERE id=?",(row['id'],))
    except (OSError,ValueError) as err:
        with connect() as db:
            db.execute('UPDATE knowledge_events SET error=? WHERE id=?',(str(err),row['id']))


def ref_note(db, path, info, out):
    note='案例/逐镜 '+info['sha']
    related=[r[0] for r in db.execute("SELECT id FROM note_index WHERE reference=? AND grp='案例' AND id<>?",(str(path),note))]
    text=[f'# {path.name} · rea-video 逐镜拆解',f"全片 {info['duration']:.2f} 秒；上游识别 {info['shots']} 镜。制作方式为离线推测，成交未知。",
          f"SHA-256：{info['sha']}　rea-video：{info['engine']} · {info['profile']}",
          local_link('原片',path),local_link('逐镜报告',out/'report.md'),local_link('分镜总览',out/'storyboard.jpg'),
          local_link('待复核问题',out/'review-questions.json')]
    text += [f"关联创作拆解：[[{n}]]" for n in related]
    create_note(note,'\n\n'.join(text)+'\n')
    index_one(db,note)
    return note
