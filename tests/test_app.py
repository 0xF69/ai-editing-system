import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import app


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.old = app.DATA, app.DB
        app.DATA, app.DB = self.folder / 'data', self.folder / 'data' / 'test.db'
        self.vault_patch=patch('knowledge.VAULT',self.folder)
        self.vault_patch.start()
        self.addCleanup(self.vault_patch.stop)
        app.initialize()

    def tearDown(self):
        app.DATA, app.DB = self.old
        self.temp.cleanup()

    def batch(self):
        with app.connect() as db:
            return db.execute("INSERT INTO batches(name,path,status) VALUES('test',?,'queued')", (str(self.folder),)).lastrowid

    def test_scan_preserves_success_and_rejects_broken_media(self):
        (self.folder / 'ok.mp4').touch()
        (self.folder / 'bad.mp4').touch()
        batch_id = self.batch()
        def probe(path):
            if path.endswith('bad.mp4'):
                raise ValueError('损坏文件')
            return 8, 1080, 1920
        with patch('app.probe', side_effect=probe) as mock:
            app.scan_batch(batch_id)
            app.scan_batch(batch_id)
            self.assertEqual(mock.call_count, 2)
        b = app.snapshot()['batches'][0]
        self.assertEqual((b['total'], b['ready'], b['failed']), (2, 1, 1))

    def test_missing_folder_is_recoverable_error(self):
        batch_id = self.batch()
        with app.connect() as db:
            db.execute('UPDATE batches SET path=? WHERE id=?', (str(self.folder / 'missing'), batch_id))
        app.scan_batch(batch_id)
        self.assertEqual(app.snapshot()['batches'][0]['status'], 'error')

    def test_pending_work_resumes(self):
        (self.folder / 'one.mov').touch()
        self.batch()
        with patch('app.probe', return_value=(2, 100, 200)):
            app.scan_queue()
        self.assertEqual(app.snapshot()['batches'][0]['ready'], 1)

    def test_http_validation_and_honest_task_status(self):
        batch_id = self.batch()
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.server_port}'
        def post(data, origin=None):
            headers = {'Content-Type': 'application/json'}
            if origin:
                headers['Origin'] = origin
            return urlopen(Request(base + '/api/tasks', data=json.dumps(data).encode(), headers=headers))
        try:
            for data in [{'batch_id': batch_id, 'title': '', 'brief': 'test'}, {'batch_id': batch_id, 'title': 'test', 'brief': 'test', 'versions': 0}, {'batch_id': 999, 'title': 'test', 'brief': 'test'}]:
                with self.assertRaises(HTTPError) as cm:
                    post(data)
                self.assertEqual(cm.exception.code, 400)
                cm.exception.close()
            valid = {'batch_id': batch_id, 'title': 'test', 'brief': 'test'}
            with self.assertRaises(HTTPError) as cm:
                post(valid, 'https://untrusted.example')
            self.assertEqual(cm.exception.code, 403)
            cm.exception.close()
            with post(valid) as response:
                self.assertEqual(response.status, 201)
            self.assertEqual(app.snapshot()['tasks'][0]['status'], 'waiting')
            self.assertFalse(app.snapshot()['capabilities']['production'])
            config = {'provider': '测试供应商', 'base_url': 'https://example.com/v1', 'model': 'test', 'purpose': '脚本创作', 'protocol': 'openai-compatible', 'key_env': 'VIDEO_MODEL_API_KEY'}
            request = Request(base + '/api/models', data=json.dumps(config).encode(), headers={'Content-Type': 'application/json'})
            with urlopen(request) as response:
                self.assertFalse(json.load(response)['verified'])
            self.assertEqual(app.snapshot()['model_configs'][0]['model'], 'test')
            config['base_url'] = 'https://example.com/v1?key=secret'
            with self.assertRaises(HTTPError) as cm:
                urlopen(Request(base + '/api/models', data=json.dumps(config).encode()))
            self.assertEqual(cm.exception.code, 400)
            cm.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
