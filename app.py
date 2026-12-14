"""Local video workspace. Run: python3 app.py"""
from contextlib import closing, contextmanager
from datetime import datetime
import argparse
import json
import mimetypes
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
from uuid import uuid4
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
import knowledge
import reference_library
import production
import production_capacity
import production_notes
import production_planner
from production_render import FPS, frame_ranges, display_size
from candidates import import_candidates, list_candidates

ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'data'
DB = DATA / 'workspace.sqlite3'
EXTENSIONS = {'.mp4', '.mov', '.mkv', '.webm', '.avi', '.m4v'}


@contextmanager
def connect():
    with closing(sqlite3.connect(DB, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        yield db


def initialize():
    DATA.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
        CREATE TABLE IF NOT EXISTS batches (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL,
            status TEXT NOT NULL, error TEXT DEFAULT '', created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS assets (
            id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL, path TEXT NOT NULL,
            name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            duration REAL, width INTEGER, height INTEGER, error TEXT DEFAULT '',
            UNIQUE(batch_id, path));
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL, title TEXT NOT NULL,
            brief TEXT NOT NULL, versions INTEGER NOT NULL, status TEXT NOT NULL,
            reason TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS candidates(
            id INTEGER PRIMARY KEY, platform TEXT NOT NULL, name TEXT NOT NULL, url TEXT NOT NULL,
            period TEXT NOT NULL, observation TEXT NOT NULL, UNIQUE(platform,name,url,period));
        CREATE TABLE IF NOT EXISTS source_leads(
            candidate_id INTEGER NOT NULL, video_id TEXT NOT NULL, title TEXT NOT NULL, search_url TEXT NOT NULL,
            PRIMARY KEY(candidate_id,video_id));
        CREATE TABLE IF NOT EXISTS candidate_tasks(task_id INTEGER PRIMARY KEY,candidate_id INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS sample_outputs(task_id INTEGER PRIMARY KEY, filename TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS buyer_handoffs(candidate_id INTEGER PRIMARY KEY,batch_id INTEGER NOT NULL,task_id INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS model_configs (
            id INTEGER PRIMARY KEY, provider TEXT NOT NULL, base_url TEXT NOT NULL,
            model TEXT NOT NULL, purpose TEXT NOT NULL, protocol TEXT NOT NULL,
            key_env TEXT NOT NULL, UNIQUE(purpose));
        ''')
        db.executescript("""
        BEGIN IMMEDIATE;
        CREATE INDEX IF NOT EXISTS asset_queue ON assets(batch_id,status,id);
        CREATE INDEX IF NOT EXISTS asset_page ON assets(batch_id,id);
        CREATE TABLE IF NOT EXISTS batch_counts(batch_id INTEGER PRIMARY KEY,total INTEGER,ready INTEGER,failed INTEGER);
        INSERT INTO batch_counts SELECT b.id,count(a.id),count(CASE WHEN a.status='ready' THEN 1 END),
            count(CASE WHEN a.status='error' THEN 1 END) FROM batches b LEFT JOIN assets a ON a.batch_id=b.id
            WHERE NOT EXISTS(SELECT 1 FROM batch_counts k WHERE k.batch_id=b.id) GROUP BY b.id;
        CREATE TRIGGER IF NOT EXISTS count_new_batch AFTER INSERT ON batches BEGIN
            INSERT INTO batch_counts VALUES(NEW.id,0,0,0); END;
        CREATE TRIGGER IF NOT EXISTS count_new_asset AFTER INSERT ON assets BEGIN
            UPDATE batch_counts SET total=total+1,ready=ready+(NEW.status='ready'),failed=failed+(NEW.status='error') WHERE batch_id=NEW.batch_id; END;
        CREATE TRIGGER IF NOT EXISTS count_changed_asset AFTER UPDATE OF status ON assets WHEN NEW.status<>OLD.status BEGIN
            UPDATE batch_counts SET ready=ready+(NEW.status='ready')-(OLD.status='ready'),failed=failed+(NEW.status='error')-(OLD.status='error') WHERE batch_id=NEW.batch_id; END;
        CREATE TRIGGER IF NOT EXISTS count_removed_asset AFTER DELETE ON assets BEGIN
            UPDATE batch_counts SET total=total-1,ready=ready-(OLD.status='ready'),failed=failed-(OLD.status='error') WHERE batch_id=OLD.batch_id; END;
        COMMIT;
        """)
        db.executescript(knowledge.SCHEMA)
        db.executescript(production_notes.SCHEMA)
        production.init(db)
        db.execute("""CREATE TABLE IF NOT EXISTS production_runs (
            batch_id INTEGER PRIMARY KEY, state TEXT NOT NULL,message TEXT NOT NULL,item_id INTEGER)""")
        db.execute('''CREATE TABLE IF NOT EXISTS production_run_inputs(
            batch_id INTEGER PRIMARY KEY,manifest TEXT NOT NULL,sha256 TEXT NOT NULL)''')


def probe(path):
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(path)],
        capture_output=True, text=True, timeout=60, check=True)
    info = json.loads(result.stdout)
    video = next((s for s in info.get('streams', []) if s.get('codec_type') == 'video'), None)
    if not video:
        raise ValueError('文件没有视频轨道')
    return float(info.get('format', {}).get('duration') or video.get('duration') or 0), *display_size(video)


def scan_batch(batch_id):
    try:
        with connect() as db:
            batch = db.execute('SELECT * FROM batches WHERE id=?', (batch_id,)).fetchone()
            db.execute("UPDATE batches SET status='scanning', error='' WHERE id=?", (batch_id,))
        folder = Path(batch['path'])
        if not folder.is_dir():
            raise ValueError('素材目录不存在或无法读取，请恢复目录后重试')
        def walk_error(error):
            raise error
        for base, _, files in os.walk(folder, onerror=walk_error):
            candidates = []
            for name in files:
                path = Path(base) / name
                if path.suffix.lower() in EXTENSIONS and not path.is_symlink():
                    candidates.append((batch_id, str(path.resolve()), name))
            with connect() as db:
                db.executemany('INSERT OR IGNORE INTO assets(batch_id,path,name) VALUES(?,?,?)', candidates)
        while True:
            with connect() as db:
                asset = db.execute("SELECT * FROM assets WHERE batch_id=? AND status='pending' LIMIT 1", (batch_id,)).fetchone()
            if not asset:
                break
            try:
                duration, width, height = probe(asset['path'])
                with connect() as db:
                    db.execute("UPDATE assets SET status='ready',duration=?,width=?,height=?,error='' WHERE id=?", (duration, width, height, asset['id']))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                with connect() as db:
                    db.execute("UPDATE assets SET status='error',error=? WHERE id=?", (str(error)[:800], asset['id']))
        with connect() as db:
            db.execute("UPDATE batches SET status='indexed' WHERE id=?", (batch_id,))
    except Exception as error:
        with connect() as db:
            db.execute("UPDATE batches SET status='error',error=? WHERE id=?", (str(error)[:800], batch_id))


# One scanner bounds local disk and CPU use; interrupted work resumes on startup.
scan_lock = threading.Lock()
render_slot = threading.Lock()


def finish_sample(run,args):
    try:run(*args)
    finally:render_slot.release()


def scan_queue():
    if not scan_lock.acquire(blocking=False):
        return
    try:
        while True:
            with connect() as db:
                batch = db.execute("SELECT id FROM batches WHERE status IN ('queued','scanning') ORDER BY id LIMIT 1").fetchone()
            if not batch:
                break
            scan_batch(batch['id'])
    finally:
        scan_lock.release()
        with connect() as db:
            pending = db.execute("SELECT 1 FROM batches WHERE status IN ('queued','scanning') LIMIT 1").fetchone()
        if pending:
            start_scan()


def start_scan():
    threading.Thread(target=scan_queue, daemon=True).start()


def candidate_page(db, before=None, query=''):
    rows=list_candidates(db,before,query,limit=30)
    for row in rows:
        row['source_leads']=[dict(r) for r in db.execute('SELECT * FROM source_leads WHERE candidate_id=? ORDER BY rowid DESC LIMIT 40',(row['id'],))]
    return rows


def snapshot(light=False):
    tool_catalog = json.loads((ROOT / 'config' / 'tools.json').read_text())
    for tool in tool_catalog:
        if tool['id'] == 'ffmpeg':
            tool['status'] = '已接入素材读取、内部样片导出与技术复审' if shutil.which('ffmpeg') and shutil.which('ffprobe') else '所需程序不齐全'
    with connect() as db:
        batches = [dict(r) for r in db.execute("""SELECT b.*,k.total,k.ready,k.failed FROM batches b
            JOIN batch_counts k ON k.batch_id=b.id ORDER BY b.id DESC""")]
        tasks = [dict(r) for r in db.execute('''SELECT t.*, o.filename AS preview,
            c.id AS candidate_id, c.name AS candidate_name, c.url AS candidate_url
            FROM tasks t LEFT JOIN sample_outputs o ON t.id=o.task_id
            LEFT JOIN candidate_tasks ct ON ct.task_id=t.id
            LEFT JOIN candidates c ON c.id=ct.candidate_id ORDER BY t.id DESC LIMIT 200''')]
        for task in tasks:
            task['product_check'] = (DATA/'samples'/f"product-{task['id']}.json").is_file()
            task['review'] = (DATA/'samples'/f"review-{task['id']}.json").is_file()
        indexed = {t['id']:t for t in tasks}
        for t in tasks:
            t['history']=[]
        for row in db.execute('SELECT task_id,note,synced,error FROM knowledge_events WHERE task_id IN (SELECT id FROM tasks ORDER BY id DESC LIMIT 200) ORDER BY id'):
            indexed[row['task_id']]['history'].append(dict(row,url=knowledge.uri(row['note'])))
        candidates = [] if light else candidate_page(db)
        configs = [dict(r) for r in db.execute('SELECT * FROM model_configs ORDER BY id')]
    return {'candidates': candidates, 'batches': batches, 'tasks': tasks, 'model_configs': configs, 'tools': tool_catalog, 'capabilities': {
        'ffprobe': bool(shutil.which('ffprobe')), 'ffmpeg': bool(shutil.which('ffmpeg')),
        'model': bool(configs), 'production': False}}


def link_candidate(db, task_id, candidate_id):
    if candidate_id is None or candidate_id == '':
        return
    row = db.execute('SELECT id FROM candidates WHERE id=?', (candidate_id,)).fetchone()
    if not row:
        raise ValueError('候选商品不存在')
    db.execute('INSERT INTO candidate_tasks(task_id,candidate_id) VALUES(?,?)', (task_id,row['id']))


def check_task_inputs(task_id):
    with connect() as db:
        task = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not task:
            raise ValueError('制作任务不存在')
        if task['status'] not in ('waiting', 'pending'):
            raise ValueError('当前任务状态不支持重新检查')
        batch = db.execute('SELECT status FROM batches WHERE id=?', (task['batch_id'],)).fetchone()
        if batch['status'] != 'indexed':
            raise ValueError('请等待批次索引完成，索引失败时请先重试')
        assets = db.execute("SELECT path,duration FROM assets WHERE batch_id=? AND status='ready'", (task['batch_id'],)).fetchall()
        available = [row for row in assets if Path(row['path']).is_file()]
        seconds = sum(row['duration'] or 0 for row in available)
        notes = [f'可读取 {len(available)} 条素材，索引总时长 {seconds:.1f} 秒。']
        if seconds < 180:
            notes.append('素材总时长低于默认目标 180 秒，请补充可用片段或明确缩短样片时长。')
        notes.append('尚未完成主题与画面的核对，需补充对应实拍或提供片段依据。自动选片与独立复审待接入。')
        reason = ''.join(notes)
        db.execute("UPDATE tasks SET status='pending', reason=? WHERE id=?", (reason, task_id))
        knowledge.record(db,task_id,DATA)
    knowledge.flush(connect)
    return {'id': task_id, 'status': 'pending', 'reason': reason}


def produce(data, *, batch_worker=False):
    if not render_slot.acquire(blocking=batch_worker):
        raise production.ServiceUnavailable('本机正在制作另一条视频，请稍后重试')
    try:
        if batch_worker and data.get('manifest_sha'):
            path=Path(data['manifest_path'])
            if not path.is_file() or production.digest(path)!=data['manifest_sha']:
                raise production.ServiceUnavailable('共用素材清单已移动或改变，请核对后重新启动该批')
        with connect() as db:
            item = db.execute('SELECT * FROM production_items WHERE id=?',(data['item_id'],)).fetchone()
            if not item or item['status'] not in ('waiting','hold','rework'):
                raise ValueError('请选择待制作或待返工的条目')
            if not batch_worker and db.execute("SELECT 1 FROM production_runs WHERE batch_id=? AND state='running'",(item['batch_id'],)).fetchone():
                raise production.ServiceUnavailable('本批正在后台制作，请在批次结束后单独处理此条')
            if production.render_count(db,item['id'])>=production.MAX_VERSIONS:
                raise ValueError('本条已达到四版上限，请人工处理')
            batch = dict(db.execute('SELECT * FROM production_batches WHERE id=?',(item['batch_id'],)).fetchone())
            batch.update(production.batch_options(db,batch['id']))
            rule = production.duration_rule(db,item['id'])
            batch['duration_rule'] = dict(zip(('min_seconds','max_seconds','short_min'),rule))
            if not batch['sku'] or not batch['batch_id']:
                raise ValueError('先绑定本批实际货号和已索引的素材批次')
            history = []
            for r in db.execute("""SELECT r.item_id,r.materials FROM production_renders r JOIN
                    production_items i ON r.item_id=i.id WHERE i.batch_id=? ORDER BY r.id DESC LIMIT 14""",(batch['id'],)):
                shots = json.loads(r['materials'])
                history.append(dict(item=r['item_id'],shots=[{k:s[k] for k in ('copy','visual','copy_intent','inventory_index','start','end','timeline_start','timeline_end','cues','action_title_timeline','framing') if k in s} for s in shots]))
            for r in db.execute('SELECT notes,issues FROM production_reviews WHERE item_id=? ORDER BY id DESC LIMIT 3',(item['id'],)):
                history.append(dict(notes=r['notes'],issues=json.loads(r['issues'])))
            held=db.execute('SELECT reason FROM production_item_errors WHERE item_id=?',(item['id'],)).fetchone()
            if held:
                history.append(dict(last_attempt_error=held['reason'],instruction='本条上次暂停于此。结合当前素材与时长重新核对。'))
            ctx = production_notes.context(db,batch['id'])
            batch['style']=production_notes.style(db,batch['id'])
            if batch['stage']==1 and not (len(ctx.get('references',[]))==4 and ctx.get('templates')):
                raise production.ServiceUnavailable('月亮椅批次缺已冻结的四条参考片或制作模板，请补齐依据')
            if (batch['style'] or {}).get('source_cut_check')=='required' and data.get('plan') is None:
                import production_local_repair
                batch['_repair']=production_local_repair.previous(db,item['id'])
                batch['_resume_draft']=bool(held)
            elif (batch['style'] or {}).get('short_action_sync')=='required':
                last=db.execute('SELECT manifest_path FROM production_renders WHERE item_id=? ORDER BY id DESC LIMIT 1',
                                (item['id'],)).fetchone()
                if last and Path(last[0]).is_file():
                    rendered=json.loads(Path(last[0]).read_text())
                    if rendered.get('action_sync') and rendered.get('manifest_sha256')==production.digest(Path(data['manifest_path'])):
                        trace_path=Path(rendered['script_trace'])
                        if trace_path.is_file():
                            history.append(dict(previous_edit=json.loads(trace_path.read_text())['outline'],
                                instruction='这是本条最近一次导出的剪辑方案，动作入点已预检。保留无问题部分，只处理复审指出的时段。'))
            templates = [db.execute('SELECT body FROM note_versions WHERE hash=?',(n['sha'],)).fetchone()[0]
                         for n in ctx.get('templates',[])]
            fitted=None
            fit_used=False
            retried=False
            while True:
                trace=DATA/'production-plans'/f'item-{item["id"]}-{uuid4().hex}.json'
                try:
                    plan=production_planner.prepare(db,batch,item,data['manifest_path'],history,templates,data.get('plan'),
                        reference_speech=ctx.get('speech_examples',[]),trace_path=trace,**({'fitted':fitted} if fitted else {}))
                    seconds=frame_ranges(plan['shots'])[-1][1]/FPS
                    production.duration_class(seconds,rule)
                    if (batch['style'] or {}).get('short_action_sync')=='required' and round(seconds*FPS)<=30*FPS:
                        if (batch['style'] or {}).get('source_cut_check')=='required':
                            import production_shot_evidence
                            from production_render import checked_sources
                            checked_sources(plan)
                            vision=db.execute("SELECT * FROM model_configs WHERE purpose='素材理解'").fetchone()
                            fit_rule=batch['duration_rule'] if not (fit_used or batch.get('_repair') or data.get('plan') is not None) else None
                            plan['source_checks']=production_shot_evidence.verify(plan,vision,trace.with_suffix('.sources.json'),fit_rule,
                                                                                 fitted['matches'] if fitted else None,reviewed=batch.get('_repair'))
                            if plan.get('source_slips'):
                                repair=plan['repair']
                                production_local_repair.verify(batch['_repair'],plan,repair['kept']|repair['subtitle_only'])
                                checked_sources(plan)
                            kept={after:before for before,after in plan.get('repair',{}).get('kept',{}).items()}
                            for i,(shot,check) in enumerate(zip(plan['shots'],plan['source_checks'],strict=True),1):
                                if i in kept:
                                    old=batch['_repair']['manifest']['shots'][kept[i]-1]
                                    shot['confirmed_source_captions']=old.get('confirmed_source_captions',[])
                                else:
                                    shot['confirmed_source_captions']=check['confirmed_source_captions']
                        from production_action_sync import verify
                        plan['action_sync']=verify(db,plan,.32,trace.with_suffix('.action.json'))
                    break
                except ValueError as error:
                    if isinstance(error,production.ServiceUnavailable) or data.get('plan') is not None or not trace.is_file():
                        raise
                    failed_draft=json.loads(trace.read_text())
                    outline=failed_draft.get('outline')
                    if not isinstance(outline,dict) or not (outline.get('shots') or ('replacements' in outline or batch.get('_repair')) and not outline.get('needed_material')):
                        raise
                    if getattr(error,'fitted',None) and not fit_used:
                        for cut,adjustment in zip(outline['shots'],error.fitted,strict=True):
                            cut.update(adjustment)
                        fitted=dict(outline=outline,parent_trace=str(trace),matches=error.matches)
                        fit_used=True
                        continue
                    if retried or failed_draft.get('preflight_correction_used'):
                        raise
                    fitted=None
                    retried=True
                    history.append(dict(invalid_outline=outline,draft_trace=str(trace),validation_error=str(error),failed_shots=getattr(error,'failed_shots',[]),
                        instruction='修正本次计划的校验错误，逐项核对原声编号、逐字稿、动作大字及区间。'))
            plan['duration_rule']=batch['duration_rule']
            plan['template_versions'] = ctx.get('templates',[])
            plan['reference_hashes'] = [r['sha'] for r in ctx.get('references',[])]
        from production_render import render_item
        result = render_item(plan, DATA/'production', item['id'])
        with connect() as db:
            record = production.register_render(db,item['id'],result,dict(plan,shots=result['shots']))
        return dict(record,output_path=str(result['output_path']),
                    media_url=f"/media/production/{item['id']}?render_id={record['render_id']}")
    finally:
        render_slot.release()


def produce_and_review(data, *, batch_worker=False):
    from production_autoreview import run
    item_id=data['item_id']
    with connect() as db:
        current=db.execute('SELECT status FROM production_items WHERE id=?',(item_id,)).fetchone()
        last=db.execute('''SELECT r.id,EXISTS(SELECT 1 FROM production_reviews v WHERE v.render_id=r.id) reviewed
            FROM production_renders r WHERE item_id=? ORDER BY r.id DESC LIMIT 1''',(item_id,)).fetchone()
        retry_review=current and current['status']=='hold' and last and not last['reviewed'] and not data.get('plan')
        configured=db.execute("SELECT 1 FROM model_configs WHERE purpose='独立复审'").fetchone()
        if current:
            batch_id=db.execute('SELECT batch_id FROM production_items WHERE id=?',(item_id,)).fetchone()[0]
            configured=configured or production.batch_options(db,batch_id)['scope']=='internal'
    if current and last and (current['status']=='awaiting_review' or retry_review):
        result=dict(item_id=item_id,render_id=last['id'],status='awaiting_review',
                    media_url=f"/media/production/{item_id}?render_id={last['id']}")
    else:
        result=produce(data,batch_worker=batch_worker)
    versions=[]
    while configured:
        try:
            review=run(connect,item_id,result['render_id'])
        except production.ServiceUnavailable:
            raise
        except (ValueError,OSError,subprocess.SubprocessError) as exc:
            return dict(result,versions=versions,review_error=str(exc))
        versions.append(dict(render_id=result['render_id'],review=review))
        if review['status']!='rework':
            return dict(result,status=review['status'],versions=versions)
        try:
            result=produce({k:v for k,v in data.items() if k!='plan'},batch_worker=batch_worker)
        except production.ServiceUnavailable:
            raise
        except (ValueError,OSError,subprocess.SubprocessError) as exc:
            return dict(result,status='rework',versions=versions,repair_error=str(exc))
    return result


def start_production_run(data):
    batch_id = int(data['id'])
    manifest = Path(data['manifest_path']).expanduser()
    if not manifest.is_file():
        raise ValueError('请选择本批入选原片的镜头或授权清单')
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        batch = db.execute('SELECT sku,batch_id FROM production_batches WHERE id=?',(batch_id,)).fetchone()
        if not batch or not batch['sku'] or not batch['batch_id']:
            raise ValueError('请先填写本批货号、绑定已有素材批次')
        configs = dict(db.execute("SELECT purpose,protocol FROM model_configs"))
        internal=production.batch_options(db,batch_id)['scope']=='internal'
        if configs.get('脚本创作') not in ('openai-compatible','codex-login') or (not internal and configs.get('独立复审')!='provider-native'):
            raise ValueError('自动跑完整批次需要先配置脚本创作与独立复审模型')
        active=db.execute("SELECT 1 FROM production_runs WHERE batch_id=? AND state='running'",(batch_id,)).fetchone()
        if active:
            raise ValueError('这批已经在制作')
        if manifest.suffix.lower()!='.json' or manifest.stat().st_size>4_000_000:
            raise ValueError('请选择不超过 4 MB 的本地 JSON 清单')
        manifest_sha=production.digest(manifest)
        # An explicit start retries held work after the user supplies/fixes inputs.
        # Automatic restart recovery leaves held items alone; exhausted cuts never reopen.
        db.execute('''WITH held AS (
                SELECT i.id,max(r.id) AS latest,count(r.id) AS versions FROM production_items i
                LEFT JOIN production_renders r ON r.item_id=i.id WHERE i.batch_id=? AND i.status='hold' GROUP BY i.id),
            retries AS (
                SELECT id,CASE WHEN versions=0 THEN 'waiting' WHEN NOT EXISTS (
                    SELECT 1 FROM production_reviews v WHERE v.render_id=held.latest) THEN 'awaiting_review'
                    WHEN versions<? THEN 'rework' END AS next_status FROM held)
            UPDATE production_items SET status=retries.next_status FROM retries
            WHERE production_items.id=retries.id AND retries.next_status IS NOT NULL''',
            (batch_id,production.MAX_VERSIONS))
        db.execute('INSERT OR REPLACE INTO production_run_inputs VALUES(?,?,?)',
                   (batch_id,str(manifest.resolve()),manifest_sha))
        db.execute("INSERT OR REPLACE INTO production_runs VALUES(?,'running','准备制作',NULL)",(batch_id,))
    threading.Thread(target=run_production_batch,args=(batch_id,str(manifest.resolve()),manifest_sha),daemon=True).start()
    return {'id':batch_id,'state':'running'}


def run_production_batch(batch_id, manifest, manifest_sha=None):
    state,message='complete','全批已验收'
    current=None
    try:
        # Visit each eligible item once per run. A result awaiting human input stays out of the next run.
        with connect() as db:
            items=db.execute("""SELECT id,number FROM production_items WHERE batch_id=?
                AND status IN ('waiting','awaiting_review','rework') ORDER BY number""",(batch_id,)).fetchall()
        for item in items:
            current=item['id']
            with connect() as db:
                db.execute('UPDATE production_runs SET message=?,item_id=? WHERE batch_id=?',
                           (f"正在处理第 {item['number']} 条",current,batch_id))
            try:
                result=produce_and_review(dict(item_id=current,manifest_path=manifest,manifest_sha=manifest_sha),batch_worker=True)
                error=result.get('review_error') or result.get('repair_error')
            except production.ServiceUnavailable:
                raise
            except ValueError as exc:
                error=str(exc)
            if error:
                with connect() as db:
                    changed=db.execute("""UPDATE production_items SET status='hold'
                        WHERE id=? AND status IN ('waiting','rework','awaiting_review')""",(current,)).rowcount
                    if changed:
                        db.execute('INSERT OR REPLACE INTO production_item_errors VALUES(?,?)',(current,error[:600]))
        with connect() as db:
            pending=db.execute("SELECT count(*) FROM production_items WHERE batch_id=? AND status<>'passed'",
                               (batch_id,)).fetchone()[0]
        if pending:
            state,message='waiting',f'还有 {pending} 条未通过，请查看逐片记录'
        current=None
    except Exception as exc:
        state,message='waiting',str(exc)[:600]
    finally:
        with connect() as db:
            db.execute('UPDATE production_runs SET state=?,message=?,item_id=? WHERE batch_id=?',
                       (state,message,current,batch_id))


class Handler(BaseHTTPRequestHandler):
    def respond(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def trusted(self):
        expected = f'127.0.0.1:{self.server.server_port}'
        return self.headers.get('Host') == expected and self.headers.get('Origin', 'http://' + expected) == 'http://' + expected

    def media(self,path):
        import re
        size=path.stat().st_size
        start,end=0,size-1
        raw=self.headers.get('Range')
        if raw:
            m=re.fullmatch(r'bytes=(\d*)-(\d*)',raw)
            if not m or not any(m.groups()):
                self.send_error(416);return
            start=int(m[1]) if m[1] else max(0,size-int(m[2]))
            end=min(int(m[2]),end) if m[1] and m[2] else end
            if start>end:
                self.send_response(416);self.send_header('Content-Range',f'bytes */{size}');self.end_headers();return
        self.send_response(206 if raw else 200)
        self.send_header('Content-Type',mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
        self.send_header('Accept-Ranges','bytes')
        if raw:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
        self.send_header('Content-Length',str(end-start+1));self.end_headers()
        with path.open('rb') as f:
            f.seek(start)
            left=end-start+1
            try:
                while left:
                    b=f.read(min(65536,left))
                    if not b:break
                    self.wfile.write(b);left-=len(b)
            except (BrokenPipeError,ConnectionResetError):
                pass

    def do_GET(self):
        if not self.trusted():
            return self.respond({'error': '仅允许本机页面访问'}, 403)
        route = urlparse(self.path)
        from urllib.parse import parse_qs
        params=parse_qs(route.query)
        if route.path in ('/production/chair-sources','/production/chair-ai-sources'):
            name='月亮椅AI画面选材.md' if route.path.endswith('ai-sources') else '月亮椅本批可用素材.md'
            report=ROOT/'docs'/'协作'/name
            if not report.is_file():
                return self.respond({'error':'尚无素材核对记录'},404)
            body=report.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type','text/plain; charset=utf-8')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if route.path == '/api/chair-pilot/01' or route.path.startswith('/media/chair-pilot/01/'):
            directory = DATA / 'chair-pilot-review' / '01'
            audit_path = directory / 'audit.json'
            if directory.resolve() != DATA.resolve()/'chair-pilot-review'/'01' or audit_path.is_symlink() or not audit_path.is_file():
                return self.respond({'error':'内部候审记录尚未就绪'},404)
            try:
                audit = json.loads(audit_path.read_text())
                versions = audit['versions']
                if not isinstance(versions,list) or not versions:
                    raise ValueError
                media_files = []
                for version in versions:
                    name = version['filename']
                    if not isinstance(name,str) or Path(name).name != name or '\\' in name or Path(name).suffix.lower() != '.mp4':
                        raise ValueError
                    path = directory / name
                    if path.is_symlink() or not path.is_file():
                        raise ValueError
                    media_files.append(path)
            except (OSError, ValueError, TypeError, KeyError):
                return self.respond({'error':'内部候审记录或其中的 MP4 文件暂不可用'},409)
            if route.path == '/api/chair-pilot/01':
                return self.respond(audit)
            version_id = route.path.removeprefix('/media/chair-pilot/01/')
            for number, path in enumerate(media_files,1):
                if version_id == str(number):
                    return self.media(path)
            return self.respond({'error':'没有这个内部候审版本'},404)
        if route.path=='/api/production':
            with connect() as db:
                db.execute('BEGIN')
                result=production.overview(db)
                result['last_24_hours']=production_capacity.window_counts(db,datetime.now().astimezone(),production.OUTPUT)
                for batch in result['batches']:
                    batch['context']=production_notes.context(db,batch['id'])
                    job=db.execute('SELECT state,message,item_id FROM production_runs WHERE batch_id=?',(batch['id'],)).fetchone()
                    batch['run']=dict(job) if job else None
                    if batch['stage']==1:
                        audit_path = DATA/'chair-pilot-review'/'01'/'audit.json'
                        batch['has_internal_pilot'] = (audit_path.resolve()==DATA.resolve()/'chair-pilot-review'/'01'/'audit.json'
                                                       and audit_path.is_file())
            return self.respond(result)
        if route.path.startswith('/media/production/'):
            item=route.path.rsplit('/',1)[-1]
            with connect() as db:
                version=params.get('render_id',[None])[0]
                row=db.execute('''SELECT output_path,sha256 FROM production_renders WHERE item_id=?
                    AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1''',(item,version,version)).fetchone()
            if not row:
                return self.respond({'error':'该版本尚无成片'},404)
            issue=production.delivery_issue(row[0],row['sha256'],DATA/'production')
            if issue:
                return self.respond({'error':issue},409 if '指纹' in issue else 404)
            return self.media(Path(row[0]))
        if route.path=='/api/knowledge':
            with connect() as db:
                query=params.get('q',[''])[0].strip()[:160]
                refs=[dict(r,url=knowledge.uri(r['note'])) for r in db.execute('SELECT * FROM ref_cases WHERE instr(path,?)>0 ORDER BY path LIMIT 60',(query,))]
                notes=knowledge.catalog(db,query)
            return self.respond(dict(notes=notes,references=refs,available=knowledge.VAULT.is_dir()))
        if route.path=='/api/note':
            try: return self.respond(knowledge.read(params.get('id',[''])[0]))
            except ValueError as err: return self.respond({'error':str(err)},404)
        if route.path.startswith('/api/context/'):
            with connect() as db:
                task=route.path.rsplit('/',1)[1]
                info=db.execute('''SELECT t.id,t.title,t.status,t.reason,t.brief,t.batch_id,c.id candidate_id,c.name candidate_name
                    FROM tasks t LEFT JOIN candidate_tasks ct ON t.id=ct.task_id LEFT JOIN candidates c ON c.id=ct.candidate_id
                    WHERE t.id=?''',(task,)).fetchone()
                if not info:return self.respond({'error':'没有这个任务编号'},404)
                row=db.execute('SELECT content FROM task_context WHERE task_id=?',(task,)).fetchone()
                ctx=json.loads(row[0]) if row else {}
                if params.get('brief')==['1']:
                    for key in (*knowledge.FIELDS,'recipe'):
                        if key in ctx:
                            ctx[key]={k:ctx[key][k] for k in ('id','hash') if k in ctx[key]}
                else:
                    ctx=knowledge.expand(db,ctx)
                ctx['task']=dict(info)
                ctx['task']['history']=[dict(h,url=knowledge.uri(h['note'])) for h in db.execute(
                    'SELECT note,synced,error FROM knowledge_events WHERE task_id=? ORDER BY id',(task,))]
                ctx['technical_review']='/api/review/'+task if (DATA/'samples'/f'review-{task}.json').is_file() else None
                output=db.execute('SELECT filename FROM sample_outputs WHERE task_id=?',(task,)).fetchone()
                if output:
                    ctx['preview']='/samples/'+output[0]
                    timeline=(DATA/'samples'/output[0]).with_suffix('.json')
                    if timeline.is_file():
                        ctx['shots']=[{k:s[k] for k in ('asset','in','out','role','caption','source_video') if k in s}
                                      for s in json.loads(timeline.read_text()).get('shots',[])]
            return self.respond(ctx)
        if route.path.startswith('/media/asset/'):
            with connect() as db:
                row=db.execute("SELECT path FROM assets WHERE id=? AND status='ready'",(route.path.split('/')[-1],)).fetchone()
            if not row or not Path(row[0]).is_file():
                return self.respond({'error':'源素材不在原位置'},404)
            return self.media(Path(row[0]))
        if route.path.startswith('/api/reference/'):
            parts=route.path.split('/')
            with connect() as db:
                row=db.execute('SELECT * FROM ref_cases WHERE sha=?',(parts[3],)).fetchone()
            if not row or len(parts)!=5:
                return self.respond({'error':'找不到该次拆解'},404)
            out=reference_library.directory(DATA,row['sha'])
            if parts[4]=='shots':
                return self.respond(reference_library.detail(DATA,row))
            if parts[4]=='original':
                path=Path(row['path'])
                if not path.is_file():
                    return self.respond({'error':'参考片原件缺失'},404)
                st=path.stat()
                if production.delivery_digest(path,(st.st_ino,st.st_ctime_ns,st.st_mtime_ns,st.st_size))!=row['sha']:
                    return self.respond({'error':'参考片已更换，请重新登记'},409)
                return self.media(path)
            name=parts[4]
            if name not in ('storyboard.jpg','report.md','review-questions.json') or not (out/name).is_file():
                return self.respond({'error':'报告文件不存在'},404)
            body=(out/name).read_bytes()
            self.send_response(200)
            self.send_header('Content-Type',{'report.md':'text/plain; charset=utf-8','storyboard.jpg':'image/jpeg','review-questions.json':'application/json; charset=utf-8'}[name])
            self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            return
        if route.path.startswith('/api/product-check/'):
            number = route.path.removeprefix('/api/product-check/')
            if number.isascii() and number.isdigit():
                path = DATA/'samples'/f'product-{number}.json'
                if path.is_file():
                    return self.respond(json.loads(path.read_text()))
            return self.respond({'error':'暂无商品来源记录'},404)
        if route.path.startswith('/api/review/'):
            number = route.path.removeprefix('/api/review/')
            if number.isascii() and number.isdigit():
                report = DATA/'samples'/f'review-{number}.json'
                if report.is_file():
                    return self.respond(json.loads(report.read_text()))
            return self.respond({'error':'尚无技术复审记录'},404)
        if route.path.startswith('/samples/'):
            filename = route.path.removeprefix('/samples/')
            with connect() as db:
                row = db.execute('SELECT filename FROM sample_outputs WHERE filename=?', (filename,)).fetchone()
            path = DATA / 'samples' / Path(filename).name
            if not row or not path.is_file():
                return self.respond({'error':'样片不存在'}, 404)
            return self.media(path)
        if route.path=='/api/candidate-page':
            with connect() as db:
                rows=candidate_page(db,params.get('before',[None])[0],params.get('q',[''])[0][:160])
            return self.respond(rows)
        if route.path == '/api/state':
            return self.respond(snapshot(light=params.get('light')==['1']))
        if route.path.startswith('/api/assets/'):
            try:
                batch_id = int(route.path.rsplit('/', 1)[1])
            except ValueError:
                return self.respond({'error': '批次编号无效'}, 400)
            from urllib.parse import parse_qs
            try:
                offset = max(0, int(parse_qs(route.query).get('offset', ['0'])[0]))
            except ValueError:
                return self.respond({'error': '分页参数无效'}, 400)
            with connect() as db:
                rows = [dict(r) for r in db.execute('SELECT * FROM assets WHERE batch_id=? ORDER BY id LIMIT 100 OFFSET ?', (batch_id, offset))]
            return self.respond(rows)
        if route.path in ('/','/knowledge.js','/production.js'):
            js = route.path.endswith('.js')
            body = (ROOT / 'static' / (route.path[1:] if js else 'index.html')).read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', ('text/javascript' if js else 'text/html')+'; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        return self.respond({'error': '页面不存在'}, 404)

    def do_POST(self):
        if not self.trusted():
            return self.respond({'error': '仅允许本机页面操作'}, 403)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 65536:
                raise ValueError('请求大小无效')
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError('请求必须为对象')
            if self.path == '/api/production/create':
                with connect() as db:
                    result=production.create(db,data)
                    production_notes.freeze(db,result['id'],DATA,chair=data['stage']==1,payload=data)
            elif self.path == '/api/production/inputs':
                with connect() as db:
                    result=production.update_inputs(db,data)
            elif self.path == '/api/production/duration':
                with connect() as db:
                    result=production.set_item_duration(db,data)
            elif self.path == '/api/production/time':
                with connect() as db:
                    result=production.record_time(db,data)
            elif self.path == '/api/reference/transcribe':
                with connect() as db:
                    ref=db.execute('SELECT sha,path FROM ref_cases WHERE sha=?',(data.get('sha'),)).fetchone()
                if not ref or not Path(ref['path']).is_file() or production.digest(Path(ref['path']))!=ref['sha']:
                    raise ValueError('参考片未登记或原片已改变，请重新拆解')
                from tools.transcribe_reference import transcribe
                transcript=transcribe(Path(ref['path']),DATA)
                result=dict(sha=transcript['sha256'],lines=len(transcript['lines']))
            elif self.path == '/api/production/run':
                return self.respond(start_production_run(data),202)
            elif self.path == '/api/production/render':
                result=produce_and_review(data)
            elif self.path == '/api/production/auto-review':
                from production_autoreview import run
                result=run(connect,data['item_id'],data['render_id'])
            elif self.path == '/api/production/review':
                with connect() as db:
                    result=production.review(db,data)
                    production_notes.record_review(db,result['batch_id'],result['item_id'],dict(data,review_id=result['id']))
                knowledge.flush(connect)
            elif self.path == '/api/references':
                path=Path(str(data.get('path',''))).expanduser().resolve()
                if not path.is_file() or path.suffix.lower() not in EXTENSIONS:
                    raise ValueError('请选择本地可读的视频文件')
                info,out=reference_library.breakdown(path,DATA)
                with connect() as db:
                    result=reference_library.register(db,path,info,out)
            elif self.path == '/api/knowledge/reindex':
                result=knowledge.reindex(connect)
            elif self.path == '/api/knowledge/retry':
                knowledge.flush(connect)
                with connect() as db:
                    pending=db.execute('SELECT count(*) FROM knowledge_events WHERE synced=0').fetchone()[0]
                result={'pending':pending}
            elif self.path == '/api/models/local-gpt':
                from local_gpt import MODEL, PROTOCOL, executable
                if not executable():
                    raise ValueError('本机没有找到 Codex')
                with connect() as db:
                    for purpose in ('素材理解','脚本创作'):
                        db.execute('''INSERT INTO model_configs(provider,base_url,model,purpose,protocol,key_env)
                            VALUES('本机 Codex','',?,?,?,'') ON CONFLICT(purpose) DO UPDATE SET
                            provider=excluded.provider,base_url='',model=excluded.model,protocol=excluded.protocol,key_env='' ''',
                            (MODEL,purpose,PROTOCOL))
                result={'ok':True,'model':MODEL}
            elif self.path == '/api/models':
                import re
                fields = {k: str(data.get(k, '')).strip() for k in ('provider', 'base_url', 'model', 'purpose', 'protocol', 'key_env')}
                url = urlparse(fields['base_url'])
                if not all(fields.values()):
                    raise ValueError('请填写全部模型配置项')
                if url.scheme not in ('https', 'http') or not url.hostname or url.username or url.password or url.query or url.fragment:
                    raise ValueError('请输入不含密钥、查询参数或账号密码的 HTTP(S) 接口地址')
                if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', fields['key_env']):
                    raise ValueError('这里只填写环境变量名，不能填写密钥本身')
                if fields['purpose'] not in ('素材理解', '脚本创作', '独立复审', '配音') or fields['protocol'] not in ('openai-compatible', 'provider-native'):
                    raise ValueError('任务用途或接口类型无效')
                with connect() as db:
                    db.execute('''INSERT INTO model_configs(provider,base_url,model,purpose,protocol,key_env)
                        VALUES(:provider,:base_url,:model,:purpose,:protocol,:key_env)
                        ON CONFLICT(purpose) DO UPDATE SET provider=excluded.provider,
                        base_url=excluded.base_url,model=excluded.model,protocol=excluded.protocol,key_env=excluded.key_env''', fields)
                result = {'ok': True, 'verified': False}
            elif self.path == '/api/candidates':
                with connect() as db:
                    import_candidates(db, data.get('entries'))
                result = {'ok': True}
            elif self.path == '/api/batches':
                if not shutil.which('ffprobe'):
                    raise ValueError('请先安装 ffprobe，再导入素材')
                raw = str(data.get('path', '')).strip()
                if not raw:
                    raise ValueError('请输入素材目录的完整路径')
                folder = Path(raw).expanduser().resolve()
                if not folder.is_dir():
                    raise ValueError('素材目录不存在')
                with connect() as db:
                    existing = db.execute('SELECT id FROM batches WHERE path=?', (str(folder),)).fetchone()
                    if existing:
                        raise ValueError('该目录已经导入，请在现有批次中刷新索引')
                    cursor = db.execute("INSERT INTO batches(name,path,status) VALUES(?,?,'queued')", (folder.name, str(folder)))
                    result = {'id': cursor.lastrowid}
                start_scan()
            elif self.path == '/api/rescan':
                batch_id = int(data['id'])
                with connect() as db:
                    row = db.execute('SELECT status FROM batches WHERE id=?', (batch_id,)).fetchone()
                    if not row:
                        raise ValueError('批次不存在')
                    if row['status'] in ('scanning', 'queued'):
                        raise ValueError('该批次正在排队或分析')
                    db.execute("UPDATE assets SET status='pending' WHERE batch_id=? AND status='error'", (batch_id,))
                    db.execute("UPDATE batches SET status='queued' WHERE id=?", (batch_id,))
                start_scan()
                result = {'ok': True}
            elif self.path == '/api/buyer-sources':
                from buyer_sources import collect, choose_candidate, LOCK
                if not LOCK.acquire(blocking=False):
                    return self.respond({'error':'另一项买家视频采集正在运行'},409)
                try:
                    with connect() as db:
                        candidate_id=int(data['candidate_id']) if 'candidate_id' in data else choose_candidate(db)
                        rows=list_candidates(db,only=candidate_id)
                    if not rows:
                        raise ValueError('候选商品不存在')
                    candidate=rows[0]
                    folder,receipt=collect(candidate,DATA/'buyer-sourced')
                    with connect() as db:
                        db.execute('BEGIN IMMEDIATE')
                        existing=db.execute('SELECT batch_id,task_id FROM buyer_handoffs WHERE candidate_id=?',(candidate_id,)).fetchone()
                        if existing:
                            batch_id,task_id=existing
                        else:
                            batch_id=db.execute("INSERT INTO batches(name,path,status) VALUES(?,?,'queued')",
                                                (candidate['name']+' · 买家实拍',str(folder))).lastrowid
                            task_id=db.execute("INSERT INTO tasks(batch_id,title,brief,versions,status,reason) VALUES(?,?,?,1,'waiting',?)",
                                (batch_id,candidate['name'],'同款买家实拍 · 内部试剪','已取得两位买家的同款同色评价视频')).lastrowid
                            link_candidate(db,task_id,candidate_id)
                            db.execute('INSERT INTO buyer_handoffs VALUES(?,?,?)',(candidate_id,batch_id,task_id))
                            knowledge.record(db,task_id,DATA)
                    start_scan()
                    knowledge.flush(connect)
                    result=dict(batch_id=batch_id,task_id=task_id,count=len(receipt['accepted']))
                finally:
                    LOCK.release()
            elif self.path == '/api/source-search':
                from source_search import search_videos
                candidate_id=int(data['candidate_id'])
                with connect() as db:
                    row=db.execute('SELECT name FROM candidates WHERE id=?',(candidate_id,)).fetchone()
                if not row:
                    raise ValueError('候选商品不存在')
                query=str(data.get('query') or row['name']).strip()
                if not 1<=len(query)<=250:
                    raise ValueError('请填写商品名称')
                try:
                    url,leads=search_videos(query)
                except OSError as error:
                    raise ValueError('公开搜索暂时不可用，请稍后重试') from error
                with connect() as db:
                    db.executemany('INSERT INTO source_leads VALUES(?,?,?,?) ON CONFLICT(candidate_id,video_id) DO UPDATE SET title=excluded.title,search_url=excluded.search_url',
                                   [(candidate_id,v['video_id'],v['title'],url) for v in leads])
                result={'count':len(leads)}
            elif self.path == '/api/ranked-samples':
                batch_id = int(data['batch_id'])
                python = DATA/'rea-env/bin/python'
                if not python.is_file():
                    raise ValueError('请先配置 README 中的本地试剪环境')
                if not render_slot.acquire(blocking=False):
                    return self.respond({'error':'本机正在渲染另一条样片，请完成后重试。'},409)
                try:
                    process = subprocess.run([str(python),str(ROOT/'ranked_samples.py'),str(batch_id),'--request-stdin'],
                                             input=json.dumps(data,ensure_ascii=False),
                                             capture_output=True,text=True)
                finally:
                    render_slot.release()
                if process.returncode:
                    lines=process.stderr.strip().splitlines()
                    raise ValueError((lines[-1] if lines else '试剪失败，请查看任务记录')[:400])
                result = {'files':[Path(p).name for p in process.stdout.splitlines() if p]}
            elif self.path == '/api/sample-tasks':
                from jacket_workflow import make_sample
                title = str(data.get('title', '')).strip()
                with connect() as db:
                    ctx=knowledge.capture(db,data)
                raw_ref = ctx.get('reference',{}).get('path','')
                reference = Path(raw_ref).expanduser() if raw_ref else DATA/'shell-motion/reverse/reference.mp4'
                gpt_trial = data.get('mode')=='gpt-silent'
                if not title or (not gpt_trial and (reference.suffix.lower() not in EXTENSIONS or not reference.is_file())):
                    raise ValueError('请填写主题并选择可读取的参考视频')
                target_item = str(data.get('target_item','')).strip()
                target_color = str(data.get('target_color','')).strip()
                if target_color and not target_item:
                    raise ValueError('按颜色核对时，请同时填写目标商品编码')
                batch_id = int(data['batch_id'])
                if not render_slot.acquire(blocking=False):
                    return self.respond({'error':'本机正在渲染另一条样片，请完成后重试。'},409)
                try:
                    with connect() as db:
                        batch = db.execute('SELECT status FROM batches WHERE id=?',(batch_id,)).fetchone()
                        if not batch or batch['status'] != 'indexed':
                            raise ValueError('请选择已完成索引的批次')
                        if gpt_trial:
                            conf=db.execute("SELECT model FROM model_configs WHERE purpose='素材理解' AND protocol='codex-login'").fetchone()
                            if not conf:
                                raise ValueError('请在设置中接入本机 GPT')
                        cursor = db.execute("INSERT INTO tasks(batch_id,title,brief,versions,status,reason) VALUES(?,?,?,1,'rendering','正在匹配片段并渲染')",
                                            (batch_id,title,'GPT 静音内部试剪' if gpt_trial else '短样片 · 无独白 · 参考片 '+str(reference)))
                        task_id = cursor.lastrowid
                        link_candidate(db, task_id, data.get('candidate_id'))
                        knowledge.attach(db,task_id,ctx)
                        knowledge.record(db,task_id,DATA)
                    knowledge.flush(connect)
                    if gpt_trial:
                        from gpt_sample import make
                        job=(make,(task_id,batch_id,title,DATA,connect,conf['model']))
                    else:
                        job=(make_sample,(task_id,batch_id,title,reference,DATA,connect,target_item,target_color))
                    threading.Thread(target=finish_sample,args=job,daemon=True).start()
                except Exception:
                    render_slot.release()
                    raise
                result = {'id':task_id}
            elif self.path == '/api/tasks/check':
                result = check_task_inputs(int(data['id']))
            elif self.path == '/api/tasks':
                title, brief = str(data.get('title', '')).strip(), str(data.get('brief', '')).strip()
                versions = int(data.get('versions', 1))
                if not title or not brief or not 1 <= versions <= 100:
                    raise ValueError('请填写主题和创作要求，版本数为 1–100')
                with connect() as db:
                    batch = db.execute('SELECT id FROM batches WHERE id=?', (int(data['batch_id']),)).fetchone()
                    if not batch:
                        raise ValueError('请选择已有素材批次')
                    cursor = db.execute('INSERT INTO tasks(batch_id,title,brief,versions,status,reason) VALUES(?,?,?,?,?,?)', (batch['id'], title, brief, versions, 'waiting', '尚未接入模型与自动制作链路；任务要求已保存，未开始制作。'))
                    link_candidate(db, cursor.lastrowid, data.get('candidate_id'))
                    knowledge.attach(db,cursor.lastrowid,knowledge.capture(db,data))
                    knowledge.record(db,cursor.lastrowid,DATA)
                    result = {'id': cursor.lastrowid}
                knowledge.flush(connect)
            else:
                return self.respond({'error': '接口不存在'}, 404)
            return self.respond(result, 201)
        except (OSError,subprocess.SubprocessError) as error:
            return self.respond({'error':str(error)},503)
        except (ValueError, TypeError, KeyError) as error:
            return self.respond({'error': str(error)}, 400)


def resume_production_runs():
    with connect() as db:
        runs=db.execute("""SELECT r.batch_id,p.manifest,p.sha256 FROM production_runs r
            LEFT JOIN production_run_inputs p USING(batch_id) WHERE r.state='running'""").fetchall()
        for row in runs:
            if not row['manifest']:
                db.execute("UPDATE production_runs SET state='waiting',message='请重新选择旧批次的素材清单' WHERE batch_id=?",
                           (row['batch_id'],))
    for row in runs:
        if row['manifest']:
            threading.Thread(target=run_production_batch,args=tuple(row),daemon=True).start()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--render-sample', type=int, metavar='TASK_ID')
    parser.add_argument('--timeline', type=Path)
    args = parser.parse_args()
    initialize()
    if args.render_sample is not None:
        if not args.timeline:
            parser.error('--render-sample requires --timeline')
        from sample_render import render
        with connect() as db:
            task = db.execute('SELECT batch_id FROM tasks WHERE id=?', (args.render_sample,)).fetchone()
            if not task:
                parser.error('任务不存在')
            assets = {row['id']: Path(row['path']) for row in db.execute(
                "SELECT id,path FROM assets WHERE batch_id=? AND status='ready'", (task['batch_id'],))}
            output = render(assets, json.loads(args.timeline.read_text()), DATA / 'samples', args.render_sample)
            db.execute("UPDATE tasks SET status='sample', reason=? WHERE id=?", (f'测试样片已导出，待内容复审。文件：{output}', args.render_sample))
        print(output)
        return
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    from gpt_sample import recover
    recover(connect,DATA)
    resume_production_runs()
    knowledge.flush(connect)
    threading.Thread(target=knowledge.reindex,args=(connect,),daemon=True).start()
    start_scan()
    print(f'本地工作台：http://127.0.0.1:{args.port}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
