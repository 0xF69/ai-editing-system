import json
import tempfile
import unittest
from pathlib import Path

import production_action_sync as sync


class PriorActionOnsets(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder=Path(tmp.name)
        self.sha='a'*64
        self.clip=dict(asset_id=42,sha256='b'*64,start=3,end=6,framing=None,source='甲的原片')
        self.text='拎起椅子。'
        self.cut=dict(inventory_index=0,start=3.2,end=4.2,copy=self.text)
        self.line=dict(text=self.text,start=0,end=.8,samples=[dict(shot=1,at=.32,source_at=3.52)])
        self.obs=dict(line=1,kind='action',first_column=1,seen='轮脚离地',frames=[dict(supports=True,seen='轮脚离地',checked_through=.32)])
        self.source=dict(shot=1,inventory_index=0,source_range=[3.2,4.2],issues=[],actions=[dict(kind='action',start=3.35,last_frame=3.64,end=3.68,visual='椅架被提离地面')],details=[])

    def save(self,name='item-9-a',manifest=None,legacy=False):
        def write(suffix,obj):
            (self.folder/(name+suffix)).write_text(json.dumps(obj,ensure_ascii=False))
        brief=dict(inventory=[dict(index=0,asset_id=42,start=3,end=6,framing=None)],verified_action_windows=getattr(self,'windows',[]))
        write('.json',dict(manifest_sha256=manifest or self.sha,brief=brief,outline=dict(shots=[self.cut])))
        proof=self.folder/'source.json'
        proof.write_text(json.dumps(dict(source_sha256=self.clip['sha256'])))
        write('.sources.json',[dict(self.source,evidence=str(proof))])
        record=dict(lines=[self.line],observations=[self.obs])
        if not legacy:
            record.update(manifest_sha256=self.sha,shots=[dict(inventory_index=0,asset_id=42,sha256=self.clip['sha256'],framing=None,start=3.2,end=4.2)])
        write('.action.json',record)

    def suggestions(self,clip=None):
        return sync.prior_onsets(self.folder,9,self.sha,[clip or self.clip])

    def test_same_take_deduplicates_across_receipts_and_carries_observed_source_range(self):
        self.save(legacy=True)
        self.line['samples'][0].update(at=.28,source_at=3.48)
        self.obs['frames'][0]['checked_through']=.28
        self.save('item-9-b')
        found=self.suggestions()
        self.assertEqual(len(found),1)
        self.assertEqual((found[0]['inventory_index'],found[0]['sha256'],found[0]['text'],found[0]['seen']),(0,self.clip['sha256'],self.text,'轮脚离地'))
        self.assertEqual(found[0]['take']['last_frame'],3.64)
        self.assertEqual(self.suggestions(dict(self.clip,sha256='c'*64)),[])
        self.assertEqual(self.suggestions(dict(self.clip,asset_id=43)),[])
        self.assertEqual(self.suggestions(dict(self.clip,framing=dict(x=0,y=0,width=160,height=280))),[])

    def test_legacy_needs_independent_source_sha_and_exact_original_wording(self):
        self.save(legacy=True)
        self.assertEqual(len(self.suggestions()),1)
        (self.folder/'source.json').write_text(json.dumps(dict(source_sha256='c'*64)))
        self.assertEqual(self.suggestions(),[])
        self.line['text']='放下椅子。'
        self.save(legacy=True)
        self.assertEqual(self.suggestions(),[])

    def test_wrong_item_manifest_context_late_and_unsupported_are_excluded(self):
        self.save('item-19-a')
        self.save(manifest='d'*64)
        self.assertEqual(self.suggestions(),[])
        self.obs['kind']='context';self.save()
        self.assertEqual(self.suggestions(),[])
        self.obs['kind']='action';self.line['samples'][0].update(at=.36,source_at=3.56);self.save()
        self.assertEqual(self.suggestions(),[])
        self.line['samples'][0].update(at=.32,source_at=3.52);self.obs['frames'][0]['supports']=False;self.save()
        self.assertEqual(self.suggestions(),[])

    def test_registered_window_reuses_its_actual_source_receipt_only(self):
        self.obs=dict(line=1,kind='action',first_column=1,seen='对应原片画格',basis='已核原片时段',source_at=3.52,window_evidence='3.52秒脚离地')
        self.windows=[dict(text=self.text,asset_id=42,sha256=self.clip['sha256'],framing=None,start=3.5,end=3.8,evidence='3.52秒脚离地')]
        self.save(legacy=True)
        row=self.suggestions()[0]
        self.assertEqual(row['seen'],'3.52秒脚离地')
        self.windows[0]['framing']={'x':8};self.save(legacy=True)
        self.assertEqual(self.suggestions(),[])

    def test_frames_before_the_verified_take_and_foreign_crop_are_not_suggestions(self):
        self.line['samples'][0].update(at=.12,source_at=3.32)
        self.obs['frames'][0]['checked_through']=.12
        self.save()
        self.assertEqual(self.suggestions(),[])
        self.line['samples'][0].update(at=.32,source_at=3.52)
        self.obs['frames'][0]['checked_through']=.32
        self.cut['framing']={'x':4,'y':2,'width':120,'height':140};self.save(legacy=True)
        self.assertEqual(self.suggestions(),[])

    def test_only_a_bounded_set_of_recent_item_receipts_is_read(self):
        import os
        self.save('item-9-old')
        old=self.folder/'item-9-old.action.json'
        os.utime(old,ns=(1_000_000_000,1_000_000_000))
        for i in range(8):
            self.save(f'item-9-other-{i}',manifest='d'*64)
        self.assertEqual(self.suggestions(),[])

    def test_static_appearance_misclassified_as_action_is_excluded(self):
        self.cut['copy']=self.line['text']='是谁发明的这把椅子？'
        self.source['details']=[dict(self.source['actions'][0],kind='detail',visual='椅子静置地上')]
        self.source['actions']=[]
        self.save()
        self.assertEqual(self.suggestions(),[])

    def test_opposite_observations_of_the_same_frame_remove_only_that_frame(self):
        self.save()
        self.line['samples'][0].update(at=.316,source_at=3.516)
        self.obs['first_column']=0
        self.obs['frames']=[dict(supports=False,seen='看不见椅脚离开地面')]
        self.save('item-9-b')
        self.assertEqual(self.suggestions(),[])
        self.line['samples'][0].update(at=.28,source_at=3.48)
        self.obs.update(first_column=1,frames=[dict(supports=True,seen='轮脚离地',checked_through=.28)])
        self.save('item-9-c')
        self.assertEqual([x['source_at'] for x in self.suggestions()],[3.48])

