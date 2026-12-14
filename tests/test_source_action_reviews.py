import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import production_action_sync as sync


class VerifiedTakes(unittest.TestCase):
    def setUp(self):
        folder=TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        override=patch.object(sync,'ACTION_REVIEWS',self.root)
        override.start()
        self.addCleanup(override.stop)
        self.sha='a'*64
        self.shot=dict(sha256=self.sha)
        take=dict(kind='action',start=11.2,last_frame=11.7,end=11.74,
                  visual='提离台面',before='脚垫着地',after='脚垫下方露出空隙')
        region=dict(start=11,end=12,framing=None,evidence='逐帧对照图',takes=[take])
        (self.root/(self.sha+'.json')).write_text(json.dumps(dict(source_sha256=self.sha,regions=[region])))
        self.old=dict(source_range=[10,13],texts=[dict(text='原字幕')],takes=[
            dict(kind='detail',start=10,last_frame=10.6,end=10.9,visual='外观'),
            dict(kind='action',start=11.04,last_frame=11.6,end=11.8,visual='人站到地面')])

    def test_replaces_only_the_reviewed_span_and_keeps_source_caption_clock(self):
        output=sync.merge_verified_takes(self.shot,self.old)
        self.assertEqual([t['visual'] for t in output['takes']],['外观','提离台面'])
        self.assertEqual(output['takes'][1]['last_frame'],11.7)
        self.assertEqual(output['texts'],self.old['texts'])
        self.assertEqual(sync.merge_verified_takes(self.shot,output),output)
        self.assertEqual(self.old['takes'][1]['visual'],'人站到地面')

    def test_other_file_or_crop_does_not_inherit_action(self):
        self.assertIs(sync.merge_verified_takes(dict(sha256='b'*64),self.old),self.old)
        cut=dict(self.shot,framing=dict(x=0,y=0,width=300,height=50))
        self.assertIs(sync.merge_verified_takes(cut,self.old),self.old)
        short=dict(self.old,source_range=[11.4,11.74])
        self.assertNotIn('提离台面',[t['visual'] for t in sync.merge_verified_takes(self.shot,short)['takes']])
        trunc=dict(self.old,source_range=[11,11.7])
        self.assertNotIn('提离台面',[t['visual'] for t in sync.merge_verified_takes(self.shot,trunc)['takes']])

    def test_planner_gets_cut_or_unseen_result_notes_only_for_the_reviewed_region(self):
        path=self.root/(self.sha+'.json')
        saved=json.loads(path.read_text())
        saved['regions'][0]['limits']='切到下一个场景时袋口仍然敞开'
        old_title=dict(kind='claim',text='升级',start=11.6,last_frame=11.68,end=11.72,
                       clock='source_frame_review',native_fps=25)
        saved['regions'][0]['texts']=[old_title]
        path.write_text(json.dumps(saved))
        output=sync.merge_verified_takes(self.shot,self.old)
        region=output['verified_regions'][0]
        self.assertEqual(region['limits'],saved['regions'][0]['limits'])
        self.assertEqual(output['texts'],self.old['texts']+[old_title])
        self.assertEqual(sync.merge_verified_takes(self.shot,output),output)
        outside=dict(self.old,source_range=[13,14])
        self.assertIs(sync.merge_verified_takes(self.shot,outside),outside)

    def test_registered_onset_does_not_bypass_fresh_visual_check_after_crop(self):
        shot=dict(asset_id=3,sha256=self.sha,start=11,end=12,framing=dict(x=0,y=0,width=300,height=50))
        window=dict(asset_id=3,sha256=self.sha,start=11,end=12,text='拎走',evidence='全幅可见接点')
        plan=dict(shots=[shot],verified_action_windows=[window])
        line=dict(text='拎走',start=0,end=1,samples=[dict(at=0),dict(at=.32)])
        self.assertIsNone(sync.registered_observation(plan,line,1))
        plan['verified_action_windows'].append(dict(window,framing=shot['framing'],evidence='该裁切也核过'))
        match=sync.registered_observation(plan,line,1)
        self.assertEqual(match['first_column'],1)
        self.assertEqual(match['window_evidence'],'该裁切也核过')

    def test_future_result_cannot_turn_an_earlier_touch_into_a_lift(self):
        samples=[dict(at=t) for t in (0,.2,.32)]
        def model(cfg,line,group,path):
            if len(group)==1:
                return 'action',[dict(supports=False,seen='手刚碰到，底部仍着地')]
            return 'action',[dict(supports=True,seen='提起') for s in group]
        with patch.object(sync,'sheet') as read_media,patch.object(sync.subprocess,'run'), \
                patch.object(sync,'observe_group',side_effect=model) as calls:
            _,frames=sync.observe({},[],{},samples,self.root/'frames.jpg')
        read_media.assert_called_once()
        self.assertEqual([len(call.args[2]) for call in calls.call_args_list],[3,1,2])
        self.assertEqual([f['supports'] for f in frames],[False,True,True])
        self.assertEqual(frames[1]['checked_through'],.2)
