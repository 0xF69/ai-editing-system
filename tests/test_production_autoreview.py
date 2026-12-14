import base64
from contextlib import closing,contextmanager
import json
from http.server import BaseHTTPRequestHandler,HTTPServer
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import knowledge
import production as p
import production_autoreview as ar
import production_notes


class ReviewProtocol(unittest.TestCase):
    @staticmethod
    def observation(shot=1, at=0, until=1, **overrides):
        row=dict(shot=shot,at=at,until=until,before='手掌在扣件上方',after='扣件闭合、手掌已移开',
                 action='按下连接扣',repeat='unique',previous_at=None,continuity='coherent',
                 motion_evidence='手指压下连接扣后松开，铰链仍在同一根杆上',
                 product='match',identity_evidence='蓝面两侧各有白边缝线，黑色交叉架在中段铰接')
        return dict(row,**overrides)

    def test_partial_and_uncompared_responses(self):
        evidence=[dict(at=t,visual='开椅扣',audio='旁白') for t in (0,50,110)]
        tl=ar._timeline([dict(start=0,end=120)],120)
        d=dict(notes='通过',observations=evidence,comparisons=[],shot_checks=[self.observation()])
        with self.assertRaises(ValueError): ar._findings(d,120,[{'id':17}],tl)
        with self.assertRaises(ValueError): ar._findings(dict(d,observations=evidence[:1]),120,[],tl)
        with self.assertRaises(ValueError): ar._config(dict(protocol='provider-native',base_url='http://example.com'))

    def test_each_negative_needs_an_in_shot_issue_and_cannot_pass(self):
        tl=ar._timeline([dict(start=20,end=22),dict(start=8,end=10)],4)
        for change in (dict(repeat='repeat',previous_at=.5),dict(continuity='defect'),
                       dict(product='mismatch'),dict(product='unknown'),dict(continuity='unknown')):
            with self.subTest(change=change):
                rows=[self.observation(),self.observation(2,2.3,3.5,**change)]
                with self.assertRaises(ValueError): ar._check_shots(dict(decision='pass',shot_checks=rows),tl)
                with self.assertRaises(ValueError): ar._check_shots(dict(decision='hold',shot_checks=rows,
                    issues=[dict(start=0,end=1)]),tl)
                ar._check_shots(dict(decision='hold',shot_checks=rows,issues=[dict(start=2.4,end=3)]),tl)

    def test_repeated_action_needs_reference_and_new_visible_detail(self):
        tl=ar._timeline([dict(start=3,end=5,sha256='a'),dict(start=3,end=5,sha256='a')],4)
        rows=[self.observation(),self.observation(2,2.4,3.8)]
        def check(): ar._check_shots(dict(decision='pass',shot_checks=rows),tl)
        with self.assertRaises(ValueError): check()
        rows[1].update(repeat='adds_detail',previous_at=2.1,new_detail='这一次看到扣件咬入销孔')
        with self.assertRaises(ValueError): check()
        rows[1].update(previous_at=.6,new_detail='')
        with self.assertRaises(ValueError): check()
        rows[1]['new_detail']='这一次看到扣件咬入销孔'
        with self.assertRaises(ValueError): check()
        tl=ar._timeline([dict(start=3,end=5,sha256='a'),dict(start=6,end=8,sha256='b')],4)
        check()

    def test_missing_evidence_invalid_role_and_bad_timestamps(self):
        tl=ar._timeline([dict(start=10,end=11.03),dict(start=1,end=2.01,visual_role='scene')],2.04)
        self.assertEqual(tl[1]['output_start'],1.04)
        scene=self.observation(2,1.04,2,product='scene',identity_evidence='远景只有树林和帐篷')
        def check(rows): ar._check_shots(dict(decision='pass',shot_checks=rows),tl)
        check([self.observation(),scene])
        for change in (dict(product='scene'),dict(motion_evidence='正常'),dict(after=''),
                       dict(identity_evidence='无法确认架型'),dict(until=1.1),dict(at=.5,until=.5)):
            with self.subTest(change=change),self.assertRaises(ValueError): check([self.observation(**change),scene])
        with self.assertRaises(ValueError): check([self.observation()])
        with self.assertRaises(ValueError): check([scene,self.observation()])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'需要本地 FFmpeg')
    def test_video_request_and_commit(self):
        observed=[]
        class Mock(BaseHTTPRequestHandler):
            def do_POST(self):
                observed.append((self.path,json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                reply=dict(score=30,decision='rework',checks=dict.fromkeys(p.CHECKS,False),notes='测试复审',
                    observations=[dict(at=t,visual='测试色块',audio='测试音') for t in (0,1,1.9)],
                    comparisons=[],shot_checks=[ReviewProtocol.observation(product='unknown',
                        identity_evidence='色块遮挡，无法识别椅架')],issues=[dict(start=0,end=1,problem='色块遮挡，无法辨认商品')])
                out=json.dumps(dict(candidates=[dict(finishReason='STOP',content={'parts':[{'text':json.dumps(reply)}]})])).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(out)
        server=HTTPServer(('127.0.0.1',0),Mock)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            @contextmanager
            def connect():
                with closing(sqlite3.connect(folder/'test.db')) as db,db:
                    db.row_factory=sqlite3.Row
                    yield db
            out=folder/'out.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=red:s=90x160:d=2',
                '-f','lavfi','-i','sine=duration=2','-c:v','libx264','-c:a','aac',str(out)],check=True)
            with connect() as db:
                p.init(db)
                db.executescript(knowledge.SCHEMA+production_notes.SCHEMA+''';CREATE TABLE model_configs
                    (purpose,protocol,base_url,provider,model,key_env);
                    CREATE TABLE batches(id); INSERT INTO batches VALUES(1);''')
                db.execute('INSERT INTO model_configs VALUES(?,?,?,?,?,?)',('独立复审','provider-native',
                    f'http://127.0.0.1:{server.server_port}/v1beta','mock','video-test','TEST_ONLY'))
                batch=p.create(db,dict(stage=1,sku='a',product='月亮椅',basis='测试',source='测试',observed_at='2026-01-01'))
                item=batch['items'][0]['id']
                shots=[dict(start=0,end=2,sku='a',source='测试原件',rights_evidence='仅供测试',ai_generated=True,ai_evidence='测试证据',visual='色块',copy='测试',sha256='123')]
                rid=db.execute('''INSERT INTO production_renders(item_id,output_path,sha256,duration,materials,manifest_path)
                    VALUES(?,?,?,?,?,?)''',(item,str(out),p.digest(out),2,json.dumps(shots),'test')).lastrowid
                audio=dict(path='private.wav',sha256='test_sha',source='测试授权原声',rights_evidence='测试依据',start=4,end=6,final_start=0)
                db.execute('INSERT INTO production_audio_timeline VALUES(?,?)',(rid,json.dumps(dict(bgm=audio))))
                db.execute("UPDATE production_items SET status='awaiting_review' WHERE id=?",(item,))
            (folder/'vault').mkdir()
            with patch.object(p,'OUTPUT',folder),patch.object(knowledge,'VAULT',folder/'vault'):
                res=ar.run(connect,item,rid)
            self.assertEqual(res['status'],'rework')
            path,body=observed[0]
            self.assertEqual(path,'/v1beta/models/video-test:generateContent')
            parts=body['contents'][0]['parts']
            proxy=folder/'proxy.mp4'
            proxy.write_bytes(base64.b64decode(parts[1]['inlineData']['data'],validate=True))
            codecs=subprocess.check_output(['ffprobe','-v','error','-show_entries','stream=codec_type',
                '-of','csv=p=0',str(proxy)],text=True)
            self.assertEqual(set(codecs.split()),{'video','audio'})
            self.assertEqual(parts[1]['videoMetadata']['fps'],12)
            dossier=json.loads(parts[-1]['text'])
            self.assertEqual(dossier['bgm'],{k:v for k,v in audio.items() if k!='path'})
            sent=dossier['shots'][0]
            self.assertEqual((sent['shot'],sent['output_start'],sent['output_end']),(1,0,2))
            self.assertIn('rights_evidence',sent)
            with connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM knowledge_events WHERE synced=1').fetchone()[0],1)
                self.assertEqual(db.execute('SELECT reviewer FROM production_reviews').fetchone()[0],'mock / video-test')
                notes=db.execute('SELECT notes FROM production_reviews').fetchone()[0]
                self.assertEqual(json.loads(notes.split('\n',1)[1])['shot_checks'][0]['product'],'unknown')
