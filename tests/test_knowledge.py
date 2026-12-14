import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import app
import knowledge as kb
from ranked_samples import recipe_scripts

class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base=Path(temp.name)
        self.vault=base/'vault'
        for mod,key,val in [(app,'DATA',base),(app,'DB',base/'db'),(kb,'VAULT',self.vault)]:
            change=patch.object(mod,key,val);change.start();self.addCleanup(change.stop)
        (self.vault/'制作模板').mkdir(parents=True)
        self.method=self.vault/'制作模板/验货.md';self.method.write_text('v1 起手读标牌')
        app.initialize()

    def test_retry_preserves_human_edits_and_frozen_template(self):
        with app.connect() as db:
            ctx=kb.capture(db,{'template':'制作模板/验货'})
            db.execute("INSERT INTO tasks VALUES(1,1,'试剪','验证',1,'waiting','待查',CURRENT_TIMESTAMP)")
            kb.attach(db,1,ctx);kb.record(db,1,app.DATA)
        self.method.write_text('v2 改成先看整袋')
        self.vault.rename(self.vault.with_name('offline'))
        kb.flush(app.connect)
        with app.connect() as db:
            r=db.execute('SELECT * FROM knowledge_events').fetchone()
            self.assertTrue(r['error']);self.assertEqual(r['synced'],0)
        self.vault.with_name('offline').rename(self.vault);kb.flush(app.connect)
        first=self.vault/(r['note']+'.md');self.assertIn('模板快照/修订',first.read_text());self.assertEqual(next(self.vault.glob('模板快照/*.md')).read_text(),'v1 起手读标牌')
        with first.open('a') as f:f.write('手工备注')
        with app.connect() as db:
            db.execute('UPDATE knowledge_events SET synced=0');kb.record(db,1,app.DATA)
            db.execute("UPDATE tasks SET status='pending',reason='缺少另一位拍摄者'")
            kb.record(db,1,app.DATA)
        kb.flush(app.connect)
        self.assertTrue(first.read_text().endswith('手工备注'))
        self.assertEqual(len(list(self.vault.glob('版本/*.md'))),1)
        failure=next(self.vault.glob('制作经验/*.md')).read_text()
        self.assertIn('缺少另一位拍摄者',failure);self.assertIn(r['note'],failure);self.assertNotIn('v2 改成',failure)

    def test_rejects_foreign_lead_wrong_note_folder_or_conflicting_reference(self):
        with app.connect() as db:
            db.execute("INSERT INTO source_leads VALUES(3,'123','标题','https://example.org')")
            for fields in ({'candidate_id':2,'lead_id':'123'},{'template':'商品/验货'},{'template':'制作模板/../验货'}):
                with self.subTest(fields=fields),self.assertRaises(ValueError):kb.capture(db,fields)
            self.assertEqual(kb.capture(db,{'candidate_id':3,'lead_id':'123'})['lead']['video_id'],'123')
            p=self.vault/'a.mp4';p.touch()
            (self.vault/'案例').mkdir()
            (self.vault/'案例/A.md').write_text('[原片]('+p.as_uri()+')')
            with self.assertRaisesRegex(ValueError,'不同'):kb.capture(db,{'case':'案例/A','reference':str(self.vault/'b.mp4')})

    def test_recipe_changes_reach_rendered_script(self):
        spec={'recipe':'packaging-pair-v1','scripts':[['A','先看包装','转动袋面'],['B','看净含量','袋面是{weight}']]}
        body='```json\n'+json.dumps(spec)+'\n```'
        self.assertEqual(recipe_scripts(body,'2kg')[1],('B',['看净含量','袋面是2kg']))
        with self.assertRaises(ValueError):recipe_scripts('{}','2kg')

    def test_index_search_reads_no_markdown_and_refresh_picks_up_change(self):
        kb.reindex(app.connect)
        with patch('knowledge.read',side_effect=AssertionError('search reopened Markdown')),app.connect() as db:
            self.assertEqual(kb.catalog(db,'验货')[0]['id'],'制作模板/验货')
        self.method.write_text('新修订 [[包装方法]]')
        self.assertEqual(kb.reindex(app.connect)['changed'],1)
        with app.connect() as db:self.assertEqual(kb.catalog(db,'包装方法')[0]['links'],['包装方法'])
        self.method.unlink();kb.reindex(app.connect)
        with app.connect() as db:self.assertEqual(kb.catalog(db,'包装方法'),[])

    def test_many_tasks_share_one_template_revision(self):
        with app.connect() as db:
            ctx=kb.capture(db,{'template':'制作模板/验货'})
            for task in range(20):kb.attach(db,task,ctx)
            self.assertEqual(db.execute('SELECT count(*) FROM note_versions').fetchone()[0],1)
            compact=json.loads(db.execute('SELECT content FROM task_context LIMIT 1').fetchone()[0])
            self.assertNotIn('body',compact['template']);self.assertEqual(kb.expand(db,compact)['template']['body'],'v1 起手读标牌')
