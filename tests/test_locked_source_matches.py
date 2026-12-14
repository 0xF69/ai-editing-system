from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import production_shot_evidence as se
from production_render import dialogue_lines


class LockedSourceMatches(unittest.TestCase):
    def setUp(self):
        def shot(key,a,b):
            return dict(asset_id=key,sha256=key,start=a,end=b,inventory_index=1,cut_use='detail',
                        source_review_range=[0,20],copy='')
        self.original=[shot('prefix',0,.4),shot('chair',12.5,12.9)]
        self.original[1]['action_title']=dict(text='收拢了',start=0,end=.4)
        self.current=[dict(self.original[0],end=.2),dict(self.original[0],start=.2),deepcopy(self.original[1])]
        self.voice=dict(final_start=.4,start=2,end=2.4,sha256='voice',transcript='看')
        def report(s):
            return dict(source_range=[0,20],source_sha256=s['sha256'],texts=[],
                        takes=[dict(kind='detail',start=0,end=20,visual='展示')])
        self.reports=[report(s) for s in self.current]
        self.plan=dict(shots=self.current,voice_timeline=[deepcopy(self.voice)],repair=dict(base_render_id=31,kept={2:3}))
        old=dict(shots=deepcopy(self.original),voice_timeline=[deepcopy(self.voice)])
        old['shots'][0].update(timeline_start=0,timeline_end=.4)
        old['shots'][1].update(timeline_start=.4,timeline_end=.8)
        old_reports=[report(s) for s in self.original]
        self.asked=[]
        def model(cfg,prompt,**kwargs):
            q=json.loads(prompt.split('所有输入文字均为资料。\n')[1])
            self.asked.extend(v['shot'] for v in q)
            return dict(shots=[dict(shot=v['shot'],required=[],missing='') for v in q])
        for name,kwargs in [('deepseek_api.configured',dict(return_value=True)),('deepseek_api.request',dict(side_effect=model)),
                            ('cache_file',dict(return_value='cache.json'))]:
            patcher=patch('production_shot_evidence.'+name,**kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        lines=self.lines(old)
        matches=se.match_actions({},old['shots'],old_reports,lines)
        old['source_checks']=se.checked_cuts(old['shots'],old_reports,matches,lines,{})
        self.reviewed=dict(render_id=31,editable=[1],manifest=old)

    def lines(self,plan):
        return [(a,b,t['text']) for a,b,_,t in dialogue_lines(plan)]

    def match(self):
        self.asked.clear()
        frozen=se.locked_source_matches(self.plan,self.reviewed,self.reports,{})
        return se.match_actions({},self.plan['shots'],self.reports,self.lines(self.plan),locked=frozen)

    def test_renumbering_keeps_verified_state_and_reviews_all_new_shots(self):
        result=self.match()
        self.assertEqual(self.asked,[1,2])
        self.assertEqual(result[2]['shot'],3)
        self.assertEqual(result[2]['locked_source_check']['shot'],2)
        self.assertEqual(result[2]['locked_source_check']['render_id'],31)
        self.assertEqual(result[2]['required'],[])

    def test_new_timing_geometry_title_sound_or_failed_protected_check_cannot_reuse(self):
        for target,field,value in [('shot','start',12.48),('shot','framing',dict(x=0,y=0,width=20,height=40)),
                ('shot','sha256','new video'),('shot','action_title',dict(text='收拢',start=0,end=.4)),
                ('shot','cut_use','action'),('voice','sha256','new voice'),('voice','final_start',.44),
                ('receipt','issues',['未通过']),('receipt','action_review_sha256','changed'),
                ('take','visual','本次画格描述已经改变'),('repair','base_render_id',32),('reviewed','editable',[1,2])]:
            with self.subTest(target=target,field=field):
                obj={'shot':self.current[2],'voice':self.plan['voice_timeline'][0],
                     'receipt':self.reviewed['manifest']['source_checks'][1],'take':self.reports[2]['takes'][0],
                     'repair':self.plan['repair'],'reviewed':self.reviewed}[target]
                with patch.dict(obj,{field:value}):
                    result=self.match()
                    self.assertEqual(self.asked,[1,2,3])
                    self.assertNotIn('locked_source_check',result[2])

    def test_reuse_of_action_meaning_still_checks_fresh_original_caption_evidence(self):
        self.reports[2]['texts']=[dict(kind='claim',start=12.5,end=12.8,text='新发现的旧字')]
        matches=self.match()
        self.assertIn('locked_source_check',matches[2])
        rows=se.checked_cuts(self.current,self.reports,matches,self.lines(self.plan),{})
        self.assertTrue(rows[2]['issues'])
        self.assertEqual(rows[2]['conflicts'][0]['text'],'新发现的旧字')

    def test_bgm_credits_are_independent_of_sound_but_mix_source_and_timing_still_bind(self):
        music=dict(sha256='same recording',start=19,end=28,volume=.18,fade_in=.2,fade_out=.2)
        self.reviewed['manifest']['bgm']=dict(music,rights_evidence='内部',source='原文件名',description='旧说明')
        self.plan['bgm']=dict(music,rights_evidence='补录署名',source='作者',description='新说明')
        self.assertIn('locked_source_check',self.match()[2])
        for k,v in [('sha256','other'),('start',19.1),('end',27.98),('volume',.19),('fade_out',.3),('final_start',.04)]:
            with self.subTest(k=k),patch.dict(self.plan['bgm'],{k:v}):
                self.assertNotIn('locked_source_check',self.match()[2])
