"""迭代 v3 回归：杠上花结构性判胡(C) + 补杠不拆听(B)。

- hu.win_from_state 改结构性口径后：暗杠/补杠后补摸(conce=14-3M) 成胡要能判出。
- claim.value_gang 补杠新增"抽掉第 4 张仍听"判据：承载听牌的杠张应捏着不杠。
"""
from __future__ import annotations

import unittest

from hzbot.engine.eval_hand import shanten
from hzbot.engine.hu import win_from_state
from hzbot.engine.tiles import ids2codes, parse
from hzbot.strategy.claim import GangCtx, value_gang


def _codes(hand: str) -> list[str]:
    return ids2codes(parse(hand))


class GangStructuralWinTest(unittest.TestCase):
    def test_gang_win_after_replacement_structural(self):
        # 暗杠 1w = 1 组面子；杠后补摸 concealed 11 张凑 3 面子+1 将 → 应判胡
        conc = parse("2w3w4w5t6t7t2b3b4b东东")
        melds = [{"kind": "gang_an", "tiles": ["1w", "1w", "1w", "1w"]}]
        self.assertEqual(len(conc), 11)
        self.assertTrue(win_from_state(conc, melds))              # 结构性（默认）
        self.assertTrue(win_from_state(conc, melds, gang_extra_credit=False))

    def test_bu_gang_win_structural(self):
        # 补杠 5b（peng→gang_bu）后补摸 concealed 11 张成胡（含 1 白万能补位）
        conc = parse("2w3w4w5t6t7t1b2b3b白东")
        melds = [{"kind": "gang_bu", "tiles": ["5b"] * 4}]
        self.assertEqual(len(conc), 11)
        self.assertTrue(win_from_state(conc, melds))


def _gang_ctx(conc_codes, melds, candidates):
    return GangCtx(
        conc=tuple(conc_codes),
        melds=tuple(melds),
        visible=tuple([0] * 34),
        wall_remaining=60,
        tail=20,
        catch_play=False,
        candidates=tuple(candidates),
    )


class GangBuNoBreakTenpaiTest(unittest.TestCase):
    PENG_5B = {"kind": "peng", "tiles": ["5b", "5b", "5b"]}

    def test_bu_gang_refused_when_4th_carries_tenpai(self):
        # peng5b + 暗牌 3b4b5b(第4张)作 345 + 两面子 + 两张单 → 已听；抽 5b 即拆听
        conc = _codes("3b4b5b2w3w4w7t8t9t东发")
        self.assertEqual(len(conc), 11)
        melds = [self.PENG_5B]
        h_no4 = conc[:]
        h_no4.remove("5b")
        self.assertNotEqual(shanten(parse(h_no4), melds).best, 0)  # 去 5b 后不再听
        ctx = _gang_ctx(conc, melds, [("gang_bu", "5b")])
        self.assertIsNone(value_gang(ctx))

    def test_bu_gang_allowed_when_4th_is_spare(self):
        # peng5b + 5b 只是多余张（另有 中中 对 + 3 面子成听）→ 抽掉仍听 → 可补杠
        conc = _codes("3b4b5b2w3w4w7t8t9t中中")
        melds = [self.PENG_5B]
        h_no4 = conc[:]
        h_no4.remove("5b")
        self.assertEqual(shanten(parse(h_no4), melds).best, 0)
        ctx = _gang_ctx(conc, melds, [("gang_bu", "5b")])
        self.assertEqual(value_gang(ctx), {"kind": "gang_bu", "tile": "5b"})


if __name__ == "__main__":
    unittest.main()
