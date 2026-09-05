"""smart 策略回归（P3a）：永不出财神 / 爆头形弃孤张 / 抓打圈强制。"""
from __future__ import annotations

import unittest

from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.strategy.base import HuCtx, Policy
from hzbot.strategy.smart import SmartPolicy, SmartV3Policy, _pick_discard_v3 as _pick_discard


def _d(hand_ids):
    return _pick_discard(hand_ids, [], [0] * 34)


class DecideHuTest(unittest.TestCase):
    """E 判胡钩子：默认恒胡（旧策略/基线逐字节不变）；smart3 待接 EV 追番门。"""

    def _ctx(self):
        return HuCtx(conc14=parse(["1w", "2w", "3w", "4w", "5w", "6w",
                                   "7w", "8w", "9w", "1b", "2b", "3b", "白", "1w"]),
                     melds=(), pending_baotou=True, visible=(0,) * 34,
                     wall_remaining=60, tail=20)

    def test_all_policies_default_hu(self):
        for cls in (Policy, SmartPolicy, SmartV3Policy):
            self.assertEqual(cls().decide_hu(self._ctx()), "hu")


class SmartDiscardTest(unittest.TestCase):
    def test_never_discard_joker(self):
        h = parse(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                   "1b", "2b", "3b", "5b", "白"])
        self.assertNotEqual(_d(h), BAI)

    def test_discard_isolated_for_baotou(self):
        # 4 面子 + 财神 = 爆头听；打孤张 9t 保留爆头
        h = parse(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                   "1b", "2b", "3b", "白", "9t"])
        self.assertEqual(ids2codes([_d(h)])[0], "9t")

    def test_keep_pair_discard_honor_single(self):
        # 成型面子足够时保对子、丢孤张字（与旧 hz 同方向）
        h = parse(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                   "5b", "5b", "中", "发", "东"])
        d = _d(h)
        self.assertNotEqual(ids2codes([d])[0], "5b")

    def test_catch_play_forced_drawn(self):
        p = SmartPolicy()

        class _B:
            def __init__(self):
                self.phase = "draw"
                self.turn = 0
                self.seat = 0
                self.my_hand = ["1w", "2w", "3w", "白", "5t"]
                self.drawn_tile = "5t"
                self.catch_play = True
                self.my_melds = []

            def is_my_turn(self):
                return True

            def visible_counts(self):
                return [0] * 34

        self.assertEqual(p.decide(_B()), {"action": "discard", "tile": "5t"})


if __name__ == "__main__":
    unittest.main()
