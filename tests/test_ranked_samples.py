import unittest
from ranked_samples import match_candidate
from source_search import VideoLinks


class RankedSamplesTests(unittest.TestCase):
    def setUp(self):
        self.candidate=dict(id=1,name='测试牌春季洗衣液袋装',scope='video_product',works=[{'rank':2}])
        self.a=dict(series_name='测试牌 春季洗衣液',item='测试牌春季洗衣液2kg袋装',
                    spec=[{'name':'净含量','value':'2kg'}],author='甲',video_id='100',sha256='aaa')
        self.b=dict(self.a,author='乙',video_id='101',sha256='bbb')

    def test_two_verified_sources_choose_the_ranked_series(self):
        winner,group=match_candidate([self.candidate],{1:self.a,2:self.b})
        self.assertEqual(winner['id'],1)
        self.assertEqual(len(group),2)

    def test_variants_reuploads_and_single_creator_rejected(self):
        for override in [{'item':'不同商品'},{'spec':[{'name':'净含量','value':'1kg'}]},
                         {'video_id':'100'},{'sha256':'aaa'},{'author':'甲'},{'series_name':''}]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                match_candidate([self.candidate],{1:self.a,2:dict(self.b,**override)})

    def test_search_hits_keep_video_links_only(self):
        parser=VideoLinks()
        parser.feed('<a data-mdurl="https://www.douyin.com/video/1234567890123456789">商品<b>展示</b></a>'
                    '<a href="https://example.org/video/9876543210123456789">其他</a>')
        self.assertEqual(parser.links,{'1234567890123456789':'商品展示'})
