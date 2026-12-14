"""Import source observations and classify the evidence available for selection."""
import json
import re
from urllib.parse import urlsplit


def import_candidates(db, entries):
    if not isinstance(entries, list) or not entries:
        raise ValueError('请导入包含候选商品的 JSON 数组')
    for row in entries:
        if not isinstance(row, dict):
            raise ValueError('每条候选都应为对象')
        for key in ('platform','name','source_url','scope'):
            if not isinstance(row.get(key),str) or not row[key].strip():
                raise ValueError(f'候选缺少 {key}')
        link = urlsplit(row['source_url'])
        if link.scheme not in ('http','https') or not link.hostname or link.username or link.password:
            raise ValueError('来源需为公开 HTTP(S) 地址')
        if row['scope'] not in ('product','video_product','video','unknown'):
            raise ValueError('请注明指标归属范围')
        works = row.get('works', [])
        if not isinstance(works, list) or any(
                not isinstance(work, dict) or not isinstance(work.get('video_id'), str)
                or not re.fullmatch(r'[0-9]{1,32}', work['video_id'])
                or not isinstance(work.get('creator'), str) for work in works):
            raise ValueError('请提供作品数字 ID 和作者')
        if row.get('observation_type') == 'third_party_estimate' and row.get('paid_orders') is not None:
            raise ValueError('榜单预估销量请记录在作品区间，支付订单填 null')
        for key in ('views','paid_orders'):
            value=row.get(key)
            if value is not None and (type(value) is not int or value<0):
                raise ValueError(f'{key} 请填写可核实的非负整数，未知填 null；区间或估算写入备注')
        metric = row.get('metric')
        if metric is not None:
            units = {'activity_gmv_share':'percent','gmv':'CNY','orders':'单'}
            if (not isinstance(metric,dict) or metric.get('kind') not in units
                    or metric.get('unit')!=units[metric['kind']]
                    or type(metric.get('value')) not in (float,int)
                    or not 0 <= metric['value'] < float('inf')
                    or metric.get('comparison') not in ('gt','eq')):
                raise ValueError('请核对披露指标、数值、单位和上下限')
        window = row.get('window') or ''
        if not isinstance(window,str):
            raise ValueError('统计周期请填写文本或 null')
        db.execute('''INSERT INTO candidates(platform,name,url,period,observation) VALUES(?,?,?,?,?)
                      ON CONFLICT(platform,name,url,period) DO UPDATE SET observation=excluded.observation''',
                   (row['platform'],row['name'],row['source_url'],window,json.dumps(row,ensure_ascii=False)))


def list_candidates(db, before=None, query="", limit=None, only=None):
    result=[]
    sql='SELECT id,observation FROM candidates WHERE 1=1'
    args=[]
    if only is not None: sql+=' AND id=?';args.append(only)
    if before is not None: sql+=' AND id<?';args.append(before)
    if query: sql+=' AND instr(name,?)>0';args.append(query)
    sql+=' ORDER BY id DESC' if limit else ' ORDER BY id'
    if limit: sql+=' LIMIT ?';args.append(limit)
    for record in db.execute(sql,args):
        row=json.loads(record['observation'])
        if row.get('observation_type') == 'third_party_estimate':
            label='第三方榜单线索，待核作品成交'
        elif row.get('paid_orders',0) and row.get('window') and row['scope']=='video_product':
            label='有作品与商品归因的成交记录'
        elif row.get('paid_orders',0) and row.get('window') and row['scope']=='product':
            label='有商品成交记录，待核短视频贡献'
        elif row.get('views',0) and row['scope'] in ('video','video_product'):
            label='有播放数据，可研究内容'
        elif row.get('metric') and row['scope']=='product':
            label='商品经营案例，待核作品成交'
        elif row.get('metric') and row['scope']=='video':
            label='作品表现案例，待核具体商品'
        else:
            label='待补证据'
        result.append(dict(row,id=record['id'],basis=label))
    return result
