"""Collect two distinct buyers' videos for a selected Yahoo Shopping item and color."""
import hashlib
from itertools import combinations
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import threading
from urllib.parse import urlencode
from urllib.request import Request, urlopen, getproxies

from production import digest

LOCK = threading.Lock()
ORIGIN = 'https://store.shopping.yahoo.co.jp'


def choose_candidate(db):
    from candidates import list_candidates
    import deepseek_api
    import knowledge
    from production_notes import DEFAULT_STYLE
    from local_gpt import request
    pool=[]
    # Use the candidate index, never walk the media library to select a product.
    for row in db.execute("""SELECT id FROM candidates WHERE url LIKE 'https://store.shopping.yahoo.co.jp/%'
                             ORDER BY id DESC LIMIT 100"""):
        c=list_candidates(db,only=row['id'])[0]
        if c.get('item') and c.get('color'):
            pool.append(c)
    if not pool:
        raise ValueError('尚无已登记商品编号和颜色的受支持候选')
    if len(pool)==1:
        return pool[0]['id']
    style=knowledge.read(DEFAULT_STYLE,'制作模板')
    prompt='按已确定的成片风格，从可取得买家视频的候选中选一个值得试剪的商品，注意经营证据归属。长素材只是制作条件，还要比较商品是否有吸引人的动作、购买动机和可用原声。未见视频的内容不可编造。只返回 {"id":整数}。'+json.dumps(dict(
        style=dict(note=style['id'],sha=style['hash'],body=style['body']),
        candidates=[{k:c.get(k) for k in ('id','name','basis','note','metric')} for c in pool]),ensure_ascii=False)
    config=db.execute("SELECT * FROM model_configs WHERE purpose='脚本创作'").fetchone()
    response=(deepseek_api.request(config,prompt) if deepseek_api.configured(config)
              else request(prompt))
    choice=response.get('id') if isinstance(response,dict) else None
    if type(choice) is not int or choice not in {c['id'] for c in pool}:
        raise ValueError('模型未选中有效的候选商品')
    return choice


def read_page(url):
    with urlopen(Request(url,headers={'User-Agent':'Mozilla/5.0'}),timeout=30) as reply:
        return reply.read(6_000_000).decode('utf-8')


def page_props(page):
    script=re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',page,re.S)
    if not script:
        raise ValueError('页面没有可读的评价数据')
    return json.loads(script[1])['props']['pageProps']


def reviews(candidate, page, *, fetch_reviews=None):
    match=re.fullmatch(r'https://store\.shopping\.yahoo\.co\.jp/([\w-]+)/([\w-]+)\.html',candidate['source_url'])
    if not match or not candidate.get('color') or candidate.get('item')!='_'.join(match.groups()):
        raise ValueError('候选缺少该来源支持的商品编号或目标颜色')
    data=page_props(page)
    if data['item']['url']!=candidate['source_url'] or data['item']['srid']!=match[2]:
        raise ValueError('网页商品编号与候选不符')
    # Some review pages display the selected options in a different order than the listing.
    dimensions=[v['name'] for v in data['item'].get('individualItemOptionList',[]) if v.get('name')]
    options={}
    for group in data['item'].get('skuIdList',[]):
        for sku,values in group.items():
            key=tuple(v.get('choiceName') for v in values)
            if key and all(key) and sku:
                options.setdefault(key,[]).append(sku)
    found=[]; skipped=[]; seen=set()
    def add(row,videos,source):
        rid=row['id']
        for video in videos:
            vid=str(video['yvpContentId'])
            base=f'{ORIGIN}/{match[1]}/{match[2]}/review-movie/{rid}/{vid}'
            if (video.get('isCatalogReview') is not False or video.get('id')!=rid or
                not vid.isdecimal() or video['pageUrl'].split('?')[0]!=base):
                skipped.append([vid,'评价来源与商品不符']); continue
            if vid in seen:continue
            seen.add(vid)
            if not any(s.get('name')=='カラー' and s.get('value')==candidate['color'] for s in row['subCodeOptions']):
                skipped.append([vid,'购买规格与目标颜色不符']);continue
            if not row.get('ppid') or not row.get('maskYid'):
                skipped.append([vid,'缺买家标识']);continue
            purchased={s.get('name'):s.get('value') for s in row['subCodeOptions']}
            key=tuple(purchased.get(name) for name in dimensions) if dimensions else tuple(s.get('value') for s in row['subCodeOptions'])
            sku=options.get(key,[])
            found.append(dict(item=candidate['item'],spec=row['subCodeOptions'],review=rid,video_id=vid,
                         author=row['maskYid'],author_hash=hashlib.sha256(row['ppid'].encode()).hexdigest(),
                         url=video['pageUrl'],duration=video['duration'],rights='仅内部试剪，发布权限待核',
                         variant_sku=sku[0] if len(sku)==1 else None,review_source=source))
    for row in data['review']['itemReviews']:
        add(row,row.get('videos',[]),candidate['source_url'])
    catalog={(v['id'],v['fileId']):v for v in (data['review'].get('videos') or {}).get('item',[])
             if v.get('isCatalogReview') is False and v.get('id') and v.get('fileId') and v.get('yvpContentId')}
    catalog_ids={str(v['yvpContentId']) for v in catalog.values()}
    params=urlencode(dict(store_id=match[1],page_key=match[2]))
    offset=0
    for number in range(1,11):
        if not fetch_reviews or not catalog_ids-seen or any(
                a['variant_sku'] and a['variant_sku']==b['variant_sku'] and a['author_hash']!=b['author_hash']
                for a,b in combinations(found,2)):
            break
        suffix='' if number==1 else f'/{number}/'
        url=f'https://shopping.yahoo.co.jp/review/item/list{suffix}?{params}'
        try:
            listing=page_props(fetch_reviews(url))
            item=listing['lookupItemEntity']['item']
            if (item.get('storeId'),item.get('pageKey'))!=match.groups():
                raise ValueError('评价分页与商品不符')
            block=listing['reviewEntity']['itemReview']
            for row in block['reviews']:
                # The review index uses a file UUID, while the public player uses a numeric ID.
                videos=[catalog[(row['id'],v['id'])] for v in row.get('videos',[]) if (row['id'],v.get('id')) in catalog]
                add(row,videos,url)
            next_offset=block.get('nextOffset')
            if not isinstance(next_offset,int) or next_offset<=offset or next_offset>=block['filteredCount']:
                break
            offset=next_offset
        except (KeyError,TypeError,ValueError,OSError):
            skipped.append([url,'未能核实本页评价与商品的关联'])
            break
    return found,skipped


def download(entry, target):
    env=os.environ.copy()
    node_modules=Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
    if node_modules.is_dir():env.setdefault('NODE_PATH',str(node_modules))
    proxy=getproxies().get('https')
    if proxy:env['REVIEW_PROXY']=proxy
    player=Path(__file__).parent/'tools/review_player.cjs'
    run=subprocess.run(['node',str(player),entry['url'],entry['video_id']],env=env,capture_output=True,text=True,timeout=65)
    if run.returncode:
        raise ValueError('公开评价播放器不可用，请检查 Chrome、Playwright 和网络')
    cmd=['ffmpeg','-v','error','-nostdin']
    if proxy:cmd+=['-http_proxy',proxy]
    cmd+=['-i',run.stdout.strip(),'-map','0:v:0','-map','0:a:0?','-c','copy','-movflags','+faststart',str(target)]
    if subprocess.run(cmd,capture_output=True,timeout=180).returncode:
        raise ValueError('原视频下载或封装失败')
    from app import probe
    span,w,h=probe(target)
    if span<=0 or min(w,h)<1 or abs(span-entry['duration'])>1.6:
        raise ValueError('下载时长与评价记录不符')
    subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(target),'-f','null','-'],check=True,timeout=90,capture_output=True)
    return span


def signature(path,span):
    return subprocess.check_output(['ffmpeg','-v','error','-i',str(path),'-an','-vf',
        f'fps={8/span},scale=16:16:flags=area,format=gray','-frames:v','8','-f','rawvideo','-'],timeout=60)


def same_picture(a,b):
    return len(a)==len(b) and bool(a) and sum(abs(x-y) for x,y in zip(a,b))/len(a)<4


def collect(candidate, root):
    url=candidate['source_url']
    if not re.fullmatch(r'https://store\.shopping\.yahoo\.co\.jp/[\w-]+/[\w-]+\.html',url):
        raise ValueError('目前自动取买家视频支持 Yahoo 购物商品页')
    root.mkdir(parents=True,exist_ok=True)
    dest=root/str(int(candidate['id']))
    if dest.exists():
        receipt=json.loads((dest/'来源.json').read_text())
        rows=receipt.get('accepted')
        if (receipt.get('candidate_id')!=candidate['id'] or receipt.get('item')!=candidate.get('item')
                or receipt.get('color')!=candidate.get('color') or receipt.get('product_url')!=url
                or not isinstance(rows,list) or len(rows)!=2):
            raise ValueError('已交接批次与候选或双来源记录不符')
        for row in rows:
            if not isinstance(row,dict) or not (isinstance(row.get('video_id'), str) and re.fullmatch(r'[0-9]+',row['video_id'])):
                raise ValueError('原片来源记录无效')
            name=row['video_id']+'.mp4'
            if (row.get('file')!=name or row.get('item')!=receipt['item']
                    or not any(spec.get('name')=='カラー' and spec.get('value')==receipt['color']
                               for spec in row.get('spec',[]))
                    or digest(dest/name)!=row.get('sha256')
                    or json.loads((dest/(name+'.source.json')).read_text())!=row):
                raise ValueError('已交接原片或购买规格记录已改变')
        if any(not rows[0].get(k) or not rows[1].get(k) or rows[0][k]==rows[1][k]
               for k in ('author_hash','review','video_id','sha256')):
            raise ValueError('已交接记录缺少两条独立买家原片')
        if 'identity_scope' in receipt:
            variant=rows[0].get('variant_sku') if rows[0].get('variant_sku')==rows[1].get('variant_sku') else None
            if (receipt.get('variant_sku')!=variant or
                receipt['identity_scope']!=('same_variant' if variant else 'same_listing_and_color')):
                raise ValueError('已交接记录与两位买家的实购规格不符')
        return dest,receipt
    candidates,skipped=reviews(candidate,read_page(url),fetch_reviews=read_page)
    pairs=[(a,b) for a,b in combinations(candidates,2)
           if a['author_hash']!=b['author_hash'] and a['review']!=b['review'] and a['video_id']!=b['video_id']]
    pairs.sort(key=lambda pair:not (pair[0]['variant_sku'] and pair[0]['variant_sku']==pair[1]['variant_sku']))
    selected=[]
    with TemporaryDirectory(dir=root) as stage:
        folder=Path(stage)/'batch';folder.mkdir()
        fingerprints={}
        def fetch(entry):
            vid=entry['video_id']
            if vid in fingerprints:
                return fingerprints[vid]
            path=Path(stage)/(vid+'.mp4')
            try:
                span=download(entry,path)
                fp=signature(path,span)
                if not fp:
                    raise ValueError('画面为空')
                entry.update(file=path.name,seconds=span,sha256=digest(path))
                fingerprints[vid]=fp
            except (ValueError,subprocess.SubprocessError,OSError) as exc:
                skipped.append([vid,str(exc) if isinstance(exc,ValueError) else '无法完整取得或解码视频'])
                fingerprints[vid]=None
            return fingerprints[vid]
        for a,b in pairs:
            first=fetch(a)
            if first is None:continue
            second=fetch(b)
            if second is None:continue
            if same_picture(first,second) or a['sha256']==b['sha256']:
                skipped.append([b['video_id'],f"与 {a['video_id']} 画面重复"]);continue
            selected=[a,b]
            break
        if not selected:
            authors=len({c['author_hash'] for c in candidates})
            details='；'.join(dict.fromkeys(r[1] for r in skipped))
            missing=f'还缺 {2-authors} 位买家的原片' if authors<2 else '请补能完整解码且画面不同的原片'
            raise ValueError(f"未取得两位买家的同款原片：{candidate['item']} {candidate['color']} 核到 {authors} 位买家的同色评价，"
                             +missing+('。'+details if details else ''))
        for row in selected:
            path=folder/row['file']
            (Path(stage)/row['file']).rename(path)
            path.with_suffix('.mp4.source.json').write_text(json.dumps(row,ensure_ascii=False,indent=2))
        a,b=selected
        variant=a['variant_sku'] if a['variant_sku']==b['variant_sku'] else None
        receipt=dict(candidate_id=candidate['id'],product_url=url,item=candidate['item'],color=candidate['color'],
                     accepted=selected,excluded=skipped,variant_sku=variant,
                     identity_scope='same_variant' if variant else 'same_listing_and_color')
        (folder/'来源.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2))
        folder.rename(dest)
    return dest,receipt
