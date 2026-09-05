"""engine/scoring.py 番型与得点单测（python -m unittest discover -s tests）。

构造含 副露(杠/碰)/门清七对/爆头/4白/庄与闲 等样例：
先对每例断言 hu 判胡 oracle（win_ids / is_chiitoi_ids / partition_ids 结构判定）通过，
再断言 compute_fan_tally 的 fan 与 breakdown 与"手算预期"一致（期望值写死）；
score_round 校验 4 家 delta 守恒、庄胡×8 / 闲胡庄×8闲×1，以及门清七对闲胡精确 delta。
"""
from __future__ import annotations

import unittest

from hzbot.engine.hu import is_chiitoi_ids, partition_ids, win_ids
from hzbot.engine.scoring import (
    FanFactors,
    FanTally,
    compute_fan_tally,
    score_round,
)
from hzbot.engine.tiles import parse


def _tally(conc, melds=None, *, baotou=False, dealer=False, gang_win=False,
           drift=0, factors=None):
    return compute_fan_tally(
        parse(conc),
        melds or [],
        seat_baotou=baotou,
        seat_gang_win=gang_win,
        seat_drift=drift,
        seat_is_dealer=dealer,
        factors=factors,
    )


def _recon14(conc, melds):
    """把 (暗牌+副露) 归并为 14 张"结构等价"牌（杠只取其中 3 张当 1 面子），供 win_ids 判定。"""
    tiles = parse(conc)
    for md in melds or []:
        tiles += parse((md.get("tiles") or [])[:3])
    return tiles


class ComputeFanTallyTest(unittest.TestCase):
    """每例：先验 hu oracle，再验番型因子与来源清单。"""

    def assert_oracles(self, conc, melds, *, expect_win, expect_seven):
        ids = parse(conc)
        if melds:
            # 副露手：结构判胡 = conc 能分成 (4 - |melds|) 面子 + 将；七对不可能
            self.assertFalse(expect_seven)
            need = 4 - len(melds)
            self.assertTrue(partition_ids(ids, need, True), "结构判胡应通过")
            self.assertFalse(is_chiitoi_ids(ids), "副露手不可能是七对")
            r14 = _recon14(conc, melds)
            self.assertTrue(win_ids(r14), "结构等价 14 张应能胡")
            self.assertEqual(len(r14), 14)
        else:
            self.assertTrue(win_ids(ids), "门清 14 张应能胡")
            self.assertEqual(is_chiitoi_ids(ids), expect_seven)
            self.assertEqual(len(ids), 14)

    def test_pinghu_plain(self):
        c = "1w2w3w4w5w6w7w8w9w1b2b3b1t1t"
        self.assert_oracles(c, [], expect_win=True, expect_seven=False)
        t = _tally(c)
        self.assertEqual(t.fan, 1)
        self.assertEqual(t.breakdown, ["底1"])
        self.assertFalse(t.seven)
        self.assertFalse(t.four_white)
        self.assertFalse(t.baotou)
        self.assertEqual(t.gangs, 0)

    def test_seven_pairs(self):
        c = "1w1w2w2w3w3w4w4w5w5w6w6w7w7w"
        self.assert_oracles(c, [], expect_win=True, expect_seven=True)
        t = _tally(c)
        self.assertEqual(t.fan, 2)
        self.assertEqual(t.breakdown, ["底1", "七对×2"])
        self.assertTrue(t.seven)

    def test_baotou_selfdraw(self):
        c = "1w2w3w4w5w6w7w8w9w1b2b3b白1w"
        self.assert_oracles(c, [], expect_win=True, expect_seven=False)
        t = _tally(c, baotou=True)
        self.assertEqual(t.fan, 2)
        self.assertEqual(t.breakdown, ["底1", "爆头×2"])
        self.assertTrue(t.baotou)
        self.assertFalse(t.four_white)

    def test_four_white_is_not_baotou(self):
        c = ["白", "白", "白", "白"] + ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "1t"]
        self.assert_oracles(c, [], expect_win=True, expect_seven=False)
        t = _tally(c, baotou=False)  # 4 白不算爆头 → baotou 由调用方传 False
        self.assertTrue(t.four_white)
        self.assertFalse(t.baotou)
        self.assertEqual(t.fan, 2)
        self.assertEqual(t.breakdown, ["底1", "4白×2"])

    def test_seven_pairs_plus_baotou_stacks(self):
        c = "1w1w2w2w3w3w4w4w5w5w6w6w白白"
        self.assert_oracles(c, [], expect_win=True, expect_seven=True)
        t = _tally(c, baotou=True)
        self.assertEqual(t.fan, 4)
        self.assertEqual(t.breakdown, ["底1", "七对×2", "爆头×2"])

    def test_gang_an_meld(self):
        melds = [{"kind": "gang_an", "tiles": ["1w"] * 4}]
        c = ["2w", "3w", "4w", "5t", "6t", "7t", "2b", "3b", "4b", "东", "东"]
        self.assert_oracles(c, melds, expect_win=True, expect_seven=False)
        t = _tally(c, melds)
        self.assertEqual(t.gangs, 1)
        self.assertFalse(t.seven)
        self.assertEqual(t.fan, 2)
        self.assertEqual(t.breakdown, ["底1", "杠1×2"])

    def test_gang_bu_meld_counts_as_gang(self):
        melds = [{"kind": "gang_bu", "tiles": ["5b"] * 4}]
        c = ["2w", "3w", "4w", "5t", "6t", "7t", "2b", "3b", "4b", "东", "东"]
        self.assert_oracles(c, melds, expect_win=True, expect_seven=False)
        t = _tally(c, melds)
        self.assertEqual(t.gangs, 1)
        self.assertEqual(t.fan, 2)
        self.assertEqual(t.breakdown, ["底1", "杠1×2"])

    def test_peng_meld_no_fan_extra(self):
        melds = [{"kind": "peng", "tiles": ["中"] * 3}]
        c = ["1w", "2w", "3w", "4w", "5w", "6w", "7t", "8t", "9t", "发", "发"]
        self.assert_oracles(c, melds, expect_win=True, expect_seven=False)
        t = _tally(c, melds)
        self.assertEqual(t.gangs, 0)
        self.assertFalse(t.seven)
        self.assertEqual(t.fan, 1)
        self.assertEqual(t.breakdown, ["底1"])

    def test_multiple_gangs_multiplies(self):
        melds = [
            {"kind": "gang_an", "tiles": ["1w"] * 4},
            {"kind": "gang_ming", "tiles": ["5b"] * 4},
        ]
        c = ["2w", "3w", "4w", "6b", "7b", "8b", "东", "东"]
        need = 4 - len(melds)
        ids = parse(c)
        self.assertTrue(partition_ids(ids, need, True))
        t = _tally(c, melds)
        self.assertEqual(t.gangs, 2)
        self.assertEqual(t.fan, 4)
        self.assertEqual(t.breakdown, ["底1", "杠2×2"])

    def test_codes_and_ids_inputs_equivalent(self):
        c_codes = "1w1w2w2w3w3w4w4w5w5w6w6w7w7w"
        a = _tally(c_codes)
        b = compute_fan_tally(
            parse(c_codes), [], seat_baotou=False, seat_is_dealer=False
        )
        self.assertEqual(a.fan, b.fan)
        self.assertEqual(a.breakdown, b.breakdown)

    def test_drift_multiplies_per_action(self):
        # "飘"(判胡点弃胡打白追番) 计入动作链：每次 ×2（STRATEGY §0）
        c = "1w2w3w4w5w6w7w8w9w1b2b3b1t1t"
        t = _tally(c, drift=1)
        self.assertEqual(t.drift, 1)
        self.assertEqual(t.fan, 2)
        self.assertEqual(t.breakdown, ["底1", "飘1×2"])
        t2 = _tally(c, drift=2)
        self.assertEqual(t2.fan, 4)
        self.assertEqual(t2.breakdown, ["底1", "飘2×2"])

    def test_drift_stacks_with_gang_and_baotou(self):
        # 动作链连乘：一杠(×2) + 一飘(×2) + 爆头(×2) → 2×2×2=8
        melds = [{"kind": "gang_an", "tiles": ["1w"] * 4}]
        c = ["2w", "3w", "4w", "5t", "6t", "7t", "2b", "3b", "4b", "东", "东"]
        t = _tally(c, melds, baotou=True, drift=1)
        self.assertEqual(t.fan, 8)
        self.assertEqual(t.breakdown, ["底1", "杠1×2", "飘1×2", "爆头×2"])

    def test_drift_coef_configurable(self):
        c = "1w2w3w4w5w6w7w8w9w1b2b3b1t1t"   # 平胡 → 底1
        t = _tally(c, drift=1, factors=FanFactors(drift_coef=3))
        self.assertEqual(t.fan, 3)
        self.assertEqual(t.breakdown, ["底1", "飘1×3"])

    def test_factor_overrides_are_configurable(self):
        c = "1w1w2w2w3w3w4w4w5w5w6w6w7w7w"
        # 待校准项：把七对系数改成 ×1 → fan 回到 1
        t = _tally(c, factors=FanFactors(seven_coef=1))
        self.assertEqual(t.fan, 1)
        self.assertEqual(t.breakdown, ["底1", "七对×1"])
        # 把杠系数改成 ×3、两杠 → 3^2
        melds = [
            {"kind": "gang_an", "tiles": ["1w"] * 4},
            {"kind": "gang_bu", "tiles": ["5b"] * 4},
        ]
        c2 = ["2w", "3w", "4w", "6b", "7b", "8b", "东", "东"]
        t2 = _tally(c2, melds, factors=FanFactors(gang_coef=3))
        self.assertEqual(t2.gangs, 2)
        self.assertEqual(t2.fan, 9)
        self.assertEqual(t2.breakdown, ["底1", "杠2×3"])


class ScoreRoundTest(unittest.TestCase):
    """自摸结算：守恒 + 庄/闲赔付倍率方向 + 精确 delta。"""

    def assert_conserved(self, delta):
        self.assertEqual(sum(delta), 0)
        self.assertAlmostEqual(sum(delta), 0.0)

    def test_dealer_wins_three_losers_pay_x8(self):
        tally = FanTally(fan=1)  # 平胡
        ff = FanFactors()
        delta = score_round(0, 0, base=1, fan_factors=ff, tally=tally)
        self.assertEqual(delta, [24, -8, -8, -8])   # 庄胡 → 三家各付 base×1×8
        self.assert_conserved(delta)

    def test_non_dealer_wins_dealer_pays_x8_others_x1(self):
        tally = FanTally(fan=1)
        delta = score_round(1, 0, base=1, fan_factors=FanFactors(), tally=tally)
        self.assertEqual(delta, [-8, 10, -1, -1])   # 输家中 seat0 是庄 → ×8；闲 ×1
        self.assert_conserved(delta)

    def test_chiitoi_non_dealer_vs_dealer_precise(self):
        # 门清七对自摸（fan=2）、胡家 seat2 为闲、庄 seat1：
        # 输家中 seat1(庄) 付 base×2×8=16，seat0/3(闲) 各付 ×2
        tally = FanTally(fan=2)
        delta = score_round(2, 1, base=1, fan_factors=FanFactors(), tally=tally)
        self.assertEqual(delta, [-2, -16, 20, -2])
        self.assert_conserved(delta)

    def test_base_scales_linearly(self):
        tally = FanTally(fan=2)
        d1 = score_round(2, 1, base=1, fan_factors=FanFactors(), tally=tally)
        d10 = score_round(2, 1, base=10, fan_factors=FanFactors(), tally=tally)
        self.assertEqual([x * 10 for x in d1], d10)

    def test_seat_out_of_range_raises(self):
        with self.assertRaises(ValueError):
            score_round(4, 0, base=1, fan_factors=FanFactors(), tally=FanTally(fan=1))

    def test_calibrated_mult_override(self):
        # 若 fan-calc 校准后庄闲倍率是 ×4/×1，则只改配置即可
        tally = FanTally(fan=1)
        ff = FanFactors(dealer_loser_mult=4, normal_loser_mult=1)
        self.assertEqual(score_round(0, 0, base=1, fan_factors=ff, tally=tally),
                         [12, -4, -4, -4])


if __name__ == "__main__":
    unittest.main()
