"""P4 mc 决策层单测（离线 sim）。

覆盖：
- equal_best_discards：同弃后向听的候选集自洽（在手里、非财神、同最优向听）；
- decide_discard_mc 对无 sim 能力的对象安全回退 None；
- MCPolicy 在非 sim BoardView 上回退 base(Smart) 解析弃牌。
（完整 rollout EV 正确性依赖 resume/post_draw 语义，已由 tests/test_resume.py 锁定。）
"""
from __future__ import annotations

import unittest

from hzbot.engine.eval_hand import shanten
from hzbot.engine.tiles import BAI, parse
from hzbot.strategy.mc import MCPolicy, decide_discard_mc, equal_best_discards


class EqualBestTest(unittest.TestCase):
    def test_candidates_consistent(self):
        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                "9w", "1b", "2b", "3b", "5t", "白"]
        ids = parse(hand)
        cands = equal_best_discards(ids, [])
        self.assertTrue(cands)
        # 每张候选弃后都达到全局最优向听
        all_vals = []
        for t in set(ids):
            if t == BAI:
                continue
            after = list(ids)
            after.remove(t)
            all_vals.append((shanten(after, []).best, t))
        gmin = min(v for v, _ in all_vals)
        expect = {t for v, t in all_vals if v == gmin}
        self.assertEqual(set(cands), expect)
        self.assertNotIn(BAI, cands)


class McGuardTest(unittest.TestCase):
    def test_decide_mc_returns_none_without_sim_board(self):
        bare = object()  # 无 remaining_by_kind / visible_counts
        self.assertIsNone(decide_discard_mc(bare, [1, 2]))

    def test_mcpolicy_falls_back_to_smart_on_non_sim_board(self):
        class Fake:
            phase = "draw"

            def __init__(self, hand):
                self.my_hand = hand
                self.my_melds = []
                self.catch_play = False
                self.drawn_tile = None

            def is_my_turn(self):
                return True

        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                "9w", "1b", "2b", "3b", "5t", "北"]
        pol = MCPolicy()
        act = pol.decide(Fake(hand))
        self.assertEqual(act["action"], "discard")
        self.assertIn(act["tile"], hand)


if __name__ == "__main__":
    unittest.main()
