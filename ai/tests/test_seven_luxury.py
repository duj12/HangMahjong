"""豪华七对（豪七）建模 + 4 白爆头口径。

背景（2026-09-12）：
- `_seven_no_joker`/`_seven_wild` 早期照搬**日麻**七对向听公式 `6 - pairs + max(0, 7 - kinds)`，
  有两处与杭麻不符：① `pairs = sum(x >= 2)` 把 **4 张同牌只算 1 对**；② `kinds` 罚项假设
  "7 对必须来自 7 个不同种"。杭麻允许**豪华七对**（4 张 = 2 对，门户 ×4/×8/×16），
  于是四张同牌带来的 +1 对被 kinds−1 的罚项**正好抵消** → 豪七在策略眼里根本不存在。
  本文件把新口径钉死。
- `win_any_draw`/`is_baotou` 早期有 `BAI == 4 → False` 硬排除（抄自门户 2026-09-07 修订前的旧文）。
  平台 fan-calc 神谕实测：`3顺 + 白白白白` → `baotou=1, fan=4`（= 4白×2 × 爆头×2）。
"""
from __future__ import annotations

import itertools
import random
import unittest
from collections import Counter

from hzbot.engine.eval_hand import _seven_no_joker, shanten, win_any_draw
from hzbot.engine.hu import is_baotou, is_chiitoi_ids
from hzbot.engine.scoring import compute_fan_tally
from hzbot.engine.tiles import BAI, counts, ids2codes, parse


def _seven_ref(ids) -> int:
    """暴力真值：把 j 张白分配到任意 34 种真牌上，取 ``_seven_no_joker`` 最小。"""
    real = [i for i in ids if i != BAI]
    j = len(ids) - len(real)
    base = Counter(real)
    if j == 0:
        return _seven_no_joker([base.get(i, 0) for i in range(34)])
    best = 99
    for combo in itertools.combinations_with_replacement(range(34), j):
        c = [base.get(i, 0) for i in range(34)]
        for k in combo:
            c[k] += 1
        best = min(best, _seven_no_joker(c))
    return best


def _hand(rng, n_quads=0, with_bai=False):
    """造 13 张手：含 n_quads 个"4 张同牌"，可选若干白。"""
    kinds = list(range(27))
    rng.shuffle(kinds)
    hand, used = [], Counter()
    for t in kinds[:n_quads]:
        hand += [t] * 4
        used[t] = 4
    if with_bai:
        for _ in range(rng.randint(0, 3)):
            if len(hand) < 13:
                hand.append(BAI)
    while len(hand) < 13:
        t = rng.choice(kinds)
        if used[t] < 4:
            hand.append(t)
            used[t] += 1
    return sorted(hand[:13])


class SevenShantenLuxuryTest(unittest.TestCase):
    """七对向听：4 张同牌 = 2 对；无 kinds 罚项（5 值用例 + 暴力不变式）。"""

    def test_four_of_a_kind_counts_as_two_pairs(self):
        # 4张×1 + 5对 + 孤张 → 6 对，摸孤张成 7 对 → 听（旧式算成 2 向听）
        st = shanten(parse("1w1w1w1w2w2w3w3w4w4w5w5w6w"), [])
        self.assertEqual(st.seven, 0)
        # 4张×3 + 孤张 = 三豪华七对听牌（旧式算成 6 向听）
        st = shanten(parse("1w1w1w1w2w2w2w2w3w3w3w3w9b"), [])
        self.assertEqual(st.seven, 0)

    def test_three_kinds_of_quads_is_tenpai(self):
        # 三组四张 + 1 孤张：摸该孤张即三豪华七对 → seven == 0
        # （旧式 `sum(x>=2)` + kinds 罚项会算成 6，策略完全看不到这条 ×16 的路线）
        ids = parse("1w1w1w1w2w2w2w2w3w3w3w3w9b")
        self.assertEqual(shanten(ids, []).seven, 0)
        self.assertTrue(is_chiitoi_ids(sorted(ids + [parse("9b")[0]])))

    def test_five_pairs_with_quad_is_one_shanten(self):
        # 4张×1 + 3对 + 3孤张 → 5 对 → 1 向听
        self.assertEqual(
            shanten(parse("1w1w1w1w2w2w3w3w4w4w9b8b7t"), []).seven, 1)

    def test_seven_shanten_matches_bruteforce(self):
        """随机手（含 4 张同牌 / 含白）对暴力真值 0 偏差。"""
        rng = random.Random(20260912)
        for nq in (0, 1, 2, 3):
            for wb in (False, True):
                for _ in range(120):
                    h = _hand(rng, nq, wb)
                    if len(h) != 13:
                        continue
                    self.assertEqual(shanten(h, []).seven, _seven_ref(h),
                                     f"手={ids2codes(h)} 4张同牌={nq} 含白={wb}")

    def test_seven_zero_iff_chiitoi_tenpai(self):
        """边界不变式：``seven == 0`` ⟺ 存在摸张使 ``is_chiitoi_ids`` 成立。"""
        rng = random.Random(7)
        for nq in (0, 1, 2, 3):
            for wb in (False, True):
                for _ in range(80):
                    h = _hand(rng, nq, wb)
                    if len(h) != 13:
                        continue
                    tenpai = any(is_chiitoi_ids(sorted(h + [t])) for t in range(34))
                    self.assertEqual(shanten(h, []).seven == 0, tenpai,
                                     f"手={ids2codes(h)}")


class LuxurySevenFanTest(unittest.TestCase):
    """豪七番：对齐门户 §1.3（七对×2 / 豪华×4 / 双豪华×8 / 三豪华×16）。

    四档已用平台 fan-calc 神谕逐条对拍通过（`POST /portal/api/tools/fan-calc`）。
    """

    def _fan(self, codes, **kw):
        t = compute_fan_tally(parse(codes), [], seat_baotou=kw.pop("baotou", False),
                              seat_is_dealer=False, **kw)
        return t

    def test_fan_tiers_match_platform(self):
        cases = [
            ("1w1w2w2w3w3w4w4w5w5w6w6w7w7w", 0, 2),    # 七对子
            ("1w1w1w1w2w2w3w3w4w4w5w5w6w6w", 1, 4),    # 豪华七对
            ("1w1w1w1w2w2w2w2w3w3w4w4w5w5w", 2, 8),    # 双豪华七对
            ("1w1w1w1w2w2w2w2w3w3w3w3w4w4w", 3, 16),   # 三豪华七对
        ]
        for codes, quads, fan in cases:
            t = self._fan(codes)
            self.assertTrue(t.seven, codes)
            self.assertEqual(t.seven_quads, quads, codes)
            self.assertEqual(t.fan, fan, codes)

    def test_breakdown_names(self):
        self.assertIn("豪华七对×4", self._fan("1w1w1w1w2w2w3w3w4w4w5w5w6w6w").breakdown)
        self.assertIn("三豪华七对×16", self._fan("1w1w1w1w2w2w2w2w3w3w3w3w4w4w").breakdown)

    def test_four_real_white_counts_as_group_when_others_are_natural_pairs(self):
        # 门户白板特例：4 张真白板 + 其余全为自然对 → 也算 1 组四张 → 豪华×4，
        # 再与「4 白板 ×2」叠乘 → fan = 4 × 2 = 8
        t = self._fan("白白白白1w1w2w2w3w3w4w4w5w5w")
        self.assertEqual(t.seven_quads, 1)
        self.assertTrue(t.four_white)
        self.assertEqual(t.fan, 8)

    def test_four_white_patching_a_single_does_not_count_as_group(self):
        # 白若被当百搭去补落单（其余牌非全对）→ 不算组四张 → 只 七对×2 × 4白×2 = 4
        t = self._fan("白白白白1w1w2w2w3w3w4w4w5w6w")
        self.assertEqual(t.seven_quads, 0)
        self.assertEqual(t.fan, 4)


class FourWhiteBaotouTest(unittest.TestCase):
    """4 张白板按爆头判定（门户 §1.2 2026-09-07 修订；神谕 `baotou=1`）。"""

    _FOUR = ["白", "白", "白", "白", "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w"]

    def test_four_white_is_baotou(self):
        ids = parse(self._FOUR)
        self.assertTrue(win_any_draw(ids, []))
        self.assertTrue(is_baotou(ids))

    def test_win_any_draw_mirrors_is_baotou(self):
        # 两处必须同口径（早期是两处各自硬排除，改一处会漏）
        rng = random.Random(3)
        for _ in range(200):
            ids = sorted(rng.randrange(34) for _ in range(13))
            if max(counts(ids)) > 4:
                continue
            self.assertEqual(win_any_draw(ids, []), is_baotou(ids), ids2codes(ids))


if __name__ == "__main__":
    unittest.main()
