"""Run the pinned upstream detector inside its local numpy/OpenCV environment."""
import json
from pathlib import Path
import sys
import re
import subprocess
sys.path.insert(0, str(Path(__file__).resolve().parent / 'rea_vendor'))
from rea_video.media import video_info
from rea_video.shots import build_track, detect_shots


def inspect(path):
    info = video_info(path)
    shots = detect_shots(build_track(path, info))
    if not shots or abs(shots[-1].end - info.duration) > max(.25, 2/info.fps):
        raise ValueError('参考片的解码覆盖与时长不符')
    candidates = [shot.to_dict() for shot in shots]
    corroborated = []
    if any(s['transition_in']=='jump' for s in candidates):
        scan = subprocess.run(['ffmpeg','-hide_banner','-nostdin','-i',str(path),'-an',
                               '-vf',"scale=240:-2,select='gt(scene,0.27)',showinfo",
                               '-f','null','-'],capture_output=True,text=True,check=True)
        corroborated = [float(t) for t in re.findall(r'pts_time:\s*([\d.]+)',scan.stderr)]
    selected = []
    for shot in candidates:
        if shot['transition_in']=='jump' and not any(abs(shot['start']-t)<=.1 for t in corroborated):
            selected[-1]['end'] = shot['end']
            selected[-1]['duration'] = round(shot['end']-selected[-1]['start'],3)
            selected[-1]['end_frame'] = shot['end_frame']
        else:
            selected.append(dict(shot))
    return {'candidates':candidates, 'shots':selected}


if __name__ == '__main__':
    print(json.dumps(inspect(sys.argv[1])))
