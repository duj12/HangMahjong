"""引擎/出牌单元测试（python -m unittest discover -s tests）。"""
from __future__ import annotations

import unittest

from hzbot.engine.hu import (
    is_baotou,
    is_chiitoi_ids,
    wait_tiles,
    win_from_state,
    win_ids,
)
from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.strategy.discard import pick_discard


class HuTest(unittest.TestCase):
    def test_baotou_guide_example(self):
        # 指南默认例：三副顺子+顺子+财神，摸任意即胡 = 平胡×爆头
        h13 = parse("1w2w3w4w5w6w7w8w9w1b2b3b白")
        self.assertEqual(len(wait_tiles(h13)), 34)
        self.assertTrue(is_baotou(h13))
        self.assertTrue(win_ids(parse("1w2w3w4w5w6w7w8w9w1b2b3b白1w")))

    def test_chiitoi_with_joker_baotou(self):
        h13 = parse("1w1w2w2w3w3w4w4w5w5w6w6w白")
        self.assertEqual(len(wait_tiles(h13)), 34)
        self.assertTrue(is_baotou(h13))

    def test_plain_seven_pairs(self):
        h = parse("1w1w2w2w3w3w4w4w5w5w6w6w7w7w")
        self.assertTrue(win_ids(h))
        self.assertTrue(is_chiitoi_ids(h))

    def test_four_white_is_baotou(self):
        # 门户 §1.2（2026-09-07 修订）：正好 4 张白板亦按爆头判定。
        # 3 顺 + 4 白 = 摸任意真牌 t 后：白×2 补成刻子(面子)、余白×2 作将 → 任意即胡。
        # 平台 fan-calc 神谕实测 baotou=1, fan=4（= 4白×2 × 爆头×2）。
        codes = ["白", "白", "白", "白", "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w"]
        h13 = parse(codes)
        self.assertEqual(len(h13), 13)
        self.assertTrue(is_baotou(h13))

    def test_plain_win_and_nonwin(self):
        self.assertTrue(win_ids(parse("1w1w1w2w3w4w6w7w8w5b5b5b中中")))
        self.assertFalse(win_ids(parse("1w1w1w2w3w4w6w7w8w5b5b5b中1b")))

    def test_no_cross_suit_run_bridge(self):
        # 回归（2026-09-06 真服 hu-409 / fan-calc mismatch 根因）：hu._finish 的顺子曾
        # 跨花色吞牌——最小锚 8w 时把 9w+相邻花色 1b 当"顺子"，孤张 1b 被吞 → 假阳性胡。
        # 两例穷举均 0 拆解、fan-calc 判非胡，必须判 False（j=0 与带白各一）。
        self.assertFalse(win_ids(parse("8w9w1b4b5b6b6b7b8b8b7t8t9t白")))
        self.assertFalse(win_ids(parse("8w9w1b4b5b6b6b7b8b8b8b7t8t9t")))

    def test_chiitoi_double_luxury(self):
        # 1w×4(2对) + 5 个对子 = 7 对（含 1 组四张 → 豪华）
        h = parse("1w1w1w1w2w2w3w3w4w4w5w5w6w6w")
        self.assertTrue(win_ids(h))
        self.assertTrue(is_chiitoi_ids(h))

    def test_win_with_peng_meld(self):
        # 一手碰 5b + 三门暗牌 3 面子+将
        melds = [{"kind": "peng", "tiles": ["5b", "5b", "5b"]}]
        conc = parse("1w2w3w4w5w6w7w8w9w东东")
        self.assertEqual(len(conc), 11)
        self.assertTrue(win_from_state(conc, melds))


class DiscardTest(unittest.TestCase):
    def test_never_discard_joker(self):
        hand = parse("1w2w3w4w5w6w7w8w9w1b2b3b白5t")
        d = pick_discard(hand)
        self.assertNotEqual(d, BAI)

    def test_discard_isolated_over_pair(self):
        # 一对 5b 保留，孤张字牌 优先打出（不拆对）
        hand = parse("1w2w3w4w5w6w7w8w9w5b5b发中东".split() if False else
                     ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                      "5b", "5b", "发", "中", "东"])
        self.assertEqual(len(hand), 14)
        d = pick_discard(hand)
        self.assertNotEqual(ids2codes([d])[0], "5b")  # 保留对子
        self.assertIn(ids2codes([d])[0], {"东", "中", "发"})

    def test_keep_baotou_waits(self):
        # 4面子+白 是爆头听：手里多一张孤张 9t，出 9t 即爆头
        hand = parse(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                      "1b", "2b", "3b", "白", "9t"])
        self.assertEqual(len(hand), 14)
        d = pick_discard(hand)
        self.assertEqual(ids2codes([d])[0], "9t")


if __name__ == "__main__":
    unittest.main()
