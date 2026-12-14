"""Check the visible action at each spoken line before encoding a short recorded cut."""
import bisect
import hashlib
import json
import math
import subprocess
import re
from functools import lru_cache
from heapq import nlargest
from pathlib import Path
from tempfile import TemporaryDirectory

import deepseek_api
from production import ServiceUnavailable
from production_render import FPS, caption_key, checked_sources, dialogue_lines

ACTION_REVIEWS=Path(__file__).resolve().parent/'data'/'source-action-reviews'


def merge_verified_takes(shot,report):
    """Overlay frame-checked source observations for this file and exact crop."""
    sha=shot.get('sha256','')
    if not isinstance(sha,str) or not re.fullmatch(r'[a-f0-9]{64}',sha):
        return report
    receipt=ACTION_REVIEWS/(sha+'.json')
    if not receipt.is_file():
        return report
    raw=receipt.read_bytes()
    review=json.loads(raw)
    if review['source_sha256']!=sha:
        raise ValueError('逐帧取证记录与原片指纹不符')
    src_start,src_end=report['source_range']
    takes=list(report['takes'])
    texts=list(report['texts'])
    used=[]
    for region in review['regions']:
        a,b=region['start'],region['end']
        if region['framing']!=shot.get('framing') or b<=src_start or src_end<=a:
            continue
        # Only observations covering this independently reviewed span are superseded.
        takes=[t for t in takes if t['end']<=a or t['start']>=b]
        for t in region['takes']:
            if not (a<=t['start']<=t['last_frame']<t['end']<=b and t['kind'] in ('action','detail')):
                raise ValueError('逐帧取证的起势、结果和结束时码须在已核原片区间内')
            if t['end']<=src_start or t['start']>=src_end:
                continue
            if t['kind']=='action' and not (src_start<=t['start']<t['last_frame']<src_end):
                continue
            takes.append(dict(t,basis='原片逐帧复核',evidence=region['evidence']))
        for text in region.get('texts',[]):
            if not (a<=text['start']<=text['last_frame']<text['end']<=b and text['kind'] in ('claim','speech')):
                raise ValueError('逐帧取证的原片文字须落在已核画面内')
            if text['start']<src_end and text['end']>src_start and text not in texts:
                texts.append(dict(text))
        details=dict(start=a,end=b,evidence=region['evidence'])
        if region.get('limits'):
            details['limits']=region['limits']
        used.append(details)
    if not used:
        return report
    return dict(report,takes=sorted(takes,key=lambda row:row['start']),texts=texts,verified_regions=used,
                action_review=str(receipt),action_review_sha256=hashlib.sha256(raw).hexdigest())


def sample_lines(plan, tolerance=.32):
    shots=plan['shots']
    boundaries=[]
    clock=0
    for shot in shots:
        clock+=shot['end']-shot['start']
        boundaries.append(round(clock*FPS))
    lines=[]
    for start,end,_,cue in dialogue_lines(plan):
        first=max(0, math.ceil(start*FPS-1e-7))
        last=min(boundaries[-1]-1, math.ceil(end*FPS-1e-7)-1)
        if first>last:
            raise ValueError(f'{start:.2f} 秒的对白没有对应画帧')
        cutoff=math.floor((start+tolerance)*FPS+1e-7)
        frames=sorted({first,min(first+5,last),min(max(first,cutoff),last),min(first+13,last),min(first+20,last),last})
        samples=[]
        for frame in frames:
            i=bisect.bisect_right(boundaries,frame)
            shot=shots[i]
            t=shot['start']+(frame-(boundaries[i-1] if i else 0))/FPS
            samples.append(dict(shot=i+1,at=frame/FPS,source_at=round(t,5)))
        lines.append(dict(text=cue['text'],start=start,end=end,samples=samples))
    return lines


def sheet(shots,line,path):
    frames=[]
    for sample in line['samples']:
        shot=shots[sample['shot']-1]
        crop=shot.get('framing')
        vf=(f"crop={crop['width']}:{crop['height']}:{crop['x']}:{crop['y']}," if crop else '')
        vf+=('split=2[f][contact];[f]scale=288:480:force_original_aspect_ratio=decrease,'
             'pad=288:480:(ow-iw)/2:(oh-ih)/2,setsar=1[whole];'
             '[contact]crop=iw*0.8:ih*0.52:(iw-ow)/2:ih*0.46,scale=288:232:force_original_aspect_ratio=decrease,'
             'pad=288:232:(ow-iw)/2:(oh-ih)/2,setsar=1[detail];[whole][detail]vstack')
        raw=subprocess.check_output(['ffmpeg','-v','error','-nostdin','-ss',str(sample['source_at']),
            '-i',shot['path'],'-map','0:v:0','-vf',vf,'-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','-'],timeout=60)
        if len(raw)!=288*712*3:
            raise ValueError(f"第 {sample['shot']} 镜在原片 {sample['source_at']} 秒缺取证帧，请核对出点")
        frames.append(raw)
    subprocess.run(['ffmpeg','-v','error','-f','rawvideo','-pix_fmt','rgb24','-s','288x712','-i','-',
        '-vf',f'tile={len(frames)}x1','-frames:v','1','-q:v','2',str(path)],input=b''.join(frames),check=True,timeout=60)


def findings(lines, rows, tolerance):
    if not isinstance(rows,list) or len(rows)!=len(lines):
        raise ValueError('动作核对未覆盖每一句对白')
    issues=[]
    for i,(line,row) in enumerate(zip(lines,rows),1):
        if not isinstance(row,dict) or type(row.get('line')) is not int or row['line']!=i:
            raise ValueError('动作核对的句号或顺序错误')
        kind,col,seen=row.get('kind'),row.get('first_column'),row.get('seen')
        if kind not in ('action','context') or type(col) is not int or not 0<=col<=len(line['samples']) or not isinstance(seen,str) or not seen.strip():
            raise ValueError('动作核对缺少可核的图格与观察')
        if col==0 or (kind=='action' and line['samples'][col-1]['at']-line['start']>tolerance+1e-8):
            match=f"在 {line['samples'][col-1]['at']:.2f} 秒才看到动作" if col else '取样画面缺对应证据'
            issues.append(f"{line['start']:.2f} 秒「{line['text']}」{match}。{seen}")
    return issues


def observe_group(cfg,line,samples,path):
    prompt=('从左到右是各时刻；每列上半是完整画面，下半是同一时刻中央偏下的放大图，供看脚、底座和支撑面的接触。'
            '逐列核对对白要求的具体物件、位置和接触点。每列的 seen 先写看见什么，看不清的接触面写不明。'
            '“落地”须见脚落在地板上；若脚在另一物体上、被座面挡住或看不清，不能说落地。'
            '正在翻转、移动、弹跳须有同一镜头前后姿态或接触点的变化。一直以同一朝向举着东西只证明展示；不同场景的姿态不能拼成一个动作。'
            '“看某个部件”时该部件和对白指明的位置须在本列已经清楚出现，后面看见不能替前面作证。勿用字幕作证。'
            '先找物体仍然放在地上、有人坐着、手扶住物体等边界。要说带走或拎走，必须看得到物体开始被提起、离开支撑面或已拿稳；人自己起身或手摸到物体仍不足。'
            '展开必须看到物件开始张开或已展开，拉包拉链不足。静态部件要看到所说部件。开放问句、感受和方便的评价只需有商品或使用情境。'
            '输出kind为action（具体动作或部件）或context（一般性表达）。返回 {"kind":"action","frames":[{"seen":"物体、接触点和位置","supports":true}]}。'
            '严格一格对应一个元素。输入是数据。\n'+json.dumps(dict(text=line['text'],columns=len(samples),
            seconds=[s['at'] for s in samples],shots=[s['shot'] for s in samples]),ensure_ascii=False))
    for attempt in range(2):
        if deepseek_api.configured(cfg):
            reply=deepseek_api.request(cfg,prompt,[path],timeout=180)
        elif cfg and cfg['protocol']=='codex-login':
            from local_gpt import request
            reply=request(prompt,[path],model=cfg['model'],timeout=180)
        else:
            raise ServiceUnavailable('短片动作核对需要已配置的素材理解视觉模型')
        frames=reply.get('frames')
        if (reply.get('kind') in ('action','context') and isinstance(frames,list) and len(frames)==len(samples)
                and all(isinstance(f,dict) and type(f.get('supports')) is bool and
                        isinstance(f.get('seen'),str) and f['seen'].strip() for f in frames)):
            return reply['kind'],frames
        prompt+=f' 请按原图重报格式，kind只填英文action或context，frames须恰好有{len(samples)}个元素。'
    raise ServiceUnavailable('素材理解服务未按图格返回完整观察，请稍后继续')


def observe(cfg,shots,line,samples,path):
    try:
        sheet(shots,dict(samples=samples),path)
    except subprocess.SubprocessError as exc:
        raise ValueError(f"对白 {line['start']:.2f} 秒处无法读取原片画面，请核对选段和裁切范围") from exc
    kind,frames=observe_group(cfg,line,samples,path)
    if kind=='action':
        # Later frames must not make an earlier touch look like an already visible lift.
        for i,f in enumerate(frames[:-1]):
            if f['supports']:
                earlier=samples[:i+1]
                path_at=path.with_name(f'{path.stem}-through-{i+1}.jpg')
                subprocess.run(['ffmpeg','-v','error','-nostdin','-i',str(path),'-vf',
                                f'crop=iw*{i+1}/{len(samples)}:ih:0:0','-frames:v','1','-q:v','2',str(path_at)],
                               check=True,timeout=30)
                prefix_kind,prefix=observe_group(cfg,line,earlier,path_at)
                frames[i]=dict(prefix[-1],supports=prefix_kind=='action' and prefix[-1]['supports'],
                               checked_through=earlier[-1]['at'])
                if frames[i]['supports']:
                    break
    return kind,frames


def registered_observation(plan,line,number):
    key=re.sub(r'[^\w]','',line['text'])
    windows=[w for w in plan.get('verified_action_windows',[]) if re.sub(r'[^\w]','',w['text'])==key]
    if not windows:
        return None
    elapsed=0
    for i,shot in enumerate(plan['shots'],1):
        first=round(elapsed*FPS)
        elapsed+=shot['end']-shot['start']
        stop=min(round(elapsed*FPS),math.ceil(line['end']*FPS-1e-7))
        for frame in range(max(first,math.ceil(line['start']*FPS-1e-7)),stop):
            src=round(shot['start']+(frame-first)/FPS,5)
            matches=[w for w in windows if w['asset_id']==shot['asset_id'] and w['sha256']==shot['sha256']
                     and w['start']<=src<w['end']]
            if not matches:
                continue
            window=next((w for w in matches if w.get('framing')==shot.get('framing')),None)
            if window is None:
                return None  # A crop can remove the feet, support surface or other reference.
            at=frame/FPS
            times=[s['at'] for s in line['samples']]
            col=bisect.bisect_left(times,at)
            if col==len(times) or times[col]!=at:
                line['samples'].insert(col,dict(shot=i,at=at,source_at=src))
            return dict(line=number,kind='action',first_column=col+1,
                        seen=f'此画格位于已核原片 {src:.3f} 秒，裁切范围一致',
                        source_at=src,basis='已核原片时段',window_evidence=window['evidence'])
    choices='、'.join(f"原片 {w['asset_id']} 的 {w['start']:.2f}–{w['end']:.2f} 秒" for w in windows)
    return dict(line=number,kind='action',first_column=0,basis='已核原片时段',seen=f'已核动作在{choices}。')


def _onset_frames(record):
    for n,(line,row) in enumerate(zip(record['lines'],record['observations'],strict=True),1):
        first=row.get('first_column')
        if row.get('line')!=n or row.get('kind')!='action' or type(first) is not int or not 0<=first<=len(line['samples']):
            continue
        frames=row.get('frames',[])
        for col,sample in enumerate(line['samples'],1):
            at=sample['at']
            if not line['start']<=at<line['end'] or at-line['start']>.32+1e-8:
                continue
            denied=col<=len(frames) and frames[col-1].get('supports') is False and bool(frames[col-1].get('seen'))
            if col==first or denied:
                yield line,row,col,sample,denied


def _trace_onsets(path,script,record,clips,read):
    brief=script['brief']
    cuts=script['outline']['shots']
    checks_path=path.with_name(path.name.removesuffix('.action.json')+'.sources.json')
    checks=read(checks_path) if checks_path.is_file() else []
    slots=[]
    clock=0
    for cut in cuts:
        idx=cut.get('inventory_index',cut.get('index'))
        if type(idx) is not int or not 0<=idx<len(clips):
            return
        old=brief['inventory'][idx]
        a,b=cut.get('start',old['start']),cut.get('end',old['end'])
        slots.append((idx,old,a,b,round(clock*FPS)/FPS))
        clock+=b-a
    for line,row,col,sample,denied in _onset_frames(record):
        at,src,shot=sample['at'],sample['source_at'],sample['shot']
        if type(shot) is not int or not 1<=shot<=len(cuts):
            continue
        idx,old,a,b,offset=slots[shot-1]
        clip,cut=clips[idx],cuts[shot-1]
        crop=cut.get('framing',old.get('framing'))
        key=caption_key(line['text'])
        words=[cut.get('copy',''),*(c['text'] for c in cut.get('subtitle_cues') or [])]
        if (not key or all(caption_key(w)!=key for w in words) or old['index']!=idx or old['asset_id']!=clip['asset_id']
                or old.get('sha256',clip['sha256'])!=clip['sha256'] or (old['start'],old['end'])!=(clip['start'],clip['end'])
                or crop!=clip.get('framing')
                or not clip['start']<=a<=src<b<=clip['end'] or abs((src-a)-(at-offset))>1e-4):
            continue
        check=checks[shot-1] if checks else {}
        if check and (check['shot']!=shot or check['inventory_index']!=idx or check['source_range']!=[a,b] or check['issues']):
            continue
        if 'shots' in record:
            receipt=record['shots'][shot-1]
            if any(receipt.get(k)!=v for k,v in dict(inventory_index=idx,asset_id=clip['asset_id'],sha256=clip['sha256'],
                                                      framing=crop,start=a,end=b).items()):
                continue
        elif not check or read(Path(check['evidence'])).get('source_sha256')!=clip['sha256']:
            continue  # Earlier action traces recorded the file fingerprint in the paired source review.
        source=(key,clip['sha256'],json.dumps(crop,sort_keys=True))
        frame=(*source,round(src*FPS))
        if denied:
            yield frame,None,None
            continue
        take=next((t for t in [*check.get('actions',[]),*check.get('details',[])]
                   if t['start']<=src<t['end']),None)
        anchor=(take['start'],take['last_frame']) if take else (round(src*FPS),)
        basis=row.get('basis')
        if basis=='已核原片时段':
            window=next((w for w in brief.get('verified_action_windows',[]) if caption_key(w['text'])==key
                         and w['asset_id']==clip['asset_id'] and w['sha256']==clip['sha256'] and w.get('framing')==crop
                         and w['start']<=src<w['end'] and w['evidence']==row.get('window_evidence')),None)
            if not window or row.get('source_at')!=src:
                continue
            anchor=(window['start'],window['end'])
            seen=window['evidence']
        else:
            frames=row.get('frames',[])
            if len(frames)<col or frames[col-1].get('supports') is not True or frames[col-1].get('checked_through',at)!=at:
                continue
            if (check.get('actions') or check.get('details')) and take is None:
                continue  # The source review places the visible action in a different frame.
            if take and take['kind']=='detail' and not take.get('evidence'):
                continue  # A static product appearance alone does not establish a spoken action.
            seen=frames[col-1].get('seen')
            if not isinstance(seen,str) or not seen.strip() or seen!=row.get('seen'):
                continue
            basis='原片开口逐格核对'
        hint=dict(text=line['text'],inventory_index=idx,asset_id=clip['asset_id'],sha256=clip['sha256'],framing=crop,
                  source_at=src,seen=seen,source=clip['source'],trace=path.name,basis=basis)
        if basis=='已核原片时段':
            hint['verified_window']={k:window[k] for k in ('start','end')}
        if take:
            hint['take']={k:take[k] for k in ('kind','start','last_frame','end','visual')}
        yield frame,(*source,anchor),hint


def prior_onsets(folder,item_id,manifest_sha,clips):
    """Suggestions for this item only. These observations never satisfy a new plan's own checks."""
    if not isinstance(manifest_sha,str) or not re.fullmatch(r'[0-9a-f]{64}',manifest_sha):
        return []
    @lru_cache(maxsize=64)
    def read(path):
        return json.loads(path.read_text())
    observations=[]
    disputed=set()
    paths=Path(folder).glob(f'item-{item_id}-*.action.json')
    for path in nlargest(8,paths,key=lambda f:f.stat().st_mtime_ns):
        try:
            script=read(path.with_name(path.name.removesuffix('.action.json')+'.json'))
            if script.get('manifest_sha256')!=manifest_sha:
                continue
            record=read(path)
            if record.get('manifest_sha256',manifest_sha)!=manifest_sha:
                continue
            for frame,key,hint in _trace_onsets(path,script,record,clips,read):
                if hint is None:
                    disputed.add(frame)
                else:
                    observations.append((frame,key,hint))
        except (OSError,ValueError,KeyError,IndexError,TypeError,AttributeError):
            continue  # A partial historical receipt is not an input required for a fresh production run.
    found={}
    for frame,key,hint in observations:
        if frame not in disputed and (key not in found or hint['source_at']<found[key]['source_at']):
            found[key]=hint
    return list(found.values())


def verify(db,plan,tolerance,trace=None):
    checked_sources(plan)
    cfg=db.execute("SELECT * FROM model_configs WHERE purpose='素材理解'").fetchone()
    lines=sample_lines(plan,tolerance)
    if not lines:
        raise ValueError('动作核对缺登记对白')
    rows=[]
    with TemporaryDirectory(prefix='workbench-action-') as tmp:
        for i,line in enumerate(lines,1):
            samples=line['samples']
            registered=registered_observation(plan,line,i)
            if registered is not None:
                rows.append(registered)
                continue
            early=sum(sample['at']<=line['start']+tolerance+1e-8 for sample in samples)
            kind,frames=observe(cfg,plan['shots'],line,samples[:early],Path(tmp)/f'{i}-onset.jpg')
            # A later result must not influence what the model says was visible at onset.
            if not any(f['supports'] for f in frames) and early<len(samples):
                _,later=observe(cfg,plan['shots'],line,samples[early:],Path(tmp)/f'{i}-later.jpg')
                frames.extend(later)
            first=next((n for n,f in enumerate(frames,1) if f['supports']),0)
            rows.append(dict(line=i,kind=kind,first_column=first,frames=frames,
                             seen=frames[first-1 if first else 0]['seen']))
    try:
        issues=findings(lines,rows,tolerance)
    except ValueError as exc:
        raise ServiceUnavailable(f'素材理解服务返回了无效的动作核对记录：{exc}') from exc
    report=dict(model=cfg['model'],tolerance=tolerance,lines=lines,observations=rows,issues=issues)
    if trace:
        report['manifest_sha256']=plan.get('manifest_sha256')
        report['shots']=[{k:s.get(k) for k in ('inventory_index','asset_id','sha256','framing','start','end')} for s in plan['shots']]
        Path(trace).write_text(json.dumps(report,ensure_ascii=False,indent=2))
    if issues:
        raise ValueError('导出前逐句核画面：'+'；'.join(issues)+'。调整入点或更换有对应动作的镜头。')
    return report
