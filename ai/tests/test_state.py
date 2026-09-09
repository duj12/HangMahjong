"""engine.state 共享记账单测 —— sim/net 同源，专防“两套实现漂移”。

补杠必须把原碰升格为杠（不得重复计一副）；吃/碰/杠张数扣除与副露结构一致。
"""
from __future__ import annotations

import unittest

from hzbot.engine import state as S


def codes(*t): return list(t)


class StateMeldTest(unittest.TestCase):
    def test_peng(self):
        hand = ["1t", "1t", "1t", "2w", "3w"]
        melds = []
        S.apply_peng(hand, melds, "1t")          # 手里原有 3 张 1t，碰付出 2
        self.assertEqual(hand.count("1t"), 1)
        self.assertEqual(melds, [{"kind": "peng", "tiles": ["1t"] * 3}])

    def test_chi(self):
        hand = ["6w", "7w", "2b", "9b"]
        melds = []
        S.apply_chi(hand, melds, "5w", ["6w", "7w"])   # 吃 567w
        self.assertEqual(hand, ["2b", "9b"])
        self.assertEqual(melds, [{"kind": "chi", "tiles": ["5w", "6w", "7w"]}])

    def test_gang_bu_upgrades_peng(self):
        # 碰 1t 后补杠：peng 升格为 gang_bu，不重复计、且只扣 1 张手牌
        hand = ["1t", "2w", "3w", "4w"]           # 手里有第 4 张 1t
        melds = [{"kind": "peng", "tiles": ["1t"] * 3}]
        S.apply_gang(hand, melds, "1t", "bu")
        self.assertNotIn("1t", hand)
        self.assertEqual(melds, [{"kind": "gang_bu", "tiles": ["1t"] * 4}])

    def test_gang_an(self):
        hand = ["9b"] * 4 + ["2w"]
        melds = []
        S.apply_gang(hand, melds, "9b", "an")
        self.assertEqual(hand, ["2w"])
        self.assertEqual(melds, [{"kind": "gang_an", "tiles": ["9b"] * 4}])

    def test_gang_ming(self):
        hand = ["南"] * 3 + ["2w"]                # 手里 3 张，河牌第 4 张
        melds = []
        S.apply_gang(hand, melds, "南", "ming")
        self.assertEqual(hand, ["2w"])
        self.assertEqual(melds, [{"kind": "gang_ming", "tiles": ["南"] * 4}])


if __name__ == "__main__":
    unittest.main()
