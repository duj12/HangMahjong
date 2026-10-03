"""v8 听牌态「无白 · 愚形 → 保『摸白转爆头』期权」（用户 2026-10-03 口径）。

口径：手里**没有白**、听口又是**愚形**（边/坎/单骑，没有两面）时，肯为「摸白转爆头」让最多
`HZ_V8_KEEP_BAOTOU_TOL`（默认 **2**）张听口 —— 保刻子 / 拆成单骑都行，因为下一旬自然还能换听。

真服反例（房 a_8e6c8edc8854 · b0 第1局 · 活墙 18 · 无白）：
    副露 北北北 + 9t9t9t；暗牌 `2b3b4b + 444t + 6w8w`，摸 4t
    · 切 4t → 44t 雀头 + 6w8w 坎张，听 {7w,白} = 8 张，**摸白只能平胡**
    · 切 6w/8w → 保 444t + 8w/6w 单骑，听 {x,白} = 7 张，**摸白后切单骑张 = 4面子+白 = 爆头**
旧口径（ΔE=0 只看听口）取 4t；新口径取 8w（或 6w）。
"""
from __future__ import annotations

import importlib
import os
import unittest

from hzbot.engine.eval_hand import tenpai_waits
from hzbot.engine.tiles import ids2codes, parse
from hzbot.strategy.smart import _has_ryanmen_wait, SmartV8Policy, _pick_discard_v8


def _meld(kind, s):
    from hzbot.engine.tiles import tokenize

    return {"kind": kind, "tiles": tokenize(s)}


TARGET_HAND = "6w8w2b3b4b4t4t4t"          # 暗牌（含刚摸的 4t）
TARGET_MELDS = [_meld("peng", "北北北"), _meld("peng", "9t9t9t")]


class RyanmenGateTest(unittest.TestCase):
    def test_detects_ryanmen_wait(self):
        """3w4w 搭子听 2w/5w → 有两面（该门必须拦下这条路）。"""
        h = parse("3w4w5b5b5b8b8b8b1t2t3t东东")
        self.assertEqual(sorted(set(tenpai_waits(h, []))) is not None, True)
        self.assertTrue(_has_ryanmen_wait(h, []))

    def test_kanchan_is_not_ryanmen(self):
        """3w5w 坎张 → 不是两面（允许走保爆头路线）。"""
        h = parse("3w5w5b5b5b8b8b8b1t2t3t东东")
        self.assertFalse(_has_ryanmen_wait(h, []))


class KeepBaotouTest(unittest.TestCase):
    def test_no_white_kanchan_keeps_triplet_for_baotou(self):
        """真服那手：新口径必须保 444t（弃 6w/8w），而不是拆刻子弃 4t。"""
        p = SmartV8Policy()
        pick = _pick_discard_v8(parse(TARGET_HAND), TARGET_MELDS, [0] * 34, v8=p)
        self.assertIn(ids2codes([pick])[0], ("6w", "8w"))

    def test_env_off_restores_old_pick(self):
        """`HZ_V8_KEEP_BAOTOU=0` 回到旧口径（拆刻子弃 4t）。"""
        old = os.environ.get("HZ_V8_KEEP_BAOTOU")
        os.environ["HZ_V8_KEEP_BAOTOU"] = "0"
        try:
            import hzbot.strategy.smart as sm

            importlib.reload(sm)
            pick = sm._pick_discard_v8(parse(TARGET_HAND), TARGET_MELDS, [0] * 34,
                                       v8=sm.SmartV8Policy())
            self.assertEqual(ids2codes([pick])[0], "4t")
        finally:
            if old is None:
                os.environ.pop("HZ_V8_KEEP_BAOTOU", None)
            else:
                os.environ["HZ_V8_KEEP_BAOTOU"] = old
            importlib.reload(sm)

    def test_tolerance_default_is_two(self):
        """容差默认 2（用户口径：即使拆成只有一枚的单骑也接受）。"""
        self.assertEqual(SmartV8Policy.keep_baotou_tol, 2)
        self.assertTrue(SmartV8Policy.keep_baotou_on_gyokei)


if __name__ == "__main__":
    unittest.main()
