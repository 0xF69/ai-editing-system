"""Import same-name products featured by multiple creators on the public daily video chart."""
import argparse
from collections import defaultdict
from html import unescape
import json
from pathlib import Path
import re
import sys
from urllib.request import Request, urlopen

SOURCE = 'https://www.wenguatang.com/top50.html'


def read_ranking(page):
    pane = re.search(r'<div class="pane" data-p="today"[^>]*>(.*?)</table>', page, re.S)
    if not pane:
        raise ValueError('找不到日榜表格')
    date = re.search(r'(\d{4}-\d{2}-\d{2})（日榜）', pane[1])
    headings = re.findall(r'<th>(.*?)</th>', pane[1], re.S)
    if not date or headings != ['#', '视频 / 带货商品', '达人', '销量', '销售额', '点赞', '转发']:
        raise ValueError('榜期或指标列已变动')
    products = defaultdict(dict)
    for row in re.findall(r'<tr>(.*?)</tr>', pane[1], re.S):
        cells = re.findall(r'<td\b[^>]*>(.*?)</td>', row, re.S)
        if not cells:
            continue
        if len(cells) != 7:
            raise ValueError('日榜列数已变动')
        video = re.search(r'https://www\.iesdouyin\.com/share/video/(\d+)/', cells[1])
        product = re.search(r"<div class='sub'>(.*?)</div>", cells[1], re.S)
        creator = unescape(cells[2].split('<div', 1)[0]).strip()
        if not (video and product and creator):
            raise ValueError('日榜作品、商品或作者字段缺失')
        name = unescape(product[1]).strip()
        products[name][video[1]] = dict(video_id=video[1], creator=creator, rank=int(cells[0]),
                                         sales=cells[3], sales_amount=cells[4])
    if not products:
        raise ValueError('日榜没有可解析的作品')
    result = []
    for name, videos in products.items():
        works = list(videos.values())
        if len({w['creator'] for w in works}) < 2:
            continue
        result.append(dict(platform='抖音', name=name, window=date[1], source_url=SOURCE,
                           observation_type='third_party_estimate', scope='video_product',
                           views=None, paid_orders=None, works=works, usable_assets=[],
                           note='按榜单商品名称归组，具体货号待核。销量和销售额为各作品榜单区间，支付订单及商用素材待核。'))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', type=Path, help='从已有的榜单网页复跑')
    parser.add_argument('--workspace', default='http://127.0.0.1:8765')
    args = parser.parse_args()
    if args.snapshot:
        html = args.snapshot.read_text(encoding='utf-8')
    else:
        request = Request(SOURCE, headers={'User-Agent':'VideoWorkspace/1.0 (public chart reader)', 'Accept':'text/html'})
        with urlopen(request, timeout=30) as response:
            html = response.read().decode('utf-8')
    entries = read_ranking(html)
    if entries:
        payload = json.dumps({'entries': entries}).encode()
        req = Request(args.workspace.rstrip('/') + '/api/candidates', data=payload, headers={'Content-Type':'application/json'})
        with urlopen(req, timeout=15) as response:
            if not json.load(response).get('ok'):
                sys.exit('候选导入失败')
    print(f'共筛出 {len(entries)} 个有多位作者上榜的同名商品')
