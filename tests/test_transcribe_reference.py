from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from tools.transcribe_reference import transcribe, directory, digest


class ReferenceTranscript(unittest.TestCase):
    def test_cache_and_unchanged_report(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            source = data/'test.mp4'
            source.write_bytes(b'reference identity')
            out = directory(data, digest(source))
            out.mkdir(parents=True)
            report = out/'report.md'
            report.write_text('原拆解')
            expected = dict(engine='local', lines=[dict(start=0, end=1, text='你好')])
            with patch('tools.transcribe_reference._new_transcript', return_value=expected) as model:
                first = transcribe(source, data)
                second = transcribe(source, data)
            model.assert_called_once()
            self.assertEqual(first, second)
            self.assertEqual(first['sha256'], digest(source))
            self.assertEqual(report.read_text(), '原拆解')

    def test_changed_source_during_recognition_does_not_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            source = data/'test.mp4'
            source.write_bytes(b'old')
            original = digest(source)
            def replace_input(*_):
                source.write_bytes(b'new')
                return dict(engine='local', lines=[])
            with patch('tools.transcribe_reference._new_transcript', side_effect=replace_input):
                with self.assertRaisesRegex(ValueError,'发生变更'):
                    transcribe(source, data)
            self.assertFalse((directory(data, original)/'voice.json').exists())

    def test_old_reference_transcript_uses_no_asr(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            source = data/'test.mp4'
            source.write_bytes(b'identified reference')
            sha = digest(source)
            (data/'config').mkdir()
            (data/'config/chair-references.json').write_text(json.dumps({sha:'01'}))
            (data/'wechat-reference-4').mkdir()
            sidecar = data/'wechat-reference-4/01.voice.json'
            sidecar.write_text(json.dumps([dict(start=0, end=1, text='原台词')]))
            with patch('tools.transcribe_reference.ROOT', data):
                record = transcribe(source, data)
            self.assertEqual(record['source'],str(sidecar.resolve()))
            self.assertEqual(record['lines'][0]['text'],'原台词')
