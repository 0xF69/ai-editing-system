"""Run the local, read-only audio/picture diagnostics for a workbench export."""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.request import build_opener, ProxyHandler


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.listen_export_segments import export_pcm, listen_export, MissingAudioWindow

ALIAS = 'qwen25-omni-local'


def whisper_worker(video, output):
    import mlx_whisper
    import numpy as np
    cache = Path.home()/'.cache/huggingface/hub/models--mlx-community--whisper-large-v3-turbo'
    revision = (cache/'refs/main').read_text().strip()
    weights = cache/'snapshots'/revision
    if not (weights/'weights.safetensors').is_file():
        raise FileNotFoundError('本机缺少 Whisper large-v3-turbo 权重')
    duration = float(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration',
        '-of','csv=p=0',str(video)]))
    raw = export_pcm(video,duration)
    samples = np.frombuffer(raw,dtype='<i2').astype(np.float32)/32768.
    result = mlx_whisper.transcribe(samples,path_or_hf_repo=str(weights),language='zh',word_timestamps=True,
        condition_on_previous_text=False,temperature=0.,verbose=None)
    with video.open('rb') as f:
        digest = hashlib.file_digest(f,'sha256').hexdigest()
    record = dict(media=str(video.resolve()),media_sha256=digest,pcm_sha256=hashlib.sha256(raw).hexdigest(),
        duration=duration,model='mlx-community/whisper-large-v3-turbo',revision=revision,
        method='只听成片PCM，按容器PTS还原时间。未提供画面、脚本、字幕或商品名。',text=result['text'],
        segments=[{k:s[k] for k in ('start','end','text','words')} for s in result['segments']])
    atomic_json(output,record)


def atomic_json(path, value):
    temp = path.with_suffix('.partial')
    temp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
    temp.replace(path)


@contextmanager
def local_omni(cache, work):
    runtime = cache/'runtime/llama-b12774/llama-server'
    model = cache/'weights/Qwen2.5-Omni-3B-Q4_K_M.gguf'
    projector = cache/'weights/mmproj-Qwen2.5-Omni-3B-Q8_0.gguf'
    for p in (runtime,model,projector):
        if not p.is_file():
            raise FileNotFoundError(f'本机缺少内部复核依赖 {p}')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    args = [str(runtime),'-m',str(model),'-mm',str(projector),'--alias',ALIAS,'--host','127.0.0.1',
        '--port',str(port),'--parallel','1','--no-webui','-t','3','-tb','3','--threads-http','2',
        '-c','3072','-b','128','-ub','64','-ngl','8','--mmproj-device','MTL0','--reasoning','off',
        '--no-warmup','--cache-ram','32','--log-verbosity','2']
    with (work/'本机盲听服务.log').open('a') as log:
        child = subprocess.Popen(['nice','-n','8',*args],stdout=log,stderr=subprocess.STDOUT)
        try:
            opener = build_opener(ProxyHandler({}))
            deadline = time.monotonic()+120
            while time.monotonic()<deadline:
                if child.poll() is not None:
                    raise RuntimeError(f'本地模型提前退出，详情见 {log.name}')
                try:
                    with opener.open(base+'/health',timeout=1) as reply:
                        if reply.status==200:
                            break
                except OSError:
                    pass
                time.sleep(.3)
            else:
                raise RuntimeError('本机盲听服务未在两分钟内就绪')
            yield base+'/v1/chat/completions'
        finally:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def registered(args):
    sql = 'SELECT id,item_id,output_path,manifest_path,sha256 FROM production_renders WHERE '
    values = []
    if args.video:
        sql += 'output_path=?'
        values.append(str(args.video.resolve()))
    else:
        sql += 'item_id=?'
        values.append(args.item_id)
    if args.render_id is not None:
        sql += ' AND id=?'
        values.append(args.render_id)
    with sqlite3.connect((ROOT/'data/workspace.sqlite3').as_uri()+'?mode=ro',uri=True,timeout=10) as db:
        db.row_factory=sqlite3.Row
        row=db.execute(sql+' ORDER BY id DESC LIMIT 1',values).fetchone()
    if row is None:
        raise ValueError('没有找到这个条目的登记导出')
    return dict(row)


def run(args):
    from tools.compare_export_tracks import compare, read, sha
    row = registered(args)
    video = Path(row['output_path'])
    if sha(video)!=row['sha256']:
        raise ValueError('磁盘成片指纹与登记记录不符')
    folder = args.out or ROOT/'data/验收/内部音画复核'/f"条目{row['item_id']}-导出{row['id']}-{row['sha256'][:12]}"
    folder.mkdir(exist_ok=True,parents=True)
    import fcntl
    # An item may be reviewed while another version renders. Lock this receipt folder only.
    with (folder/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        transcript = folder/'整轨逐词盲听.json'
        if not transcript.exists():
            subprocess.run(['uv','run','--offline','--no-project','--python','3.12','--with','mlx-whisper==0.4.3',
                'python',str(Path(__file__).resolve()),'--whisper-worker',str(video),str(transcript)],check=True)
        speech=read(transcript)
        if speech['media_sha256']!=row['sha256']:
            raise ValueError('输出目录里已有其他成片的盲听记录')
        hearings=folder/'分段纯音轨盲听.json'
        try:
            listen_export(video,hearings,args.endpoint,ALIAS,12,args.reuse_qwen)
        except MissingAudioWindow:
            with local_omni(args.cache,folder) as url:
                listen_export(video,hearings,url,ALIAS,12,args.reuse_qwen)
        visual = args.visual or video.with_name('internal-review.json')
        if not visual.is_file():
            print(f'导出 {row["id"]} 已完成纯音轨盲听。等待本版独立画面记录 {visual}',file=sys.stderr)
            return 2
        report=compare(video,Path(row['manifest_path']),transcript,visual,hearings,folder/'逐镜音画对照.json')
        brief={'item_id':row['item_id'],'render_id':row['id'],'export_sha256':row['sha256'],'scope':'internal_diagnostics',
               'coverage':report['coverage'],'original_audio_timestamp_gaps':report['original_audio_timestamp_gaps'],
               'source_timing_exceptions':report['source_timing_exceptions'],
               'word_results':report['word_checks']['status_counts'],'unresolved_words':report['unresolved_words'],
               'music_dominant_ranges':report['music_dominant_ranges'],
               'music_without_registered_or_recognized_speech':report['music_with_no_recognized_or_registered_voice'],
               'picture_result':report['visual_decision'],'picture_issues':report['visual_issues'],
               'picture_followup':(report.get('visual_followup') or {}).get('corrected_findings',[])}
        atomic_json(folder/'内部检查摘要.json',brief)
        print(f"条目 {row['item_id']}，导出 {row['id']}；{len(report['timeline'])} 镜，"
              f"{report['coverage']['actual_audio_seconds']:.2f} 秒，{len(report['unresolved_words'])} 句待核。\n{folder/'内部检查摘要.json'}")
        return 0


if __name__=='__main__':
    if len(sys.argv)==4 and sys.argv[1]=='--whisper-worker':
        whisper_worker(Path(sys.argv[2]),Path(sys.argv[3]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        item=parser.add_mutually_exclusive_group(required=True)
        item.add_argument('--item-id',type=int,help='默认取条目最新登记导出')
        item.add_argument('--video',type=Path,help='已登记成片的具体 MP4 路径')
        parser.add_argument('--render-id',type=int)
        parser.add_argument('--out',type=Path)
        parser.add_argument('--visual',type=Path,help='同一 MP4 的独立画面回执')
        parser.add_argument('--endpoint',help='已启动的本机 Qwen Omni chat/completions 入口')
        parser.add_argument('--reuse-qwen',type=Path,help='仅复用模型、提示和送入WAV完全相同的窗口')
        parser.add_argument('--cache',type=Path,default=Path.home()/'Library/Caches/video-workbench/omni-acceptance')
        sys.exit(run(parser.parse_args()))
