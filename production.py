"""Keep the two pilot lots, their immutable renders and editorial decisions in SQLite."""
import hashlib
import json
import math
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from urllib.error import HTTPError, URLError
import subprocess

from production_render import sku_matches, require_evidence, require_publish_rights

OUTPUT = Path(__file__).resolve().parent / 'data' / 'production'
CHECKS = ('product', 'claims', 'opening', 'pacing', 'subtitles', 'audio', 'distinct', 'rights')


MAX_VERSIONS = 4
PILOT_DURATION = (115, 125, None)


class ServiceUnavailable(ValueError):
    """Shared service failure. Stop dispatching new work until it recovers."""


def shared_model_failure(error):
    if isinstance(error,HTTPError):
        return error.code in (401,403,404,405,408,429) or error.code>=500
    return isinstance(error,(URLError,TimeoutError))


def init(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS production_batches(
        id INTEGER PRIMARY KEY, stage INTEGER NOT NULL UNIQUE, product TEXT NOT NULL,
        sku TEXT NOT NULL, basis TEXT NOT NULL, source TEXT NOT NULL, observed_at TEXT NOT NULL,
        batch_id INTEGER, candidate_id INTEGER, target INTEGER NOT NULL, setup_minutes REAL);
    CREATE TABLE IF NOT EXISTS production_items(
        id INTEGER PRIMARY KEY,batch_id INTEGER NOT NULL,number INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'waiting', UNIQUE(batch_id,number));
    CREATE TABLE IF NOT EXISTS production_renders(
        id INTEGER PRIMARY KEY,item_id INTEGER NOT NULL,output_path TEXT NOT NULL UNIQUE,
        sha256 TEXT NOT NULL UNIQUE,duration REAL NOT NULL,materials TEXT NOT NULL,
        manifest_path TEXT NOT NULL,created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS production_audio_timeline(
        render_id INTEGER PRIMARY KEY,tracks TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS render_items ON production_renders(item_id,id);
    CREATE TABLE IF NOT EXISTS production_reviews(
        id INTEGER PRIMARY KEY,item_id INTEGER NOT NULL,render_id INTEGER NOT NULL,
        score INTEGER NOT NULL,decision TEXT NOT NULL,notes TEXT NOT NULL,issues TEXT NOT NULL,
        human_minutes REAL,checks TEXT NOT NULL,reviewer TEXT NOT NULL,
        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE INDEX IF NOT EXISTS review_items ON production_reviews(item_id,id);
    CREATE TABLE IF NOT EXISTS production_duration_rules(
        item_id INTEGER PRIMARY KEY,min_seconds REAL NOT NULL,max_seconds REAL NOT NULL,short_min REAL);
    CREATE TABLE IF NOT EXISTS production_item_errors(item_id INTEGER PRIMARY KEY,reason TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS production_time_receipts(
        review_id INTEGER PRIMARY KEY,minutes REAL NOT NULL,source TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS production_batch_options(
        batch_id INTEGER PRIMARY KEY,scope TEXT NOT NULL,narration_mode TEXT NOT NULL);
    ''')


def batch_options(db, batch_id):
    row=db.execute('SELECT scope,narration_mode FROM production_batch_options WHERE batch_id=?',(batch_id,)).fetchone()
    return dict(row) if row else dict(scope='formal',narration_mode='auto')


def _text(payload, key):
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'请填写 {key}')
    return value.strip()


def _number(value, label):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f'{label} 请填写非负数')
    return value


def _minutes(value):
    return None if value is None else _number(value, '人工分钟')


def _write(db):
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')


def _batch_exists(db, key):
    if key is not None and not db.execute('SELECT 1 FROM batches WHERE id=?', (key,)).fetchone():
        raise ValueError('所选素材批次不存在')


def duration_rule(db, item_id):
    row = db.execute('SELECT min_seconds,max_seconds,short_min FROM production_duration_rules WHERE item_id=?',
                     (item_id,)).fetchone()
    return tuple(row) if row else PILOT_DURATION


def read_duration(data, default):
    lower = _number(data.get('min_seconds', default[0]), '标准片最短秒数')
    upper = _number(data.get('max_seconds', default[1]), '标准片最长秒数')
    short = data.get('short_min', default[2])
    if lower <= 0 or upper < lower:
        raise ValueError('标准片时长范围无效')
    if short is not None and not 0 < _number(short, '短版最短秒数') < lower:
        raise ValueError('短版下限须大于零并小于标准片下限')
    return lower, upper, short


def set_item_duration(db, data):
    _write(db)
    item_id=data['item_id']
    if not db.execute('SELECT 1 FROM production_items WHERE id=?',(item_id,)).fetchone():
        raise ValueError('制作条目不存在')
    if render_count(db,item_id):
        raise ValueError('已有导出，不能更改本条的验收标准')
    rule=read_duration(data,duration_rule(db,item_id))
    db.execute('INSERT OR REPLACE INTO production_duration_rules VALUES(?,?,?,?)',(item_id,*rule))
    return dict(item_id=item_id)


def duration_class(seconds, rule):
    lower, upper, short = rule
    # Subtracting and summing source timecodes can introduce sub-nanosecond noise.
    if lower - 1e-9 <= seconds <= upper + 1e-9:
        return '标准版'
    if short is not None and short - 1e-9 <= seconds < lower:
        return '短版'
    raise ValueError(f'成片 {seconds:g} 秒，任务允许 {short if short is not None else lower:g}–{upper:g} 秒')


def render_count(db, item_id):
    return db.execute('SELECT count(*) FROM production_renders WHERE item_id=?',(item_id,)).fetchone()[0]


def create(db, payload):
    _write(db)
    scope=payload.get('scope','formal')
    narration_mode=payload.get('narration_mode','auto')
    if scope not in ('formal','internal') or narration_mode not in ('auto','none'):
        raise ValueError('制作范围或独白方式无效')
    stage = payload.get('stage')
    general = stage == 'regular'
    if general:
        last_stage = db.execute('SELECT max(stage) FROM production_batches').fetchone()[0]
        stage = max(last_stage or 0,2)+1
    elif type(stage) is not int or stage not in (1, 2):
        raise ValueError('请选择第一或第二批')
    product, basis, source, observed = [_text(payload, k) for k in ('product','basis','source','observed_at')]
    try:
        datetime.fromisoformat(observed.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('选品依据的记录日期请用 YYYY-MM-DD 或 ISO 日期时间') from None
    if db.execute('SELECT 1 FROM production_batches WHERE stage=?', (stage,)).fetchone():
        raise ValueError('该批试验已创建，请继续已有批次')
    candidate = payload.get('candidate_id') or None
    if candidate:
        row = db.execute('SELECT name FROM candidates WHERE id=?',(candidate,)).fetchone()
        if not row or row['name'] != product:
            raise ValueError('候选商品不存在或商品名称不一致')
    if stage == 1 and '月亮椅' not in product:
        raise ValueError('首批商品为月亮椅')
    if stage == 2:
        done = db.execute("""SELECT count(*) FROM production_items i JOIN production_batches b
            ON b.id=i.batch_id WHERE b.stage=1 AND i.status='passed'""").fetchone()[0]
        if done != 10 or not candidate or '月亮椅' in product:
            raise ValueError('请先验收完 10 条月亮椅，再从候选数据中选择另一个商品')
    asset_batch = payload.get('batch_id') or None
    _batch_exists(db, asset_batch)
    target = payload.get('target') if general else (10 if stage == 1 else 4)
    if type(target) is not int or not 1 <= target <= 1000:
        raise ValueError('每批可创建 1–1000 条成片任务')
    rule = read_duration(payload,(180,240,None) if general else PILOT_DURATION)
    batch = db.execute('''INSERT INTO production_batches
        (stage,product,sku,basis,source,observed_at,batch_id,candidate_id,target,setup_minutes)
        VALUES(?,?,?,?,?,?,?,?,?,?)''',(stage,product,str(payload.get('sku') or '').strip(),basis,
        source,observed,asset_batch,candidate,target,_minutes(payload.get('setup_minutes')))).lastrowid
    db.executemany('INSERT INTO production_items(batch_id,number) VALUES(?,?)',
                   ((batch,i) for i in range(1,target+1)))
    db.execute('INSERT INTO production_duration_rules SELECT id,?,?,? FROM production_items WHERE batch_id=?',
               (*rule,batch))
    db.execute('INSERT INTO production_batch_options VALUES(?,?,?)',(batch,scope,narration_mode))
    return {'id':batch,'items':[dict(r) for r in db.execute(
        'SELECT id,number,status FROM production_items WHERE batch_id=? ORDER BY number',(batch,))]}


def update_inputs(db, payload):
    _write(db)
    batch = db.execute('SELECT * FROM production_batches WHERE id=?',(payload.get('id'),)).fetchone()
    if not batch:
        raise ValueError('生产批次不存在')
    asset_batch = payload.get('batch_id',batch['batch_id'])
    sku = payload.get('sku',batch['sku'])
    if not isinstance(sku,str):
        raise ValueError('SKU 请填写文本')
    sku = sku.strip()
    _batch_exists(db, asset_batch)
    if (asset_batch,sku) != (batch['batch_id'],batch['sku']) and db.execute('''SELECT 1
        FROM production_items i JOIN production_renders r ON i.id=r.item_id WHERE i.batch_id=? LIMIT 1''',
        (batch['id'],)).fetchone():
        raise ValueError('已导出成片的批次不能更换 SKU 和素材批次')
    db.execute('UPDATE production_batches SET batch_id=?,sku=?,setup_minutes=? WHERE id=?',
        (asset_batch,sku,_minutes(payload.get('setup_minutes',batch['setup_minutes'])),batch['id']))
    return {'id':batch['id']}


def digest(path):
    with path.open('rb') as stream:
        h = hashlib.sha256()
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            h.update(chunk)
    return h.hexdigest()


def _output(path):
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(OUTPUT.resolve()) or not resolved.is_file():
        raise ValueError('制作记录指向的导出文件缺失或不在成片目录')
    return resolved


def register_render(db, item_id, result, plan):
    """Called exclusively by the server after the local producer has rendered the plan."""
    _write(db)
    item = db.execute('''SELECT i.status,b.batch_id,b.sku,b.id AS production_batch FROM production_items i
        JOIN production_batches b ON i.batch_id=b.id WHERE i.id=?''',(item_id,)).fetchone()
    if not item or item['status']=='passed' or not item['sku'] or item['sku']!=plan.get('sku'):
        raise ValueError('请核对任务、SKU 和该条片的状态')
    options=batch_options(db,item['production_batch'])
    if any(plan.get(k,default)!=v for k,v,default in
           [('scope',options['scope'],'formal'),('narration_mode',options['narration_mode'],'auto')]):
        raise ValueError('导出范围和声音方式与冻结的任务不符')
    internal=options['scope']=='internal'
    if 'duration_rule' in plan and read_duration(plan['duration_rule'],PILOT_DURATION)!=duration_rule(db,item_id):
        raise ValueError('制作期间本条时长标准已改变，请按当前标准重新制作')
    if render_count(db,item_id) >= MAX_VERSIONS:
        raise ValueError('已达到四版上限，请在待处理记录核对已有成片')
    output = _output(result['output_path'])
    manifest = _output(result['manifest_path'])
    if output.suffix.lower()!='.mp4' or digest(output)!=result['sha256']:
        raise ValueError('导出文件类型或指纹不符')
    media = json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-show_format',
        '-of','json',str(output)],timeout=60))
    video = next((s for s in media['streams'] if s['codec_type']=='video'),{})
    if not video or video['width']*16 != video['height']*9 or not any(
            s['codec_type']=='audio' for s in media['streams']):
        raise ValueError('请导出带音轨的 9:16 成片')
    duration = _number(float(video.get('duration') or media['format']['duration']), '成片视频轨时长')
    if duration <= 0 or not plan.get('shots'):
        raise ValueError('成片或剪辑记录为空')
    if not any(s.get('visual_role','product')=='product' for s in plan['shots']):
        raise ValueError('正式带货片缺少同款商品画面')
    materials = []
    sources = {}
    for shot in plan['shots']:
        key = shot['asset_id']
        if key not in sources:
            asset = db.execute("""SELECT path,width,height,duration FROM assets
                WHERE id=? AND batch_id=? AND status='ready'""",(key,item['batch_id'])).fetchone()
            if not asset:
                raise ValueError('镜头不属于该批次的就绪素材')
            path = Path(asset['path']).resolve()
            if not path.is_file():
                raise ValueError('源素材已缺失')
            sources[key] = (path,digest(path),asset['duration'])
        path,sha,span = sources[key]
        if Path(shot['path']).resolve()!=path or sha!=shot['sha256'] or not sku_matches(shot,item['sku']):
            raise ValueError('镜头路径、指纹或商品记录不符')
        start = _number(shot['start'],'镜头起点')
        end = _number(shot['end'],'镜头终点')
        if not start<end<=span+0.05:
            raise ValueError('用料时间点超出原片')
        _text(shot,'source')
        if not internal:
            require_publish_rights(shot,'正式用料授权')
            if shot.get('ai_generated') is True:
                require_evidence(shot,('ai_evidence',),'AI 画面来源')
        materials.append(dict(shot,path=str(path)))
    if db.execute('SELECT 1 FROM production_renders WHERE output_path=? OR sha256=?',
                  (str(output),result['sha256'])).fetchone():
        raise ValueError('该成片已登记，请勿重复交付')
    rid = db.execute('''INSERT INTO production_renders
        (item_id,output_path,sha256,duration,materials,manifest_path) VALUES(?,?,?,?,?,?)''',
        (item_id,str(output),result['sha256'],duration,json.dumps(materials,ensure_ascii=False),str(manifest))).lastrowid
    tracks={k:plan[k] for k in ('voice_timeline','bgm') if k in plan}
    if tracks:
        db.execute('INSERT INTO production_audio_timeline VALUES(?,?)',(rid,json.dumps(tracks,ensure_ascii=False)))
    db.execute("UPDATE production_items SET status='awaiting_review' WHERE id=?",(item_id,))
    return {'id':rid,'render_id':rid,'item_id':item_id,'status':'awaiting_review'}


def previous_passes(db, batch_id, item_id):
    return [dict(r) for r in db.execute("""SELECT r.* FROM production_reviews v
        JOIN production_items i ON i.id=v.item_id JOIN production_renders r ON r.id=v.render_id
        WHERE i.batch_id=? AND i.id<>? AND v.decision='pass' ORDER BY v.id DESC""",(batch_id,item_id))]


def script_text(materials):
    lines=[]
    previous=None
    for shot in materials:
        if shot.get('narration_mode')=='timeline' and isinstance(shot.get('cues'),list):
            for cue in shot['cues']:
                if previous!=(cue['text'],cue['start']):
                    lines.append(cue['text'])
                previous=(cue['text'],cue['end'])
        else:
            lines.append(shot.get('copy',''))
            previous=None
    return re.sub(r'[\W_]+','', ''.join(lines)).casefold()


def review(db, payload):
    _write(db)
    item_id, render_id = payload.get('item_id'), payload.get('render_id')
    row = db.execute('''SELECT i.status,i.batch_id,r.id,r.output_path,r.sha256,r.duration,r.materials
        FROM production_items i JOIN production_renders r ON r.item_id=i.id
        WHERE i.id=? ORDER BY r.id DESC LIMIT 1''',(item_id,)).fetchone()
    if not row or row['id']!=render_id or row['status'] not in ('awaiting_review','hold'):
        raise ValueError('请选择待审的最新导出版本；需返工的成片请先重新制作')
    if digest(_output(row['output_path']))!=row['sha256']:
        raise ValueError('导出后文件已改变，请重新制作并复审')
    score, decision = payload.get('score'), payload.get('decision')
    if type(score) is not int or not 0<=score<=100 or decision not in ('pass','hold','rework'):
        raise ValueError('请填写 0–100 整数评分和审核结论')
    reviewer, notes = _text(payload,'reviewer'), _text(payload,'notes')
    checks = payload.get('checks')
    if not isinstance(checks,dict) or any(type(checks.get(k)) is not bool for k in CHECKS):
        raise ValueError('请逐项记录八项检查结果')
    issues = payload.get('issues')
    if not isinstance(issues,list) or (decision!='pass' and not issues):
        raise ValueError('未通过的成片需填写问题和时间点')
    for issue in issues:
        if not isinstance(issue,dict):
            raise ValueError('请填写具体问题')
        _text(issue,'problem')
        if not _number(issue.get('start'),'问题起点')<=_number(issue.get('end'),'问题终点')<=row['duration']:
            raise ValueError('问题发生时间超出成片')
    if decision=='pass':
        duration_class(row['duration'],duration_rule(db,item_id))
        script=script_text(json.loads(row['materials']))
        if script and any(script_text(json.loads(r['materials']))==script
                          for r in previous_passes(db,row['batch_id'],item_id)):
            raise ValueError('同批已通过版本使用了相同脚本，请调整内容后重剪')
    internal=batch_options(db,row['batch_id'])['scope']=='internal'
    required=[k for k in CHECKS if not internal or k!='rights']
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='production_context'").fetchone():
        import production_notes
        if production_notes.context(db,row['batch_id']).get('style'):
            if type(checks.get('style')) is not bool:
                raise ValueError('请对照本批冻结的风格模板记录检查结果')
            required.append('style')
    if decision=='pass' and (issues or not all(checks[k] for k in required)):
        raise ValueError('问题未处理或检查未通过，不能入库')
    rid = db.execute('''INSERT INTO production_reviews
        (item_id,render_id,score,decision,notes,issues,human_minutes,checks,reviewer)
        VALUES(?,?,?,?,?,?,?,?,?)''',(item_id,render_id,score,decision,notes,json.dumps(issues,ensure_ascii=False),
        _minutes(payload.get('human_minutes')),json.dumps(checks),reviewer)).lastrowid
    status = 'passed' if decision=='pass' else decision
    if status=='rework' and render_count(db,item_id)>=MAX_VERSIONS:
        status='hold'
        db.execute('INSERT OR REPLACE INTO production_item_errors VALUES(?,?)',
                   (item_id,'已完成初版和三轮返工，仍需修改，请人工处理'))
    else:
        db.execute('DELETE FROM production_item_errors WHERE item_id=?',(item_id,))
    db.execute('UPDATE production_items SET status=? WHERE id=?',(status,item_id))
    return {'id':rid,'item_id':item_id,'batch_id':row['batch_id'],'status':status}


def record_time(db, payload):
    review_id=payload.get('review_id')
    if type(review_id) is not int or review_id<=0:
        raise ValueError('复审编号无效')
    minutes=_number(payload.get('human_minutes'),'本版实记人工分钟')
    source=_text(payload,'source')
    if source.lower() in ('unknown','未知','无','无记录','估算','估计','待确认') or source.startswith(('估算','估计','大约','大概')):
        raise ValueError('请按实际用时记录补填，并注明记录出处')
    _write(db)
    row=db.execute("""SELECT r.item_id,i.batch_id,r.human_minutes,t.minutes FROM production_reviews r
        JOIN production_items i ON i.id=r.item_id LEFT JOIN production_time_receipts t ON t.review_id=r.id
        WHERE r.id=?""",(review_id,)).fetchone()
    if not row:
        raise ValueError('复审记录不存在')
    if row['human_minutes'] is not None or row['minutes'] is not None:
        raise ValueError('该版已有实际人工分钟，不能重复补录或覆盖')
    receipt=db.execute("""INSERT INTO production_time_receipts(review_id,minutes,source)
        VALUES(?,?,?) RETURNING recorded_at""",(review_id,minutes,source)).fetchone()
    return dict(id=review_id,review_id=review_id,item_id=row['item_id'],batch_id=row['batch_id'],
                human_minutes=minutes,time_source=source,time_recorded_at=receipt[0])


@lru_cache(maxsize=4096)
def delivery_digest(path, stat_key):
    return digest(path)


def delivery_issue(path, expected_sha, root):
    try:
        path = Path(path).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            return '成片文件缺失'
        st = path.stat()
        if delivery_digest(path,(st.st_dev,st.st_ino,st.st_ctime_ns,st.st_mtime_ns,st.st_size)) != expected_sha:
            return '成片文件指纹已改变'
    except OSError:
        return '成片文件无法读取'
    return None


def overview(db):
    batches = []
    for row in db.execute('SELECT * FROM production_batches ORDER BY stage'):
        batch = dict(row,items=[],passed=0,deliverable=0,internal_passed=0,internal_deliverable=0,**batch_options(db,row['id']))
        total = batch['setup_minutes']
        for record in db.execute('SELECT * FROM production_items WHERE batch_id=? ORDER BY number',(row['id'],)):
            item = dict(record,reviews=[],renders=[])
            for r in db.execute('''SELECT r.*,a.tracks FROM production_renders r LEFT JOIN production_audio_timeline a
                ON a.render_id=r.id WHERE r.item_id=? ORDER BY r.id''',(item['id'],)):
                item['renders'].append(dict(r,materials=json.loads(r['materials']),tracks=json.loads(r['tracks'] or '{}')))
            for r in db.execute('''SELECT r.*,t.source AS time_source,t.recorded_at AS time_recorded_at,
                    coalesce(r.human_minutes,t.minutes) AS recorded_minutes FROM production_reviews r
                    LEFT JOIN production_time_receipts t ON t.review_id=r.id WHERE r.item_id=? ORDER BY r.id''',(item['id'],)):
                entry=dict(r,checks=json.loads(r['checks']),issues=json.loads(r['issues']))
                minutes=entry.pop('recorded_minutes')
                entry['human_minutes']=minutes
                item['reviews'].append(entry)
                total = None if total is None or minutes is None else total+minutes
            problem = db.execute('SELECT reason FROM production_item_errors WHERE item_id=?',(item['id'],)).fetchone()
            item['reason'] = problem[0] if problem else None
            rule=duration_rule(db,item['id'])
            item['duration_rule']=dict(zip(('min_seconds','max_seconds','short_min'),rule))
            if item['status']=='passed' and item['renders']:
                out=item['renders'][-1]
                item['delivery_issue']=delivery_issue(out['output_path'],out['sha256'],OUTPUT)
                if batch['scope']=='internal':
                    batch['internal_passed']+=1
                    if not item['delivery_issue']:
                        batch['internal_deliverable']+=1
                elif not item['delivery_issue']:
                    batch['deliverable']+=1
                try:
                    item['duration_class']=duration_class(out['duration'],rule)
                except ValueError:
                    item['duration_class']='历史通过版'
            batch['items'].append(item)
            batch['passed'] += item['status']=='passed' and batch['scope']=='formal'
        batch.update(human_minutes=total,minutes_per_pass=total/batch['passed'] if total is not None and batch['passed'] else None)
        batches.append(batch)
    return {'batches':batches}
