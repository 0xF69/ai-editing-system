import unittest
from unittest.mock import Mock, patch
import json
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

import production_local_repair as repair
import production_shot_evidence as source


class TestSourceCut(unittest.TestCase):
    def setUp(self):
        self.report=source.source_ranges(dict(takes=[
            dict(kind='action',first=1,last=8,visual='提起',before='落地',after='离地'),
            dict(kind='detail',first=9,last=11,visual='提手',before='握住',after='握住')],
            texts=[dict(kind='claim',first=6,last=7,text='承重120斤'),
                   dict(kind='mark',first=0,last=11,text='作者')]),10,12,11)
        self.shot=dict(start=10,end=12)

    def test_cut_must_show_start_and_result_of_the_action(self):
        for a,b in [(10.4,12),(10,11.2)]:
            out=source.check_cut(dict(start=a,end=b),self.report,3,[], 'action')
            self.assertIn('起势和结果',out['issues'][0])
        self.assertTrue(source.check_cut(self.shot,self.report,3,[], 'action')['actions'])
        self.assertFalse(source.check_cut(dict(start=11.52,end=11.96),self.report,3,[], 'detail')['issues'])

    def test_text_overlap_uses_final_clock_and_preserves_marks(self):
        v=source.check_cut(self.shot,self.report,3,[(4,4.4,'拎着就走')],'action')
        self.assertEqual(v['conflicts'],[dict(text='承重120斤',start=4,end=4.333)])
        self.assertFalse(source.check_cut(self.shot,self.report,3,[(4,4.4,'承重120斤')],'action')['conflicts'])
        self.assertTrue(source.check_cut(self.shot,self.report,3,[(3,3.8,'承重120斤')],'action')['conflicts'])

    def test_an_unrelated_complete_action_cannot_stand_in_for_a_jump(self):
        report=source.source_ranges(dict(takes=[
            dict(kind='action',first=0,last=3,visual='站上椅子',before='脚在地上',after='站稳'),
            dict(kind='action',first=4,last=8,visual='跳下椅子',before='屈膝',after='着地')],texts=[]),0,2,11)
        match=dict(shot=1,required=[1],missing='')
        for mode in ('action','detail',None):
            cut=source.check_cut(dict(start=0,end=1.2),report,0,[],mode,match)
            self.assertTrue(any('跳下椅子' in issue for issue in cut['issues']))
        # The nominal out-point is past 1.333s but the final encoded frame starts at 1.32s.
        self.assertTrue(source.check_cut(dict(start=0,end=1.35),report,0,[],'action',match)['issues'])
        self.assertFalse(source.check_cut(dict(start=0,end=1.4),report,0,[],'action',match)['issues'])

    def test_local_ocr_places_old_words_before_the_cut_and_keeps_separate_appearances(self):
        raw=dict(source_range=[1,3],ocr=[
            dict(at=0,text=['源头工厂','买它']),dict(at=.25,text=['源头工厂']),
            dict(at=.5,text=['打开看看']),dict(at=.75,text=['打开看看']),dict(at=1.5,text=['源头工厂'])],
            texts=[dict(kind='claim',text='源头工厂',start=1,end=3),dict(kind='speech',text='打开看看',start=1,end=3),
                   dict(kind='claim',text='买它',start=1,end=3)],takes=[])
        fixed=source.caption_clock(raw)
        self.assertEqual([(s['start'],s['end']) for s in fixed['texts'] if s['text']=='源头工厂'],[(1,1.5),(2.5,2.75)])
        checked=source.check_cut(dict(start=1.5,end=2),fixed,0,[(0,.5,'打开看看')],None)
        self.assertFalse(checked['conflicts'])
        self.assertEqual(checked['confirmed_source_captions'],[dict(text='打开看看',start=0,end=.25)])
        self.assertFalse(source.check_cut(dict(start=1.5,end=2),fixed,0,[(0,.5,'一起打开看看')],None)['confirmed_source_captions'])
        self.assertEqual(raw['texts'][0]['end'],3)

    def test_fitting_frames_keeps_action_identity_and_new_crop_is_checked_independently(self):
        shot=dict(self.shot,cut_use='action',sha256='a'*64,action_title={'text':'提起来'})
        cfg=dict(protocol='openai-compatible',base_url='https://api.deepseek.com')
        lines=[(0,1,'提起来')]
        with patch.object(source.deepseek_api,'request',return_value=dict(shots=[dict(shot=1,required=[0],missing='')])) as ask:
            match=source.match_actions(cfg,[shot],[self.report],lines)[0]
            prior={match['basis']:match}
            reused=source.match_actions(cfg,[dict(shot,end=11.92)],[self.report],lines,prior)
            self.assertTrue(reused[0]['reused'])
            self.assertEqual(ask.call_count,1)
            source.match_actions(cfg,[dict(shot,framing={'x':5})],[self.report],lines,prior)
            self.assertEqual(ask.call_count,2)

    def test_sentence_tail_does_not_require_an_already_seen_action_a_second_time(self):
        shots=[dict(start=0,end=1,sha256='a'*64,cut_use='action'),
               dict(start=1,end=2,sha256='a'*64,cut_use='action',action_title={'text':'装袋收好'})]
        cfg=dict(protocol='openai-compatible',base_url='https://api.deepseek.com')
        answer=dict(shots=[dict(shot=i,required=[],missing='') for i in (1,2)])
        lines=[(.25,1.01,'把椅子折起来'),(1.4,1.44,'看')]
        with patch.object(source.deepseek_api,'request',return_value=answer) as ask:
            source.match_actions(cfg,shots,[self.report]*2,lines)
        prompt=json.loads(ask.call_args.args[1].splitlines()[-1])
        self.assertEqual([entry['text'] for entry in prompt[0]['speech']],['把椅子折起来'])
        self.assertEqual([entry['text'] for entry in prompt[1]['speech']],['看'])
        self.assertEqual(prompt[1]['title'],'装袋收好')

    def test_matching_knows_which_detail_covers_the_entire_current_cut(self):
        detail=dict(kind='detail',start=12.45,last_frame=13.21,end=13.25,visual='布边仍露在黑色袋口',
                    before='已压进袋内',after='袋口仍开')
        report=dict(takes=[detail])
        shots=[dict(start=12.46,end=13.25,sha256='a'*64,cut_use='detail',action_title={'text':'收好大小'}),
               dict(start=13.26,end=13.80,sha256='a'*64,cut_use='detail')]
        cfg=dict(protocol='openai-compatible',base_url='https://api.deepseek.com')
        answer=dict(shots=[dict(shot=i,required=[],missing='') for i in (1,2)])
        with patch.object(source.deepseek_api,'request',return_value=answer) as ask:
            source.match_actions(cfg,shots,[report]*2,[])
        questions=json.loads(ask.call_args.args[1].splitlines()[-1])
        self.assertEqual(questions[0]['visible_details'],[{k:detail[k] for k in ('visual','before','after')}])
        self.assertEqual(questions[1]['visible_details'],[])

    def test_zero_and_zero_point_zero_reuse_existing_source_observation(self):
        cfg=dict(provider='local',model='v',base_url='local')
        shot=dict(start=0,end=4.44,sha256='a'*64)
        ident=[3,source.RATE,source.PROMPT,shot['sha256'],[0,4.44],None,'local','v','local']
        key=hashlib.sha256(json.dumps(ident,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        with TemporaryDirectory() as folder,patch.object(source,'CACHE',Path(folder)):
            old=Path(folder)/key[:2]/(key+'.json')
            old.parent.mkdir();old.write_text('旧观察')
            a=source.cache_file(shot,cfg)
            b=source.cache_file(dict(shot,start=0.0),cfg)
            self.assertEqual(a,b)
            self.assertEqual(a.read_text(),'旧观察')

    def test_one_uninterrupted_source_can_cross_an_edit_boundary_but_not_a_crop_or_jump(self):
        shots=[dict(start=0,end=.061,sha256='other'),dict(start=10.14,end=11.71,sha256='same'),
               dict(start=11.71,end=12.96,sha256='same')]
        required=dict(kind='action',start=11.333,last_frame=11.667,end=11.708,visual='起提')
        report=dict(takes=[required],texts=[])
        def errors():
            span=source.continuous_spans(shots)[2]
            return source.check_cut(shots[2],report,1.64,[],'action',dict(required=[0],missing=''),continuous=span)['issues']
        self.assertFalse(errors())
        shots[2]['framing']=dict(x=5)
        self.assertTrue(errors())
        del shots[2]['framing']
        shots[2]['start']+=.12
        self.assertTrue(errors())


class TestLocalRepair(unittest.TestCase):
    def setUp(self):
        self.cuts=[dict(asset_id=i,sha256=f'h{i}',start=1,end=3,copy='',subtitle_position='top')
                   for i in range(3)]
        self.previous=[dict(c,timeline_start=2*i,timeline_end=2*(i+1)) for i,c in enumerate(self.cuts)]
        self.base=dict(render_id=4,editable=[2],manifest=dict(shots=self.previous))
        self.prompt=dict(editable=[2],previous_outline=dict(shots=self.cuts))
        self.patch=dict(replacements={'2':[dict(self.cuts[1],start=0,end=1),dict(self.cuts[1],start=5,end=6)]})

    def test_half_open_review_ranges_and_named_boundary_spill(self):
        cases=[(2,4,'重剪',[2]),(1.96,2.4,'S02 开头要改',[2]),(1.5,2.5,'转场',[1,2]),
               (2,2,'该处字幕',[2]),(6,6,'片尾',[3])]
        for a,b,text,expected in cases:
            with self.subTest(a=a,b=b):
                self.assertEqual(repair.affected(self.previous,[dict(start=a,end=b,problem=text)]),expected)

    def test_retains_other_shots_and_checks_their_timing(self):
        out,kept=repair.apply(self.prompt,self.patch)
        self.assertEqual(kept,{1:1,3:4})
        self.assertEqual(repair.verify(self.base,out,kept)['kept'],kept)
        out['shots'][2]=dict(out['shots'][2],end=6.12)
        with self.assertRaisesRegex(ValueError,'保持在'):
            repair.verify(self.base,out,kept)

    def test_out_of_scope_and_sound_changes_are_rejected(self):
        with self.assertRaisesRegex(ValueError,'镜号'):
            repair.apply(self.prompt,dict(replacements={'1':[],**self.patch['replacements']}))
        plan,kept=repair.apply(self.prompt,self.patch)
        plan['voice_timeline']=[dict(start=0,end=.5,final_start=0,transcript='错配',sha256='a')]
        with self.assertRaisesRegex(ValueError,'原声'):
            repair.verify(self.base,plan,kept)

    def test_long_shot_bound_voice_moves_with_its_picture(self):
        voice=dict(sha256='original',start=0,end=1,transcript='看架子')
        self.previous[2].update(narration=voice,copy='看架子')
        self.cuts[2].update(narration=voice,copy='看架子')
        self.base['manifest']['duration']=181.6
        plan,kept=repair.apply(self.prompt,self.patch)
        plan['shots'][2]=dict(plan['shots'][2],end=5.6)
        self.assertEqual(repair.verify(self.base,plan,kept)['kept'],kept)
        plan['shots'][-1]['narration']=dict(voice,sha256='different')
        with self.assertRaisesRegex(ValueError,'原声|对白'):
            repair.verify(self.base,plan,kept)
        plan['shots'][-1]['narration']=voice
        plan['voice_timeline']=[dict(voice,final_start=0)]
        with self.assertRaises(ValueError):
            repair.verify(self.base,plan,kept)

    def test_a_caption_only_receipt_keeps_the_underlying_cut_and_voice(self):
        plan,kept=repair.apply(self.prompt,self.patch)
        base=dict(self.base,caption_only=[1])
        checked=repair.verify(base,plan,kept)
        self.assertEqual((checked['kept'],checked['subtitle_only']),({3:4},{1:1}))
        plan['shots'][0]=dict(plan['shots'][0],sha256='different')
        with self.assertRaisesRegex(ValueError,'画面、字幕或对白改变'):
            repair.verify(base,plan,kept)

    def test_additional_av_receipt_is_bound_to_this_internal_export(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            manifest=dict(duration=6,scope='internal',shots=self.previous,script_trace=str(root/'script.json'))
            (root/'script.json').write_text(json.dumps(dict(outline=self.prompt['previous_outline'])))
            main=dict(id=4,manifest_path=str(root/'manifest.json'),sha256='same-export',decision='rework',
                      issues=json.dumps([dict(start=2,end=4,problem='S2 动作不完整')]))
            db=Mock()
            db.execute.return_value.fetchone.return_value=main
            def receipt(name,start,end,sha='same-export'):
                (root/name).write_text(json.dumps(dict(export_sha256=sha,issues=[dict(start=start,end=end,problem='复审发现问题')])))
            (root/'manifest.json').write_text(json.dumps(manifest))
            receipt('internal-caption-review.json',4,6)
            receipt('internal-av-supplement.json',0,2)
            actual=repair.previous(db,23)
            self.assertEqual((actual['editable'],actual['caption_only']),([1,2],[3]))
            receipt('internal-av-supplement.json',0,2,'different-export')
            with self.assertRaisesRegex(ValueError,'指纹'):
                repair.previous(db,23)
            receipt('internal-av-supplement.json',5,7)
            with self.assertRaisesRegex(ValueError,'时段'):
                repair.previous(db,23)
            (root/'manifest.json').write_text(json.dumps(dict(manifest,scope='production')))
            self.assertEqual(repair.previous(db,23)['editable'],[2])

    def test_fractional_phase_cannot_add_one_frame_to_a_protected_closing_shot(self):
        base=[dict(start=0,end=1.47,timeline_start=0,timeline_end=1.48,sha256='a',inventory_index=0),
              dict(start=10,end=10.53,timeline_start=1.48,timeline_end=2,sha256='b',inventory_index=1)]
        shots=[dict(base[0],end=1.49667),dict(base[1])]
        old=dict(manifest=dict(shots=base))
        self.assertEqual(round((shots[0]['end']+.53)*25),51)
        self.assertEqual(repair.align_locked_frames(old,shots,{2:2},[dict(end=4),dict(end=12)]),
                         [dict(shot=1,old_end=1.49667,end=1.47)])
        self.assertEqual(shots[1],base[1])
        self.assertEqual(round((shots[0]['end']+.53)*25),50)
        shots[0]['end']=1.55
        self.assertFalse(repair.align_locked_frames(old,shots,{2:2},[dict(end=4),dict(end=12)]))
