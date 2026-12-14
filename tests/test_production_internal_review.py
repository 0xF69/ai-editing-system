import math
from pathlib import Path
import subprocess
import tempfile
import unittest

from production_internal_review import audio_checks


class InternalTechnicalChecks(unittest.TestCase):
    def test_only_continuous_strong_music_matches_go_to_the_visual_reviewer(self):
        from production_internal_review import music_windows
        grid=[dict(start=i/4,end=(i+1)/4,music_reference_correlation=score)
              for i,score in enumerate([None,.99,.99,.99,.96,.97,.98,.99,.98,.1,.99])]
        self.assertEqual(music_windows(grid),[[1.25,2.25]])

    def test_music_under_silent_product_demo_is_allowed_but_muted_presenter_is_flagged(self):
        from production_internal_review import check_muted_hosts
        for state,expected in [('no_visible_speech','pass'),('speaking','rework'),('unclear','hold')]:
            record=dict(decision='pass',checks=dict(audio=True),shots_by_id={
                'S03':dict(on_camera_speech=state,mouth_evidence='画格内的观察')})
            check_muted_hosts(record,{'S03':(8.92,12.25)})
            self.assertEqual(record['decision'],expected)
            self.assertEqual(record['checks']['audio'],expected=='pass')
            if expected!='pass':
                self.assertEqual(record['issues'][0]['start'],8.92)
        with self.assertRaisesRegex(ValueError,'S03'):
            check_muted_hosts(dict(decision='pass',checks={},shots_by_id={}),{'S03':(8.92,12.25)})

    def test_music_after_a_host_finishes_the_registered_sentence_is_checked(self):
        from production_internal_review import host_review_windows
        shots=[dict(shot=1,output_start=0,output_end=5,narration_mode='source',cues=[dict(start=0,end=2.9)]),
               dict(shot=2,output_start=5,output_end=8,narration_mode='source',cues=[dict(start=5,end=8)]),
               dict(shot=3,output_start=8,output_end=9,narration_mode='picture_only',cues=[])]
        self.assertEqual(host_review_windows(shots,[(2.75,6),(7,9)]),{'S01':(2.9,5),'S03':(8,9)})

    def test_blind_hearing_of_the_same_file_is_required_before_spoken_export_passes(self):
        from production_internal_review import apply_listening
        hearing=dict(export_sha256='abc',coverage=dict(actual_audio_seconds=180),
                     original_audio_timestamp_gaps=[],source_timing_exceptions=[],unresolved_words=[])
        cue=dict(start=1,end=2,registered='原话')
        for changes,verdict in [({},'pass'),(dict(original_audio_timestamp_gaps=[[178,178.04]]),'rework'),
                (dict(source_timing_exceptions=[dict(cue,correlation=.1)]),'rework'),(dict(unresolved_words=[cue]),'hold')]:
            result=dict(decision='pass',checks=dict(audio=True,subtitles=True),issues=[])
            apply_listening(result,dict(hearing,**changes),'abc',180)
            self.assertEqual(result['decision'],verdict)
        for digest,duration in [('different',180),('abc',181)]:
            with self.assertRaisesRegex(ValueError,'指纹或时长'):
                apply_listening(result,hearing,digest,duration)

    def test_a_model_pass_with_open_content_problems_goes_back_for_clarification(self):
        from production import CHECKS
        from production_internal_review import disputed_pass
        checks=dict.fromkeys(CHECKS,True)
        checks.update(style=True,rights=False)
        approved=dict(decision='pass',checks=checks,issues=[])
        self.assertFalse(disputed_pass(approved,True))
        self.assertTrue(disputed_pass(dict(approved,checks=dict(checks,style=False)),True))
        self.assertTrue(disputed_pass(dict(approved,issues=[{'problem':'缺少开头动作'}]),True))
        self.assertFalse(disputed_pass(dict(approved,decision='hold'),True))

    def test_observations_bind_to_distinct_frames_in_the_export(self):
        from production_internal_review import shot_anchors, review_rate, bind_shot_observations
        shots=[dict(shot=1,output_start=0.,output_end=.2),dict(shot=2,output_start=.2,output_end=2.)]
        rate=review_rate(shots)
        keys=shot_anchors(shots)
        self.assertGreater(rate,4)
        response=dict(decision='rework',shots_by_id={'S01':{},'S02':{'repeat':'repeat'}})
        bind_shot_observations(response,keys,rate)
        self.assertEqual(response['shot_checks'][1]['repeat'],'unknown')
        response['shots_by_id']['S02']['previous_shot']='S02'
        bind_shot_observations(response,keys,rate)
        self.assertEqual(response['shot_checks'][1]['repeat'],'unknown')
        self.assertIsNone(response['shot_checks'][1]['previous_at'])
        with self.assertRaisesRegex(ValueError,'此前镜头'):
            bind_shot_observations(dict(response,decision='pass'),keys,rate)
        for cut,obs in zip(shots,response['shot_checks']):
            self.assertLessEqual(cut['output_start'],obs['at'])
            self.assertLess(obs['at'],obs['until'])
            self.assertLessEqual(obs['until'],cut['output_end'])
        response['shots_by_id']['S01']['previous_shot']='S02'
        with self.assertRaisesRegex(ValueError,'此前镜头'):
            bind_shot_observations(response,keys,rate)
        del response['shots_by_id']['S02']
        with self.assertRaisesRegex(ValueError,'覆盖每个'):
            bind_shot_observations(response,keys,rate)

    def test_changing_source_color_tags_keeps_frames_across_cut(self):
        from local_gpt import filmstrips
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            for name,colour,tags in [('first','red',[]),('last','blue',['-colorspace','bt709'])]:
                subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',f'color={colour}:s=90x160:r=25',
                    '-t','3','-c:v','libx264',*tags,str(root/(name+'.mp4'))],check=True)
            (root/'clips.txt').write_text("file 'first.mp4'\nfile 'last.mp4'\n")
            path=root/'joined.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','concat','-i',str(root/'clips.txt'),'-c','copy',str(path)],check=True)
            pages=filmstrips(path,0,6,4,root,'review',empty_color='magenta')
            self.assertEqual(len(pages),2)
            # First frame is before the cut; the last real cell on page two is after it.
            for page,x,y,channel in [(pages[0],120,210,0),(pages[1],840,639,2)]:
                rgb=subprocess.check_output(['ffmpeg','-v','error','-i',str(page),'-vf',
                    f'format=rgb24,crop=1:1:{x}:{y}','-frames:v','1','-f','rawvideo','-'])
                self.assertGreater(rgb[channel],200)
                self.assertLess(rgb[2-channel],40)

    def test_contact_sheet_padding_is_not_presented_as_a_black_video_frame(self):
        from local_gpt import filmstrips
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            path=root/'source.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=black:s=90x160:r=25',
                '-t','1.8','-c:v','libx264',str(path)],check=True)
            sheets=filmstrips(path,0,1.8,4,root,'review',empty_color='magenta',cover_end=True)
            rgb=subprocess.check_output(['ffmpeg','-v','error','-i',str(sheets[-1]),
                '-vf','format=rgb24,crop=1:1:850:1600','-frames:v','1','-f','rawvideo','-'])
            self.assertGreater(rgb[0],200)
            self.assertLess(rgb[1],20)
            self.assertGreater(rgb[2],200)
            actual=subprocess.check_output(['ffmpeg','-v','error','-i',str(sheets[0]),
                '-vf','format=rgb24,crop=1:1:120:210','-frames:v','1','-f','rawvideo','-'])
            self.assertLess(max(actual),20)
            # At 4 fps the eighth cell covers the real final interval [1.75, 1.8).
            tail=subprocess.check_output(['ffmpeg','-v','error','-i',str(sheets[0]),
                '-vf','format=rgb24,crop=1:1:840:639','-frames:v','1','-f','rawvideo','-'])
            self.assertLess(max(tail),20)

    def test_decode_sound_and_silence_without_claiming_listening_review(self):
        with tempfile.TemporaryDirectory() as folder:
            for name,audio,expected in [('tone','sine=f=440',True),('silent','anullsrc',False)]:
                path=Path(folder)/(name+'.mp4')
                subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=gray:s=90x160:r=25',
                    '-f','lavfi','-i',audio,'-t','2','-c:v','libx264','-c:a','aac',str(path)],check=True)
                report=audio_checks(path,2)
                self.assertEqual(report['technical_pass'],expected)
                self.assertTrue(report['full_av_decode'])
                self.assertIsNone(report['listening_review'])
                self.assertTrue(report['integrated_lufs'] is None or math.isfinite(report['integrated_lufs']))
