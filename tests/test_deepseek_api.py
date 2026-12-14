"""Provider failures must retain queue and credential boundaries."""
import io
from contextlib import closing
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import deepseek_api as api
from production import ServiceUnavailable


class DeepSeekAPI(unittest.TestCase):
    config = dict(base_url=api.BASE, model='deepseek-flash',
                  protocol='openai-compatible', key_env='WORKBENCH_DEEPSEEK_API_KEY')

    def test_partial_transport_retries_once_without_marking_a_video_failed(self):
        response=dict(choices=[dict(finish_reason='stop',message=dict(content='{"ready":true}'))])
        with patch.dict(os.environ,{self.config['key_env']:'test'}),patch.object(api,'build_opener') as opener:
            send=opener.return_value.open
            send.side_effect=[IncompleteRead(b'{'),io.BytesIO(json.dumps(response).encode())]
            self.assertEqual(api.request(self.config,'test'),dict(ready=True))
            self.assertEqual(send.call_count,2)
            send.reset_mock()
            send.side_effect=[IncompleteRead(b'{'),IncompleteRead(b'{')]
            with self.assertRaises(ServiceUnavailable):
                api.request(self.config,'test')
            self.assertEqual(send.call_count,2)

    def test_configured_request_uses_isolated_key_and_image_bytes(self):
        reply = dict(choices=[dict(finish_reason='stop', message=dict(content='{"shots":[]}'))])
        with tempfile.TemporaryDirectory() as folder:
            image = Path(folder) / 'frame.jpg'
            image.write_bytes(b'jpeg fixture')
            with patch.dict(os.environ, {'WORKBENCH_DEEPSEEK_API_KEY': 'new-test-key',
                                         'DEEPSEEK_API_KEY': 'unrelated-old-key'}), \
                    patch.object(api, 'build_opener') as opener, \
                    patch.object(api.subprocess, 'run') as keychain:
                opener.return_value.open.return_value = io.BytesIO(json.dumps(reply).encode())
                self.assertEqual(api.request(self.config, 'JSON shots', [image], system='Review frames'),
                                 {'shots': []})
                req = opener.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, api.BASE + '/chat/completions')
                self.assertEqual(req.get_header('Authorization'), 'Bearer new-test-key')
                body = json.loads(req.data)
                self.assertEqual(body['messages'][0]['role'], 'system')
                self.assertEqual(body['messages'][1]['content'][1]['type'], 'image_url')
                self.assertNotIn('new-test-key', req.data.decode())
                keychain.assert_not_called()

    def test_other_hosts_never_receive_the_workbench_key(self):
        with patch.object(api, 'build_opener') as opener:
            for base in ('https://api.deepseek.com.other.test', 'http://api.deepseek.com',
                         'https://user@api.deepseek.com', api.BASE + '/?key=bad'):
                with self.subTest(base=base), self.assertRaises(ValueError):
                    api.request(dict(self.config, base_url=base), 'JSON')
            opener.assert_not_called()

    def test_openai_uses_official_endpoint_and_provider_specific_payload(self):
        config=dict(self.config,base_url=api.OPENAI,key_env='OPENAI_API_KEY',model='gpt-6.1-sol')
        reply={'choices':[{'finish_reason':'stop','message':{'content':'{"ok":true}'}}]}
        with patch.dict(os.environ,{'OPENAI_API_KEY':'openai-fixture'}), patch.object(api,'build_opener') as opener:
            opener.return_value.open.return_value=io.BytesIO(json.dumps(reply).encode())
            self.assertEqual(api.request(config,'JSON'),{'ok':True})
            req=opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url,api.OPENAI+'/chat/completions')
            self.assertEqual(req.get_header('Authorization'),'Bearer openai-fixture')
            self.assertNotIn('thinking',json.loads(req.data))
            for wrong in (dict(config,base_url=api.BASE),dict(config,key_env=self.config['key_env'])):
                with self.assertRaises(ValueError):
                    api.request(wrong,'JSON')
            self.assertEqual(opener.return_value.open.call_count,1)

    def test_quota_rate_and_network_failures_stay_service_errors(self):
        with patch.dict(os.environ, {'WORKBENCH_DEEPSEEK_API_KEY': 'test-key'}):
            for failure in (HTTPError(api.BASE, 402, 'balance', {}, None),
                            HTTPError(api.BASE, 429, 'rate', {}, None),
                            HTTPError(api.BASE, 503, 'unavailable', {}, None), TimeoutError()):
                with self.subTest(failure=failure), patch.object(api, 'build_opener') as opener:
                    opener.return_value.open.side_effect = failure
                    with self.assertRaises(ServiceUnavailable):
                        api.request(self.config, 'JSON')

    def test_incomplete_and_invalid_json_cannot_become_success(self):
        responses = [{}, {'choices': []}]
        for finish, content in [('length', '{"decision":"pass"}'), ('stop', 'broken json'),
                                ('stop', '[]'), ('stop', 'null')]:
            responses.append(dict(choices=[dict(finish_reason=finish, message=dict(content=content))]))
        with patch.dict(os.environ, {'WORKBENCH_DEEPSEEK_API_KEY': 'test-key'}):
            for reply in responses:
                with self.subTest(reply=reply), patch.object(api, 'build_opener') as opener:
                    opener.return_value.open.return_value = io.BytesIO(json.dumps(reply).encode())
                    with self.assertRaises(ValueError):
                        api.request(self.config, 'JSON')

    def test_malformed_model_text_gets_one_fresh_reply(self):
        def response(content):
            choice=dict(finish_reason='stop',message=dict(content=content))
            return io.BytesIO(json.dumps(dict(choices=[choice])).encode())

        with patch.dict(os.environ,{self.config['key_env']:'test'}),patch.object(api,'build_opener') as opener:
            send=opener.return_value.open
            send.side_effect=[response('{"decision":'),response('{"decision":"rework"}')]
            self.assertEqual(api.request(self.config,'review'),{'decision':'rework'})
            self.assertEqual(send.call_count,2)
            send.reset_mock()
            send.side_effect=[response('{"decision":'),response('{"decision":"pass"')]
            with self.assertRaisesRegex(ValueError,'重试后的正文不是完整 JSON'):
                api.request(self.config,'review')
            self.assertEqual(send.call_count,2)

    def test_keychain_failure_is_recoverable_and_does_not_use_other_env_key(self):
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'unrelated-old-key'}, clear=True), \
                patch.object(api.sys, 'platform', 'darwin'), \
                patch.object(api.subprocess, 'run', side_effect=subprocess.TimeoutExpired('security', 10)), \
                patch.object(api, 'build_opener') as opener:
            with self.assertRaises(ServiceUnavailable):
                api.request(self.config, 'JSON')
            opener.assert_not_called()

    def test_product_selection_uses_deepseek_and_rejects_unknown_candidates(self):
        from buyer_sources import choose_candidate
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript('''CREATE TABLE candidates(id INTEGER, observation TEXT, url TEXT);
                CREATE TABLE model_configs(base_url TEXT, model TEXT, protocol TEXT,
                                           key_env TEXT, purpose TEXT);''')
            db.execute('INSERT INTO model_configs VALUES(?,?,?,?,?)',
                       (*self.config.values(), '脚本创作'))
            for candidate_id in (1, 2):
                row = dict(id=candidate_id, name='雨衣', item='test', color='黑色', scope='product')
                db.execute('INSERT INTO candidates VALUES(?,?,?)',
                           (candidate_id, json.dumps(row), 'https://store.shopping.yahoo.co.jp/test/test.html'))
            with patch('knowledge.read',return_value=dict(id='测试风格',hash='test',body='动作开场，真人原声')), \
                    patch.object(api, 'request', return_value={'id': 2}) as request, \
                    patch('local_gpt.request') as gpt:
                self.assertEqual(choose_candidate(db), 2)
                self.assertIn('动作开场，真人原声',request.call_args.args[1])
                gpt.assert_not_called()
            with patch('knowledge.read',return_value=dict(id='测试风格',hash='test',body='真人原声')), \
                    patch.object(api, 'request', return_value={'id': 99}):
                with self.assertRaisesRegex(ValueError, '有效的候选'):
                    choose_candidate(db)
