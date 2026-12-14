"""Generate a local Chinese reference transcript. Usage: python3 tools/transcribe_reference.py VIDEO"""
import argparse
import fcntl
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import wave

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
from reference_library import directory, digest


def _lines(rows):
    if not isinstance(rows, list):
        raise ValueError('转写缺少时间段列表')
    lines = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('转写行格式不正确')
        start, end, text = (row.get(k) for k in ('start', 'end', 'text'))
        if (type(start) not in (float, int) or type(end) not in (float, int) or
                not 0 <= start < end or not math.isfinite(end) or
                not isinstance(text, str) or not text.strip()):
            raise ValueError('转写时间段或文本不正确')
        lines.append(dict(start=start, end=end, text=text.strip()))
    return lines


def _recognize(source, data):
    """Called with the project's rea-env interpreter, which owns the native ASR dependency."""
    from importlib.metadata import version
    from pywhispercpp.model import Model
    model = Path(os.environ.get('REFERENCE_WHISPER_MODEL', data/'reference-asr/whisper-base.bin')).expanduser().resolve()
    if not model.is_file():
        raise ValueError('缺少本地 Whisper 模型，请设置 REFERENCE_WHISPER_MODEL')
    with tempfile.TemporaryDirectory(prefix='reference-speech-') as temp:
        audio = Path(temp)/'source.wav'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(source), '-map', '0:a:0',
                        '-vn', '-c:a', 'pcm_s16le', '-ar', '16000', '-ac', '1', str(audio)], check=True)
        with wave.open(str(audio)) as stream:
            duration = stream.getnframes()/stream.getframerate()
        recognizer = Model(str(model), n_threads=4, language='zh', print_progress=False,
                           print_realtime=False, print_timestamps=False)
        lines = []
        for row in recognizer.transcribe(str(audio)):
            start, end = row.t0/100, min(row.t1/100, duration)
            if start < end and row.text.strip():
                lines.append(dict(start=start, end=end, text=row.text))
    return dict(engine='pywhispercpp '+version('pywhispercpp'), language='zh',
                model_sha256=digest(model), lines=_lines(lines))


def _new_transcript(path, data, sha):
    known = json.loads((ROOT/'config/chair-references.json').read_text()).get(sha)
    if known:
        sidecar = data/'wechat-reference-4'/f'{known}.voice.json'
        if sidecar.is_file():
            return dict(engine='既有 pywhispercpp 中文转写', language='zh',
                        source=str(sidecar), lines=_lines(json.loads(sidecar.read_text())))
    python = data/'rea-env/bin/python'
    if not python.is_file():
        raise ValueError('请先在 data/rea-env 安装 pywhispercpp 并提供本地模型')
    result = subprocess.run([str(python), str(Path(__file__).resolve()), '--worker',
                             '--data', str(data), str(path)], capture_output=True, text=True, timeout=3600)
    if result.returncode:
        raise ValueError('参考片本机转写失败：'+result.stderr.strip()[-1200:])
    return json.loads(result.stdout)


def transcribe(path, data):
    path, data = Path(path).expanduser().resolve(), Path(data).resolve()
    if not path.is_file():
        raise ValueError('参考片文件不存在')
    sha = digest(path)
    output = directory(data, sha)/'voice.json'
    output.parent.mkdir(parents=True, exist_ok=True)
    # Separate CLI / workbench processes may request the same reference at the same time.
    with (output.parent/'voice.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if output.is_file():
            record = json.loads(output.read_text())
            if record.get('sha256') != sha or not record.get('engine'):
                raise ValueError('已有转写记录指纹或引擎缺失，请检查 voice.json')
            _lines(record.get('lines'))
            return record
        record = dict(_new_transcript(path, data, sha), sha256=sha)
        if digest(path) != sha:
            raise ValueError('转写期间参考片发生变更，请重试')
        with tempfile.NamedTemporaryFile(mode='w', dir=output.parent, delete=False, encoding='utf-8') as tmp:
            name = Path(tmp.name)
            try:
                json.dump(record, tmp, ensure_ascii=False, indent=2)
                tmp.flush()
                name.replace(output)
            finally:
                name.unlink(missing_ok=True)
        return record


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='本机中文参考片转写，复用同一文件的已有结果')
    parser.add_argument('video', type=Path)
    parser.add_argument('--data', type=Path, default=ROOT/'data')
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(_recognize(args.video, args.data), ensure_ascii=False))
    else:
        record = transcribe(args.video, args.data)
        print(directory(args.data, record['sha256'])/'voice.json')
