"""Local rea-video reports; a completed run is keyed by engine revision and the full file hash."""
import json
from pathlib import Path
import re
import subprocess
import threading
from jacket_workflow import digest

REV = '3669923645e3953632e7406a57fb883e0ba8a6e0'
PROFILE = 'local-v1'
lock = threading.Lock()


def directory(data, fingerprint):
    return data/'rea-breakdowns'/REV/PROFILE/fingerprint


def breakdown(path, data):
    sha = digest(path)
    out = directory(data, sha)
    if (out/'complete.json').is_file():
        return json.loads((out/'complete.json').read_text()), out
    if not lock.acquire(blocking=False):
        raise ValueError('本机正在拆解另一条参考片，请完成后重试。')
    try:
        if not (out/'complete.json').is_file():
            python = data/'rea-env/bin/python'
            if not python.exists() or not (data/'rea-full/rea_video/pipeline.py').is_file():
                raise ValueError('请先按 README 安装 rea-video 完整离线拆解环境')
            out.mkdir(parents=True, exist_ok=True)
            with (out/'run.log').open('w') as log:
                proc = subprocess.run([str(python), str(Path(__file__).parent/'tools/rea_breakdown.py'), str(path), str(out)],
                                      stdout=log, stderr=log, timeout=1800)
            if proc.returncode:
                raise ValueError(f'拆解失败，日志：{out}/run.log')
            report = json.loads((out/'breakdown.json').read_text())
            if not report['shots'] or not (out/'report.md').is_file() or not (out/'storyboard.jpg').is_file():
                raise ValueError('未得到可查看的完整拆解')
            if digest(path) != sha:
                raise ValueError('分析中参考片发生变更，请重试')
            info = dict(sha=sha, shots=len(report['shots']), duration=report['source']['duration'], engine=REV, profile=PROFILE)
            tmp = out/'complete.tmp'
            tmp.write_text(json.dumps(info))
            tmp.replace(out/'complete.json')
    finally:
        lock.release()
    return json.loads((out/'complete.json').read_text()), out

def register(db, path, info, out):
    import knowledge
    note = knowledge.ref_note(db, path, info, out)
    db.execute('''INSERT INTO ref_cases VALUES(?,?,?,?,?) ON CONFLICT(sha) DO UPDATE SET path=excluded.path,
                  shots=excluded.shots,duration=excluded.duration,note=excluded.note''',
               (info['sha'],str(path),info['shots'],info['duration'],note))
    return dict(info,note=note)


def speech_lines(data, sha, code=None):
    cached = directory(data, sha)/'voice.json'
    if cached.is_file():
        transcript = json.loads(cached.read_text())
        if transcript.get('sha256') == sha:
            return transcript['lines']
    legacy = data/'wechat-reference-4'/f'{code}.voice.json'
    return json.loads(legacy.read_text()) if code and legacy.is_file() else []


def speech_examples(lines):
    """Candidate lines for the writer, not a transcript correction or a rights grant."""
    patterns = [('引起好奇', r'舍不得|幸好|后悔|没想到|买错|为什么|怎么选'),
                ('交易条件', r'成本价|清仓|优惠|便宜|福利|活动|直销'),
                ('使用场景', r'出门|下班|阳台|露营|客厅|后备厢'),
                ('动作或细节', r'收纳|折叠|展开|侧袋|口袋|支架|回弹')]
    found = []
    for role, pattern in patterns:
        matches = [s for s in lines if re.search(pattern, s['text'])]
        for s in matches[:2]:
            found.append(dict(role=role,start=s['start'],end=s['end'],text=s['text']))
    return sorted(found,key=lambda x:x['start'])


def detail(data, row):
    out = directory(data,row['sha'])
    report = json.loads((out/'breakdown.json').read_text())
    # Only use the existing, identified four source packages for transcript and editorial cut corroboration.
    source = Path(row['path'])
    manifest = json.loads((Path(__file__).parent/'config/chair-references.json').read_text())
    code = manifest.get(row['sha'])
    base = data/'wechat-reference-4'
    def side(suffix, default):
        file = base/f'{code}.{suffix}.json'
        return json.loads(file.read_text()) if code and file.is_file() else default
    voice,ocr,accepted = speech_lines(data,row['sha'],code),side('ocr',[]),side('cuts',{})
    shots=[]
    for s in report['shots']:
        framing=s['aspects'].get('framing',{}).get('result') or {}
        camera=s['aspects'].get('camera',{}).get('result') or {}
        start,end=s['start'],s['end']
        shots.append(dict(n=s['index'],start=start,end=end,transition=s['transition_in'],
                          framing=' · '.join(str(v) for v in (framing.get('shot_size'),framing.get('position')) if v),
                          camera=camera.get('support_zh'),guess=s['base'].get('label_zh'),
                          speech=' / '.join(t['text'] for t in voice if t['start']<end and t['end']>start),
                          text=' / '.join(dict.fromkeys(l['text'] for t in ocr if start<=t['time']<end for l in t['lines'] if l['h']>.028))))
    return dict(id=row['sha'],file=source.name,shots=shots,duration=report['source']['duration'],
                selected=len(accepted['shots']) if 'shots' in accepted else None,
                has_speech=bool(voice),speech_examples=speech_examples(voice),has_text=bool(ocr),note=row['note'])
