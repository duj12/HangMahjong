"""P1 eval_hand 牌效评估单测（v2：数值以 MahjongRepository 权威实现为准）。

覆盖：
- 无财神普通胡向听与 vendored 权威实现随机逐手一致；
- 成听边界 best==0 ⟺ 存在胡张（含 0..4 财神）；
- 门清 tenpai_waits 与 hu.wait_tiles 一致；win_any_draw 与 hu.is_baotou 一致；
- 已知典型值：孤张 13=8、4面子+财神=爆头0、6对+财神七对爆头0、单骑中 waits 含 白；
- 单调性仅在无财神时成立（财神可让一手摸牌降 >1 档，不做该断言）；
- ukeire 冒烟。
"""
from __future__ import annotations

import random
import unittest

from hzbot.engine import _shanten_ref, eval_hand as E
from hzbot.engine.hu import is_baotou, wait_tiles
from hzbot.engine.tiles import BAI, parse

_rng = random.Random(20240904)


def _parse(codes) -> list[int]:
    return parse(codes)


def _rand_hand13(n_white: int, rng=None) -> list[int]:
    rng = rng or _rng
    real = [rng.randrange(33) for _ in range(13 - n_white)]
    ids = real + [BAI] * n_white
    rng.shuffle(ids)
    return ids


class KnownValuesTest(unittest.TestCase):
    def test_isolated13_normal_is_8(self):
        h = _parse("1w9w1b9b1t9t东南西北中发5t")
        self.assertEqual(E.shanten(h, []).normal, 8)

    def test_four_sets_plus_white_is_tenpai(self):
        h = _parse("1w2w3w4w5w6w7w8w9w1b2b3b白")
        s = E.shanten(h, [])
        self.assertEqual(s.best, 0)
        self.assertTrue(E.win_any_draw(h, []))

    def test_six_pairs_plus_white_seven_baotou(self):
        h = _parse("1w1w2w2w3w3w4w4w5w5w6w6w白")
        s = E.shanten(h, [])
        self.assertEqual(s.best, 0)
        self.assertEqual(s.seven, 0)
        self.assertTrue(E.win_any_draw(h, []))

    def test_single_ride_zhong_waits_include_white(self):
        h = _parse("1w1w1w2w3w4w6w7w8w5b5b5b中")
        waits = E.tenpai_waits(h, [])
        self.assertEqual(set(waits), set(wait_tiles(h)))
        self.assertIn(_parse(["白"])[0], waits)

    def test_regression_h2_magnitude_3(self):
        # 旧版牌效把该手低估为 2（正是要修的 bug）；权威值 3
        h = _parse("1w2w3w4w5w6w1b1b东南西北中")
        self.assertEqual(E.shanten(h, []).normal, 3)


class ReferenceEqualityTest(unittest.TestCase):
    def test_no_joker_normal_matches_vendored_reference(self):
        bad = 0
        for _ in range(800):
            ids = _rand_hand13(0)
            ref = _shanten_ref.Shanten.calculate_shanten_for_regular_hand(
                [ids.count(i) for i in range(34)], False)
            if E.shanten(ids, []).normal != ref:
                bad += 1
        self.assertEqual(bad, 0)


class BoundaryTest(unittest.TestCase):
    def test_tenpai_iff_waits_including_jokers(self):
        bad = 0
        for _ in range(600):
            ids = _rand_hand13(_rng.randint(0, 4))
            s = E.shanten(ids, [])
            if (s.best == 0) != (len(E.tenpai_waits(ids, [])) > 0):
                bad += 1
        self.assertEqual(bad, 0)

    def test_win_any_draw_matches_baotou(self):
        bad = 0
        for _ in range(400):
            ids = _rand_hand13(_rng.randint(0, 4))
            if E.win_any_draw(ids, []) != is_baotou(ids):
                bad += 1
        self.assertEqual(bad, 0)

    def test_conc_len_must_be_13_3m(self):
        with self.assertRaises(ValueError):
            E.shanten(_parse("1w2w3w4w5w6w7w8w9w1b2b3b白1t"), [])


class MonotonicNoJokerTest(unittest.TestCase):
    def test_draw_once_drop_at_most_one(self):
        # 无财神时一手摸 1 张再弃最优，向听最多降 1（财神手不保证，故排除）
        bad = 0
        for _ in range(300):
            ids = _rand_hand13(0)
            base = E.shanten(ids, []).best
            if base <= 0:
                continue
            draw = _rng.randrange(33)
            hand14 = ids + [draw]
            bestv = 9
            for d in sorted(set(hand14)):
                h13 = hand14[:]
                h13.remove(d)
                s = E.shanten(h13, []).best
                if s < bestv:
                    bestv = s
            if bestv < base - 1:
                bad += 1
        self.assertEqual(bad, 0)


class UkeireSmokeTest(unittest.TestCase):
    def test_tenpai_waits_in_ukeire_as_win(self):
        h = _parse("1w1w1w2w3w4w6w7w8w5b5b5b中")
        uk = E.ukeire(h, [])
        for t in E.tenpai_waits(h, []):
            self.assertIn(t, uk)
            self.assertEqual(uk[t]["kind"], "win")
            self.assertGreater(uk[t]["weight"], 0)


if __name__ == "__main__":
    unittest.main()
