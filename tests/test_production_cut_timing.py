from copy import deepcopy
import math
import unittest
from unittest.mock import patch

from production_cut_timing import fit_draft, slip_for_captions
from production_render import FPS, dialogue_lines
from production_shot_evidence import check_cut, continuous_spans


def detail(sha,start,end,low,high,seen=None,texts=None,**fields):
    a,b=seen or (low,high)
    shot=dict(sha256=sha,start=start,end=end,source_review_range=[low,high],cut_use='detail',**fields)
    report=dict(source_range=[low,high],takes=[dict(kind='detail',start=a,last_frame=b-1/FPS,end=b,visual='细节')],
                texts=texts or [])
    return shot,report


def fit(entries,rule,*,editable=None,**plan_fields):
    shots,reports=map(list,zip(*entries))
    plan=dict(shots=shots,**plan_fields)
    snapshot=deepcopy(plan)
    matches=[dict(required=[],missing='') for _ in shots]
    result=fit_draft(plan,reports,matches,rule,editable)
    assert plan==snapshot
    if result:
        lines=[(a,b,c['text']) for a,b,_,c in dialogue_lines(plan)]
        clock=0
        for old,cut,r,m in zip(shots,result,reports,matches):
            stop=clock+(cut['end']-cut['start'])
            row=check_cut(cut,r,round(clock*FPS)/FPS,lines,old['cut_use'],m,round(stop*FPS)-round(clock*FPS))
            assert not row['issues'],row['issues']
            clock=stop
    return result


class CutTiming(unittest.TestCase):
    def test_shorten_title_and_gain_verified_frames_on_another_shot(self):
        # The last 0.25 s of the drafted detail has become a different shot.
        title=dict(text='看款',position='top',color='yellow',start=0,end=.75)
        entries=[detail('a',0,8.28,0,8.6),
                 detail('b',2.5,3.25,2.5,3.25,seen=(2.5,3),action_title=title)]
        result=fit(entries,(9,9.08,None))
        self.assertIsNotNone(result)
        self.assertGreater(result[0]['end'],8.28)
        self.assertEqual(result[1]['action_title'],dict(title,end=.5))
        self.assertAlmostEqual(result[1]['start'],2.5)
        self.assertAlmostEqual(result[1]['end'],3)
        length=sum(s['end']-s['start'] for s in result)
        before=round((result[0]['end']-result[0]['start'])*FPS)
        self.assertGreaterEqual(round(length*FPS)-before,math.ceil(.5*FPS))
        self.assertGreaterEqual(length,9)

    def test_missing_quarter_second_and_too_long_title_stay_unresolved(self):
        entries=[detail('a',0,8.25,0,8.25),
                 detail('b',2.5,3.25,2.5,3.25,seen=(2.5,3),action_title=dict(text='看款',start=0,end=.75))]
        self.assertIsNone(fit(entries,(9,12,None)))
        # Eight characters require at least the original .75 s, beyond this detail.
        entries[0]=detail('a',0,8.55,0,9)
        entries[1][0]['action_title']['text']='一起来看看这把椅'
        self.assertIsNone(fit(entries,(9,12,None)))

    def test_protected_shot_and_per_shot_voice_remain_on_original_frame(self):
        first=detail('a',0,1,0,1,seen=(0,.8))
        second=detail('b',4,5,4,5.32)
        self.assertIsNone(fit([first,second],(1.7,2.2,None),editable=[1]))
        second[0].update(narration=dict(start=0,end=.6,transcript='看这个'),copy='看这个')
        self.assertIsNone(fit([first,second],(1.7,2.2,None)))

    def test_reused_source_cannot_supply_overlapping_intervals(self):
        entries=[detail('one',0,1,0,1.25),detail('one',.8,1.8,.7,1.8)]
        self.assertIsNone(fit(entries,(2,2.2,None)))

    def test_unmatched_original_caption_at_first_displayed_frame_is_removed(self):
        texts=[dict(kind='speech',text='原作者说的话',start=.9,end=1.01)]
        result=fit([detail('a',1,2,1,2.32,texts=texts)],(.96,1.2,None))
        self.assertIsNotNone(result)
        self.assertGreaterEqual(result[0]['start'],1.01)

    def test_moves_the_boundary_to_match_registered_voice_without_changing_it(self):
        claim=dict(kind='speech',text='看这里',start=2,end=2.12)
        a=detail('a',0,.80,0,1.12)
        b=detail('b',2,2.51,2,2.51,texts=[claim])
        b[0]['cut_use']='action'
        b[1]['takes']=[dict(kind='action',start=2,last_frame=2.44,end=2.5,visual='推开')]
        track=dict(final_start=1.04,start=0,end=.36,transcript='看这里')
        result=fit([a,b],(1.4,1.8,None),voice_timeline=[track])
        self.assertIsNotNone(result)
        self.assertGreater(result[0]['end'],.90)
        self.assertEqual(track,dict(final_start=1.04,start=0,end=.36,transcript='看这里'))

    def test_original_non_frame_aligned_points_remain_when_already_valid(self):
        a=detail('a',.64667,1.54667,.64667,1.55)
        self.assertEqual(fit([a],(.8,1,None)),[dict(start=.64667,end=1.54667)])

    def test_optional_search_yields_to_the_editor_at_each_work_limit(self):
        clip=detail('a',.25,.75,0,1)
        self.assertIsNotNone(fit([clip],(.4,.8,None)))
        self.assertIsNone(fit([clip]*33,(10,20,None)))
        with patch('production_cut_timing.MAX_SOURCE_PAIRS_PER_SHOT',5):
            self.assertIsNone(fit([clip],(.4,.8,None)))
        with patch('production_cut_timing.MAX_TRANSITIONS',2):
            self.assertIsNone(fit([clip],(.4,.8,None)))

    def test_an_unreviewed_shot_cannot_enter_the_search(self):
        shot,report=detail('a',0,.6,0,.6)
        for missing in [None,{},dict(required=[],missing='缺少开椅动作')]:
            self.assertIsNone(fit_draft(dict(shots=[shot]),[report],[missing],(.4,.8,None)))

    def test_unobserved_material_is_not_used_for_an_extension(self):
        # Extending the in-point into a blank section would otherwise make the nominal duration.
        a=detail('a',.25,1.25,0,1.25,seen=(.25,1.25))
        a[0]['cut_use']='action'
        a[1]['takes']=[dict(kind='action',start=.4,last_frame=1.05,end=1.1,visual='动作')]
        self.assertIsNone(fit([a],(1.2,1.25,None)))


class CaptionSlip(unittest.TestCase):
    def run_case(self,entries,editable,required=None,report_problem=False,**plan_fields):
        shots,reports=map(list,zip(*entries))
        plan=dict(shots=shots,**plan_fields)
        matches=[dict(required=indices,missing='') for indices in (required or [[] for s in shots])]
        lines=[(a,b,c['text']) for a,b,_,c in dialogue_lines(plan)]
        def check(selected):
            clock=0
            times=[0]
            rows=[]
            for i,(s,span) in enumerate(zip(selected,continuous_spans(selected))):
                clock+=s['end']-s['start']
                times.append(round(clock*FPS))
                rows.append(check_cut(s,reports[i],times[-2]/FPS,lines,s['cut_use'],matches[i],times[-1]-times[-2],span))
            return times,rows
        times,rows=check(shots)
        if report_problem:rows[-1]['issues'].append('另有动作未完成')
        snapshot=deepcopy((plan,rows,reports,matches))
        result=slip_for_captions(plan,reports,matches,rows,editable)
        self.assertEqual(snapshot,(plan,rows,reports,matches))
        if result:
            self.assertTrue(all(set(s)=={'start','end'} for s in result))
            new_times,checked=check([dict(s,**cut) for s,cut in zip(shots,result)])
            self.assertEqual(new_times,times)
            self.assertFalse(any(r['issues'] for r in checked))
        return result

    def test_single_shot_moves_and_other_frames_and_subtitles_stay_in_place(self):
        word=dict(kind='claim',start=2.94,end=3.1,text='旧推广')
        primary=detail('one',2,3,1.5,3.1,texts=[word],action_title=dict(text='看这里',start=.2,end=.8))
        protected=detail('two',5,6,4,6)
        result=self.run_case([primary,protected],[1],repair=dict(kept={2:2}))
        self.assertEqual(result,[dict(start=1.92,end=2.92),dict(start=5,end=6)])

    def test_forward_slip_clears_an_original_caption_at_the_in_point(self):
        word=dict(kind='claim',start=1.4,end=2.04,text='原促销语')
        shot=detail('one',2,3,2,3.3,texts=[word])
        self.assertEqual(self.run_case([shot],[1]),[dict(start=2.08,end=3.08)])

    def two_continuous_actions(self):
        # This is the 24 fps -> 25 fps case. The final visible source frame is 13.45 s.
        word=dict(kind='claim',start=13.375,end=13.48,text='旧推广',clock='source_frame_review',native_fps=24)
        takes=[dict(kind='action',start=10.833333,last_frame=11.5,end=11.583333,visual='收拢'),
               dict(kind='action',start=11.958333,last_frame=12.416667,end=12.458333,visual='入袋')]
        entries=[]
        for a,b in [(10.64,12.21),(12.21,13.48)]:
            s,r=detail('one',a,b,10.44,13.48,texts=[word])
            s['cut_use']='action'
            r['takes']=takes
            entries.append((s,r))
        return entries

    def test_four_frames_clear_native_caption_and_keep_two_complete_actions(self):
        result=self.run_case(self.two_continuous_actions(),[1,2],[[0],[1]])
        self.assertEqual(result,[dict(start=10.48,end=12.05),dict(start=12.05,end=13.32)])

    def test_cannot_move_locked_neighbour_different_crop_or_subtitle_only_slot(self):
        entries=self.two_continuous_actions()
        for scope in [dict(kept={1:1}),dict(subtitle_only={7:2})]:
            self.assertIsNone(self.run_case(entries,[1,2],[[0],[1]],repair=scope))
        self.assertIsNone(self.run_case(entries,[2],[[0],[1]]))
        entries[0][0]['framing']=dict(x=2,y=0,width=30,height=40)
        self.assertIsNone(self.run_case(entries,[1,2],[[0],[1]]))

    def test_other_issue_attached_voice_and_unavailable_registered_footage(self):
        word=dict(kind='claim',start=2.94,end=3.5,text='旧推广')
        s,r=detail('one',2,3,1.5,3.1,texts=[word])
        self.assertIsNone(self.run_case([(s,r)],[1],report_problem=True))
        self.assertIsNone(self.run_case([(dict(s,narration=dict(start=0,end=.3,transcript='别的'),copy='别的'),r)],[1]))
        self.assertIsNone(self.run_case([(dict(s,source_review_range=[2,3]),r)],[1]))
        self.assertIsNone(self.run_case([(s,r)],[]))

    def test_second_existing_use_of_same_source_must_stay_disjoint(self):
        prefix=detail('one',1.7,2,1.7,2)
        other=detail('other',0,.12,0,.12)
        word=dict(kind='claim',start=2.94,end=3.5,text='旧推广')
        disputed=detail('one',2,3,1.5,3.1,texts=[word])
        self.assertIsNone(self.run_case([prefix,other,disputed],[1,2,3]))
