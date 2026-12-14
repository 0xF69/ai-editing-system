"""Offline sample workflow using verified product footage and measured reference cuts."""
import hashlib
import json
import os
from tempfile import NamedTemporaryFile
import subprocess
from pathlib import Path

from sample_render import render


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def reference_pacing(path, data):
    engine = 'rea-3669923645e3-confirm-jump-v1'
    fingerprint = digest(path)
    folder = data/'reference-analysis'/engine
    folder.mkdir(parents=True, exist_ok=True)
    cached = folder/(fingerprint + '.json')
    if cached.exists():
        return json.loads(cached.read_text())
    python = data/'rea-env/bin/python'
    if not python.is_file():
        raise ValueError('本地逐镜分析环境缺失，请按 README 配置 rea-env。')
    tool = Path(__file__).parent/'tools/reference_shots.py'
    result = subprocess.run([str(python),str(tool),str(path)],capture_output=True,text=True,timeout=600)
    if result.returncode:
        raise ValueError('参考片逐镜分析失败，请检查视频是否完整并可解码。')
    report = dict(engine=engine, sha256=fingerprint, **json.loads(result.stdout))
    with NamedTemporaryFile(dir=folder,mode='w',delete=False) as tmp:
        json.dump(report,tmp,ensure_ascii=False)
    os.replace(tmp.name,cached)
    return report


def make_sample(task_id, batch_id, title, reference, data, connect, target_item="", target_color=""):
    root = data / 'shell-motion'
    try:
        if '冲锋衣' not in title:
            raise ValueError('当前本地样片支持冲锋衣主题，请补充该主题的镜头标注。')
        catalog = json.loads((root / 'verified.json').read_text())
        with connect() as db:
            rows = db.execute("SELECT id,path FROM assets WHERE batch_id=? AND status='ready'", (batch_id,)).fetchall()
        assets = {row['id']:Path(row['path']) for row in rows if Path(row['path']).is_file()}
        from product_source import assess_batch
        rows = assess_batch(assets, target_item, target_color)
        report = {'target_item':target_item, 'target_color':target_color,'assets':rows,
                  'action_status':'尚未选段'}
        report_path = data/'samples'/f'product-{task_id}.json'
        report_path.parent.mkdir(exist_ok=True)
        report_path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
        matches = [row for row in rows if row['product_status']=='source_match']
        if target_item:
            assets = {row['asset']:assets[row['asset']] for row in matches}
            if not assets:
                raise ValueError('尚无来源记录与目标商品规格一致的视频。请查看商品核对记录，核对未确认的素材。')
        from visual_selection import select, check_actions
        from render_review import render_checked
        analysis = reference_pacing(reference, data)
        pacing = analysis['shots']
        try:
            shots = select(assets, root, catalog, pacing)
        except ValueError as error:
            report['action_status'] = str(error)
            report_path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
            prefix = f'有 {len(matches)} 条素材的来源记录符合商品规格。' if target_item else '商品身份未单独确认。'
            raise ValueError(prefix + str(error)) from error
        report['action_status'] = '已匹配制作镜头'
        report_path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
        soundtrack = root/'pulse.wav'
        # Asset zero is reserved for the local instrumental track.
        assets[0] = soundtrack
        plan = dict(reference=str(reference), reference_engine=analysis['engine'], reference_sha256=analysis['sha256'], shots=shots, audio_asset=0, audio_start=0)
        excluded=[]
        def reselect(current,issues):
            roles={issue['role'] for issue in issues}
            excluded.extend((s['asset'],s['in'],s['out']) for s in current['shots'] if s['role'] in roles)
            replacement = select({k:v for k,v in assets.items() if k},root,catalog,pacing,excluded)
            missing = roles - {s['role'] for s in replacement}
            if missing:
                raise ValueError('无法补全动作，请提供完整片段：'+'、'.join(sorted(missing)))
            return replacement

        output = render_checked(render, assets, plan, data/'samples', task_id, soundtrack,
                                lambda out,p: check_actions(out,p,root,catalog),reselect)
        output.with_suffix('.json').write_text(json.dumps(plan, ensure_ascii=False, indent=2))
        status, reason = 'sample', f'已按参考节奏编排 {len(plan["shots"])} 个镜头，已逐帧核对源片并校验无独白音轨，商品内容待复核。'
    except Exception as error:
        output = None
        status, reason = 'pending', str(error)[:500]
    with connect() as db:
        db.execute('UPDATE tasks SET status=?,reason=? WHERE id=?',(status,reason,task_id))
        if output:
            db.execute('INSERT INTO sample_outputs(task_id,filename) VALUES(?,?)',(task_id,output.name))
        import knowledge
        knowledge.record(db,task_id,data)
    knowledge.flush(connect)
