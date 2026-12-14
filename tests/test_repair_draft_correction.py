from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import sqlite3
import unittest

import production_local_repair as repair
import production_planner as planner


class DraftScope(unittest.TestCase):
    def setUp(self):
        self.clips=[dict(start=0,end=20)]
        a=dict(inventory_index=0,start=1,end=3)
        self.base=dict(render_id=29,editable=[2,4],caption_only=[3],issues=['成片意见'],supplemental_review='字幕回执',
                       previous_outline=dict(shots=[a]*5,voice_timeline=['原声']))
        self.first=dict(replacements={'2':[dict(a,start=4,end=5),dict(a,start=5,end=6)],'4':[]},voice_timeline=['本轮原声'])
        draft,kept=repair.apply(self.base,self.first)
        self.saved=dict(brief=dict(repair=self.base),outline=draft,patch=self.first)
        self.retry=dict(validation_error='第3镜缺少动作',failed_shots=[3],invalid_outline=draft)

    def test_shots_split_or_removed_in_first_patch_keep_base_numbering(self):
        scope=repair.preflight_scope(self.base,self.saved,self.retry,self.clips)
        self.assertEqual(scope['locked_from_render'],{1:1,3:4,5:5})
        a=self.saved['outline']['shots'][2]
        fix=dict(replacements={'1':[],'3':[dict(a,end=5.52),dict(a,start=5.52)],'4':[]},voice_timeline=['试图换对白'])
        effective,kept=repair.correct_draft(self.base,self.saved,scope,fix)
        draft,base_kept=repair.apply(self.base,effective)
        self.assertEqual(kept,{1:1,2:2,4:5,5:6})
        self.assertEqual(base_kept,{1:1,3:5,5:6})
        self.assertEqual(effective['voice_timeline'],self.first['voice_timeline'])
        self.assertEqual(effective['replacements']['4'],[])
        self.assertFalse(repair.keep_draft_timing(scope,draft['shots'],kept,self.clips))
        draft['shots'][3]=dict(draft['shots'][3],end=5.8)
        with self.assertRaisesRegex(ValueError,'草案原第 4 镜'):
            repair.keep_draft_timing(scope,draft['shots'],kept,self.clips)

    def test_foreign_or_protected_shot_and_second_correction_are_refused(self):
        for bad in [dict(self.retry,failed_shots=[4]),dict(self.retry,failed_shots=[6]),dict(self.retry,invalid_outline={'shots':[]})]:
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                repair.preflight_scope(self.base,self.saved,bad,self.clips)
        for old in [dict(self.saved,preflight_parent='previous.json'),dict(self.saved,preflight_correction_used=True)]:
            with self.subTest(old=old),self.assertRaisesRegex(ValueError,'已用过一次'):
                repair.preflight_scope(self.base,old,self.retry,self.clips)


class DraftPlanner(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory();self.addCleanup(tmp.cleanup);self.folder=Path(tmp.name)
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close);self.db.row_factory=sqlite3.Row
        self.db.executescript("CREATE TABLE assets(id,batch_id,path,width,height,duration,status);INSERT INTO assets VALUES(1,1,'sample.mp4',720,1280,20,'ready')")
        clips=[dict(sku='x',asset_id=1,source='原片',sha256='a'*64,rights_evidence='混剪授权',visual='手提',start=i*4,end=i*4+4) for i in range(3)]
        self.path=self.folder/'manifest.json';self.path.write_text(json.dumps(dict(sku='x',shots=clips)))
        cuts=[dict(inventory_index=i,start=i*4,end=i*4+2,copy='手提',copy_intent='说动作',visual_support='实际提起',transition='接动作') for i in range(3)]
        self.batch=dict(sku='x',product='商品',batch_id=1,scope='internal');self.item=dict(id=21,number=1)
        plan=planner.prepare(self.db,self.batch,self.item,self.path,[],[],dict(shots=cuts))
        for i,s in enumerate(plan['shots']):s.update(timeline_start=i*2,timeline_end=i*2+2)
        self.batch['_repair']=dict(render_id=29,editable=[1,2],caption_only=[3],supplemental_review='附加复审',issues=['退回'],manifest=plan,outline=dict(shots=cuts))
        self.first=self.folder/'item-21-a.json';self.second=self.folder/'item-21-b.json'
        expanded=dict(replacements={'1':[dict(cuts[0],start=.2,end=2.2)],'2':[dict(cuts[1],start=4.16,end=6.16)]})
        with patch.object(planner,'script',return_value=expanded):
            planner.prepare(self.db,self.batch,self.item,self.path,[],[],trace_path=self.first)
        saved=json.loads(self.first.read_text());self.retry=dict(draft_trace=str(self.first),invalid_outline=saved['outline'],failed_shots=[2],validation_error='只指出第2镜')
        self.fix=dict(replacements={'2':[dict(cuts[1],start=4.4,end=6.4)],'1':[]},voice_timeline=[])

    def test_normal_planner_stores_both_patches_and_checks_original_caption_only_permission(self):
        original=self.first.read_bytes()
        with patch.object(planner,'script',return_value=self.fix) as model:
            plan=planner.prepare(self.db,self.batch,self.item,self.path,[self.retry],[],trace_path=self.second)
        self.assertEqual(model.call_args.args[1]['repair']['editable'],[2])
        self.assertEqual([s['start'] for s in plan['shots']],[.2,4.4,8])
        self.assertEqual(plan['repair'],dict(base_render_id=29,editable=[1,2],subtitle_only={3:3},kept={}))
        d=json.loads(self.second.read_text());self.assertEqual(self.first.read_bytes(),original)
        self.assertEqual(d['preflight_patch'],self.fix);self.assertEqual(d['preflight_parent'],str(self.first))
        self.assertEqual(set(d['patch']['replacements']),{'1','2'})
        self.assertNotIn('voice_timeline',d['patch'])
        with patch.object(planner,'script') as model:
            resumed=planner.prepare(self.db,dict(self.batch,_resume_draft=True),self.item,self.path,[],[],trace_path=self.folder/'item-21-c.json')
            model.assert_not_called()
        self.assertEqual(resumed['shots'],plan['shots'])
        self.assertTrue(json.loads((self.folder/'item-21-c.json').read_text())['preflight_correction_used'])

    def test_needed_material_remains_visible_and_a_changed_manifest_cannot_reuse_the_old_patch(self):
        with patch.object(planner,'script',return_value=dict(needed_material='缺提起画面',shots=[{}])),self.assertRaisesRegex(ValueError,'缺提起画面'):
            planner.prepare(self.db,self.batch,self.item,self.path,[self.retry],[],trace_path=self.second)
        self.assertEqual(json.loads(self.second.read_text())['preflight_patch']['needed_material'],'缺提起画面')
        self.path.write_text(self.path.read_text()+' ')
        with patch.object(planner,'script') as model,self.assertRaisesRegex(ValueError,'清单已变更'):
            planner.prepare(self.db,self.batch,self.item,self.path,[self.retry],[],trace_path=self.second)
        model.assert_not_called()
