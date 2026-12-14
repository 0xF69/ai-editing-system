import unittest

from production_action_sync import findings, registered_observation, sample_lines


class ActionSync(unittest.TestCase):
    def test_cross_cut_uses_original_in_points_and_video_frame_clock(self):
        plan=dict(shots=[dict(start=10,end=10.615),dict(start=19,end=20)],
                  voice_timeline=[dict(start=0,end=.7,final_start=.42,transcript='拎走')])
        samples=sample_lines(plan)[0]['samples']
        self.assertEqual([(x['shot'],x['at'],x['source_at']) for x in samples],
                         [(1,.44,10.44),(2,.64,19.04),(2,.72,19.12),(2,.96,19.36),(2,1.08,19.48)])

    def test_late_and_missing_actions_are_returned_with_the_spoken_line(self):
        lines=[dict(text='拎着就走',start=3.6,samples=[dict(at=t) for t in (3.6,3.8,4.12,4.76)])]
        early=dict(line=1,kind='action',first_column=2,seen='手把椅子提起')
        self.assertFalse(findings(lines,[early],.32))
        for col in (0,3,4):
            with self.subTest(column=col):
                self.assertIn('3.60 秒「拎着就走」',findings(lines,[dict(early,first_column=col)],.32)[0])
        self.assertFalse(findings(lines,[dict(early,kind='context',first_column=4)],.32))
        for rows in ([],[dict(early,line=2)],[dict(early,first_column=5)],[dict(early,seen='')]):
            with self.subTest(rows=rows),self.assertRaises(ValueError):
                findings(lines,rows,.32)

    def test_verified_source_window_matches_the_exact_frame_and_sha(self):
        shot=dict(asset_id=4,sha256='verified',start=12,end=13)
        window=dict(text='拎起来。',asset_id=4,sha256='verified',start=12.28,end=12.30,evidence='椅腿离地')
        plan=dict(shots=[shot],voice_timeline=[dict(start=0,end=.8,final_start=0,transcript='拎起来')],
                  verified_action_windows=[window])
        line=sample_lines(plan)[0]
        obs=registered_observation(plan,line,1)
        self.assertEqual(obs['source_at'],12.28)
        self.assertEqual(findings([line],[obs],.32),[])
        shot['sha256']='other'
        self.assertEqual(registered_observation(plan,line,1)['first_column'],0)
        self.assertIsNone(registered_observation(plan,dict(line,text='放下来'),1))
