"""待办 D 回归：爆头含副露 + 杠后重算 + 杠上花位（2026-09-05）。

- 引擎层：`win_any_draw(暗牌, 副露)` 判"摸任意 34 种都胡"——副露(碰/杠)后暗牌仍处
  完整面子+富余财神，摸任意即胡 → 也记爆头（STRATEGY §0：爆头不要求门清）。
- sim 层：`pending_baotou` 摸牌前按 win_any_draw 重算（不再只认门清 13 张）；
  杠后补摸前重算（不再一律清 False）→ 杠上花(补摸胡)可叠加爆头；`gang_draw` 标记补摸胡。
- scoring 层：`FanTally.gang_win`/`FanFactors.gang_win_coef`（默认 ×1 仅记账）。
"""
from __future__ import annotations

import random
import unittest

from hzbot.engine.eval_hand import win_any_draw
from hzbot.engine.scoring import FanFactors, compute_fan_tally
from hzbot.engine.tiles import parse
from hzbot.sim import game as G
from hzbot.sim.wall import TAIL_TILES


# 副露(碰)爆头示例：1 碰 + 暗牌 10 张 = 三副顺子 + 财神（摸任意即胡）
_PENG_MELD = {"kind": "peng", "tiles": ["中"] * 3}
_CONC10 = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "白"]
_GANG_MELD = {"kind": "gang_an", "tiles": ["东"] * 4}


class _GangBot:
    """已听+能暗杠的桩：decide_gang 一律杠东（D 测试驱动用）。"""

    name = "gangbot"
    hu_on_win = True
    gangs = True
    claims = False

    def decide(self, board):
        return {"action": "discard", "tile": board.my_hand[-1]}

    def decide_gang(self, ctx):
        return {"kind": "gang_an", "tile": "东"}

    def decide_claim(self, ctx):
        return None


def _game(cls=_GangBot, dealer=0):
    return G._Game(random.Random(1), [cls() for _ in range(4)], dealer, 1, TAIL_TILES)


class EngineBaotouMeldTest(unittest.TestCase):
    """win_any_draw 对副露手也能判爆头（含副露泛化）。"""

    def test_baotou_holds_with_peng_meld(self):
        # 碰 1 摊 + 暗牌三副顺子 + 财神 → 摸任意即胡 = 爆头（不要求门清）
        self.assertTrue(win_any_draw(_CONC10, [_PENG_MELD]))

    def test_baotou_holds_with_gang_meld(self):
        # 杠(1 组面子) + 同样暗牌 → 爆头照记
        self.assertTrue(win_any_draw(_CONC10, [_GANG_MELD]))

    def test_no_bai_is_not_baotou(self):
        self.assertFalse(
            win_any_draw(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "东"],
                         [_PENG_MELD]))

    def test_menqing_mirror_four_bai_is_baotou(self):
        # 门清镜像：4 白同样按爆头判定（门户 §1.2 2026-09-07 修订），两处特判已同步删除。
        h = parse("1w2w3w4w5w6w7w8w9w1b2b3b白")
        self.assertTrue(win_any_draw(h, []))
        four = ["白", "白", "白", "白"] + ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w"]
        self.assertTrue(win_any_draw(four, []))    # 3 顺 + 4 白：任意摸即胡（神谕 baotou=1）


class SimPendingBaotouTest(unittest.TestCase):
    def test_pending_baotou_set_on_meld_pre_draw(self):
        # 摸牌前暗牌处"摸任意即胡"（含副露）→ _draw_and_check 置 pending，非补摸
        g = _game()
        g.seats[0].conc = list(_CONC10)
        g.seats[0].melds = [_PENG_MELD]
        out = g._draw_and_check(0)
        self.assertIn(out, ("action", ("win", 0)))
        self.assertTrue(g.seats[0].pending_baotou)
        self.assertFalse(g.seats[0].gang_draw)

    def test_gang_draw_recomputes_not_clears(self):
        # 暗杠拆 4 张后补摸前重算：若剩 3 副顺子+财神 → 杠上花×爆头叠加
        g = _game()
        g.seats[0].conc = ["东"] * 4 + list(_CONC10)
        res = g._run(dealer=0, start_seat=0, post_draw=True)
        self.assertEqual(res.winner, 0)
        wd = res.winner_detail
        self.assertTrue(wd["baotou"])
        self.assertTrue(wd["gang_win"])
        self.assertEqual(wd["gangs"], 1)
        # 2026-10-03：sim 改按**未断动作链**计番（平台 `god.chain_count` 同口径）——
        # 这一手是「杠（链+1）→ 补摸胡」，故动作链 = 1（不再是「杠数」那一项）。
        self.assertEqual(wd["chain"], 1)
        self.assertEqual(wd["breakdown"], ["底1", "链1×2", "杠上花×1", "爆头×2"])
        self.assertEqual(wd["fan"], 4)

    def test_gang_replacement_non_win_leaves_flag_but_no_baotou(self):
        # 杠后补摸不胡（也不是爆头态）：gang_draw 置位、pending 保持 False → 正常出牌
        g = _game()
        g.seats[0].conc = ["东"] * 4 + ["1w", "2w", "4w", "6w", "9w",
                                        "1b", "3b", "5b", "7b", "中"]
        out = g._one_iteration(0, post=True)
        self.assertIsInstance(out, int)             # 出牌进下家，未胡
        self.assertFalse(g.seats[0].pending_baotou)
        self.assertTrue(g.seats[0].gang_draw)

    def test_next_normal_draw_clears_gang_draw(self):
        # 杠后补摸到下一手普通自摸时 gang_draw 复位（防旧值误标杠上花）
        g = _game()
        g.seats[0].gang_draw = True                 # 模拟上一轮杠后补摸遗留
        g.seats[0].conc = list("1w2w4w6w9w1b3b5b7b中东南北")
        g._draw_and_check(0)
        self.assertFalse(g.seats[0].gang_draw)

    def test_snapshot_roundtrip_preserves_gang_draw(self):
        # 快照/续跑要原样携带 pending_baotou 与 gang_draw（MC 续跑逐字节一致）
        g = _game()
        g.seats[0].pending_baotou = True
        g.seats[0].gang_draw = True
        snap = g.snapshot()
        self.assertTrue(snap.seats[0].pending_baotou)
        self.assertTrue(snap.seats[0].gang_draw)
        g2 = G._Game.from_snapshot(snap, [_GangBot() for _ in range(4)])
        self.assertTrue(g2.seats[0].pending_baotou)
        self.assertTrue(g2.seats[0].gang_draw)


class ScoringGangWinTest(unittest.TestCase):
    def _tally(self, gang_win, baotou=False, coef=None):
        melds = [_GANG_MELD]
        conc = ["2w", "3w", "4w", "5t", "6t", "7t", "2b", "3b", "4b", "东", "东"]
        kw = {} if coef is None else {"factors": FanFactors(gang_win_coef=coef)}
        return compute_fan_tally(conc, melds, seat_baotou=baotou,
                                 seat_gang_win=gang_win, seat_is_dealer=False, **kw)

    def test_gang_win_recorded_default_x1(self):
        t = self._tally(gang_win=True)
        self.assertTrue(t.gang_win)
        # 默认 ×1：fan 仍只来自杠动作（不额外翻倍），但 breakdown 记账杠上花
        self.assertEqual(t.fan, 2)
        self.assertEqual(t.breakdown, ["底1", "杠1×2", "杠上花×1"])

    def test_gang_win_plus_baotou_stacks(self):
        t = self._tally(gang_win=True, baotou=True)
        self.assertTrue(t.baotou)
        self.assertTrue(t.gang_win)
        self.assertEqual(t.breakdown, ["底1", "杠1×2", "杠上花×1", "爆头×2"])
        self.assertEqual(t.fan, 4)

    def test_gang_win_coef_configurable(self):
        # fan-calc 校准后若杠上花取 ×2 → 只改配置
        t = self._tally(gang_win=True, coef=2)
        self.assertEqual(t.fan, 4)
        self.assertEqual(t.breakdown, ["底1", "杠1×2", "杠上花×2"])

    def test_plain_gang_win_not_set_by_default(self):
        t = self._tally(gang_win=False)
        self.assertFalse(t.gang_win)
        self.assertNotIn("杠上花", t.breakdown)


if __name__ == "__main__":
    unittest.main()
