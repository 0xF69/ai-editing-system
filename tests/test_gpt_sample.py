import unittest

from gpt_sample import timeline


class SilentSample(unittest.TestCase):
    def test_model_cannot_escape_observed_range_or_repeat_clip(self):
        valid={'asset':7,'in':2,'out':5,'detail':[.5,.5,.65]}
        assets={7:{'span':10}}
        self.assertEqual(timeline({'decision':'cut','shots':[valid]},assets),[valid])
        for shots in ([valid,valid],[dict(valid,out=11)],[dict(valid,asset=99)],
                      [dict(valid,detail=[.5,.5,0])],[dict(valid,out=True)]):
            with self.subTest(shots=shots), self.assertRaises(ValueError):
                timeline({'decision':'cut','shots':shots},assets)

    def test_missing_evidence_is_reported(self):
        with self.assertRaisesRegex(ValueError,'没有可辨认的同款'):
            timeline({'decision':'hold','reason':'没有可辨认的同款'},{})


    def test_recovery_writes_review_history_and_only_delivers_matching_export(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import app
        from gpt_sample import recover
        from production import digest

        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            with patch.object(app,'DATA',root), patch.object(app,'DB',root/'workspace.sqlite3'):
                app.initialize()
                folder=root/'samples'
                folder.mkdir()
                for task in (1,2):
                    with app.connect() as db:
                        db.execute("""INSERT INTO tasks(id,batch_id,title,brief,versions,status,reason)
                          VALUES(?,1,'椅子','GPT 静音内部试剪',1,'rendering','')""",(task,))
                    movie=folder/f'task-{task}-saved.mp4'
                    movie.write_bytes(b'fixture')
                    entry=dict(version=1,file=movie.name,sha256=digest(movie),
                               review=dict(decision='pass',notes='画面复审通过',issues=[]))
                    (folder/f'review-{task}.json').write_text(json.dumps(dict(task_id=task,attempts=[entry])))
                    if task==2:
                        movie.write_bytes(b'changed')
                recover(app.connect,root)
                recover(app.connect,root)
                with app.connect() as db:
                    self.assertEqual([tuple(r) for r in db.execute('SELECT id,status FROM tasks ORDER BY id')],
                                     [(1,'sample'),(2,'pending')])
                    self.assertEqual(db.execute('SELECT count(*) FROM sample_outputs').fetchone()[0],1)
                    note=db.execute('SELECT content FROM knowledge_events WHERE task_id=1').fetchone()[0]
                    self.assertIn('第 1 版 GPT 画面复审 pass',note)
