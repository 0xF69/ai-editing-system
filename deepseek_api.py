"""OpenAI-compatible JSON requests for scripts and sampled images in the local workbench."""
import base64
from http.client import IncompleteRead, RemoteDisconnected
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from production import ServiceUnavailable, shared_model_failure
from production_autoreview import _NoRedirect


BASE = 'https://api.deepseek.com'


OPENAI = 'https://api.openai.com/v1'


def configured(row):
    return (row is not None and row['protocol'] == 'openai-compatible'
            and row['base_url'].rstrip('/') in (BASE, BASE + '/v1', OPENAI))


def request(config, prompt, images=(), *, system=None, thinking=False, timeout=240):
    if not configured(config):
        raise ValueError('请配置受支持的官方模型接口')
    openai = config['base_url'].rstrip('/') == OPENAI
    provider = 'OpenAI' if openai else 'DeepSeek'
    if openai != (config['key_env'] == 'OPENAI_API_KEY'):
        raise ValueError('密钥环境变量与服务商不匹配')
    key = os.getenv(config['key_env'])
    if openai and not key:
        env_path = Path.home()/'.claude/openai-proxy/.env'
        if env_path.is_file():
            for line in env_path.read_text().splitlines():
                name, _, value = line.partition('=')
                if name.strip() == 'OPENAI_API_KEY':
                    key = value.strip().strip(chr(34)+chr(39))
                    break
    if not key and sys.platform == 'darwin' and config['key_env'] == 'WORKBENCH_DEEPSEEK_API_KEY':
        try:
            result = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s',
                                     'local-video-workbench.deepseek', '-a', 'deepseek', '-w'],
                                    capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ServiceUnavailable('暂时无法读取工作台的 DeepSeek 密钥') from exc
        if result.returncode == 0:
            key = result.stdout.strip()
    if not key:
        raise ServiceUnavailable(f'未读到 {provider} 工作台密钥')
    content = [{'type': 'text', 'text': prompt}]
    for image in images:
        data = base64.b64encode(Path(image).read_bytes()).decode('ascii')
        content.append({'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + data}})
    messages = [{'role': 'system', 'content': '只返回一个合法的 JSON 对象。\n' + (system or '')}]
    messages.append({'role': 'user', 'content': content})
    payload = {'model': config['model'], 'messages': messages,
               'response_format': {'type': 'json_object'}}
    if not openai:
        payload['thinking'] = {'type': 'enabled' if thinking else 'disabled'}
    req = Request((OPENAI if openai else BASE) + '/chat/completions', data=json.dumps(payload).encode(),
                  headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    try:
        for attempt in range(2):
            try:
                with build_opener(_NoRedirect()).open(req, timeout=timeout) as reply:
                    choice = json.load(reply)['choices'][0]
                if isinstance(choice,dict) and choice.get('finish_reason')=='stop':
                    try:
                        result=json.loads(choice['message']['content'])
                    except json.JSONDecodeError as exc:
                        if attempt==0:
                            continue
                        raise ValueError(f'{provider} 重试后的正文不是完整 JSON') from exc
                    if not isinstance(result,dict):
                        raise ValueError(f'{provider} 返回的 JSON 顶层必须是对象')
                    return result
                break
            except (IncompleteRead,RemoteDisconnected) as exc:
                if attempt:
                    raise ServiceUnavailable(f'{provider} 回复传输连续中断，保留当前批次以便恢复') from exc
    except (HTTPError, URLError, TimeoutError) as exc:
        if shared_model_failure(exc) or getattr(exc, 'code', None) == 402:
            raise ServiceUnavailable(f'{provider} 服务不可用（{getattr(exc,"code",type(exc).__name__)}）') from exc
        raise ValueError(f'{provider} 请求失败（{getattr(exc,"code",type(exc).__name__)}）') from exc
    except ServiceUnavailable:
        raise
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f'{provider} 响应缺少可读取的模型回复') from exc
    if isinstance(choice,dict) and choice.get('finish_reason')=='length':
        raise ValueError(f'{provider} 达到输出长度限制，JSON 未完成')
    raise ValueError(f'{provider} 未正常结束本次回复')
