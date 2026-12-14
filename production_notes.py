"""Freeze the editorial sources used for a production batch and queue its review notes."""
import hashlib
import json
from pathlib import Path
import re

import knowledge
import reference_library


SCHEMA = '''CREATE TABLE IF NOT EXISTS production_context (
    batch_id INTEGER PRIMARY KEY, snapshot TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS production_context_addendum (
    batch_id INTEGER PRIMARY KEY, snapshot TEXT NOT NULL)'''
CHAIR_METHOD = '制作模板/椅模04 话术与镜头证据'
DEFAULT_STYLE = '制作模板/视频号商场大促风｜跨商品通用'


def _speech(data, refs):
    codes = json.loads((Path(__file__).parent/'config/chair-references.json').read_text())
    entries = []
    for ref in refs:
        sha = ref['sha']
        lines = reference_library.speech_lines(data, sha, codes.get(sha))
        reviewed = None
        code = codes.get(sha)
        if code:
            note = f'案例/月亮椅参考{code} 逐句校对'
            if (knowledge.VAULT/(note+'.md')).is_file():
                reviewed = knowledge.read(note, '案例')
                try:
                    lines = json.loads(reviewed['body'].split('```json', 1)[1].split('```', 1)[0])
                    if not isinstance(lines,list) or not all(isinstance(l,dict) and
                            isinstance(l.get('text'),str) and isinstance(l.get('visual'),str) and
                            isinstance(l.get('start'),(int,float)) and isinstance(l.get('end'),(int,float)) and
                            0 <= l['start'] < l['end'] for l in lines):
                        raise ValueError('校对行缺少台词、画面或有效时段')
                except (IndexError, ValueError) as error:
                    raise ValueError(f'请检查 {note} 中的逐句校对 JSON') from error
        if not lines:
            continue
        report = reference_library.directory(data, sha)/'breakdown.json'
        shots = json.loads(report.read_text())['shots'] if report.is_file() else []
        cuts = [dict(n=s['index'], start=s['start'], end=s['end'],
                     framing=(s.get('aspects', {}).get('framing', {}).get('result') or {}).get('shot_size'))
                for s in shots]
        sentences = [dict(line, n=i,
                          shots=[c['n'] for c in cuts if c['start'] < line['end'] and c['end'] > line['start']])
                     for i, line in enumerate(lines, 1)]
        entries.append(dict(reference_sha=sha, file=Path(ref['path']).name, lines=sentences, shots=cuts,
                            transcript_source=reviewed['id'] if reviewed else '自动转写',
                            revision=reviewed['hash'] if reviewed else None))
    return entries


def freeze(db, batch_id, data, *, chair, payload):
    if db.execute('SELECT 1 FROM production_context WHERE batch_id=?', (batch_id,)).fetchone():
        return
    refs = payload.get('reference_hashes', [])
    templates = payload.get('template_ids', [])
    if chair:
        refs = list(json.loads((Path(__file__).parent/'config/chair-references.json').read_text()))
        templates = ['制作模板/椅模01 辨款与证据', '制作模板/椅模02 场景疑问与动作回答', CHAIR_METHOD,
                     '制作模板/椅模05 逐句核话与画面']
    if not isinstance(refs, list) or not isinstance(templates, list):
        raise ValueError('参考片和模板请用列表提交')
    sources = []
    for sha in refs:
        ref = db.execute('SELECT * FROM ref_cases WHERE sha=?', (sha,)).fetchone()
        if not ref:
            raise ValueError(f'请先拆解批次指定的参考片 {sha[:12]}')
        path = reference_library.directory(data, sha)/'report.md'
        if not path.is_file():
            raise ValueError('已登记的逐镜报告缺失，请重新拆解')
        sources.append(dict(sha=sha, path=ref['path'], shots=ref['shots'], engine=reference_library.REV,
                            profile=reference_library.PROFILE, report=str(path),
                            report_sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    style_id=payload.get('style_id',DEFAULT_STYLE)
    style_note=knowledge.read(style_id,'制作模板')
    voice=re.search(r'^voice_mode:\s*(recorded|auto|none)\s*$',style_note['body'],re.M)
    style=dict(note=style_id,sha=style_note['hash'],voice_mode=voice[1] if voice else 'auto')
    if re.search(r'^opening_title: required$',style_note['body'],re.M):
        style['opening_title']='required'
    gap=re.search(r'^short_dialogue_gap_seconds:[ \t]*(.*)$',style_note['body'],re.M)
    if gap and style['voice_mode']=='recorded':
        if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?',gap[1].strip()) or not 0<float(gap[1])<=30:
            raise ValueError('短片对白最长空档请填大于 0 且不超过 30 的秒数')
        style['short_dialogue_gap_seconds']=float(gap[1])
    if style['voice_mode']=='recorded' and re.search(r'^short_action_sync: required$',style_note['body'],re.M):
        style['short_action_sync']='required'
    if style.get('short_action_sync')=='required' and re.search(r'^source_cut_check: required$',style_note['body'],re.M):
        style['source_cut_check']='required'
    from production import batch_options
    if style['voice_mode']=='recorded' and batch_options(db,batch_id)['narration_mode']=='none':
        raise ValueError('所选风格要求现有真人原声，请调整独白方式，或明确选择其他风格模板')
    notes = []
    for note in dict.fromkeys([style_id,*templates]):
        revision = knowledge.read(note, '制作模板')
        db.execute('INSERT OR IGNORE INTO note_versions VALUES(?,?)', (revision['hash'], revision['body']))
        notes.append(dict(note=note, sha=revision['hash']))
    snapshot = dict(style=style,references=sources, templates=notes,speech_examples=_speech(data,sources))
    db.execute('INSERT INTO production_context VALUES(?,?)',
               (batch_id, json.dumps(snapshot, ensure_ascii=False)))


def context(db, batch_id):
    row = db.execute('SELECT snapshot FROM production_context WHERE batch_id=?', (batch_id,)).fetchone()
    if not row:
        return {}
    snapshot = json.loads(row[0])
    extra = db.execute('SELECT snapshot FROM production_context_addendum WHERE batch_id=?',(batch_id,)).fetchone()
    if extra:
        for key, values in json.loads(extra[0]).items():
            snapshot.setdefault(key,[]).extend(values)
    return snapshot


def style(db, batch_id):
    selected=context(db,batch_id).get('style')
    if not selected:
        return None
    row=db.execute('SELECT body FROM note_versions WHERE hash=?',(selected['sha'],)).fetchone()
    if not row:
        raise ValueError('本批冻结的风格正文缺失，请恢复对应知识库版本')
    return dict(selected,body=row[0])


def supplement_chair(db, batch_id, data):
    """Append the new brief to the existing, still unproduced chair lot. Keep the original snapshot."""
    db.execute('BEGIN IMMEDIATE')
    snapshot = context(db,batch_id)
    if not snapshot or any(t['note']==CHAIR_METHOD for t in snapshot['templates']):
        return
    if not db.execute('SELECT 1 FROM production_batches WHERE stage=1 AND id=?',(batch_id,)).fetchone() or db.execute(
            'SELECT 1 FROM production_renders r JOIN production_items i ON i.id=r.item_id WHERE i.batch_id=? LIMIT 1',
            (batch_id,)).fetchone():
        raise ValueError('只可为尚未导出的首批任务补充本次制作要求')
    n = knowledge.read(CHAIR_METHOD,'制作模板')
    db.execute('INSERT OR IGNORE INTO note_versions VALUES(?,?)',(n['hash'],n['body']))
    extra = dict(templates=[dict(note=CHAIR_METHOD,sha=n['hash'])],speech_examples=_speech(data,snapshot['references']))
    db.execute('INSERT INTO production_context_addendum VALUES(?,?)',(batch_id,json.dumps(extra,ensure_ascii=False)))


def record_review(db, batch_id, item_id, revision):
    raw = json.dumps(revision, ensure_ascii=False, sort_keys=True, indent=2)
    fingerprint = hashlib.sha256(raw.encode()).hexdigest()
    note = f'版本/视频号批次 {batch_id} 片 {item_id} 复审 {fingerprint[:12]}'
    sources = context(db, batch_id)
    links = [f'[[模板快照/修订 {n["sha"]}]]' for n in sources.get('templates', [])]
    body = [f'# 视频号批次 {batch_id} · 第 {item_id} 项复审', *links, '按当次提交保存。', f'```json\n{raw}\n```']
    # Legacy task IDs are positive. Negative IDs keep production events apart in the shared outbox.
    db.execute('INSERT OR IGNORE INTO knowledge_events(task_id,fingerprint,note,content) VALUES(?,?,?,?)',
               (-item_id, fingerprint, note, '\n\n'.join(body)+'\n'))
