import json
import tempfile
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from buyer_sources import collect, reviews, same_picture, signature

URL='https://store.shopping.yahoo.co.jp/shop/coat.html'
CANDIDATE=dict(id=1, source_url=URL, item='shop_coat', color='navy')


def review_page(item='coat', seller='shop', color='navy'):
    url=f'https://store.shopping.yahoo.co.jp/{seller}/{item}'
    row=dict(id='review',ppid='account',maskYid='masked',subCodeOptions=[dict(name='カラー',value=color)],
             videos=[dict(id='review', yvpContentId=123,isCatalogReview=False,
                          pageUrl=url+'/review-movie/review/123',duration=8)])
    data=dict(item=dict(url=url+'.html',srid=item),review=dict(itemReviews=[row]))
    return '<script id="__NEXT_DATA__">'+json.dumps(dict(props=dict(pageProps=data)))+'</script>'


class BuyerSources(unittest.TestCase):
    def collect_page(self, rows):
        page=json.loads(review_page().split('>',1)[1].rsplit('<',1)[0])
        page['props']['pageProps']['review']['itemReviews']=rows
        return '<script id="__NEXT_DATA__">'+json.dumps(page)+'</script>'

    def row(self, number, author=None):
        row=json.loads(review_page().split('>',1)[1].rsplit('<',1)[0])['props']['pageProps']['review']['itemReviews'][0]
        row.update(id=f'review{number}',ppid=author or f'account{number}',maskYid=f'buyer{number}')
        row['videos'][0].update(id=row['id'],yvpContentId=number,
            pageUrl=f'https://store.shopping.yahoo.co.jp/shop/coat/review-movie/{row["id"]}/{number}')
        return row

    def collect_with_downloads(self, root, rows, download, signature):
        with patch('buyer_sources.urlopen') as response, patch('buyer_sources.download',side_effect=download), \
                patch('buyer_sources.signature',side_effect=signature):
            response.return_value.__enter__.return_value.read.return_value=self.collect_page(rows).encode()
            return collect(CANDIDATE,root)

    def test_wrong_model_rejected_even_if_color_matches(self):
        with self.assertRaisesRegex(ValueError,'编号'):
            reviews(CANDIDATE,review_page(item='other'))

    def test_variant_and_cross_product_link_excluded(self):
        for page in [review_page(color='beige'),review_page().replace('/coat/review-movie','/other/review-movie')]:
            accepted,skipped=reviews(CANDIDATE,page)
            self.assertFalse(accepted)
            self.assertEqual(len(skipped),1)
        self.assertEqual(reviews(CANDIDATE,review_page())[0][0]['item'],'shop_coat')

    def test_similar_transcode(self):
        self.assertTrue(same_picture(bytes([61])*2048,bytes([62])*2048))
        self.assertFalse(same_picture(bytes([61])*2048,bytes([172])*2048))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is required')
    def test_resized_video_transcode_is_still_a_duplicate(self):
        with tempfile.TemporaryDirectory() as temp:
            original=Path(temp)/'original.mp4';copy=Path(temp)/'copy.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=720x1280:rate=15',
                '-t','2','-an','-c:v','libx264','-preset','ultrafast',str(original)],check=True,timeout=30)
            subprocess.run(['ffmpeg','-v','error','-i',str(original),'-vf','scale=360:640',
                '-an','-c:v','libx264','-preset','ultrafast',str(copy)],check=True,timeout=30)
            self.assertTrue(same_picture(signature(original,2),signature(copy,2)))

    def test_missing_records_cannot_be_handed_off(self):
        with tempfile.TemporaryDirectory() as root:
            folder=Path(root)/'1'
            folder.mkdir()
            (folder/'来源.json').write_text(json.dumps(dict(candidate_id=1,item='shop_coat',color='navy',
                                                     product_url=URL,accepted=[])))
            with self.assertRaises(ValueError):
                collect(CANDIDATE,Path(root))

    def test_same_author_and_reposted_picture_do_not_make_two_sources(self):
        def download(entry,path):
            path.write_bytes(entry['video_id'].encode())
            return 8
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            with self.assertRaisesRegex(ValueError,'两位买家'):
                self.collect_with_downloads(root,[self.row(1),self.row(2,'account1'),self.row(3)],
                                            download,lambda *_:bytes([60])*2048)
            self.assertEqual(list(root.iterdir()),[])

    def test_failed_download_is_skipped_and_independent_sources_survive(self):
        def download(entry,path):
            path.write_bytes(entry['video_id'].encode())
            if entry['video_id']=='1':raise ValueError('无法完整解码视频')
            return 8
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            folder,receipt=self.collect_with_downloads(root,[self.row(1),self.row(2),self.row(3)],
                download,lambda path,_:bytes([int(path.stem)*60])*2048)
            self.assertEqual([r['video_id'] for r in receipt['accepted']],['2','3'])
            self.assertEqual(receipt['excluded'],[['1','无法完整解码视频']])
            self.assertFalse((folder/'1.mp4').exists())
            self.assertTrue(all(r['rights']=='仅内部试剪，发布权限待核' for r in receipt['accepted']))
            # A repeated request must reuse the handoff; no network or downloads.
            with patch('buyer_sources.urlopen',side_effect=AssertionError('unexpected network')):
                self.assertEqual(collect(CANDIDATE,root),(folder,receipt))
            (folder/'2.mp4').write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'已改变'):
                collect(CANDIDATE,root)

    def test_interrupted_collection_cannot_publish_partial_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            def stop(entry,path):
                path.write_bytes(b'partial')
                raise KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.collect_with_downloads(root,[self.row(1),self.row(2)],stop,lambda *_:b'x')
            self.assertEqual(list(root.iterdir()),[])

    def test_unsupported_platform_cannot_start_a_download(self):
        with tempfile.TemporaryDirectory() as temp, patch('buyer_sources.urlopen') as request:
            with self.assertRaisesRegex(ValueError,'支持 Yahoo'):
                collect(dict(CANDIDATE,source_url='https://www.douyin.com/video/123'),Path(temp))
            request.assert_not_called()
