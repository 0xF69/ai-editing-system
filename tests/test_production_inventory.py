from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import production_inventory as inv


class Inventory(unittest.TestCase):
    def test_licensed_landscape_live_action_keeps_its_real_metadata(self):
        with TemporaryDirectory() as tmp,sqlite3.connect(':memory:') as db:
            db.row_factory=sqlite3.Row
            db.executescript("""CREATE TABLE model_configs(purpose,protocol,provider,base_url,model,key_env);
                INSERT INTO model_configs VALUES('素材理解','provider-native','fixture','http://localhost','video','UNUSED');
                CREATE TABLE assets(id,batch_id,path,status);""")
            path=Path(tmp)/'live.mp4';path.write_bytes(b'fixture')
            db.execute('INSERT INTO assets VALUES(1,7,?,"ready")',(str(path),))
            entry=dict(asset_id=1,sku='123',source='自摄测试',rights_evidence='测试摄影组授权',
                       live_action=True,ai_generated=False,ai_evidence=None,native_vertical=False)
            with patch.object(inv,'media',return_value=(160,90,8)),patch.object(inv,'_cached',return_value=[dict(start=0,end=8,visual='展开椅架')]):
                result=inv.shots(db,dict(sku='123',batch_id=7),dict(sku='123',assets=[entry]))
                self.assertTrue(result[0]['live_action'])
                self.assertFalse(result[0]['ai_generated'])
                self.assertFalse(result[0]['native_vertical'])
                self.assertIsNone(result[0]['ai_evidence'])
                entry['rights_evidence']=None
                with self.assertRaises(ValueError):
                    inv.shots(db,dict(sku='123',batch_id=7),dict(sku='123',assets=[entry]))

    def test_cache_keeps_visuals_but_refreshes_rights(self):
        with TemporaryDirectory() as tmp,sqlite3.connect(':memory:') as db:
            db.row_factory=sqlite3.Row
            db.executescript("""CREATE TABLE model_configs(purpose,protocol,provider,base_url,model,key_env);
                INSERT INTO model_configs VALUES('素材理解','provider-native','fixture','http://localhost','video','UNUSED');
                CREATE TABLE assets(id,batch_id,path,status);""")
            path=Path(tmp)/'asset.mp4'
            path.write_bytes(b'fixture')
            db.execute('INSERT INTO assets VALUES(1,7,?,"ready")',(str(path),))
            entry=dict(asset_id=1,sku='123',source='拍摄团队',rights_evidence='凭据A',ai_generated=True,ai_evidence="来源方生成记录",native_vertical=True)
            batch=dict(sku='123',batch_id=7)
            manifest=dict(sku='123',assets=[entry])
            parts=[[dict(start=0,end=3,visual='手展开椅架')],[dict(start=1,end=4,visual='将椅子收回袋中')]]
            with patch.object(inv,'CACHE',Path(tmp)/'cache'),patch.object(inv,'media',return_value=(90,160,100)), \
                    patch.object(inv,'_observe',side_effect=parts) as observe:
                first=inv.shots(db,batch,manifest)
                self.assertEqual([s['start'] for s in first],[0,91])
                self.assertEqual(observe.call_count,2)
                entry['rights_evidence']='凭据B'
                second=inv.shots(db,batch,manifest)
                self.assertEqual(observe.call_count,2)
                self.assertEqual(second[1]['rights_evidence'],'凭据B')
                entry['rights_evidence']='未知'
                with self.assertRaises(ValueError): inv.shots(db,batch,manifest)
                self.assertEqual(observe.call_count,2)

    def test_bad_segments(self):
        for spans in ([(2,1)],[(0,3),(2,7)],[(0,10.1)],[(0,float('nan'))],[(0,True)]):
            with self.assertRaises(ValueError):
                inv._segments([dict(start=s,end=e,visual='打开') for s,e in spans],10)
