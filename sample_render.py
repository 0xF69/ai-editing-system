"""Render a local test timeline with continuous audio from the main source."""
from pathlib import Path
import math
import subprocess
from uuid import uuid4


def portrait_filter(shot):
    center = float(shot.get('crop_x', .5))
    if not 0 <= center <= 1:
        raise ValueError('无效的主体位置')
    portrait = f"scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280:x='clip(iw*{center}-ow/2,0,iw-ow)',setsar=1"
    if shot.get('flip'):
        portrait = 'hflip,' + portrait
    if 'detail' in shot:
        x,y,size = shot['detail']
        if not (0 <= x <= 1 and 0 <= y <= 1 and .25 <= size <= 1):
            raise ValueError('商品特写区域无效')
        end_x,end_y=shot.get('track_to',(x,y))
        if not (0 <= end_x <= 1 and 0 <= end_y <= 1):
            raise ValueError('商品特写终点无效')
        progress=f"clip(t/{shot['out']-shot['in']},0,1)"
        px=f"({x}+({end_x}-{x})*{progress})"
        py=f"({y}+({end_y}-{y})*{progress})"
        portrait += f",crop=iw*{size}:ih*{size}:x='clip(iw*{px}-ow/2,0,iw-ow)':y='clip(ih*{py}-oh/2,0,ih-oh)',scale=720:1280,setsar=1"
    return portrait


def render(assets, timeline, folder, task_id):
    from app import probe

    args = ['ffmpeg', '-v', 'error', '-nostdin']
    filters = []
    length = 0
    for index, shot in enumerate(timeline['shots']):
        source = assets[shot['asset']]
        start, stop = shot['in'], shot['out']
        if not 0 <= start < stop <= probe(source)[0]:
            raise ValueError('素材时间段无效')
        args.extend(['-ss', str(start), '-t', str(stop-start), '-i', str(source)])
        limit = f",trim=end_frame={int(shot['frames'])}" if 'frames' in shot else ''
        filters.append(f'[{index}:v]{portrait_filter(shot)},fps=30{limit},format=yuv420p,setpts=PTS-STARTPTS[v{index}]')
        length += stop-start
    count = len(filters)
    if not count:
        raise ValueError('时间线没有片段')
    if timeline.get('audio_mode') == 'original':
        for i in range(count):
            filters.append(f'[{i}:a]aresample=48000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS[a{i}]')
        filters.append(''.join(f'[a{i}]' for i in range(count)) + f'concat=n={count}:v=0:a=1[audio]')
        audio_map = '[audio]'
    else:
        soundtrack = assets[timeline['audio_asset']]
        offset = timeline['audio_start']
        audio_duration = float(subprocess.check_output(
            ['ffprobe','-v','error','-show_entries','format=duration','-of','csv=p=0',str(soundtrack)]))
        if not 0 <= offset <= audio_duration-length:
            raise ValueError('原声长度不足')
        args.extend(['-ss', str(offset), '-t', str(length), '-i', str(soundtrack)])
        audio_map = f'{count}:a:0'
    labels = [f'[v{i}]' for i in range(count)]
    next_input = count if audio_map == '[audio]' else count+1
    for i, shot in enumerate(timeline['shots']):
        if shot.get('caption_png'):
            args.extend(['-i',str(shot['caption_png'])])
            filters.append(f'{labels[i]}[{next_input}:v]overlay=0:0:format=yuv420[caption{i}]')
            labels[i] = f'[caption{i}]'
            next_input += 1
    filters.append(''.join(labels) + f'concat=n={count}:v=1:a=0[v]')
    folder.mkdir(parents=True, exist_ok=True)
    output = folder / f'task-{task_id}-{uuid4().hex[:8]}.mp4'
    try:
        subprocess.run(args + ['-filter_complex', ';'.join(filters), '-map', '[v]', '-map', audio_map, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-c:a', 'aac', '-movflags', '+faststart', str(output)], check=True)
        duration, width, height = probe(output)
        if (width,height) != (720,1280) or not math.isclose(duration,length,abs_tol=.12):
            raise ValueError('导出规格校验失败')
        subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(output),'-f','null','-'],check=True)
    except Exception:
        output.unlink(missing_ok=True)
        raise
    return output
