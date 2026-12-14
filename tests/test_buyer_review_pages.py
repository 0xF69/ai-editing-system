import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from buyer_sources import collect


class BuyerReviewPages(unittest.TestCase):
    def run_collection(self, *, wrong_file=False, wrong_item=False):
        url='https://store.shopping.yahoo.co.jp/shop/coat.html'
        candidate=dict(id=1,item='shop_coat',color='navy',source_url=url)
        def html(props):
            return io.BytesIO(('<script id="__NEXT_DATA__">'+json.dumps({'props':{'pageProps':props}})+'</script>').encode())
        def row(n,size,summary):
            video=dict(id=f'r{n}',fileId=f'f{n}',yvpContentId=n,duration=5,isCatalogReview=False,
                       pageUrl=f'https://store.shopping.yahoo.co.jp/shop/coat/review-movie/r{n}/{n}')
            return dict(id=f'r{n}',ppid=f'b{n}',maskYid=f'user{n}',
                        subCodeOptions=[dict(name='カラー',value='navy'),dict(name='サイズ',value=size)],
                        videos=[video] if summary else [dict(id=f'f{n}')])
        sizes=['XL','3XL','2XL','2XL']
        initial=[row(i,s,True) for i,s in enumerate(sizes,1)]
        variants=[{s:[dict(choiceName='navy'),dict(choiceName=s)]} for s in set(sizes)]
        requests=[]
        def respond(req,**kwargs):
            u=req.full_url
            requests.append(u)
            if u==url:
                return html(dict(item=dict(url=url,srid='coat',skuIdList=variants,
                    individualItemOptionList=[dict(name='カラー'),dict(name='サイズ')]),review=dict(
                    itemReviews=initial[:2],videos=dict(item=[r['videos'][0] for r in initial]))))
            second='/list/2/' in u
            review=row(4 if second else 3,'2XL',False)
            if second:
                review['subCodeOptions'].reverse()
            if second and wrong_file:
                review['videos'][0]['id']='different-file'
            return html(dict(lookupItemEntity=dict(item=dict(storeId='shop',pageKey='other' if wrong_item else 'coat')),
                             reviewEntity=dict(itemReview=dict(reviews=[review],nextOffset=40 if second else 20,filteredCount=21))))
        def local_media(entry,p):
            p.write_bytes(entry['video_id'].encode())
            return 5
        with tempfile.TemporaryDirectory() as folder, patch('buyer_sources.urlopen',side_effect=respond), \
                patch('buyer_sources.download',side_effect=local_media), \
                patch('buyer_sources.signature',side_effect=lambda p,t:bytes([int(p.stem)*35])*100):
            _,proof=collect(candidate,Path(folder))
        return proof,requests

    def test_prefers_two_independent_purchases_of_identical_variant_from_paged_reviews(self):
        proof,requests=self.run_collection()
        self.assertEqual([r['video_id'] for r in proof['accepted']],['3','4'])
        self.assertEqual(proof['variant_sku'],'2XL')
        self.assertEqual(proof['identity_scope'],'same_variant')
        self.assertEqual(len(requests),3)

    def test_wrong_media_or_other_listing_does_not_become_variant_evidence(self):
        for kwargs in (dict(wrong_file=True),dict(wrong_item=True)):
            with self.subTest(**kwargs):
                proof,_=self.run_collection(**kwargs)
                self.assertIsNone(proof['variant_sku'])
                self.assertEqual(proof['identity_scope'],'same_listing_and_color')
                self.assertEqual([r['video_id'] for r in proof['accepted']],['1','2'])
