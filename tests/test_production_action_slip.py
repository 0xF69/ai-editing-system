from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import production_shot_evidence as evidence
from production_cut_timing import _frame_boundaries


class ActionSlips(unittest.TestCase):
    def case(self,start=11.733,end=12.133,required=1,proof=True,kept=False,**options):
        actions=[dict(kind='action',start=11.333333,last_frame=11.666667,end=11.708333,visual='提离台面'),
                 dict(kind='action',start=11.666667,last_frame=12.333333,end=12.375,visual='椅腿收成一束'),
                 dict(kind='detail',start=11.666667,last_frame=12.91,end=12.96,visual='提着展示')]
        shot=dict(start=start,end=end,sha256='source',inventory_index=7,source_review_range=[8.36,12.96],
                  cut_use='action',action_title=dict(text='收窄' if required==1 else '提起'))
        other=dict(start=0.,end=.4,sha256='other',inventory_index=2,cut_use='detail')
        voice=dict(start=0,end=.2,final_start=0,transcript='看看')
        with TemporaryDirectory() as tmp:
            trace=Path(tmp)/'draft.json'
            plan=dict(shots=[other,shot],voice_timeline=[voice],script_trace=str(trace),
                      repair=dict(kept={1:1},subtitle_only={}),preflight_kept_shots=[2] if kept else [])
            old=deepcopy(plan)
            trace.write_text(json.dumps(dict(outline=dict(shots=plan['shots']))))
            other_seen=dict(kind='detail',start=0.,last_frame=.36,end=.4,visual='另一画面')
            reports=[dict(takes=[other_seen],source_range=[0,.4],texts=[]),
                     dict(takes=actions,source_range=[8.36,12.96],source_sha256='source',texts=[])]
            reports[1].update(options)
            matches=[dict(missing='',required=[],basis='other'),dict(missing='',required=[required],basis='action')]
            answer=dict(supported=proof,before='仍然撑开',after='看见末帧')
            with patch.object(evidence,'inspect',side_effect=reports),patch.object(evidence,'match_actions',return_value=matches), \
                 patch.object(evidence,'cache_file',return_value='cached'),patch.object(evidence,'review_slipped_action',return_value=answer) as reader:
                path=Path(tmp)/'source.json'
                try:
                    evidence.verify(plan,{'model':'vision'},path)
                except evidence.CutSelectionError:
                    pass
            rows=json.loads(path.read_text())
            self.assertEqual(old['voice_timeline'],plan['voice_timeline'])
            self.assertEqual(old['shots'][0],plan['shots'][0])
            self.assertEqual(_frame_boundaries(old['shots']),_frame_boundaries(plan['shots']))
            return rows[1],plan,json.loads(trace.read_text()),reader.call_count

    def test_short_slot_cannot_show_later_fold_even_though_it_can_show_a_lift(self):
        row,plan,_,calls=self.case()
        self.assertIn('本镜有10帧，单镜同时显示首尾至少需要18帧',row['issues'][0])
        self.assertNotIn('source_slips',plan)
        self.assertEqual(calls,0)

    def test_slip_to_open_legs_and_closed_legs_preserves_duration_and_records_watched_outcome(self):
        row,plan,saved,calls=self.case(12.,12.72)
        self.assertFalse(row['issues'])
        self.assertEqual((plan['shots'][1]['start'],plan['shots'][1]['end']),(11.666667,12.386667))
        self.assertEqual(saved['outline']['shots'][1]['start'],11.666667)
        self.assertEqual(saved['source_slips'][0]['action_outcome']['supported'],True)
        self.assertEqual(calls,1)

    def test_lifting_is_a_different_complete_action_that_can_fit_ten_frames(self):
        row,plan,_,_=self.case(required=0)
        self.assertFalse(row['issues'])
        self.assertAlmostEqual(plan['shots'][1]['start'],11.333333)

    def test_actual_frames_may_disagree_with_semantic_match_or_be_in_locked_area(self):
        for options in [dict(proof=False),dict(kept=True),dict(source_sha256='changed'),
                        dict(texts=[dict(kind='claim',start=11.33,end=11.5,text='另一句')])]:
            with self.subTest(options=options):
                row,plan,_,calls=self.case(required=0,**options)
                self.assertTrue(row['issues'])
                self.assertNotIn('source_slips',plan)
                self.assertEqual(calls,int(options==dict(proof=False)))
                if options==dict(proof=False):
                    self.assertFalse(row['attempted_action_slip']['supported'])
