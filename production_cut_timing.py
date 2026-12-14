"""Fit a short draft to verified footage, using the renderer's frame clock."""
from functools import lru_cache
from heapq import heappop, heappush
from itertools import count
import math

from production import duration_class
from production_render import FPS, dialogue_lines
from production_shot_evidence import check_cut, continuous_spans, normal

WINDOW=8/FPS
EPS=1e-7
# This is an optional preflight correction. Larger jobs stay on the normal editing path.
MAX_SHOTS=32
MAX_SOURCE_PAIRS_PER_SHOT=2500
MAX_TRANSITIONS=50000


def _points(origin,low,high,anchors):
    low=max(low,origin-WINDOW)
    high=min(high,origin+WINDOW)
    grid=range(math.ceil(low*FPS-EPS),math.floor(high*FPS+EPS)+1)
    points={origin,low,high,*anchors,*(n/FPS for n in grid),
            *(origin+n/FPS for n in range(-8,9))}
    return sorted({round(t,9) for t in points if low-EPS<=t<=high+EPS})


def _observed(a,b,takes):
    """Any extension beyond the original choice must itself have visible evidence."""
    for take in takes:
        if take['end']<=a:continue
        if take['start']>a+EPS:break
        a=max(a,take['end'])
        if a>=b-EPS:return True
    return b<=a+EPS


def _options(shot,report,match,move,short,anywhere):
    a,b=shot['start'],shot['end']
    lo=max(report['source_range'][0],shot.get('source_review_range',report['source_range'])[0])
    hi=min(report['source_range'][1],shot.get('source_review_range',report['source_range'])[1])
    takes=sorted(report['takes'],key=lambda t:t['start'])
    title=shot.get('action_title')
    required_end=max([c['end'] for c in shot.get('subtitle_cues',[])]+[0])
    if shot.get('narration'):
        track=shot['narration']
        required_end=max(required_end,track['end']-track['start'])
    min_title=None
    if title:
        old_span=title['end']-title['start']
        min_title=min(old_span,max(.50,len(title['text'])*.12)) if move and short else old_span
        required_end=max(required_end,title['start']+min_title)
    anchors={v[k] for v in [*takes,*report['texts']] for k in ('start','end')}
    starts=_points(a,lo,hi,anchors) if move else [a]
    ends=_points(b,lo,hi,anchors) if move else [b]
    if len(starts)*len(ends)>MAX_SOURCE_PAIRS_PER_SHOT:return []
    options=[]
    for start in starts:
        for end in ends:
            span=end-start
            if start<lo-EPS or end>hi+EPS or span<max(1/FPS,required_end)-EPS:continue
            if (start<a and not _observed(start,a,takes)) or (end>b and not _observed(b,end,takes)):continue
            if shot.get('cut_use')=='detail' and move and (start!=a or end!=b) and not any(
                    t['kind']=='detail' and t['start']<=start+EPS and end<=t['end']+EPS for t in takes):
                continue
            cut=dict(start=start,end=end)
            # A fractional phase on the incoming timeline may contribute one extra frame.
            tested=check_cut(cut,report,0,anywhere,shot.get('cut_use'),match,math.ceil(span*FPS-EPS))
            if tested['issues']:continue
            penalty=abs(start-a)+abs(end-b)
            if penalty>EPS:penalty+=.0001
            if title and title['end']>span+EPS:
                cut['action_title']=dict(title,end=round(span,9))
                penalty+=title['end']-span
            options.append((round(penalty,9),span,cut))
    return sorted(options,key=lambda o:o[0])


def fit_draft(plan,reports,matches,duration_rule,editable=None):
    """Return source in/out points in shot order, or None when the frozen draft cannot fit.

    editable contains one-based shot numbers. Protected shots retain their source and absolute
    frame positions. The voice timeline and title onsets within each shot are unchanged.
    """
    shots=plan['shots']
    if not 1<=len(shots)<=MAX_SHOTS or len(reports)!=len(shots) or len(matches)!=len(shots):
        return None
    if any(not isinstance(m,dict) or m.get('missing')!='' or not isinstance(m.get('required'),list) for m in matches):
        return None
    rule=(duration_rule['min_seconds'],duration_rule['max_seconds'],duration_rule.get('short_min')) if isinstance(duration_rule,dict) else duration_rule
    lower,upper=rule[2] or rule[0],rule[1]
    allowed=set(range(1,len(shots)+1)) if editable is None else set(editable)
    original=[0.0]
    for shot in shots:original.append(original[-1]+(shot['end']-shot['start']))
    lines=[(a,b,c['text']) for a,b,_,c in dialogue_lines(plan)]
    gap=plan.get('short_dialogue_gap_seconds')
    if gap is not None and original[-1]<=30 and (not lines or any(
            a-(lines[n-1][1] if n else 0)>gap+EPS for n,(a,_,_) in enumerate(lines))):
        return None
    anywhere=[(-1e6,1e6,' '.join(c for _,_,c in lines))]
    candidates=[_options(s,r,m,n in allowed,original[-1]<=30+EPS,anywhere)
                for n,(s,r,m) in enumerate(zip(shots,reports,matches),1)]
    if any(not opts for opts in candidates):return None

    # Keep a source interval in the search key only if a later shot can touch it.
    sources=[s.get('sha256') or s.get('asset_id') or s.get('path') for s in shots]
    touch=[{i for i in range(j) if sources[i] is not None and sources[i]==sources[j]
            and max(shots[i]['start'],s['start'])-WINDOW<min(shots[i]['end'],s['end'])+WINDOW}
           for j,s in enumerate(shots)]
    pending=[sorted({k for group in touch[i:] for k in group if k<i}) for i in range(len(shots)+1)]

    # Minimum remaining edit cost by approximate duration. Per-shot rounding can accumulate
    # half a frame per cut, which the lookup below allows without discarding a feasible path.
    suffix=[{} for _ in range(len(shots)+1)]
    suffix[-1]={0:0.0}
    for i in range(len(shots)-1,-1,-1):
        costs={}
        for cost,span,_ in candidates[i]:
            frames=round(span*FPS)
            costs[frames]=min(cost,costs.get(frames,math.inf))
        for frames,cost in costs.items():
            for k,v in suffix[i+1].items():
                total=frames+k
                suffix[i][total]=min(cost+v,suffix[i].get(total,math.inf))

    @lru_cache(None)
    def bound(i,min_frames,max_frames):
        return min((v for f,v in suffix[i].items() if min_frames<=f<=max_frames),default=math.inf)

    def remaining(i,clock):
        margin=(len(shots)-i)/2
        return bound(i,math.ceil((lower-clock)*FPS-margin-EPS),math.floor((upper-clock)*FPS+margin+EPS))

    @lru_cache(None)
    def passes(i,opt,first,frames):
        cut=candidates[i][opt][2]
        title=shots[i].get('action_title')
        if title:
            def visible(end,count):
                return max(0,min(count,math.ceil(end*FPS-EPS))-math.ceil(title['start']*FPS-EPS))
            required=min(visible(title['end'],starts[i+1]-starts[i]),math.ceil(max(.50,len(title['text'])*.12)*FPS-EPS))
            if visible(cut.get('action_title',title)['end'],frames)<required:return False
        # Even a sub-frame overlap at the in-point matters when the very first image carries the old words.
        for row in reports[i]['texts']:
            if row['kind'] in ('speech','claim') and row['start']<=cut['start']<row['end'] and row['end']-cut['start']<.5/FPS:
                if normal(row['text']) not in normal(''.join(c for a,b,c in lines if a<(first+1)/FPS and b>first/FPS)):
                    return False
        return not check_cut(cut,reports[i],first/FPS,lines,shots[i].get('cut_use'),matches[i],frames)['issues']

    starts=[round(t*FPS) for t in original]
    min_audio_end=max([v['final_start']+v['end']-v['start'] for v in plan.get('voice_timeline',[])]+[0])
    queue=[(remaining(0,0),0,0,0.,0.,())]
    order=count(1)
    best={}
    transitions=0
    while queue:
        _,neg_i,_,cost,clock,path=heappop(queue)
        i=-neg_i
        key=(i,round(clock,9),tuple(path[k] for k in pending[i]))
        if cost>best.get(key,math.inf)+EPS:continue
        if i==len(shots):
            frames=round(clock*FPS)
            try:
                duration_class(clock,rule)
                duration_class(frames/FPS,rule)
            except ValueError:continue
            if frames/FPS+.5/FPS<min_audio_end-EPS:continue
            if gap is not None and frames/FPS<=30 and (not lines or frames/FPS-lines[-1][1]>gap+EPS):continue
            return [candidates[k][opt][2] for k,opt in enumerate(path)]
        first=round(clock*FPS)
        protected=i+1 not in allowed
        if (protected or shots[i].get('narration')) and first!=starts[i]:continue
        for opt,(extra,span,cut) in enumerate(candidates[i]):
            transitions+=1
            if transitions>MAX_TRANSITIONS:return None
            finish=clock+span
            last=round(finish*FPS)
            if last<=first or (protected and last!=starts[i+1]):continue
            if any(max(cut['start'],candidates[k][path[k]][2]['start'])<
                   min(cut['end'],candidates[k][path[k]][2]['end'])-EPS for k in touch[i]):
                continue
            total=round(cost+extra,9)
            rest=remaining(i+1,finish)
            if math.isinf(rest):continue
            next_path=path+(opt,)
            state=(i+1,round(finish,9),tuple(next_path[k] for k in pending[i+1]))
            if total+EPS>=best.get(state,math.inf) or not passes(i,opt,first,last-first):continue
            best[state]=total
            heappush(queue,(round(total+rest,9),-i-1,next(order),total,finish,next_path))
    return None


def _frame_boundaries(shots):
    elapsed=0.0
    result=[0]
    for s in shots:
        elapsed+=s['end']-s['start']
        result.append(round(elapsed*FPS))
    return result


def _clear_caption_edges(shot,report,first,frames,lines):
    # A source seek rounds to a native picture before the 25 fps filter resamples it.
    for row in report['texts']:
        word=normal(row['text'])
        if not word or row['kind'] not in ('speech','claim'):continue
        margin=1.0
        if row.get('clock')=='source_frame_review':
            native=row.get('native_fps') or report.get('native_fps') or FPS
            if type(native) not in (int,float) or not math.isfinite(native) or native<=0:return False
            margin+=FPS/native
        a=max(0,math.floor((row['start']-shot['start'])*FPS-margin+EPS)+1)
        b=min(frames,math.ceil((row['end']-shot['start'])*FPS+margin-EPS))
        if a<b and word not in normal(''.join(text for x,y,text in lines
                if x<(first+b)/FPS and y>(first+a)/FPS)):
            return False
    return True


def action_slip(shots,i,report,match,row,first,frames,lines):
    """Move only the source window of a late cut, retaining its length and required outcomes."""
    shot=shots[i]
    sha=shot.get('sha256')
    if (not sha or report.get('source_sha256')!=sha or shot.get('cut_use')!='action'
            or shot.get('narration') or shot.get('music') or match.get('missing') or not match.get('required')
            or row.get('conflicts') or [shot['start'],shot['end']]!=row['source_range']):return None
    actions=[report['takes'][n] for n in match['required']]
    if all(t in row['actions'] for t in actions):return None
    source=report['source_range']
    registered=shot.get('source_review_range',source)
    duration=shot['end']-shot['start']
    # Both endpoint pictures must be displayed. The out-point itself is not an output frame.
    low=max(source[0],registered[0],max(t['last_frame'] for t in actions)-(frames-1)/FPS)
    high=min(source[1]-duration,registered[1]-duration,min(t['start'] for t in actions))
    if low>high+EPS:return None
    start=round(min(high,max(low,shot['start'])),9)
    candidate=dict(shot,start=start,end=round(start+duration,9))
    takes=sorted(report['takes'],key=lambda t:t['start'])
    if (candidate['start']!=shot['start'] and _observed(start,min(shot['start'],candidate['end']),takes)
            and _observed(max(shot['end'],start),candidate['end'],takes)
            and _clear_caption_edges(candidate,report,first,frames,lines)
            and not any(j!=i and other.get('sha256')==sha and
                        max(candidate['start'],other['start'])<min(candidate['end'],other['end'])-EPS
                        for j,other in enumerate(shots))):
        return candidate
    return None


def slip_for_captions(plan,reports,matches,rows,editable):
    """Slip one group of editable source cuts past a conflicting original caption.

    editable uses current, one-based shot numbers. Every output cut keeps its duration.
    Return None if the edit cannot preserve the original review's locked shots and audio.
    """
    shots=plan['shots']
    if not 1<=len(shots)<=MAX_SHOTS or not all(len(x)==len(shots) for x in (reports,matches,rows)):
        return None
    times=_frame_boundaries(shots)
    if times[-1]>30*FPS or any(b<=a for a,b in zip(times,times[1:])):return None
    failed=[i for i,row in enumerate(rows) if row['issues']]
    if not failed or any(not rows[i].get('conflicts') or
            any(not issue.startswith('原片文字与这段对白冲突：') for issue in rows[i]['issues']) for i in failed):
        return None
    if any('source_range' in r and list(r['source_range'])!=[s['start'],s['end']] for r,s in zip(rows,shots)):
        return None
    if any(not isinstance(m,dict) or m.get('missing')!='' or not isinstance(m.get('required'),list)
           for m in matches):return None
    repair=plan.get('repair') or {}
    allowed=set(editable or ())
    for key in ('kept','subtitle_only'):
        allowed.difference_update(repair.get(key,{}).values())
    before=continuous_spans(shots)
    first,last=failed[0],failed[-1]
    sha=shots[first].get('sha256')
    def joins_previous(i):
        a,b=shots[i-1:i+1]
        return (a.get('sha256')==b.get('sha256')==sha and a.get('framing')==b.get('framing')
                and abs(a['end']-b['start'])<=.001 and before[i-1]==before[i])
    if not sha or not all(joins_previous(i) for i in range(first+1,last+1)):return None
    lines=[(a,b,c['text']) for a,b,_,c in dialogue_lines(plan)]
    best=None
    for frames in range(1,9):
        for direction in (-1,1):
            delta=direction*frames/FPS
            lo,hi=first,last
            # Expand only in the direction that would physically reuse neighbouring frames.
            if direction<0:
                while lo>0 and joins_previous(lo) and shots[lo]['start']+delta<shots[lo-1]['end']-EPS:lo-=1
            else:
                while hi+1<len(shots) and joins_previous(hi+1) and shots[hi]['end']+delta>shots[hi+1]['start']+EPS:hi+=1
            rank=(hi-lo+1,frames)
            if best and rank>=best[0]:continue
            cuts=list(shots)
            for i in range(lo,hi+1):
                s,r=shots[i],reports[i]
                music=s.get('music')
                if i+1 not in allowed or s.get('narration') or (music and music.get('sha256') in (sha,None)):break
                a,b=round(s['start']+delta,9),round(s['end']+delta,9)
                source=r['source_range']
                registered=s.get('source_review_range',source)
                if (r.get('source_sha256',sha)!=sha or a<max(source[0],registered[0])-EPS
                        or b>min(source[1],registered[1])+EPS):break
                cuts[i]=dict(s,start=a,end=b)
                if not _clear_caption_edges(cuts[i],r,times[i],times[i+1]-times[i],lines):break
            else:
                if _frame_boundaries(cuts)!=times:continue
                if any(s.get('sha256')==t.get('sha256') and max(s['start'],t['start'])<min(s['end'],t['end'])-EPS
                        for i,s in enumerate(cuts) for t in cuts[:i]):continue
                spans=continuous_spans(cuts)
                if any(check_cut(s,r,times[i]/FPS,lines,s.get('cut_use'),m,times[i+1]-times[i],spans[i])['issues']
                       for i,(s,r,m) in enumerate(zip(cuts,reports,matches))):continue
                best=rank,[dict(start=s['start'],end=s['end']) for s in cuts]
    return best[1] if best else None
