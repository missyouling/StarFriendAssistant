import unittest
from high_friend_status import FriendAvailability as Row
from high_friend_roster_view import roster_view, observation_label


class RosterViewTests(unittest.TestCase):
    def test_actual_order_is_not_candidate_priority_order(self):
        rows = [Row('a', 'A', 'priority', 90), Row('b', 'B', 'ready'),
                Row('c', 'C', 'pending')]
        runtime = dict(state='running', round_active=True, current_id='c',
                       ordered_pending_ids=('b', 'a'))
        visible, summary = roster_view(rows, runtime, 'actual', now=100)
        self.assertEqual([r[0] for r in visible], ['c', 'b', 'a'])
        self.assertEqual(visible[0][2], '当前处理')
        self.assertIn('不补点', visible[0][-1])
        self.assertIn('实际队列顺序', summary)
        preview, _ = roster_view(rows, runtime, 'preview', now=100)
        self.assertEqual([r[0] for r in preview], ['a', 'b'])
        self.assertEqual(preview[0][2], '已到期·优先复访')
        pending, _ = roster_view(rows, runtime, 'pending', now=100)
        self.assertEqual(pending[0][2], '采集结果待确认')

    def test_stopped_never_claims_actual_round_or_execution_eta(self):
        rows = [Row('a', '', 'priority', 90)]
        visible, summary = roster_view(rows, dict(state='stopped', round_active=False,
                        ordered_pending_ids=('a',)), 'actual', now=100)
        self.assertEqual(visible, [])
        self.assertIn('尚无正在执行', summary)
        self.assertIn('候选不是执行承诺', summary)

    def test_due_time_is_retained_and_countdown_updates(self):
        rows = [Row('a', '', 'waiting', 150), Row('b', '', 'priority', 90)]
        visible, _ = roster_view(rows, {}, now=100)
        self.assertIn('还有 0分50秒', visible[0][3])
        self.assertIn('已到期', visible[1][3])
        self.assertNotEqual(visible[1][3], '现在')

    def test_observation_distinguishes_unseen_unknown_other(self):
        self.assertEqual(observation_label(Row('a', '', 'ready')), '尚无本作物的观察记录')
        unknown = observation_label(Row('b', '', 'ready', observed_at=50, visible_scissors=24))
        self.assertIn('作物未识别', unknown)
        self.assertIn('24 把剪刀', unknown)
        other = observation_label(Row('c', '', 'ready', observed_at=50, crop_match='other',
                                      observed_crop='其他作物', growth_stage='mature'))
        self.assertIn('非目标作物', other)
        self.assertIn('成熟样本', other)

    def test_filters_and_yielded_schedule(self):
        rows = [Row('a', '', 'waiting', 150), Row('b', '', 'pending')]
        visible, summary = roster_view(rows, dict(state='yielded', round_active=True,
                   ordered_pending_ids=('b',), reason='等待种植完成', next_run_at=200),
                   'pending', now=100)
        self.assertEqual([r[0] for r in visible], ['b'])
        self.assertIn('计划唤醒', summary)
        self.assertIn('可能因种植/订单让行', summary)


if __name__ == '__main__':
    unittest.main()
