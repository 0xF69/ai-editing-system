"""Production rules exercised against a disposable on-disk ledger."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app
import production as p
import production_autoreview as ar
import production_notes


class Workflow(unittest.TestCase):
    def test_same_voice_over_different_picture_cuts_has_the_same_script(self):
        def segment(text,start,end):
            return dict(copy='',narration_mode='timeline',cues=[dict(text=text,start=start,end=end)])
        self.assertEqual(p.script_text([segment('看这里',0,2),segment('看这里',2,3)]),'看这里')
        self.assertEqual(p.script_text([segment('看这里',0,3)]),'看这里')

    def test_exact_duration_accepts_float_noise_but_rejects_a_missing_frame(self):
        for seconds in (29.999999999999996,30.000000000000004):
            self.assertEqual(p.duration_class(seconds,(30,30,None)),'标准版')
        for seconds in (29.96,30.04):
            with self.assertRaises(ValueError):
                p.duration_class(seconds,(30,30,None))

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for module, name, value in [(app,'DATA',self.root),(app,'DB',self.root/'db'),
                                    (p,'OUTPUT',self.root/'production')]:
            override=patch.object(module,name,value)
            override.start()
            self.addCleanup(override.stop)
        p.OUTPUT.mkdir()
        app.initialize()
        self.inputs=dict(stage='regular',target=3,product='水壶',sku='flask',basis='测试',
                         source='测试输入',observed_at='2026-11-16',batch_id=1)
        with app.connect() as db:
            db.execute("INSERT INTO batches(name,path,status) VALUES('测试','','indexed')")
            batch=p.create(db,self.inputs)
            db.execute("INSERT INTO production_runs VALUES(?,'running','',null)",(batch['id'],))
        self.batch=batch['id']
        self.ids=[item['id'] for item in batch['items']]

    def version(self,item,number,seconds=190,copy=None):
        out=p.OUTPUT/f'{item}-{number}.mp4'
        out.write_text(f'fixture {item}-{number}')
        with app.connect() as db:
            version=db.execute("""INSERT INTO production_renders(item_id,output_path,sha256,duration,materials,manifest_path)
                VALUES(?,?,?,?,?,'fixture')""",(item,str(out),p.digest(out),seconds,json.dumps([dict(copy=copy or str(item))]))).lastrowid
            db.execute("UPDATE production_items SET status='awaiting_review' WHERE id=?",(item,))
        return version

    def decision(self,item,version,choice):
        with app.connect() as db:
            return p.review(db,dict(item_id=item,render_id=version,decision=choice,score=80,
                notes='fixture',reviewer='测试',checks=dict.fromkeys(p.CHECKS,True),
                issues=[] if choice=='pass' else [dict(start=0,end=1,problem='补充镜头')]))

    def test_retry_after_unreadable_review_keeps_the_same_export(self):
        item=self.ids[0]
        version=self.version(item,1)
        with app.connect() as db:
            db.execute("UPDATE production_items SET status='hold' WHERE id=?",(item,))
            db.execute("INSERT INTO model_configs VALUES(1,'test','local','mock','独立复审','provider-native','NONE')")
        with patch.object(app,'produce') as render,patch.object(ar,'run',return_value=dict(status='pass')) as review:
            result=app.produce_and_review(dict(item_id=item))
            render.assert_not_called()
            review.assert_called_once_with(app.connect,item,version)
            self.assertEqual(result['render_id'],version)

    def test_fourth_export_can_finish_a_missing_review_after_explicit_resume(self):
        item=self.ids[0]
        for n in range(1,4):
            self.decision(item,self.version(item,n),'rework')
        fourth=self.version(item,4)
        manifest=self.root/'source-list.json'
        manifest.write_text('{}')
        with app.connect() as db:
            db.execute("UPDATE production_items SET status='hold' WHERE id=?",(item,))
            db.execute("UPDATE production_runs SET state='waiting'")
            db.execute("UPDATE production_batch_options SET scope='internal'")
            db.execute("INSERT INTO model_configs VALUES(1,'test','','mock','脚本创作','codex-login','')")
        with patch.object(app.threading,'Thread'):
            app.start_production_run(dict(id=self.batch,manifest_path=str(manifest)))
        with app.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM production_items WHERE id=?',(item,)).fetchone()[0],'awaiting_review')
        with patch.object(app,'produce') as render,patch.object(ar,'run',return_value=dict(status='hold')) as judge:
            app.produce_and_review(dict(item_id=item))
            judge.assert_called_once_with(app.connect,item,fourth)
            render.assert_not_called()

    def test_bad_script_gets_one_validation_retry_before_any_render(self):
        traces=[]
        def invalid(db,batch,item,path,history,templates,plan,*,reference_speech,trace_path):
            trace_path.parent.mkdir(exist_ok=True)
            trace_path.write_text('{"outline":{"shots":[{"index":12}]}}')
            if traces:
                self.assertEqual(history[-1]['validation_error'],'原声编号错误')
            traces.append(trace_path)
            raise ValueError('原声编号错误')
        with patch.object(app.production_planner,'prepare',side_effect=invalid),patch('production_render.render_item') as render:
            with self.assertRaisesRegex(ValueError,'原声编号错误'):
                app.produce(dict(item_id=self.ids[0],manifest_path='fixture'),batch_worker=True)
            self.assertEqual(len(set(traces)),2)
            render.assert_not_called()

    def test_wrong_action_is_returned_to_the_planner_before_rendering(self):
        with app.connect() as db:
            p.set_item_duration(db,dict(item_id=self.ids[0],min_seconds=9,max_seconds=12))
        def plan(db,batch,item,path,history,templates,supplied,*,reference_speech,trace_path):
            trace_path.parent.mkdir(exist_ok=True)
            trace_path.write_text('{"outline":{"shots":[{"index":0}]}}')
            if history:
                self.assertIn('起身太晚',history[-1]['validation_error'])
            return dict(shots=[dict(start=2,end=11)])
        with patch.object(production_notes,'style',return_value=dict(short_action_sync='required')), \
                patch.object(app.production_planner,'prepare',side_effect=plan), \
                patch('production_action_sync.verify',side_effect=ValueError('起身太晚')) as check, \
                patch('production_render.render_item') as render:
            with self.assertRaisesRegex(ValueError,'起身太晚'):
                app.produce(dict(item_id=self.ids[0],manifest_path='fixture'),batch_worker=True)
            self.assertEqual(check.call_count,2)
            render.assert_not_called()

    def test_restarting_batch_distinguishes_missing_review_from_requested_rework(self):
        a,b,c=self.ids
        self.version(a,1)
        self.decision(b,self.version(b,1),'rework')
        manifest=self.root/'manifest.json'
        manifest.write_text('{}')
        with app.connect() as db:
            db.execute("UPDATE production_items SET status='hold' WHERE batch_id=?",(self.batch,))
            db.execute("UPDATE production_runs SET state='waiting' WHERE batch_id=?",(self.batch,))
            for purpose,protocol in [('独立复审','provider-native'),('脚本创作','openai-compatible')]:
                db.execute("INSERT INTO model_configs VALUES(NULL,'test','local','mock',?,?,'NONE')",(purpose,protocol))
        with patch.object(app.threading,'Thread'):
            app.start_production_run(dict(id=self.batch,manifest_path=str(manifest)))
        with app.connect() as db:
            self.assertEqual(dict(db.execute('SELECT id,status FROM production_items')),
                             {a:'awaiting_review',b:'rework',c:'waiting'})

    def test_ordinary_batch_does_not_depend_on_pilot_and_candidate_must_match(self):
        with app.connect() as db:
            self.assertEqual(len(p.create(db,self.inputs)['items']),3)
            db.execute("INSERT INTO candidates VALUES(1,'test','水壶','url','test','test')")
            with self.assertRaisesRegex(ValueError,'名称'):
                p.create(db,dict(self.inputs,stage=1,product='月亮椅',candidate_id=1))
            with self.assertRaisesRegex(ValueError,'参考片'):
                production_notes.freeze(db,self.batch,self.root,chair=True,payload={})

    def test_short_requires_prior_opt_in_and_cannot_be_reclassified_after_export(self):
        a,b,_=self.ids
        with app.connect() as db:
            p.set_item_duration(db,dict(item_id=b,min_seconds=115,max_seconds=125,short_min=75))
        with self.assertRaisesRegex(ValueError,'任务允许'):
            self.decision(a,self.version(a,1,80),'pass')
        rid=self.version(b,1,80)
        with app.connect() as db:
            with self.assertRaisesRegex(ValueError,'已有导出'):
                p.set_item_duration(db,dict(item_id=b,short_min=1))
        self.decision(b,rid,'pass')
        with app.connect() as db:
            row=p.overview(db)['batches'][0]
            self.assertEqual((row['passed'],row['deliverable'],row['items'][1]['duration_class']),(1,1,'短版'))
            (p.OUTPUT/f'{b}-1.mp4').write_text('changed')
            self.assertEqual(p.overview(db)['batches'][0]['deliverable'],0)
            (p.OUTPUT/f'{b}-1.mp4').unlink()
            self.assertEqual(p.overview(db)['batches'][0]['items'][1]['delivery_issue'],'成片文件缺失')

    def test_fourth_review_after_restart_holds_item_and_queue_continues(self):
        a,b,c=self.ids
        for n in (1,2,3):
            self.assertEqual(self.decision(a,self.version(a,n),'rework')['status'],'rework')
        latest=self.version(a,4)
        # Restart with an exported fourth version waiting for its editorial decision.
        app.initialize()
        with app.connect() as db:
            db.execute("INSERT INTO model_configs VALUES(1,'test','local','mock','独立复审','provider-native','NONE')")
        def produce(data,*,batch_worker=False):
            self.assertTrue(batch_worker)
            i=data['item_id']
            if i==b:
                raise ValueError('缺本款素材')
            self.assertEqual(i,c)
            return dict(item_id=i,render_id=self.version(c,1),status='awaiting_review')
        def judge(connect,i,rid):
            if i==a:
                self.assertEqual(rid,latest)
            return self.decision(i,rid,'rework' if i==a else 'pass')
        with patch.object(app,'produce',side_effect=produce),patch.object(ar,'run',side_effect=judge):
            app.run_production_batch(self.batch,'fixture')
            app.run_production_batch(self.batch,'fixture')
        with app.connect() as db:
            rows=db.execute('SELECT status FROM production_items ORDER BY id').fetchall()
            self.assertEqual([r[0] for r in rows],['hold','hold','passed'])
            self.assertEqual(p.render_count(db,a),4)
            self.assertEqual(db.execute('SELECT count(*) FROM production_reviews WHERE item_id=?',(a,)).fetchone()[0],4)
            self.assertEqual(db.execute('SELECT reason FROM production_item_errors WHERE item_id=?',(b,)).fetchone()[0],'缺本款素材')

    def test_model_rate_limit_and_invalid_media_have_different_scope(self):
        from urllib.error import HTTPError
        self.assertTrue(p.shared_model_failure(HTTPError('local',429,'rate',{},None)))
        self.assertFalse(p.shared_model_failure(HTTPError('local',413,'large',{},None)))

    def test_two_differences_required_for_each_prior_version(self):
        three=[dict(at=t,visual='画面证据',audio='声音证据') for t in (0,1,2)]
        value=dict(decision='pass',notes='测试',comparisons=[dict(render_id=9,finding='测试',
            differences=dict(visuals='更换关键镜头'))],observations=three,shot_checks=[])
        with self.assertRaisesRegex(ValueError,'两处差异'):
            ar._findings(value,3,[{'id':9}],[])
        value['comparisons'][0]['differences']['opening']='从折叠演示改为提问'
        self.assertIn('测试',ar._findings(value,3,[{'id':9}],[]))

    def test_shared_failure_leaves_other_items_queued(self):
        with patch.object(app,'produce_and_review',side_effect=p.ServiceUnavailable('模型离线')) as call:
            app.run_production_batch(self.batch,'fixture')
        self.assertEqual(call.call_count,1)
        with app.connect() as db:
            self.assertEqual(tuple(db.execute('SELECT state,message FROM production_runs').fetchone()),('waiting','模型离线'))
            self.assertEqual(db.execute("SELECT count(*) FROM production_items WHERE status='waiting'").fetchone()[0],3)

    def test_internal_scope_keeps_the_requested_voice_and_frozen_style(self):
        import knowledge
        vault=self.root/'vault'
        style=vault/(production_notes.DEFAULT_STYLE+'.md')
        style.parent.mkdir(parents=True)
        body='---\nvoice_mode: recorded\nopening_title: required\nshort_dialogue_gap_seconds: 2\n---\n# 商场风格\n真人原声，红黄大字。'
        style.write_text(body)
        with patch.object(knowledge,'VAULT',vault),app.connect() as db:
            batch=p.create(db,dict(self.inputs,scope='internal',narration_mode='auto'))
            production_notes.freeze(db,batch['id'],self.root,chair=False,payload={})
            selected=production_notes.context(db,batch['id'])['style']
            self.assertEqual(selected['voice_mode'],'recorded')
            self.assertEqual(selected['opening_title'],'required')
            self.assertEqual(selected['short_dialogue_gap_seconds'],2)
            self.assertEqual(p.batch_options(db,batch['id'])['narration_mode'],'auto')
            style.write_text('# 后续修改的风格')
            self.assertEqual(production_notes.style(db,batch['id'])['body'],body)

    def test_recorded_voice_style_rejects_silent_configuration(self):
        import knowledge
        vault=self.root/'vault'
        style=vault/(production_notes.DEFAULT_STYLE+'.md')
        style.parent.mkdir(parents=True)
        style.write_text('---\nvoice_mode: recorded\n---\n# 真人原声')
        with patch.object(knowledge,'VAULT',vault),app.connect() as db:
            batch=p.create(db,dict(self.inputs,scope='internal',narration_mode='none'))
            with self.assertRaisesRegex(ValueError,'真人原声'):
                production_notes.freeze(db,batch['id'],self.root,chair=False,payload={})
            self.assertIsNone(db.execute('SELECT snapshot FROM production_context WHERE batch_id=?',
                                        (batch['id'],)).fetchone())

    def test_style_check_is_required_only_for_batches_that_froze_a_style(self):
        item=self.ids[0]
        with app.connect() as db:
            db.execute('INSERT INTO production_context VALUES(?,?)',
                       (self.batch,json.dumps(dict(style=dict(note='测试风格',sha='test')))))
        render=self.version(item,1)
        payload=dict(item_id=item,render_id=render,decision='pass',score=90,notes='实际画面核对',
                     reviewer='测试',issues=[],checks=dict.fromkeys(p.CHECKS,True))
        with app.connect() as db:
            with self.assertRaisesRegex(ValueError,'风格模板'):
                p.review(db,payload)
            payload['checks']['style']=False
            with self.assertRaisesRegex(ValueError,'不能入库'):
                p.review(db,payload)
            payload['checks']['style']=True
            self.assertEqual(p.review(db,payload)['status'],'passed')

    def test_internal_mixed_batch_restart_limit_and_separate_library_count(self):
        with app.connect() as db:
            db.execute("UPDATE production_batch_options SET scope='internal',narration_mode='none' WHERE batch_id=?",(self.batch,))
        exhausted,missing,good=self.ids
        for n in (1,2,3):
            self.decision(exhausted,self.version(exhausted,n),'rework')
        fourth=self.version(exhausted,4)
        app.initialize()
        def produce(data,**kwargs):
            if data['item_id']==missing:
                raise ValueError('本条缺素材')
            self.assertEqual(data['item_id'],good)
            return dict(item_id=good,render_id=self.version(good,1),status='awaiting_review')
        def judge(connect,item,rid):
            self.assertEqual(rid,fourth if item==exhausted else rid)
            with connect() as db:
                return p.review(db,dict(item_id=item,render_id=rid,score=85,
                    decision='rework' if item==exhausted else 'pass',reviewer='技术测试，未听审',notes='fixture',
                    checks=dict(dict.fromkeys(p.CHECKS,True),rights=False),
                    issues=[dict(start=0,end=1,problem='字幕仍不匹配')] if item==exhausted else []))
        with patch.object(app,'produce',side_effect=produce),patch.object(ar,'run',side_effect=judge):
            app.run_production_batch(self.batch,'fixture')
        with app.connect() as db:
            batch=p.overview(db)['batches'][0]
            self.assertEqual([i['status'] for i in batch['items']],['hold','hold','passed'])
            self.assertEqual((batch['passed'],batch['deliverable'],batch['internal_passed'],batch['internal_deliverable']),(0,0,1,1))
            self.assertEqual(p.render_count(db,exhausted),4)

    def test_restart_only_resumes_recorded_running_batch(self):
        with app.connect() as db:
            db.execute("INSERT INTO production_run_inputs VALUES(?,'/fixture','sha')",(self.batch,))
        with patch.object(app.threading,'Thread') as worker:
            app.resume_production_runs()
            self.assertEqual(worker.call_args.kwargs['args'],(self.batch,'/fixture','sha'))
            worker.return_value.start.assert_called_once()
        with app.connect() as db:
            db.execute("UPDATE production_runs SET state='waiting'")
        with patch.object(app.threading,'Thread') as worker:
            app.resume_production_runs()
            worker.assert_not_called()

    def test_explicit_start_resumes_repaired_holds_but_keeps_four_version_limit(self):
        exhausted,missing,repair=self.ids
        for n in range(1,5):
            self.decision(exhausted,self.version(exhausted,n),'rework')
        self.decision(repair,self.version(repair,1),'hold')
        manifest=self.root/'new-inputs.json'
        manifest.write_text('{}')
        with app.connect() as db:
            db.execute("UPDATE production_items SET status='hold' WHERE id=?",(missing,))
            db.execute("UPDATE production_runs SET state='waiting'")
            db.execute("UPDATE production_batch_options SET scope='internal',narration_mode='none'")
            db.execute("INSERT INTO model_configs VALUES(1,'本机','','mock','脚本创作','codex-login','')")
        with patch.object(app.threading,'Thread') as worker:
            app.start_production_run(dict(id=self.batch,manifest_path=str(manifest)))
            worker.return_value.start.assert_called_once()
        with app.connect() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT status FROM production_items ORDER BY id')],
                             ['hold','waiting','rework'])

    def test_older_duplicate_is_detected_and_compared(self):
        with app.connect() as db:
            db.execute("INSERT INTO production_items(batch_id,number) VALUES(?,4)",(self.batch,))
            last=db.execute('SELECT max(id) FROM production_items').fetchone()[0]
            p.set_item_duration(db,dict(item_id=last,min_seconds=180,max_seconds=240))
        for i in self.ids:
            self.decision(i,self.version(i,1,copy='开盖喝水' if i==self.ids[0] else str(i)),'pass')
        with self.assertRaisesRegex(ValueError,'相同脚本'):
            self.decision(last,self.version(last,1,copy='开盖，喝水。'),'pass')
        with app.connect() as db:
            prior=p.previous_passes(db,self.batch,last)
        summaries,closest=ar.comparison_material([dict(copy='开盖喝水')],prior)
        self.assertEqual(len(summaries),3)
        self.assertEqual(closest[0]['item_id'],self.ids[0])
        Path(closest[0]['output_path']).unlink()
        summaries,closest=ar.comparison_material([dict(copy='开盖喝水')],prior)
        self.assertEqual((len(summaries),len(closest)),(3,2))
        self.assertNotIn(self.ids[0],[r['item_id'] for r in closest])
