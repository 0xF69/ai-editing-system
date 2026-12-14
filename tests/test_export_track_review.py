import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from tools.compare_export_tracks import audio_pts, measure_wave, sha
from tools.listen_export_segments import listen_export, MissingAudioWindow, wave_payload


class ExportTrackReview(unittest.TestCase):
    def test_pts_hole_remains_visible_even_with_speech_on_both_sides(self):
        probe = dict(streams=[{'sample_rate':'48000'}],frames=[
            {'pts_time':'0.000000', 'nb_samples':4800},
            {'pts_time':'0.140000', 'nb_samples':4800}])
        with patch('tools.compare_export_tracks.subprocess.check_output',return_value=json.dumps(probe)):
            self.assertEqual(audio_pts('test.mp4',.24), [[.10,.14]])

    def test_music_and_digital_zero_are_not_counted_as_the_same_kind_of_sound(self):
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder)/'music.wav'
            noise=np.random.default_rng(17).integers(-3000,3000,16000,dtype='<i2')
            file.write_bytes(wave_payload(noise.tobytes(),16000))
            mix=noise.copy()
            mix[8000:]=0
            results=measure_wave(mix,{'bgm':{'path':str(file),'sha256':sha(file),'start':0,'end':1}})
            self.assertEqual([r['music_reference_correlation'] for r in results], [1.,1.,None,None])
            self.assertEqual([r['nonzero'] for r in results[2:]],[0,0])

    def test_audio_cache_must_match_the_actual_bytes_of_each_window(self):
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder)/'test.wav'
            file.write_bytes(wave_payload(np.zeros(16000,dtype='<i2').tobytes(),16000))
            out=Path(folder)/'heard.json'
            with self.assertRaises(MissingAudioWindow):
                listen_export(file,out,None,'test',1)
            self.assertFalse(out.exists())
            class Reply:
                def __enter__(self):
                    from io import BytesIO
                    return BytesIO(json.dumps({'choices':[{'finish_reason':'stop','message':{
                        'content':json.dumps({'transcript':''})}}]}).encode())
                def __exit__(self,*args):
                    pass
            with patch('tools.listen_export_segments.build_opener') as opener:
                opener.return_value.open.return_value=Reply()
                first=listen_export(file,out,'http://127.0.0.1:1/test','test',1)
                self.assertEqual(opener.return_value.open.call_count,1)
            self.assertEqual(first['actual_samples'],16000)
            self.assertEqual(listen_export(file,out,None,'test',1)['segments'],first['segments'])
            altered=json.loads(out.read_text())
            altered['segments'][0]['input_wav_sha256']='other'
            out.write_text(json.dumps(altered))
            with self.assertRaises(MissingAudioWindow):
                listen_export(file,out,None,'test',1)


if __name__=='__main__':
    unittest.main()
