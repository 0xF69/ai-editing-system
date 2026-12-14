import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from production_planner import prepare


class SourceSelection(unittest.TestCase):
    def test_visual_voice_music_and_text_can_come_from_separate_sources(self):
        with tempfile.TemporaryDirectory() as temp, sqlite3.connect(':memory:') as db:
            db.row_factory=sqlite3.Row
            db.executescript("CREATE TABLE assets(id,batch_id,path,width,height,duration,status); INSERT INTO assets VALUES(7,1,'visual.mp4',720,1280,20,'ready')")
            shot=dict(asset_id=7,sku='chair',ai_generated=True,native_vertical=True,ai_evidence='生成方 A 交付原片',source='A',rights_evidence='许可 A',sha256='a'*64,visual='收拢',start=5,end=13)
            audio=dict(source='B',rights_evidence='许可 B',path='B.wav',sha256='b'*64,start=65,end=69,transcript='看它怎样收起来。')
            music=dict(source='C',rights_evidence='许可 C',path='C.wav',sha256='c'*64,start=10,end=16,description='轻音乐')
            copy=dict(source='D',rights_evidence='许可 D',text=audio['transcript'])
            manifest=dict(sku='chair',shots=[shot],narration_sources=[audio],music_sources=[music],copy_sources=[copy])
            path=Path(temp)/'selection.json'
            cut=dict(index=0,start=6,end=12,narration_index=0,music_index=0,copy_index=0,copy=copy['text'],subtitle_position='top')
            def run():
                path.write_text(json.dumps(manifest))
                return prepare(db,dict(sku='chair',product='椅',batch_id=1),dict(number=1),path,[],[],dict(shots=[cut]))['shots'][0]
            result=run()
            self.assertEqual((result['start'],result['narration']['start'],result['music']['start']),(6,65,10))
            self.assertEqual(result['copy_source'],copy)
            cut['copy']='另一句'
            with self.assertRaises(ValueError): run()
            cut['copy']=copy['text']
            shot['live_action']=True
            self.assertTrue(run()['live_action'])


class EditorialPlan(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE assets(id,batch_id,path,width,height,duration,status);
            INSERT INTO assets VALUES(1,1,'chair.mp4',720,1280,20,'ready');
            INSERT INTO assets VALUES(2,1,'chair-copy.mp4',720,1280,20,'ready');
        """)
        self.path = Path(temp.name)/'manifest.json'
        shot = dict(asset_id=1, sku='fold', visual='双手向内合拢左右椅架', start=0, end=8,
                    source='原片 A', rights_evidence='混剪商用授权 A', sha256='a'*64,
                    ai_evidence='生成记录 A', native_vertical=True, ai_generated=True)
        self.catalog = [shot, dict(shot, asset_id=2, start=3, end=12, visual='把合拢的椅架装入收纳袋')]
        self.cuts = [
            dict(index=0, start=1, end=5, copy='两边向中间收。', copy_intent='告诉观众从哪处开始收。',
                 visual_support='两手分别握住两侧，朝中间合拢。', transition='从两只手开始收拢的瞬间开场。'),
            dict(index=1, start=5, end=9, copy='收起后放进袋里。', copy_intent='回答收拢后怎么带走。',
                 visual_support='镜头里合拢的椅架进入袋口。', transition='顺着前镜的收拢动作，接椅架入袋。')
        ]

    def plan(self, manual=False, refs=()):
        self.path.write_text(json.dumps(dict(sku='fold', shots=self.catalog)))
        outline = dict(shots=self.cuts)
        with patch('production_planner.script', return_value=outline) as model:
            result = prepare(self.db, dict(sku='fold', product='椅', batch_id=1), dict(number=1),
                             self.path, [], [], outline if manual else None, reference_speech=refs)
        if not manual:
            self.assertEqual(model.call_args.args[1]['inventory'][1]['asset_id'], self.catalog[1]['asset_id'])
        return result['shots']

    def test_automatic_reasons_stay_with_the_selected_source_and_range(self):
        for index, shot in enumerate(self.plan()):
            self.assertEqual(shot['inventory_index'], index)
            self.assertEqual(shot['asset_id'], self.catalog[index]['asset_id'])
            self.assertEqual(shot['visual'], self.catalog[index]['visual'])
            for field in ('start','end','copy_intent','visual_support','transition'):
                self.assertEqual(shot[field], self.cuts[index][field])

    def test_cut_numbers_do_not_replace_explicit_inventory_indices(self):
        self.cuts.reverse()
        for n,cut in enumerate(self.cuts):
            cut['inventory_index'],cut['index']=cut['index'],n
        self.assertEqual([s['asset_id'] for s in self.plan()],[2,1])
        self.cuts[0]['inventory_index']=99
        with self.assertRaisesRegex(ValueError,'不存在'):
            self.plan()

    def test_opening_title_is_relative_to_the_cut_and_required_by_frozen_style(self):
        self.path.write_text(json.dumps(dict(sku='fold',shots=self.catalog)))
        batch=dict(sku='fold',product='椅',batch_id=1,style=dict(voice_mode='auto',opening_title='required'))
        cue=dict(text='收起来',color='red',position='top',start=0,end=1)
        args=(self.db,batch,dict(number=1),self.path,[],[],dict(shots=self.cuts))
        self.cuts[1]['action_title']=cue
        with self.assertRaisesRegex(ValueError,'前三秒'):
            prepare(*args)
        args[-1]['opening_title']=cue
        self.assertEqual(prepare(*args)['shots'][0]['action_title'],cue)
        args[-1].pop('opening_title')
        self.cuts[0]['action_title']=dict(cue,start=.5,end=2)
        self.assertEqual(prepare(*args)['shots'][0]['action_title'],self.cuts[0]['action_title'])
        self.cuts[0]['action_title']['end']=7
        with self.assertRaisesRegex(ValueError,'镜头内'):
            prepare(*args)

    def test_numbered_reference_comparison_preserves_the_frozen_words(self):
        ref = dict(reference_sha='r', lines=[dict(n=1,start=1.2,end=2.0,text='幸好昨天没买',shots=[2])])
        with self.assertRaisesRegex(ValueError, '缺少台词'):
            self.plan(refs=[ref])
        for cut in self.cuts:
            cut['sentence_comparisons'] = [dict(line=cut['copy'],reason='在动作之后给出结果',reference_sha='r',n=1)]
        self.assertEqual(self.plan(refs=[ref])[0]['sentence_comparisons'][0]['reference'],ref['lines'][0])
        self.cuts[0]['sentence_comparisons'][0]['n'] = 2
        with self.assertRaisesRegex(ValueError, '不在本批快照'):
            self.plan(refs=[ref])
        self.cuts[0]['sentence_comparisons'][0].update(n=None,reference_sha=None)
        self.assertNotIn('reference', self.plan(refs=[ref])[0]['sentence_comparisons'][0])

    def test_automatic_plan_requires_each_reason(self):
        for field in ('copy_intent','visual_support','transition'):
            for invalid in (None, '  ', '待补', 123):
                with self.subTest(field=field, invalid=invalid), patch.dict(self.cuts[1],{field:invalid}):
                    with self.assertRaisesRegex(ValueError,'第 2 镜缺少'):
                        self.plan()

    def test_whole_inventory_segment_does_not_need_a_cut_number_or_timestamps(self):
        self.cuts=[dict(self.cuts[1],inventory_index=1)]
        for key in ('index','start','end'):
            del self.cuts[0][key]
        shot=self.plan()[0]
        self.assertEqual((shot['inventory_index'],shot['start'],shot['end']),(1,3,12))
        self.cuts[0]['end']=6
        with self.assertRaisesRegex(ValueError,'同时给出'):
            self.plan()

    def test_title_only_reference_and_unmatched_spoken_sentence(self):
        ref=dict(reference_sha='r',lines=[dict(n=1,text='看看这把椅子')])
        self.cuts[0].update(copy='',action_title=dict(text='看款式',color='red',position='top',start=0,end=1),
                            sentence_comparisons=[dict(line='',reason='用标题提示观看整椅')])
        self.cuts[1].update(sentence_comparisons=[dict(line='另一段话',reason='测试错配')])
        with self.assertRaisesRegex(ValueError,'未完整覆盖实际口播'):
            self.plan(refs=[ref])
        self.cuts[1]['sentence_comparisons'][0]['line']=self.cuts[1]['copy']
        self.catalog[1]['narration']=dict(transcript=self.cuts[1]['copy'])
        self.assertEqual(self.plan(refs=[ref])[0]['sentence_comparisons'][0]['line'],'看款式')

    def test_model_declared_unfinished_subtitles_do_not_reach_export(self):
        self.cuts[0]['visual_support']='底部近景有织带，字幕第二、三句的动作时点需修正。'
        with self.assertRaisesRegex(ValueError,'自报字幕待修'):
            self.plan()

    def test_insufficient_unique_material_stops_before_script_model(self):
        self.path.write_text(json.dumps(dict(sku='fold',shots=self.catalog)))
        batch=dict(sku='fold',product='椅',batch_id=1,duration_rule=dict(min_seconds=13,max_seconds=20,short_min=None))
        args=(self.db,batch,dict(number=1),self.path,[],[])
        with patch('production_planner.script') as model:
            with self.assertRaisesRegex(ValueError,'12.000 秒'):
                prepare(*args)
            model.assert_not_called()
        batch['duration_rule']['short_min']=5
        batch['basis']='商场风格，保留这位主播的同期讲解'
        with patch('production_planner.script',return_value=dict(shots=self.cuts)) as model:
            self.assertEqual(len(prepare(*args)['shots']),2)
            model.assert_called_once()
            brief=model.call_args.args[1]
            self.assertEqual(brief['short_edit'],dict(min_seconds=5,max_seconds=12))
            self.assertEqual(brief['duration_rule']['min_seconds'],13)
            self.assertEqual(brief['batch_basis'],batch['basis'])

    def test_manual_legacy_plan_can_omit_all_reasons(self):
        self.cuts = [{key:cut[key] for key in ('index','start','end','copy')} for cut in self.cuts]
        self.assertEqual(len(self.plan(manual=True)), 2)

    def test_source_boundary_roundoff_does_not_reject_equivalent_model_timestamp(self):
        self.catalog[0]['start']=.1+.2
        self.cuts[0]['start']=.3
        self.assertEqual(self.plan()[0]['start'],self.catalog[0]['start'])
        self.cuts[0]['start']=.299
        with self.assertRaisesRegex(ValueError,'剪辑区间'):
            self.plan()

    def test_internal_repair_keeps_framing_cues_and_raw_model_trace(self):
        self.path.write_text(json.dumps(dict(sku='fold',shots=self.catalog)))
        cuts=[dict(c,subtitle_cues=[dict(start=0,end=4,text=c['copy'])],
                   framing=dict(x=0,y=0,width=360,height=1280)) for c in self.cuts]
        trace=self.path.parent/'attempt.json'
        args=(self.db,dict(sku='fold',product='椅',batch_id=1,scope='internal',narration_mode='none'),
              dict(number=1),self.path,[],[])
        with patch('production_planner.script',return_value=dict(shots=cuts)):
            result=prepare(*args,trace_path=trace)
        self.assertEqual(result['shots'][0]['framing'],cuts[0]['framing'])
        self.assertEqual(result['shots'][0]['subtitle_cues'],cuts[0]['subtitle_cues'])
        self.assertEqual(json.loads(trace.read_text())['outline']['shots'],cuts)
        with patch('production_planner.script',return_value=dict(shots=[],needed_material='缺少完整装袋过程')):
            with self.assertRaisesRegex(ValueError,'缺少完整装袋过程'):
                prepare(*args,trace_path=trace)

    def test_overlapping_selected_intervals_rejected_for_copied_and_same_files(self):
        self.cuts[1]['start'] = 4
        with self.assertRaisesRegex(ValueError,'重叠区间'):
            self.plan()
        self.catalog[1].update(asset_id=1, sha256='b'*64)
        with self.assertRaisesRegex(ValueError,'重叠区间'):
            self.plan()
        self.catalog[1]['asset_id'] = 2
        self.assertEqual(len(self.plan()), 2)

    def test_long_plan_can_split_one_inventory_entry_without_replaying_a_frame(self):
        self.db.execute('UPDATE assets SET duration=190 WHERE id=1')
        self.catalog[0]['end']=190
        self.cuts[0].update(index=0,start=5,end=95)
        self.cuts[1].update(index=0,start=95,end=185)
        self.path.write_text(json.dumps(dict(sku='fold',shots=self.catalog)))
        batch=dict(sku='fold',product='椅',batch_id=1,duration_rule=dict(min_seconds=180,max_seconds=240,short_min=None))
        def prepare_long():
            with patch('production_planner.script',return_value=dict(shots=self.cuts)):
                return prepare(self.db,batch,dict(number=1),self.path,[],[])['shots']
        self.assertEqual([(s['start'],s['end']) for s in prepare_long()],[(5,95),(95,185)])
        self.cuts[1]['start']=94.96
        with self.assertRaisesRegex(ValueError,'第 1 镜与第 2 镜.*重叠区间'):
            prepare_long()

    def test_continuous_track_selections_reference_inventory(self):
        track=dict(source='录音人',rights_evidence='授权',path='a.wav',sha256='c'*64,
                   start=8,end=10,transcript='收好就走。',cues=[dict(text='收好就走。',start=0,end=1.8)])
        music=dict(track,start=20,end=30,description='背景音乐')
        self.path.write_text(json.dumps(dict(sku='fold',shots=self.catalog,
              narration_sources=[track],music_sources=[music])))
        outline=dict(shots=self.cuts,voice_timeline=[dict(source_index=0,final_start=3,volume=.8,cues=[dict(text='收好就走。',start=.2,end=2)])],
                     bgm=dict(source_index=0,start=21,end=28.5))
        args=(self.db,dict(sku='fold',product='椅',batch_id=1),dict(number=1),self.path,[],[])
        with patch('production_planner.script',return_value=outline):
            plan=prepare(*args)
            self.assertEqual(plan['voice_timeline'],[dict(track,final_start=3,volume=.8)])
            self.assertEqual(plan['bgm'],dict(music,start=21,end=29))
            outline['bgm']['start']=16
            with self.assertRaisesRegex(ValueError,'区间'):
                prepare(*args)

    def test_registered_excerpt_uses_original_sound_and_rebinds_on_repair(self):
        from production_local_repair import source_index
        from production_render import registered_voice_excerpt
        cues=[dict(start=0,end=1.32,text='折叠后小巧便携，'),dict(start=1.32,end=2.4,text='拎着就走。')]
        audio=dict(sha256='c'*64,source='原声 B',rights_evidence='内部登记',path='B.wav',
                   start=23.48,end=25.88,transcript='折叠后小巧便携，拎着就走。',cues=cues)
        excerpt=registered_voice_excerpt(audio,[dict(text='拎着就走。',start=0,end=.6)])
        self.assertEqual((excerpt['start'],excerpt['end'],excerpt['cues']),(24.8,25.88,[dict(start=0,end=1.08,text='拎着就走。')]))
        self.assertEqual(source_index(excerpt,[audio],'narration'),0)
        self.assertIsNone(registered_voice_excerpt(audio,[dict(text='拎着')]))
        repeated=dict(audio,transcript='走走',cues=[dict(text='走',start=0,end=.9),dict(text='走',start=1,end=2)])
        self.assertIsNone(registered_voice_excerpt(repeated,[dict(text='走')]))

    def test_preflight_correction_changes_only_failed_shots(self):
        self.path.write_text(json.dumps(dict(sku='fold',shots=self.catalog)))
        error=dict(failed_shots=[2],validation_error='第二镜缺动作起势',invalid_outline=dict(shots=self.cuts))
        fix=dict(replacements={'2':[dict(self.cuts[1],start=5.5)]})
        with patch('production_planner.script',return_value=fix) as script:
            plan=prepare(self.db,dict(sku='fold',product='椅',batch_id=1),dict(number=1),self.path,[error],[])
        self.assertEqual(script.call_args.args[1]['repair']['stage'],'preflight')
        self.assertEqual([(s['start'],s['end']) for s in plan['shots']],[(1,5),(5.5,9)])
