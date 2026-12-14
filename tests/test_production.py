import json
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import production as p
from production_capacity import window_counts


class Pilot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.out = self.root/'outputs'
        self.out.mkdir()
        self.output_patch = patch.object(p,'OUTPUT',self.out)
        self.output_patch.start()
        self.addCleanup(self.output_patch.stop)
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""CREATE TABLE batches(id INTEGER PRIMARY KEY);
            CREATE TABLE candidates(id INTEGER PRIMARY KEY,name TEXT);
            CREATE TABLE assets(id INTEGER PRIMARY KEY,batch_id,path,width,height,duration,status);
            INSERT INTO batches VALUES(7); INSERT INTO candidates VALUES(1,'水壶');""")
        p.init(self.db)
        self.args = dict(stage=1,product='月亮椅',basis='团队视频表现',source='公司剪辑团队',
                         observed_at='2026-11-13',batch_id=7,sku='chair-a')
        self.batch=p.create(self.db,self.args)
        self.i=self.batch['items'][0]['id']
        raw=self.root/'源.mp4'
        raw.write_bytes(b'source')
        self.db.execute('INSERT INTO assets VALUES(1,7,?,90,160,140,"ready")',(str(raw),))
        self.shot=dict(asset_id=1,path=str(raw),sha256=p.digest(raw),sku='chair-a',source='公司摄影组',
                       rights_evidence='授权单 A',native_vertical=True,ai_generated=True,ai_evidence="来源方生成记录",start=0,end=120)
        self.plan=dict(sku='chair-a',shots=[self.shot])
        self.args2=dict(self.args,stage=2,product='水壶',candidate_id=1)

    def render(self, number=0, item=None, video_seconds=None):
        output=self.out/f'v{number}.mp4'
        output.write_bytes(f'render {number}'.encode())
        manifest=output.with_suffix('.json')
        manifest.write_text(json.dumps(self.plan))
        result=dict(output_path=str(output),manifest_path=str(manifest),sha256=p.digest(output),duration=120)
        probe=dict(format={'duration':'120'},streams=[dict(codec_type='video',width=90,height=160),dict(codec_type='audio')])
        if video_seconds is not None:
            probe['streams'][0]['duration']=str(video_seconds)
        with patch.object(p.subprocess,'check_output',return_value=json.dumps(probe)):
            return p.register_render(self.db,self.i if item is None else item,result,self.plan)

    def decision(self, rid, **changes):
        args=dict(item_id=self.i,render_id=rid,score=90,decision='pass',notes='已看完整片，按片中证据核对',
                  issues=[],reviewer='复审人员',checks=dict.fromkeys(p.CHECKS,True),human_minutes=2)
        return p.review(self.db,dict(args,**changes))

    def test_daily_deliveries_follow_approval_time_and_actual_file(self):
        rid=self.render()['id']
        self.decision(rid)
        end=datetime(2026,11,30,tzinfo=timezone.utc)
        def counts():
            return window_counts(self.db,end,self.out)
        self.db.execute("UPDATE production_renders SET created='2026-11-28 18:00:00'")
        self.db.execute("UPDATE production_reviews SET created='2026-11-29 00:00:00'")
        self.assertEqual((counts()['formal_qualified'],counts()['registered_exports']),(1,0))
        self.db.execute("UPDATE production_reviews SET created='2026-11-30 00:00:00'")
        self.assertEqual(counts()['formal_qualified'],0)
        self.db.execute("UPDATE production_reviews SET created='2026-11-29 23:00:00'")
        (self.out/'v0.mp4').write_bytes(b'changed')
        report=counts()
        self.assertEqual(report['formal_qualified'],0)
        self.assertEqual(report['pass_receipts'][0]['reason'],'成片文件指纹已改变')

    def test_audio_tail_does_not_add_to_video_duration(self):
        rid=self.render(video_seconds=114.96)['id']
        self.assertEqual(self.db.execute('SELECT duration FROM production_renders WHERE id=?',(rid,)).fetchone()[0],114.96)
        with self.assertRaisesRegex(ValueError,'时长|114.96'):
            self.decision(rid)

    def test_stage_and_version_history(self):
        with self.assertRaises(ValueError): p.create(self.db,self.args2)
        self.assertEqual(len(self.batch['items']),10)
        with self.assertRaises(ValueError): self.decision(0)
        first=self.render()['id']
        with self.assertRaises(ValueError): self.decision(first,checks=dict.fromkeys(p.CHECKS,False))
        self.decision(first,decision='rework',issues=[dict(start=4,end=7,problem='字幕遮挡折叠扣')])
        with self.assertRaises(ValueError): self.decision(first)
        second=self.render(1)['id']
        with self.assertRaises(ValueError): self.decision(first)
        self.decision(second)
        with self.assertRaises(ValueError): self.decision(second)
        record=p.overview(self.db)['batches'][0]
        self.assertEqual(record['passed'],1)
        self.assertIsNone(record['minutes_per_pass'])
        self.assertEqual(len(record['items'][0]['reviews']),2)
        self.assertEqual(record['items'][0]['renders'][0]['materials'][0]['sha256'],self.shot['sha256'])
        p.update_inputs(self.db,dict(id=self.batch['id'],setup_minutes=10))
        self.assertEqual(p.overview(self.db)['batches'][0]['minutes_per_pass'],14)
        for item in self.batch['items'][1:]:
            rid=self.render(item['number'],item['id'])['id']
            self.decision(rid,item_id=item['id'])
        self.assertEqual(len(p.create(self.db,self.args2)['items']),4)

    def test_tampering_and_stale_sources(self):
        self.shot['sha256']='forged'
        with self.assertRaises(ValueError): self.render()
        self.shot['sha256']=p.digest(Path(self.shot['path']))
        rid=self.render()['id']
        (self.out/'v0.mp4').write_text('changed')
        with self.assertRaises(ValueError): self.decision(rid)

    def test_reject_invalid_times(self):
        rid=self.render()['id']
        for value in (float('nan'),True,-2,121):
            with self.assertRaises(ValueError):
                self.decision(rid,decision='hold',issues=[dict(start=0,end=value,problem='配音过小')])

    def test_add_missing_time_once_and_recalculate(self):
        p.update_inputs(self.db,dict(id=self.batch['id'],setup_minutes=6))
        rid=self.render()['id']
        review=self.decision(rid,human_minutes=None)['id']
        self.assertIsNone(p.overview(self.db)['batches'][0]['minutes_per_pass'])
        args=dict(review_id=review,human_minutes=1.5,source='剪辑计时记录：09:15:00–09:16:30')
        for invalid in (dict(source='大约两分钟'),dict(human_minutes=float('nan')),dict(review_id=0),dict(source='')):
            with self.assertRaises(ValueError): p.record_time(self.db,dict(args,**invalid))
        rec=p.record_time(self.db,args)
        self.assertTrue(rec['time_recorded_at'])
        with self.assertRaises(ValueError): p.record_time(self.db,dict(args,human_minutes=2))
        batch=p.overview(self.db)['batches'][0]
        self.assertEqual(batch['minutes_per_pass'],7.5)
        self.assertEqual(batch['items'][0]['reviews'][0]['time_source'],args['source'])
        self.assertIsNone(self.db.execute('SELECT human_minutes FROM production_reviews WHERE id=?',(review,)).fetchone()[0])
        other=self.batch['items'][1]['id']
        second=self.decision(self.render(2,other)['id'],item_id=other,human_minutes=0)
        with self.assertRaises(ValueError): p.record_time(self.db,dict(args,review_id=second['id']))


    def test_continuous_audio_sources_are_frozen_per_version(self):
        self.plan['bgm']=dict(source='配乐 A',path='a.wav',sha256='a'*64,rights_evidence='授权 A',start=2,end=122)
        rid=self.render()['id']
        self.plan['bgm']['source']='修改后的清单'
        render=p.overview(self.db)['batches'][0]['items'][0]['renders'][0]
        self.assertEqual((render['id'],render['tracks']['bgm']['source']),(rid,'配乐 A'))
