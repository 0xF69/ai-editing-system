"""Score anonymous, independently filmed buyer reviews with the production matcher."""
import hashlib
import json
import os
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from visual_selection import find_matches

def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2))

def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()

def test_pair(folder, enrollment, positive, roles, negatives):
    trial = folder / ('test-' + enrollment + '-to-' + positive)
    for name in ('batch','reverse','anonymous'):
        (trial/name).mkdir(exist_ok=True,parents=True)
    def link(src, dest):
        if not dest.exists():
            os.link(src,dest)
        assert sha(src)==sha(dest)
    link(folder/enrollment/'original.mp4',trial/'batch/jacket.mp4')
    save(trial/'reverse/jacket.json',[{'start':a,'end':b} for _,a,b in roles])
    catalog={'action_order':[(i+1,role) for i,(role,_,_) in enumerate(roles)]}
    candidates=[(folder/positive/'original.mp4', True),*((path,False) for path in negatives)]
    random.Random(20261112).shuffle(candidates)
    assets={};truth={}
    for i,(path,label) in enumerate(candidates):
        assets[i]=trial/'anonymous'/f'{i:03}.mp4'
        link(path,assets[i])
        truth[i]={'positive':label,'file':str(path.relative_to(ROOT)),'sha256':sha(path)}
    save(trial/'frozen-inputs.json',{'enrollment_sha256':sha(trial/'batch/jacket.mp4'),
         'matcher_sha256':sha(ROOT/'visual_selection.py'),'roles':roles,'answer_key':truth})
    predicted={}
    for i,path in assets.items():
        choices,errors=find_matches({i:path},trial,catalog)
        if errors:raise ValueError(f'解码不完整：{i}')
        predicted[i]=[{'role':role,'start':c[2],'end':c[3],'distance':c[0]} for role,c in choices.items()]
    save(trial/'predictions.json',predicted)
    metrics={'tp':0,'fn':0,'fp':0,'tn':0}
    for i,observations in predicted.items():
        label=truth[i]['positive']
        metrics[('tp' if label else 'fp') if observations else ('fn' if label else 'tn')]+=1
    save(trial/'metrics.json',metrics)
    print(enrollment,metrics,predicted,flush=True)

if __name__=='__main__':
    folder=ROOT/'data/buyer-trial'
    foreign=[folder/x/'original.mp4' for x in ('other-0','other-1')]
    test_pair(folder,'buyer-0','buyer-1',[('正面口袋',0,3),('衣领',3.25,6.4),('面料标识',7,9.1)],
              foreign+[folder/'navy-0/original.mp4', ROOT/'data/shell-motion/sources/montane.mp4'])
    test_pair(folder,'navy-0','navy-1',[('正面上身',0,1.2),('侧身',1.4,2.6),('背面上身',3.2,4.9),('正面收尾',6.6,7.85)],
              foreign+[folder/'buyer-0/original.mp4', ROOT/'data/shell-motion/sources/montane.mp4'])

    test_pair(folder,'navy-0','navy-whole',[('正面上身',0,1.2),('侧身',1.4,2.6),('背面上身',3.2,4.9),('正面收尾',6.6,7.85)],
              foreign+[folder/'buyer-0/original.mp4', ROOT/'data/shell-motion/sources/montane.mp4'])
