"""Build changes against the most recently reviewed timeline and keep all other edits in place."""
from copy import deepcopy
import json
from pathlib import Path
import re

from production_render import FPS, frame_ranges, dialogue_lines, registered_voice_excerpt


def affected(shots, issues):
    editable=set()
    for problem in issues:
        a,b=problem['start'],problem['end']
        named={int(s) for s in re.findall(r'(?<![A-Za-z0-9])S0*(\d+)(?![0-9])',problem['problem'],re.I)}
        hits={}
        for n,s in enumerate(shots,1):
            left,right=s['timeline_start'],s['timeline_end']
            if a==b:
                if left<=a<right or (n==len(shots) and abs(a-right)<1/FPS):
                    hits[n]=0
            elif min(right,b)-max(left,a)>1e-7:
                hits[n]=min(right,b)-max(left,a)
        # Issue intervals from a contact sheet can straddle a named cut by a few frames.
        if named & hits.keys():
            hits={n:span for n,span in hits.items() if n in named or span>.25+1e-7}
        editable.update(hits)
    if not editable:
        raise ValueError('返工意见没有对应到上次导出的画面时段')
    return sorted(editable)


def previous(db,item_id):
    row=db.execute('''SELECT r.id,r.manifest_path,r.sha256,v.decision,v.issues FROM production_renders r
        LEFT JOIN production_reviews v ON v.render_id=r.id AND v.item_id=r.item_id
        WHERE r.item_id=? ORDER BY r.id DESC,v.id DESC LIMIT 1''',(item_id,)).fetchone()
    if not row or row['decision']!='rework':
        return None
    manifest=json.loads(Path(row['manifest_path']).read_text())
    trace=Path(manifest['script_trace'])
    prior=json.loads(trace.read_text())
    issues=json.loads(row['issues'])
    editable=affected(manifest['shots'],issues)
    caption_only=[]
    files=['internal-caption-review.json']
    if manifest.get('scope')=='internal':
        files.insert(0,'internal-av-supplement.json')
    receipts=[]
    for name in files:
        extra=Path(row['manifest_path']).with_name(name)
        if not extra.is_file():
            continue
        receipt=json.loads(extra.read_text())
        if receipt.get('export_sha256')!=row['sha256']:
            raise ValueError('补充复审对应的成片指纹不一致')
        extra_issues=receipt.get('issues',[])
        if not isinstance(extra_issues,list):
            raise ValueError('补充复审需要逐项列出问题')
        for issue in extra_issues:
            if not (isinstance(issue,dict) and isinstance(issue.get('problem'),str) and issue['problem'].strip() and
                    all(type(issue.get(k)) in (int,float) for k in ('start','end')) and
                    0<=issue['start']<issue['end']<=manifest['duration']+.001):
                raise ValueError('补充复审缺少本成片内的有效时段')
            if issue not in issues:
                issues.append(issue)
        if extra_issues:
            touched=set(affected(manifest['shots'],extra_issues))
            if name=='internal-caption-review.json':
                caption_only=sorted(touched-set(editable))
            else:
                editable=sorted(set(editable)|touched)
        receipts.append(str(extra))
    supplemental=receipts[0] if len(receipts)==1 else receipts or None
    return dict(render_id=row['id'],manifest=manifest,outline=prior['outline'],issues=issues,
                editable=editable,caption_only=caption_only,supplemental_review=supplemental)


def instructions(prior,clips,choices):
    old=prior['manifest']
    outline=deepcopy(prior['outline'])
    if len(outline['shots'])!=len(old['shots']):
        raise ValueError('上版选镜计划与导出镜数不符')
    # When a supplier appends/reorders footage, bind unchanged cuts by actual source and time.
    for n,(cut,shot) in enumerate(zip(outline['shots'],old['shots']),1):
        valid=[i for i,c in enumerate(clips) if c['asset_id']==shot['asset_id'] and c['sha256']==shot['sha256']
               and c['start']<=shot['start'] and shot['end']<=c['end']]
        if not valid:
            if n not in prior['editable']:
                raise ValueError(f'上版保留的第 {n} 镜在新清单中缺失，需恢复对应原片区间')
        else:
            cut.pop('index',None)
            cut.update(inventory_index=shot['inventory_index'] if shot['inventory_index'] in valid else valid[0],
                       start=shot['start'],end=shot['end'])
        for kind in ('narration','music','copy'):
            key=kind+'_index'
            if key in cut:
                source=shot['copy_source' if kind=='copy' else kind]
                cut[key]=source_index(source,choices[kind],kind)
    for key,kind in [('voice_timeline','narration'),('bgm','music')]:
        if key in outline:
            entries=outline[key] if key=='voice_timeline' else [outline[key]]
            tracks=old[key] if key=='voice_timeline' else [old[key]]
            for entry,track in zip(entries,tracks,strict=True):
                if 'source_index' in entry:
                    entry['source_index']=source_index(track,choices[kind],kind)
    return dict(render_id=prior['render_id'],editable=prior['editable'],issues=prior['issues'],
                shot_bound_dialogue=shot_bound_dialogue(old),
                supplemental_review=prior.get('supplemental_review'),caption_only=prior.get('caption_only',[]),
                slots=[dict(number=i,start=s['timeline_start'],end=s['timeline_end']) for i,s in enumerate(old['shots'],1)],
                voice_cues=[dict(start=round(a,5),end=round(b,5),text=cue['text']) for a,b,_,cue in dialogue_lines(old)],
                previous_outline=outline)


def source_index(track,choices,kind):
    for i,c in enumerate(choices):
        if kind=='copy':
            if c.get('text')==track.get('text') and c.get('source')==track.get('source'):
                return i
        elif c['sha256']==track['sha256'] and c['start']<=track['start']<track['end']<=c['end']:
            if kind!='narration':
                return i
            exact=registered_voice_excerpt(c,track.get('cues')) or c
            if (exact['start'],exact['end'],exact['transcript'])==(track['start'],track['end'],track['transcript']):
                return i
    raise ValueError('上版的声音或文案来源在新清单中缺失，请补齐已登记来源')


def apply(repair,patch):
    if not isinstance(patch,dict):
        raise ValueError('返工需返回镜头替换表')
    changes=patch.get('replacements')
    if isinstance(changes,dict) and repair.get('stage') in ('preflight','repair_preflight'):
        # Disregard surplus proposals. Unflagged slots always come from the checked draft.
        changes={key:value for key,value in changes.items() if key in {str(i) for i in repair['editable']}}
    if not isinstance(changes,dict) or set(changes)!={str(i) for i in repair['editable']}:
        raise ValueError(f"返工 replacements 只含需修改的镜号 {repair['editable']}，每个镜号对应一个镜头列表")
    if any(not isinstance(rows,list) or not all(isinstance(s,dict) for s in rows) for rows in changes.values()):
        raise ValueError('每个替换镜号必须给镜头列表，删除用空列表')
    old=repair['previous_outline']
    outline=dict(old,shots=[])
    retained={}
    for n,cut in enumerate(old['shots'],1):
        if str(n) in changes:
            outline['shots'].extend(changes[str(n)])
        else:
            retained[n]=len(outline['shots'])+1
            outline['shots'].append(cut)
    if 'voice_timeline' in patch:
        outline['voice_timeline']=patch['voice_timeline']
    if not outline['shots']:
        raise ValueError('返工后没有可导出的镜头')
    return outline,retained


def preflight_scope(base,saved,retry,clips):
    """Only failing shots of the unexported draft may change, under the original review's permissions."""
    if saved.get('preflight_parent') or saved.get('preflight_correction_used'):
        raise ValueError('这份返工草案已用过一次预检校正，请按最后失败原因补料或处理')
    if (saved.get('outline')!=retry['invalid_outline'] or not saved.get('patch') or
            any(saved['brief'].get('repair',{}).get(k)!=base.get(k) for k in
                ('render_id','editable','caption_only','issues','supplemental_review'))):
        raise ValueError('预检草案与当前已审成片或返工权限不一致')
    _,protected=apply(base,saved['patch'])
    shots=saved['outline']['shots']
    failed=sorted(set(retry['failed_shots']))
    if not failed or any(type(n) is not int or not 1<=n<=len(shots) for n in failed):
        raise ValueError('预检报错镜号不在这份返工草案内')
    if set(failed)&set(protected.values()):
        raise ValueError('预检报错命中了上一版已锁定的画面，请核对原复审范围后处理')
    slots=[]
    clock=0
    for i,s in enumerate(shots,1):
        clip=clips[s.get('inventory_index',s.get('index'))]
        start,end=s.get('start',clip['start']),s.get('end',clip['end'])
        begin=round(clock*FPS)/FPS
        clock+=end-start
        slots.append(dict(number=i,start=begin,end=round(clock*FPS)/FPS,source_start=start,source_end=end))
    return dict(stage='repair_preflight',render_id=base['render_id'],editable=failed,issues=retry['validation_error'],
                slots=slots,previous_outline=saved['outline'],locked_from_render=protected,
                prior_onsets=base.get('prior_onsets',[]))


def correct_draft(base,saved,scope,patch):
    """Fold the draft-indexed correction into a patch still numbered against the reviewed export."""
    _,kept=apply(scope,patch)
    original=saved['patch']['replacements']
    changes={}
    cursor=0
    for n in range(1,len(base['previous_outline']['shots'])+1):
        key=str(n)
        if key not in original:
            cursor+=1
            continue
        group=[]
        for _ in original[key]:
            cursor+=1
            if cursor in scope['editable']:
                group.extend(patch['replacements'][str(cursor)])
            else:
                group.append(saved['outline']['shots'][cursor-1])
        changes[key]=group
    if cursor!=len(scope['slots']):
        raise ValueError('返工草案镜号与上次替换表不一致')
    # The parent patch owns the previously checked voice, even if the model proposes extra edits.
    return dict(saved['patch'],replacements=deepcopy(changes)),kept


def keep_draft_timing(scope,shots,kept,clips):
    old=[dict(start=s['source_start'],end=s['source_end'],timeline_start=s['start'],timeline_end=s['end']) for s in scope['slots']]
    fixes=align_locked_frames(dict(manifest=dict(shots=old)),shots,kept,clips)
    elapsed=0
    times=[]
    for s in shots:
        first=round(elapsed*FPS)
        elapsed+=s['end']-s['start']
        times.append((first,round(elapsed*FPS)))
    for before,after in kept.items():
        slot=scope['slots'][before-1]
        if times[after-1]!=(round(slot['start']*FPS),round(slot['end']*FPS)):
            raise ValueError(f'草案原第 {before} 镜已通过原片预检，须保留在 {slot["start"]:.2f}–{slot["end"]:.2f} 秒')
    return fixes


def shot_bound_dialogue(plan):
    return (plan.get('duration',0)>30 and not plan.get('voice_timeline')
            and any(s.get('narration') for s in plan['shots']))


def sound_in(plan,start,end):
    return [(round(a-start,5),round(b-start,5),t.get('sha256'),t.get('start'),t.get('end'),t.get('volume',1),
             t.get('fade_in',0),t.get('fade_out',0),c['text'])
            for a,b,t,c in dialogue_lines(plan) if a<end-1e-7 and b>start+1e-7]


def align_locked_frames(prior,shots,retained,clips):
    """Absorb a sub-frame rounding difference in editable footage before a protected cut."""
    previous=prior['manifest']['shots']
    old_clock=[0.0]
    for shot in previous:
        old_clock.append(old_clock[-1]+shot['end']-shot['start'])
    locked={new-1:old-1 for old,new in retained.items()}
    changes=[]
    for i,old in sorted(locked.items()):
        if not i or i-1 in locked:
            continue
        now=sum(s['end']-s['start'] for s in shots[:i])
        delta=old_clock[old]-now
        if not 1e-7<abs(delta)<=1/FPS+1e-7:
            continue
        j=i
        clock=now
        while j in locked:
            end=clock+shots[j]['end']-shots[j]['start']
            ref=previous[locked[j]]
            if (round(clock*FPS),round(end*FPS))!=(round(ref['timeline_start']*FPS),round(ref['timeline_end']*FPS)):
                break
            clock=end
            j+=1
        else:
            continue
        for n in range(i-1,-1,-1):
            if n in locked:
                break
            s=shots[n]
            end=round(s['end']+delta,8)
            minimum=max([1/FPS,(s.get('action_title') or {}).get('end',0)]+[c['end'] for c in s.get('subtitle_cues',[])])
            if end-s['start']<minimum-1e-7 or end>clips[s['inventory_index']]['end']+1e-7:
                continue
            if any(k!=n and t['sha256']==s['sha256'] and max(t['start'],s['start'])<min(t['end'],end)-1e-7
                   for k,t in enumerate(shots)):
                continue
            changes.append(dict(shot=n+1,old_end=s['end'],end=end))
            s['end']=end
            break
    return changes


def verify(prior,plan,retained):
    old=prior['manifest']
    ripple=shot_bound_dialogue(old) and not plan.get('voice_timeline')
    times=frame_ranges(plan['shots'])
    for before,after in retained.items():
        s,t=old['shots'][before-1],plan['shots'][after-1]
        a,b=s['timeline_start'],s['timeline_end']
        begin,finish=times[after-1]
        if (begin,finish)!=(round(a*FPS),round(b*FPS)) and not (
                ripple and finish-begin==round(b*FPS)-round(a*FPS)):
            raise ValueError(f'原第 {before} 镜应保持在 {a:.2f}–{b:.2f} 秒，请调节之前的替换镜长')
        fields=('asset_id','sha256','start','end','framing','copy','subtitle_position','action_title','narration','music','subtitle_cues')
        if any(s.get(key)!=t.get(key) for key in fields) or sound_in(old,a,b)!=sound_in(plan,begin/FPS,finish/FPS):
            raise ValueError(f'原第 {before} 镜的画面、字幕或对白改变，请保留该镜的入点、原声及设置')
    subtitle_only={n:new for n,new in retained.items() if n in prior.get('caption_only',[])}
    return dict(base_render_id=prior['render_id'],editable=prior['editable'],subtitle_only=subtitle_only,
                kept={n:new for n,new in retained.items() if n not in subtitle_only})
