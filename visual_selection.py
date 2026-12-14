"""Find candidate intervals by matching local Vision embeddings against verified examples."""
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory


def features(path, cache):
    cache.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).parent / 'tools/frame_features.swift'
    version = hashlib.sha256(source.read_bytes()).hexdigest()[:12]
    binary = cache / ('vision-' + version)
    stat = path.stat()
    key = hashlib.sha256(f'{path}:{stat.st_size}:{stat.st_mtime_ns}:{version}'.encode()).hexdigest()
    saved = cache / (key + '.json')
    if not saved.exists():
        if not binary.exists():
            with NamedTemporaryFile(dir=cache, delete=False) as f:
                tmp = f.name
            try:
                subprocess.run(['swiftc','-O',str(source),'-o',tmp],check=True,timeout=180)
                os.replace(tmp,binary)
            finally:
                Path(tmp).unlink(missing_ok=True)
        with NamedTemporaryFile(dir=cache, delete=False) as f:
            tmp = Path(f.name)
            try:
                first = subprocess.run([str(binary),str(path)], stdout=f,stderr=subprocess.PIPE,timeout=600)
                if first.returncode:
                    with TemporaryDirectory() as work:
                        proxy = Path(work)/'proxy.mp4'
                        subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(path),'-an',
                                        '-vf','fps=8,scale=448:448:force_original_aspect_ratio=decrease:force_divisible_by=2',
                                        '-c:v','libx264','-g','1','-pix_fmt','yuv420p',str(proxy)],check=True,timeout=600)
                        f.seek(0)
                        f.truncate()
                        subprocess.run([str(binary),str(proxy)],stdout=f,check=True,timeout=600)
                f.flush()
                os.replace(tmp,saved)
            finally:
                tmp.unlink(missing_ok=True)
    return json.loads(saved.read_text())


# These examples have visually distinct initial and final poses.
COMPLETE_ACTIONS = {'抬手戴帽', '拉绳', '袖口'}


def shows_action_ends(vectors, reference):
    if len(vectors) < 3 or len(reference) < 3:
        return False
    phases = []
    for vector in vectors:
        distances = [math.dist(vector, known) for known in reference]
        index = distances.index(min(distances))
        phases.append(index / (len(reference)-1) if distances[index] <= .52 else None)
    # Four observations per second. Require the two poses in chronological order.
    return any(phase is not None and phase <= .35 and
               any(end is not None and end >= .65 for end in phases[i+2:])
               for i, phase in enumerate(phases))


def find_matches(assets, root, catalog, excluded=()):
    cache = root.parent/'vision-cache'
    gallery = features(root/'batch/jacket.mp4',cache)
    segments = json.loads((root/'reverse/jacket.json').read_text())
    examples = []
    for index, role in catalog['action_order']:
        seg = segments[index-1]
        examples.extend((role,f['vector']) for f in gallery if seg['start']+.1 < f['time'] < seg['end']-.1)
    by_role = {role:[v for label,v in examples if label == role] for _,role in catalog['action_order']}
    choices = {}
    unreadable = []
    for asset,path in assets.items():
        run = []
        def finish():
            # Bridge moderate frame-to-frame variation only within an anchored, stable region.
            if len(run)<4 or sum(sample[2]<=.46 for sample in run)<2:
                return
            role=run[0][0]
            if role in COMPLETE_ACTIONS and not shows_action_ends([v[3] for v in run],by_role[role]):
                return
            score=sum(v[2] for v in run)/len(run)
            candidate=(score,asset,run[0][1],run[-1][1],run[0][4])
            if any(asset==a and run[0][1]<stop and run[-1][1]>start for a,start,stop in excluded):
                return
            if role not in choices or score<choices[role][0]:
                choices[role]=candidate
        try:
            frames = features(path,cache)
        except subprocess.SubprocessError:
            unreadable.append(path.name)
            continue
        for frame in frames:
            views = [(0.5,frame['vector'],0.)]
            views.extend((r['center'],r['vector'],.04) for r in frame['regions'])
            matches = []
            for center,vector,penalty in views:
                distance,role = min((math.dist(vector,v),label) for label,v in examples)
                matches.append((distance+penalty,role,center,vector))
            distance,role,center,vector = min(matches,key=lambda m:m[0])
            if run and (run[-1][0]!=role or run[-1][4]!=center or distance>.52):
                finish()
                run=[]
            if distance<=.52:
                run.append((role,frame['time'],distance,vector,center))
        finish()
    return choices, unreadable


def select(assets, root, catalog, pacing, excluded=()):
    choices, unreadable = find_matches(assets, root, catalog, excluded)
    if len(choices)<3:
        warning = (' 无法解码：'+ '、'.join(unreadable)) if unreadable else ''
        raise ValueError(f'仅找到 {len(choices)} 类足够相似的连续动作。现有动作样例不足以编排本片；请复看片段或补充该商品的动作样例。'+warning)
    shots=[]
    for _,role in catalog['action_order']:
        if role not in choices:
            continue
        score,asset,start,end,center=choices[role]
        position = len(shots)/(len(choices)-1)
        ref = pacing[round(position*(len(pacing)-1))]
        duration = end-start if role in COMPLETE_ACTIONS else min(end-start, max(.5,ref['duration']))
        frames = max(1, math.floor(duration*30 + 1e-6))
        shots.append({'asset':asset,'frames':frames,'crop_x':center,'in':start,'out':start+frames/30,'role':role,'distance':round(score,3),
                      'reference_shot':ref['index'],'reference_start':ref['start'],
                      'reference_end':ref['end'],'reference_transition':ref['transition_in']})
    return shots


def check_actions(output, plan, root, catalog):
    """Compare the actual vertical edit to a separately cropped, labelled reference."""
    cache = root.parent/'vision-cache'
    proxy = cache / ('portrait-' + catalog['jacket_sha256'] + '.mp4')
    if not proxy.exists():
        with TemporaryDirectory(dir=cache) as work:
            path = Path(work)/'portrait.mp4'
            subprocess.run(['ffmpeg','-v','error','-i',str(root/'batch/jacket.mp4'),'-an',
                            '-vf','scale=360:640:force_original_aspect_ratio=increase,crop=360:640,setsar=1',
                            '-c:v','libx264',str(path)],check=True)
            os.replace(path,proxy)
    segments = json.loads((root/'reverse/jacket.json').read_text())
    gallery = features(proxy,cache)
    references={}
    for index, role in catalog['action_order']:
        seg=segments[index-1]
        references[role]=[f['vector'] for f in gallery if seg['start']+.1<f['time']<seg['end']-.1]
    observed=features(output,cache)
    issues=[]
    offset=0.
    for shot in plan['shots']:
        end=offset+shot['out']-shot['in']
        values=[f['vector'] for f in observed if offset+.1<f['time']<end-.1]
        role=shot['role']
        votes=[]
        for v in values:
            closest,label=min((min(math.dist(v,g) for g in bank),label) for label,bank in references.items())
            votes.append(label==role and closest<.52)
        if not votes or sum(votes)/len(votes)<.6:
            issues.append(dict(start=round(offset,3),end=round(end,3),role=role,
                               kind='action',fix='画面与动作样例不够匹配，需要重新选段。'))
        elif role in COMPLETE_ACTIONS and not shows_action_ends(values,references[role]):
            issues.append(dict(start=round(offset,3),end=round(end,3),role=role,kind='action',
                               fix='未确认动作从起势到收势，重选含完整动作的连续片段。'))
        offset=end
    return issues
