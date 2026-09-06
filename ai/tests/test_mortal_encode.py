"""mortal 纯模块单测：牌重映射 / 财神具体化 / 自视角 mjai 事件合成（hzbot env 直接跑）。"""
from __future__ import annotations

import unittest

from hzbot.engine.tiles import BAI, parse
from hzbot.mortal import const as C
from hzbot.mortal import encode, subst


class ConstMapTest(unittest.TestCase):
    def test_roundtrip_all_34(self):
        for hz in range(34):
            self.assertEqual(C.MJAI2HZ[C.HZ2MJAI[hz]], hz)
            self.assertEqual(C.AXIS2HZ[C.HZ2AXIS[hz]], hz)

    def test_honor_axis_swap(self):
        # 杭麻 中=31 发=32 白=33 → 立直轴 白=31 发=32 中=33（中↔白交换）
        self.assertEqual(C.HZ2AXIS[31], 33)   # 中 -> C(33)
        self.assertEqual(C.HZ2AXIS[32], 32)   # 发 -> F(32)
        self.assertEqual(C.HZ2AXIS[33], 31)   # 白 -> P(31)
        self.assertEqual(C.AXIS2HZ[31], 33)
        self.assertEqual(C.AXIS2HZ[33], 31)
        # 花色 0-26 恒等
        self.assertEqual(C.HZ2AXIS[0], 0)
        self.assertEqual(C.HZ2AXIS[26], 26)

    def test_suit_names(self):
        self.assertEqual(C.hz_id_to_mjai(0), "1m")
        self.assertEqual(C.hz_id_to_mjai(9), "1p")
        self.assertEqual(C.hz_id_to_mjai(18), "1s")
        self.assertEqual(C.hz_id_to_mjai(31), "C")
        self.assertEqual(C.hz_id_to_mjai(33), "P")


class SubstTest(unittest.TestCase):
    def test_no_white_same_len_deterministic(self):
        ids = parse(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                     "1b", "2b", "3b", "4b", "5b", "白"])
        c1, ch1 = subst.concretize_hand(ids, [], [0] * 34)
        c2, ch2 = subst.concretize_hand(ids, [], [0] * 34)
        self.assertEqual(c1, c2)
        self.assertEqual(len(c1), len(ids))
        self.assertNotIn(BAI, c1)
        self.assertEqual(len(ch1), ids.count(BAI))
        self.assertEqual(sorted(c1), sorted(c2))

    def test_concretize_keeps_white_helpful(self):
        # 111w 234w 白白 + 55t：白应化身成能推进的牌（至少不应把整手变差）
        ids = parse(["1w", "1w", "1w", "2w", "3w", "4w", "5t", "5t", "白", "白",
                     "7w", "8w", "9w", "1b"])
        out, _ = subst.concretize_hand(ids, [], [0] * 34)
        self.assertEqual(len(out), len(ids))
        self.assertNotIn(BAI, out)


class EncodeTest(unittest.TestCase):
    def test_minimal_self_draw_events(self):
        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                "1b", "2b", "3b", "4b"]
        drawn = parse(["9b"])[0]
        evs = encode.build_mjai_events(seat=0, dealer=0, round_no=0,
                                       initial_self=hand,
                                       records=[("draw", 0, drawn)],
                                       concrete_ids=parse(hand) + [drawn])
        self.assertEqual(evs[0]["type"], "start_kyoku")
        self.assertEqual(evs[0]["oya"], 0)
        # 自手 tehai 已映射成 mjai 串（花色恒等编码）
        self.assertEqual(evs[0]["tehais"][0],
                         ["1m", "2m", "3m", "4m", "5m", "6m", "7m", "8m", "9m",
                          "1p", "2p", "3p", "4p"])
        self.assertEqual(evs[0]["tehais"][1], ["?"] * 13)
        self.assertEqual(evs[-1], {"type": "tsumo", "actor": 0, "pai": "9p"})

    def test_opponent_draw_masked(self):
        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                "1b", "2b", "3b", "4b"]
        drawn = parse(["1t"])[0]
        evs = encode.build_mjai_events(seat=0, dealer=0, round_no=0,
                                       initial_self=hand,
                                       records=[("draw", 2, drawn)],
                                       concrete_ids=parse(hand))
        self.assertEqual(evs[-1], {"type": "tsumo", "actor": 2, "pai": "?"})

    def test_held_white_concretized_not_in_discard(self):
        # 起手持白不弃（在手里），draw 一张后白仍是手里 → 具体化为真牌，obs 无 P 在手
        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                "1b", "2b", "3b", "白"]                 # 白在起手
        drawn = parse(["4b"])[0]
        conc = parse(hand) + [drawn]                     # 14 含 1 白
        concrete, _ = subst.concretize_hand(conc, [], [0] * 34)
        evs = encode.build_mjai_events(seat=0, dealer=0, round_no=0,
                                       initial_self=hand,
                                       records=[("draw", 0, drawn)],
                                       concrete_ids=concrete)
        self.assertNotIn("P", evs[0]["tehais"][0])       # 起手白已被替身
        self.assertEqual(evs[-1]["pai"], "4p")           # 触发摸为真牌 4b

    def test_discarded_white_stays_public(self):
        # 摸到白又把它打掉（财飘）→ 白是公开牌，保持 P，不进入替身（存活白集为空）
        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                "9w", "1b", "2b", "3b"]                  # 12 张
        drawn_x = parse(["5b"])[0]
        records = [("draw", 0, BAI), ("discard", 0, BAI, True),
                   ("draw", 0, drawn_x)]                 # 打掉白后现手 = 12+X
        concrete = parse(hand) + [drawn_x]
        conv, cur = encode.conversion_for(hand, 0, records, concrete)
        self.assertEqual(conv, {})                        # 无存活白 → 无替身
        self.assertNotIn(BAI, cur)


if __name__ == "__main__":
    unittest.main()
