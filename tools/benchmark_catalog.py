"""Isolated metadata benchmark. No media is decoded and no production DB is touched."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import statistics
import sys
from time import perf_counter
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
import knowledge as kb


def timed(fn, n=40):
    ms=[]
    for _ in range(n):
        t=perf_counter();fn();ms.append((perf_counter()-t)*1000)
    return dict(n=n,median_ms=round(statistics.median(ms),2),p95_ms=round(sorted(ms)[int(.95*n)-1],2))


def run(base):
    app.DATA=base;app.DB=base/'test.sqlite3';kb.VAULT=base/'vault'
    app.initialize()
    with app.connect() as db:
        db.executemany("INSERT INTO batches(name,path,status) VALUES(?,?,'indexed')",[(f'批次{i}',f'/模拟/{i}') for i in range(300)])
        db.executemany("INSERT INTO assets(batch_id,path,name,status,duration) VALUES(?,?,?,'ready',12)",
                       ((1+i//1000,f'/模拟/{i}.mp4',f'{i}.mp4') for i in range(300000)))
        db.execute("UPDATE assets SET status='error' WHERE id=500")
        db.execute('DELETE FROM assets WHERE id=501')
        assert tuple(db.execute('SELECT total,ready,failed FROM batch_counts WHERE batch_id=1').fetchone())==(999,998,1)
    notes=kb.VAULT/'案例';notes.mkdir(parents=True)
    for i in range(10000):
        (notes/f'素材复盘{i:05}.md').write_text('商品方法 [[季度复盘]]\n'+'核实实际规格。'*40)
    start=perf_counter();assert kb.reindex(app.connect)['changed']==10000;cold=perf_counter()-start
    start=perf_counter();assert kb.reindex(app.connect)['changed']==0;warm=perf_counter()-start
    with app.connect() as db:
        assert sum(r[0] for r in db.execute('SELECT total FROM batch_counts'))==299999
        assert len(kb.catalog(db,'09999'))==1
        assert len(kb.catalog(db,''))==40
        return dict(scope='本机合成元数据；未解码视频、未调用模型，不代表日产能',assets_inserted=300000,batches=300,
                    notes_on_disk=10000,first_index_seconds=round(cold,2),unchanged_rescan_seconds=round(warm,2),
                    home=timed(lambda:app.snapshot(light=True)),knowledge_find=timed(lambda:kb.catalog(db,'09999')),
                    next_ready=timed(lambda:db.execute("SELECT id FROM assets WHERE batch_id=300 AND status='ready' ORDER BY id LIMIT 1").fetchone()),
                    db_mib=round(app.DB.stat().st_size/1024**2,2))

if __name__=='__main__':
    with TemporaryDirectory() as temp:
        print(json.dumps(run(Path(temp)),indent=2,ensure_ascii=False))
