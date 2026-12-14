"""Fetch only the pinned Python package and its license (no sample videos or paid APIs)."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from urllib.request import urlopen
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from reference_library import REV

root=Path(__file__).resolve().parents[1]/'data/rea-full'
repo='JuneYaooo/rea-video'
def install(row):
    rel=row['path'];path=root/rel
    def valid(b):return hashlib.sha1(b'blob '+str(len(b)).encode()+b'\0'+b).hexdigest()==row['sha']
    if path.is_file() and valid(path.read_bytes()):return
    b=urlopen(f'https://raw.githubusercontent.com/{repo}/{REV}/{rel}',timeout=40).read()
    if not valid(b):raise ValueError('源码校验失败：'+rel)
    path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_suffix(path.suffix+'.part')
    tmp.write_bytes(b);tmp.replace(path)

if __name__=='__main__':
    rows=json.load(urlopen(f'https://api.github.com/repos/{repo}/git/trees/{REV}?recursive=1',timeout=30))['tree']
    files=[r for r in rows if r['type']=='blob' and (r['path'].startswith('rea_video/') or r['path']=='LICENSE')]
    with ThreadPoolExecutor(6) as pool:list(pool.map(install,files))
    print(f'rea-video {REV[:12]} · {len(files)} 个文件已核对')
