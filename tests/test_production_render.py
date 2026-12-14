from array import array
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import production_render as render


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'需要 FFmpeg')
class ProductionRenderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        path = self.root/'fixture.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=90x160:r=25',
                        '-t','5','-c:v','libx264',str(path)],check=True)
        self.shot = dict(asset_id=1,path=str(path),sku='FIXTURE',source='临时技术测试',
            rights_evidence='自制测试信号，仅限本测试',native_vertical=True,ai_generated=True,ai_evidence='测试元数据，非业务素材',
            start=0,end=2.5,visual='临时测试信号',copy='第一段。',sha256=render.digest(path))

    def test_camera_sound_stays_on_the_same_source_time(self):
        voice=dict(sha256='camera',start=3,end=5)
        shot=dict(start=3,end=5.4,sha256='camera',narration=voice,sync_source_audio=True)
        render.validate_timeline(dict(shots=[shot]))
        for change in (dict(start=3.12),dict(end=4.9),dict(narration=None),dict(narration=dict(voice,sha256='other'))):
            with self.subTest(change=change),self.assertRaisesRegex(ValueError,'同期原声'):
                render.validate_timeline(dict(shots=[dict(shot,**change)]))

    def test_reordered_cut_keeps_its_frame_count_and_camera_sound(self):
        voice=dict(start=2,end=2.1,transcript='收椅子')
        shot=dict(start=2,end=2.1,retained_frames=2,narration=voice,copy='收椅子')
        shots=[dict(start=0,end=.05),shot,dict(start=1,end=1.08)]
        self.assertEqual(render.frame_ranges(shots),[(0,1),(1,3),(3,5)])
        line,=render.dialogue_lines(dict(shots=shots))
        self.assertEqual(line[:2],(.04,.12))
        with self.assertRaisesRegex(ValueError,'帧数'):
            render.frame_ranges([dict(shot,retained_frames=5)])

    def test_short_dialogue_checks_the_head_inner_cues_and_tail(self):
        track=dict(path='clip.wav',source='测试',rights_evidence='测试',sha256='test',
                   transcript='一二',start=0,end=6,final_start=0,
                   cues=[dict(start=0,end=2,text='一'),dict(start=4,end=6,text='二')])
        plan=dict(shots=[dict(start=0,end=8)],short_dialogue_gap_seconds=2,voice_timeline=[track])
        render.validate_timeline(plan)
        for start,end,length,errmsg in [(2.04,6,8.04,'0.00–2.04'),(0,6,8.04,'6.00–8.04')]:
            with self.subTest(errmsg=errmsg),self.assertRaisesRegex(ValueError,errmsg):
                render.validate_timeline(dict(plan,shots=[dict(start=0,end=length)],
                                              voice_timeline=[dict(track,final_start=start,end=end)]))
        cues=[track['cues'][0],dict(start=4.04,end=6,text='二')]
        with self.assertRaisesRegex(ValueError,'2.00–4.04'):
            render.validate_timeline(dict(plan,voice_timeline=[dict(track,cues=cues)]))
        with self.assertRaisesRegex(ValueError,'缺少已登记的原声'):
            render.validate_timeline(dict(shots=[dict(start=0,end=1)],short_dialogue_gap_seconds=2))
        render.validate_timeline(dict(plan,shots=[dict(start=0,end=31)]))
        render.validate_timeline(dict(shots=[dict(start=0,end=1)]))

    @unittest.skipUnless(render.PYTHON.is_file(),'需要媒体环境')
    def test_exported_speech_rejects_music_replacement_and_quiet_audio(self):
        voice=self.root/'voice.wav'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','anoisesrc=d=1:seed=10',str(voice)],check=True)
        track=dict(start=0,end=1,path=str(voice),transcript='检查原声',final_start=0)
        plan=dict(voice_timeline=[track],shots=[dict(start=0,end=1)])
        command=[str(render.PYTHON),'-c',
                 'import json,sys,production_render as r; r.check_exported_dialogue(sys.argv[1],json.loads(sys.argv[2]))']
        for name,args,error in [('原声',['-i',str(voice)],None),
                                ('其他声音',['-f','lavfi','-i','sine=f=900:d=1'],'与登记对白不符'),
                                ('过小',['-i',str(voice),'-af','volume=0.001'],'音量过低')]:
            media=self.root/(name+'.m4a')
            subprocess.run(['ffmpeg','-v','error',*args,'-ar','48000','-c:a','aac',str(media)],check=True)
            result=subprocess.run([*command,str(media),json.dumps(plan)],cwd=render.ROOT,capture_output=True,text=True)
            with self.subTest(name=name):
                if error:
                    self.assertNotEqual(result.returncode,0)
                    self.assertIn(error,result.stderr)
                else:
                    self.assertEqual(result.returncode,0,result.stderr)

    def test_reject_unlicensed_or_replaced_source(self):
        for fields in [dict(rights_evidence='UNKNOWN'),dict(sha256='0'*64),dict(sku='other'),
                       dict(end=9),dict(ai_evidence='UNKNOWN'),dict(rights_evidence='仅内部试剪，发布权限待核')]:
            with self.subTest(fields=fields),self.assertRaises(ValueError):
                render.checked_sources(dict(sku='FIXTURE',shots=[dict(self.shot,**fields)]))

    @unittest.skipUnless(render.PYTHON.is_file(),'需要媒体环境')
    def test_recorded_speech_allows_a_music_only_picture_cut(self):
        voice=self.root/'voice.wav'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=f=620:d=1',str(voice)],check=True)
        spoken=dict(self.shot,narration=dict(path=str(voice),source='测试原声',rights_evidence='测试',
            start=0,end=1,sha256=render.digest(voice),transcript=self.shot['copy']))
        silent=dict(self.shot,start=2.5,end=4,copy='')
        with self.assertRaises(ValueError):
            render.checked_sources(dict(sku='FIXTURE',shots=[silent]))
        plan=dict(sku='FIXTURE',shots=[spoken,silent])
        self.assertFalse(render.needs_tts(plan))
        shots=render.render_item(plan,self.root/'out',5)['shots']
        self.assertEqual((shots[1]['narration_mode'],shots[1]['cues']),('picture_only',[]))

    @unittest.skipUnless(render.PYTHON.is_file(),'需要媒体环境')
    def test_action_title_visible_only_on_its_action_frames(self):
        title=dict(text='看这里',color='yellow',position='top',start=.4,end=1.2)
        shot=dict(self.shot,action_title=title,subtitle_cues=[dict(text=self.shot['copy'],start=0,end=2)])
        plan=dict(sku='FIXTURE',shots=[shot],narration_mode='none')
        for change in (dict(end=3),dict(start=True),dict(text='  '),dict(color='cyan'),dict(position='bottom')):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError,'大字'):
                render.checked_sources(dict(plan,shots=[dict(shot,action_title=dict(title,**change))]))
        result=render.render_item(plan,self.root/'out',4)
        def pixels(path, time):
            return subprocess.check_output(['ffmpeg','-v','error','-ss',str(time),'-i',str(path),
                '-vf','scale=720:1280,crop=640:220:40:110,format=gray','-frames:v','1','-f','rawvideo','-'])
        for time, visible in ((.2,False),(.76,True),(1.2,False)):
            source=pixels(self.shot['path'],time)
            output=pixels(result['output_path'],time)
            self.assertEqual(sum(abs(a-b)>75 for a,b in zip(source,output))>500,visible)
        self.assertEqual(result['shots'][0]['action_title_timeline'],title)

    @unittest.skipUnless(render.PYTHON.is_file(),'需要媒体环境')
    def test_formal_live_action_landscape_full_path_still_requires_rights_and_av_review(self):
        from unittest.mock import patch
        import app,production,production_planner
        source=self.root/'live-landscape.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=160x90:r=25',
                        '-t','3','-c:v','libx264',str(source)],check=True)
        shot=dict(self.shot,path=str(source),sha256=render.digest(source),start=0,end=3,
                  live_action=True,ai_generated=False,ai_evidence=None,native_vertical=False)
        manifest=self.root/'inputs.json';manifest.write_text(json.dumps(dict(sku='FIXTURE',shots=[shot])))
        with patch.object(app,'DATA',self.root),patch.object(app,'DB',self.root/'ledger.sqlite3'),patch.object(production,'OUTPUT',self.root/'production'):
            app.initialize()
            with app.connect() as db:
                db.execute("INSERT INTO batches(name,path,status) VALUES('fixture',?,'indexed')",(str(self.root),))
                db.execute("INSERT INTO assets(batch_id,path,name,width,height,duration,status) VALUES(1,?,'live',160,90,3,'ready')",(str(source),))
                batch=production.create(db,dict(stage='regular',product='fixture',sku='FIXTURE',basis='测试',source='自制',
                    observed_at='2026-11-17',batch_id=1,target=1,scope='formal',narration_mode='none',min_seconds=1,max_seconds=5))
                item=batch['items'][0];row=dict(db.execute('SELECT * FROM production_batches WHERE id=?',(batch['id'],)).fetchone());row.update(production.batch_options(db,batch['id']))
                cut=dict(index=0,start=0,end=3,copy=shot['copy'],subtitle_cues=[dict(start=0,end=3,text=shot['copy'])],framing=dict(x=0,y=0,width=160,height=90))
                plan=production_planner.prepare(db,row,item,manifest,[],[],dict(shots=[cut]))
            output=render.render_item(plan,production.OUTPUT,item['id'])
            with app.connect() as db:
                registered=production.register_render(db,item['id'],output,dict(plan,shots=output['shots']))
                self.assertEqual(registered['status'],'awaiting_review')
                with self.assertRaisesRegex(ValueError,'不能入库'):
                    production.review(db,dict(item_id=item['id'],render_id=registered['id'],score=90,decision='pass',
                        notes='测试',reviewer='测试夹具',checks=dict(dict.fromkeys(production.CHECKS,True),rights=False),issues=[]))
            with self.assertRaisesRegex(ValueError,'独立复审'):
                app.start_production_run(dict(id=batch['id'],manifest_path=str(manifest)))
            with self.assertRaises(ValueError):
                render.checked_sources(dict(plan,shots=[dict(plan['shots'][0],rights_evidence=None)]))

    @unittest.skipUnless(render.PYTHON.is_file(),'需要媒体环境')
    def test_internal_landscape_no_voice_changes_subtitle_inside_one_shot(self):
        path=self.root/'landscape.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=gray:s=160x90:r=25',
                        '-t','3','-c:v','libx264',str(path)],check=True)
        shot=dict(self.shot,path=str(path),sha256=render.digest(path),end=3,
            live_action=True,ai_generated=False,ai_evidence=None,rights_evidence=None,native_vertical=False,
            copy='拎起。放下。',subtitle_cues=[dict(start=0,end=1,text='拎起。'),dict(start=1.5,end=3,text='放下。')],
            framing=dict(x=0,y=0,width=160,height=90))
        plan=dict(sku='FIXTURE',scope='internal',narration_mode='none',shots=[shot])
        render.checked_sources(plan)
        self.assertFalse(render.needs_tts(plan))
        with self.assertRaises(ValueError):
            render.checked_sources(dict(plan,scope='formal'))
        for bad in ([dict(start=0,end=4,text=shot['copy'])],
                    [dict(start=0,end=2,text='拎起。'),dict(start=1,end=3,text='放下。')],
                    [dict(start=0,end=3,text='不同文本')]):
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                render.checked_sources(dict(plan,shots=[dict(shot,subtitle_cues=bad)]))
        result=render.render_item(plan,self.root/'out',9)
        report=json.loads(Path(result['manifest_path']).read_text())
        self.assertIsNone(report['voice_model'])
        self.assertEqual(report['shots'][0]['narration_mode'],'none')
        def pixels(sec):
            return subprocess.check_output(['ffmpeg','-v','error','-ss',str(sec),'-i',result['output_path'],
                '-vf','crop=720:120:0:960,format=gray','-frames:v','1','-f','rawvideo','-'])
        first,gap,second=map(pixels,(.5,1.25,2))
        self.assertGreater(sum(abs(a-b)>75 for a,b in zip(first,gap)),100)
        self.assertGreater(sum(abs(a-b)>75 for a,b in zip(second,gap)),100)
        self.assertGreater(sum(abs(a-b)>75 for a,b in zip(first,second)),100)

    @unittest.skipUnless((render.MODEL/'model.int8.onnx').is_file() and render.PYTHON.is_file(),
                         '需本地中文配音模型和媒体环境')
    def test_two_cuts_with_narration_and_captions(self):
        shots=[self.shot,dict(self.shot,start=2.5,end=5,copy='第二段。')]
        result=render.render_item(dict(sku='FIXTURE',shots=shots),self.root/'out',1)
        report=json.loads(Path(result['manifest_path']).read_text())
        self.assertEqual(report['sha256'],render.digest(Path(result['output_path'])))
        self.assertAlmostEqual(result['duration'],5,places=2)
        self.assertEqual(report['shots'][1]['timeline_start'],2.48)
        self.assertEqual(report['review'],'待逐片复审')
        self.assertEqual(report['shots'][0]['cues'][0]['text'],'第一段。')
        streams=subprocess.check_output(['ffprobe','-v','error','-show_entries','stream=codec_name',
                                        '-of','csv=p=0',result['output_path']],text=True)
        self.assertEqual(streams.strip().splitlines(),['h264','aac'])
        # Read the encoded deliverable back. The caption occupies the y=960..1080 band.
        def band(path, filters):
            return subprocess.check_output(['ffmpeg','-v','error','-ss','0.12','-i',str(path),
                '-vf',filters+'crop=720:120:0:960,format=gray','-frames:v','1','-f','rawvideo','-'])
        reference=band(self.shot['path'],'scale=720:1280,')
        observed=band(result['output_path'],'')
        self.assertGreater(sum(abs(a-b)>75 for a,b in zip(reference,observed)),100)
        signal=array('h')
        signal.frombytes(subprocess.check_output(['ffmpeg','-v','error','-i',result['output_path'],
            '-t','2','-vn','-ar','8000','-ac','1','-f','s16le','-']))
        # The generated bed alone peaks below 0.04 full scale.
        self.assertGreater(max(map(abs,signal)),.08*32768)

    def test_phone_rotation_with_old_landscape_index(self):
        from unittest.mock import patch
        import app
        import production
        import production_planner
        phone=self.root/'phone.mp4'
        raw=self.root/'sideways.mp4'
        subprocess.run(['ffmpeg','-v','error','-i',self.shot['path'],'-vf','transpose=2',
                        '-c:v','libx264',str(raw)],check=True)
        subprocess.run(['ffmpeg','-v','error','-display_rotation','90','-i',str(raw),'-c','copy',str(phone)],check=True)
        self.assertEqual(app.probe(phone)[1:],(90,160))
        self.assertFalse(render.portrait_asset(dict(path=raw,width=160,height=90)))
        asset=dict(self.shot,path=str(phone),sha256=render.digest(phone))
        manifest=self.root/'inputs.json'
        manifest.write_text(json.dumps(dict(sku='FIXTURE',shots=[asset])))
        with patch.object(app,'DATA',self.root),patch.object(app,'DB',self.root/'index.sqlite3'),patch.object(production,'OUTPUT',self.root):
            app.initialize()
            with app.connect() as db:
                db.execute("INSERT INTO batches(name,path,status) VALUES('fixture',?,'indexed')",(str(self.root),))
                db.execute("""INSERT INTO assets(batch_id,path,name,width,height,duration,status)
                    VALUES(1,?,'phone',160,90,5,'ready')""",(str(phone),))
                batch=production.create(db,dict(stage=1,product='月亮椅',sku='FIXTURE',basis='测试',
                    observed_at='2026-11-13',source='测试',batch_id=1))
                item=batch['items'][0]
                outline=dict(shots=[dict(index=0,start=0,end=2.5,copy='第一段。')])
                row=db.execute("SELECT * FROM production_batches WHERE id=?",(batch["id"],)).fetchone()
                plan=production_planner.prepare(db,row,item,manifest,[],[],outline)
                output=self.root/'export.mp4'
                subprocess.run(['ffmpeg','-v','error','-i',str(phone),'-f','lavfi','-i','anullsrc',
                    '-t','2.5','-c:v','libx264','-c:a','aac',str(output)],check=True)
                result=dict(output_path=output,manifest_path=manifest,sha256=render.digest(output))
                self.assertGreater(production.register_render(db,item['id'],result,plan)['id'],0)

    @unittest.skipUnless(render.PYTHON.is_file(),'需要媒体环境')
    def test_independent_music_voice_trims_and_picture(self):
        # The first second of each recording is silent. Taking picture time instead of
        # the recorded source offsets would fail the decoded spectrum check below.
        from math import cos,sin,pi,hypot
        tracks={}
        for role,hz,offset in [('narration',660,1.0),('music',220,1.5)]:
            path=self.root/(role+'.wav')
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',f'sine=f={hz}:d=3',
                '-af','adelay=1000',str(path)],check=True)
            tracks[role]=dict(path=str(path),sha256=render.digest(path),source='自建正弦测试',
                rights_evidence='测试生成器',start=offset,end=offset+2.0)
        shot=dict(self.shot,**tracks,subtitle_position='top')
        for bad in (dict(rights_evidence='UNKNOWN'),dict(end=8),dict(sha256='0'*64)):
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                render.checked_sources(dict(sku='FIXTURE',shots=[dict(shot,music=dict(tracks['music'],**bad))]))
        bad_cue=dict(text='错字',start=0,end=1.5)
        with self.assertRaises(ValueError):
            render.checked_sources(dict(sku='FIXTURE',shots=[dict(shot,narration=dict(tracks['narration'],cues=[bad_cue]))]))
        result=render.render_item(dict(sku='FIXTURE',shots=[shot]),self.root/'out',2)
        report=json.loads(Path(result['manifest_path']).read_text())
        actual=report['shots'][0]
        self.assertEqual((actual['narration_mode'],actual['music_mode'],actual['subtitle_position']),('source','source','top'))
        self.assertIsNone(report['voice_model'])
        self.assertEqual(actual['music']['start'],1.5)
        def patch_pixels(path, chain, y):
            return subprocess.check_output(['ffmpeg','-v','error','-ss','0.2','-i',str(path),
                '-vf',chain+f'crop=720:100:0:{y},format=gray','-frames:v','1','-f','rawvideo','-'])
        for y,has_caption in [(175,True),(965,False)]:
            old=patch_pixels(self.shot['path'],'scale=720:1280,',y)
            new=patch_pixels(result['output_path'],'',y)
            different=sum(abs(a-b)>75 for a,b in zip(old,new))
            self.assertEqual(different>100,has_caption)
        signal=array('h')
        signal.frombytes(subprocess.check_output(['ffmpeg','-v','error','-ss','0.3','-t','0.25',
            '-i',result['output_path'],'-vn','-ac','1','-ar','8000','-f','s16le','-']))
        def amplitude(hz):
            phase=2*pi*hz/8000
            return hypot(sum(x*cos(i*phase) for i,x in enumerate(signal)),
                         sum(x*sin(i*phase) for i,x in enumerate(signal)))/len(signal)
        self.assertGreater(amplitude(660),400)
        self.assertGreater(amplitude(220),60)
        self.assertGreater(amplitude(660),amplitude(220)*3)

    @unittest.skipUnless(render.PYTHON.is_file(),'需要媒体环境')
    def test_global_voice_and_music_continue_across_picture_cut(self):
        from math import cos,sin,pi,hypot
        shots=[dict(self.shot,start=0,end=2),dict(self.shot,start=2,end=4)]
        def recording(name,freq):
            path=self.root/(name+'.wav')
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',f'sine=f={freq}:d=6',str(path)],check=True)
            return dict(path=str(path),source=name,rights_evidence='test',sha256=render.digest(path))
        voice=dict(recording('A',620),start=1,end=3,final_start=1,transcript='跨镜继续。',
                   volume=.7,fade_in=.2,fade_out=.15)
        voice_b=dict(recording('B',930),start=4,end=5,final_start=3,transcript='第二个人。')
        music=dict(recording('music',210),start=.5,end=4.5,final_start=0,volume=.8,fade_in=.1,fade_out=.3)
        plan=dict(sku='FIXTURE',shots=shots,voice_timeline=[voice,voice_b],bgm=music)
        for bad in (dict(voice_timeline=[voice,dict(voice_b,final_start=2.9)]),
                    dict(bgm=dict(music,rights_evidence='UNKNOWN')),dict(bgm=dict(music,end=3)),
                    dict(voice_timeline=[dict(voice,fade_in=-1)]), dict(voice_timeline=[]),
                    dict(voice_timeline=[dict(voice,sha256='0'*64)])):
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                render.checked_sources(dict(plan,**bad))
        self.assertFalse(render.needs_tts(plan))
        result=render.render_item(plan,self.root/'out',3)
        report=json.loads(Path(result['manifest_path']).read_text())
        self.assertEqual((report['voice_timeline'],report['bgm']),(plan['voice_timeline'],music))
        self.assertIsNone(report['voice_model'])
        self.assertEqual(report['shots'][0]['cues'],[dict(start=1,end=2,text='跨镜继续。')])
        self.assertEqual(report['shots'][1]['cues'],[dict(start=2,end=3,text='跨镜继续。'),dict(start=3,end=4,text='第二个人。')])
        pcm=array('h')
        pcm.frombytes(subprocess.check_output(['ffmpeg','-v','error','-i',result['output_path'],'-vn',
            '-ar','16000','-ac','1','-f','s16le','-']))
        def level(hz,sec,span=.05):
            phase=2*pi*hz/16000
            chunk=pcm[round(sec*16000):round((sec+span)*16000)]
            return hypot(sum(x*cos(i*phase) for i,x in enumerate(chunk)),
                         sum(x*sin(i*phase) for i,x in enumerate(chunk)))/len(chunk)
        # Music before speech, uninterrupted voice at the cut, then a different speaker.
        self.assertLess(level(620,.55),level(210,.55)*.1)
        self.assertGreater(level(620,1.99),level(620,1.7)*.8)
        self.assertGreater(level(210,1.99),level(210,1.7)*.8)
        self.assertGreater(level(930,3.5),level(620,3.5)*4)
        self.assertLess(level(620,1.01),level(620,1.50)*.4)
