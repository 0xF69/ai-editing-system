import unittest
from unittest.mock import patch

import production_caption_bounds as edges
from production_internal_review import caption_conflict,caption_samples
from production_render import caption_overlays


class SourceSubtitles(unittest.TestCase):
    def test_only_whole_matching_lines_are_replaced_on_observed_frames(self):
        cue=dict(start=0,end=1,text='看这个X型交叉结构！')
        native=[dict(start=.21,end=.42,text='看这个x型交叉结构'),
                dict(start=.8,end=.8,text='看这个X型交叉结构'),dict(start=0,end=1,text='看这个')]
        result=caption_overlays([cue],native)
        self.assertEqual([(c['start'],c['end']) for c in result],[(0,.24),(.44,.8),(.84,1)])
        self.assertEqual(cue,dict(start=0,end=1,text='看这个X型交叉结构！'))
        self.assertEqual(caption_overlays([cue],[dict(start=.013,end=.013,text=cue['text'])]),[cue])

    def test_only_an_existing_carry_over_can_yield_its_sub_frame_to_visible_native_words(self):
        cues=[dict(start=0,end=.01,text='上一句'),dict(start=.01,end=1,text='看支架')]
        native=[dict(start=0,end=.96,text='看支架')]
        self.assertEqual(caption_overlays(cues,native,True),[])
        self.assertEqual(caption_overlays(cues,native),[cues[0]])
        self.assertEqual(caption_overlays(cues,[],True),cues)

    def test_an_unreadable_source_frame_stops_dense_edge_extension(self):
        old=[dict(start=.12,end=.28,text='看支架')]
        readings={i:{'看支架'} for i in range(12)}
        readings[1]={'看别款'}
        readings[9]=set()
        self.assertEqual(edges.extend_edges(old,readings,12),[dict(start=.08,end=.32,text='看支架')])
        log={}
        with patch.object(edges.sys,'platform','darwin'),patch.object(edges.shutil,'which',return_value='swift'), \
             patch.object(edges,'_read_edges',side_effect=OSError('素材临时不可读')):
            self.assertEqual(edges.refine({},old,12,log),old)
        self.assertIn('沿用已有阳性',log['status'])

    def test_actual_reading_distinguishes_duplicate_from_unreadable_glyph_or_regular_outline(self):
        sample=dict(text='看这个X型交叉结构',position='bottom')
        def reading(*words,duplicate=False,overlap=False):
            return caption_conflict(sample,dict(lines=list(words),duplicate=duplicate,overlap=overlap))
        self.assertEqual(reading(sample['text'],duplicate=True),(False,False))
        self.assertEqual(reading('看这个x型交叉结构',sample['text'],duplicate=True),(True,False))
        self.assertEqual(reading('看这个V型交叉结构',sample['text'],overlap=True),(False,True))
        self.assertEqual(reading('探险哥',sample['text']),(False,False))

    def test_review_checks_native_boundaries_and_actual_last_frame(self):
        shot=dict(start=10,end=11,timeline_start=0,timeline_end=1,
                  cues=[dict(start=0,end=1,text='看支架')],confirmed_source_captions=[dict(start=.12,end=.6,text='看支架')])
        times={r['at'] for r in caption_samples(dict(shots=[shot]))}
        self.assertTrue({0,.08,.12,.6,.64,.96}.issubset(times))
        self.assertTrue(all(0<=t<1 for t in times))
