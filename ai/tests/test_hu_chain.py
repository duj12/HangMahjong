"""判胡点单一真源（2026-10-03）回归：链保护 + 白数分档 + sim 断链。

口径来源（用户逐条拍板 + 玄武-2346 的 652 手判胡靶子校准）：

- **财飘优先、任何白数一视同仁**：切白后当下仍 `win_any_draw` 且活墙 >=4 就切白；
  「白<=2 -> 胡」只是它**不成立**后的兜底。
- **不硬追财飘**：爆头态按白数分档（**2026-10-04 重定**）——
  白<=1 一律胡；**白=2** 只在**早旬（活墙>=44）**才摸切等；白>=3 要「早旬(活墙>=30)
  + 飘进张>=10」（原为 >=14）。
- **飘张下限（保险，刻意不对齐玄武）**：爆头态弃胡要**等下一巡**、中间三家可能先自摸
  把这手胡吞掉；飘进张 <= 4 时不值得拿确定的胡去换那个几乎不会到的 ×2 → 一律胡。
- **链保护**：本局已有未断动作链（飘/杠，`chain>0`）时，除续飘外一律胡 ——
  打出非飘非杠的牌会按平台规则断链清零，抹掉 2^链。
- 非爆头 k1 按白数：白<=1 胡；白=2 需「活墙>=44 且 不含白爆头进张>=12」；白>=3 追。

用例取自 `logs/_replay_cache/_xuanwu_hu_fixture.json`（真服牌谱），
`visible` 必须照抄真实亮牌 —— 用全 0 会造出假通过。
"""
from __future__ import annotations

import os
import random
import unittest
from unittest.mock import patch

from hzbot.engine.scoring import compute_fan_tally
from hzbot.engine.tiles import BAI, parse, tokenize
from hzbot.sim import game as G
from hzbot.sim.wall import TAIL_TILES
from hzbot.strategy.base import HuCtx, TsumogiriPolicy
from hzbot.strategy.ev import hu_decision
from hzbot.strategy.smart import (SmartV3Policy, SmartV5Policy, SmartV6Policy,
                                  SmartV8Policy)


def _vis(d) -> tuple:
    v = [0] * 34
    for i, n in d.items():
        v[i] = n
    return tuple(v)


def _meld(kind, s):
    return {"kind": kind, "tiles": tokenize(s)}


def _ctx(hand, *, melds=(), wall=84, tail=20, visible=None, drawn=None,
         pb=False, chain=0, catch=False):
    return HuCtx(
        conc14=tuple(parse(hand)), melds=tuple(melds), pending_baotou=pb,
        visible=_vis(visible or {}), wall_remaining=wall, tail=tail,
        catch_play=catch, chain=chain,
        drawn=(parse([drawn])[0] if drawn else None))


def _act(r):
    return r if isinstance(r, str) else r["action"]


def _disc(r):
    return None if isinstance(r, str) else r.get("discard")


class HuChainCoreTest(unittest.TestCase):
    """`ev.hu_decision` 的分支覆盖（真服牌例）。"""

    # pb + 白=3 的同一手牌/副露/亮牌；只改活墙，验「早旬」门。
    P3_HAND = "白7t白8t5b9t白4b6b6b4w"
    P3_MELDS = (_meld("chi", "3w4w5w"),)
    P3_VIS = {2: 1, 3: 1, 4: 3, 5: 1, 6: 3, 9: 2, 10: 1, 16: 1, 17: 2, 18: 2,
              19: 2, 20: 1, 21: 1, 22: 1, 24: 1, 25: 1, 26: 1, 27: 2, 28: 1,
              29: 3, 30: 3, 31: 4, 32: 3}

    def test_pb3_early_and_enough_piao_draw_waits_by_tsumogiri(self):
        """活墙 34（>=30）、飘进张 20（>=14）→ pass，弃的是刚摸那张（摸切）。"""
        ctx = _ctx(self.P3_HAND, melds=self.P3_MELDS, wall=54, drawn="4w",
                   visible=self.P3_VIS, pb=True)
        r = hu_decision(ctx)
        self.assertEqual(_act(r), "pass")
        self.assertEqual(_disc(r), parse(["4w"])[0])

    def test_pb3_piao_draw_too_small_hu(self):
        """活墙 38（>=30）但飘进张只有 13。

        **2026-10-04 起门槛 14→10**：13 已够 → 弃胡等。
        保留旧门槛（`HZ_PIAO_DRAW_MIN=14`）的**消融臂**：同一手应回到「直接胡」。
        """
        hand = "5w7b白白6w5t6t白4t5b5b"
        vis = {0: 3, 1: 3, 5: 1, 7: 2, 9: 3, 10: 3, 11: 1, 12: 1, 15: 1, 17: 1,
               18: 2, 19: 1, 20: 1, 21: 1, 23: 1, 24: 1, 26: 1, 28: 4, 29: 2,
               30: 2, 32: 2}
        ctx = _ctx(hand, melds=(_meld("peng", "1w1w1w"),), wall=58, drawn="5b",
                   visible=vis, pb=True)
        self.assertEqual(_act(hu_decision(ctx)), "pass")      # 新门槛：13 >= 10
        with patch.dict(os.environ, {"HZ_PIAO_DRAW_MIN": "14"}):
            self.assertEqual(hu_decision(ctx), "hu")          # 旧门槛消融臂

    def test_pb_w2_new_gate(self):
        """**2026-10-04 新增**：爆头 + **2 白** —— 早旬(活墙>=44)才摸切等，非早旬直接胡。

        原来 2 白一律胡；玄武在活墙>=44 时该档 15/15 全弃胡（见 docs/XUANWU_ALIGN.md）。
        ⚠️ 同时**关掉飘张下限**，否则这手飘进张=0 会被保险先拦下。
        ⚠️ 2026-10-05：飘张下限**按白数分档**（白=2 用 `piao_floor_w2`，见 `HZ_HU_PIAO_FLOOR_W2`），
        所以**两个开关都要关**（只关旧的那个，白=2 仍会被新下限拦成「直接胡」——
        本用例 2026-10-05 正是这么红的）。
        """
        hand = "5w7b白白6w5t6t4t5b5b9t"
        vis = {0: 3, 1: 3, 5: 1, 7: 2, 9: 3, 10: 3, 11: 1, 12: 1, 15: 1, 17: 1,
               18: 2, 19: 1, 20: 1, 21: 1, 23: 1, 24: 1, 26: 1, 28: 4, 29: 2,
               30: 2, 32: 2}
        with patch.dict(os.environ, {"HZ_HU_PIAO_FLOOR": "-1",
                                     "HZ_HU_PIAO_FLOOR_W2": "-1"}):
            early = _ctx(hand, melds=(_meld("peng", "1w1w1w"),), wall=70,
                         drawn="9t", visible=vis, pb=True)    # 活墙 50 >= 44 → 等
            self.assertEqual(_act(hu_decision(early)), "pass")
            late = _ctx(hand, melds=(_meld("peng", "1w1w1w"),), wall=58,
                        drawn="9t", visible=vis, pb=True)     # 活墙 38 < 44 → 胡
            self.assertEqual(hu_decision(late), "hu")

    def test_pb_piao_floor_saves_the_win(self):
        """**飘张下限（保险）**：同一手飘进张只剩 0（≤4）→ 直接胡，不等。

        这是**刻意不对齐玄武**的一条：弃胡要等下一巡、中间三家可能先自摸把这手胡吞掉，
        为 0 张飘进张去冒这个险不值（用户 2026-10-04 口径）。
        """
        hand = "5w7b白白6w5t6t4t5b5b9t"
        vis = {0: 3, 1: 3, 5: 1, 7: 2, 9: 3, 10: 3, 11: 1, 12: 1, 15: 1, 17: 1,
               18: 2, 19: 1, 20: 1, 21: 1, 23: 1, 24: 1, 26: 1, 28: 4, 29: 2,
               30: 2, 32: 2}
        ctx = _ctx(hand, melds=(_meld("peng", "1w1w1w"),), wall=70, drawn="9t",
                   visible=vis, pb=True)                      # 早旬，但飘进张 0
        self.assertEqual(hu_decision(ctx), "hu")

    def test_pb3_not_early_hu(self):
        """活墙 26（<30）→ 旬目不够早，直接胡（哪怕飘进张 20）。"""
        hand = "白7t白8t5b9t白4b6b6b7t"
        vis = {2: 2, 3: 2, 4: 3, 5: 3, 6: 3, 7: 1, 9: 2, 10: 1, 16: 1, 17: 2,
               18: 3, 19: 3, 20: 1, 21: 1, 22: 2, 24: 1, 25: 1, 26: 1, 27: 2,
               28: 1, 29: 3, 30: 3, 31: 4, 32: 3}
        ctx = _ctx(hand, melds=self.P3_MELDS, wall=46, drawn="7t",
                   visible=vis, pb=True)
        self.assertEqual(hu_decision(ctx), "hu")

    def test_pb3_with_chain_hu_instead_of_broken_chain(self):
        """核心修复：已有链（chain=1）且不能续飘 -> 胡（不许摸切断链）。"""
        ctx = _ctx(self.P3_HAND, melds=self.P3_MELDS, wall=54, drawn="4w",
                   visible=self.P3_VIS, pb=True, chain=1)
        self.assertEqual(hu_decision(ctx), "hu")

    def test_pb2_piao_available_still_piao(self):
        """白=2、切白后仍爆头（飘当下成立）-> 切白飘（不被「白<=2->胡」挡掉）。"""
        hand = "6b7b6w5b5w白白4w"
        vis = {0: 1, 1: 1, 2: 1, 3: 1, 6: 1, 7: 3, 8: 3, 9: 3, 11: 1, 17: 3,
               18: 1, 20: 2, 22: 1, 23: 2, 24: 1, 25: 1, 26: 3, 27: 4, 28: 2,
               29: 3, 30: 3, 31: 2, 32: 4, 33: 1}
        melds = (_meld("chi", "5t6t7t"), _meld("peng", "9b9b9b"))
        ctx = _ctx(hand, melds=melds, wall=50, drawn="4w", visible=vis, pb=True)
        r = hu_decision(ctx)
        self.assertEqual(_act(r), "pass")
        self.assertEqual(_disc(r), BAI)

    def test_pb2_wall_too_shallow_hu(self):
        """同一个手，活墙 3 < 4（弃张后轮不到自己再摸）-> 胡。"""
        hand = "6b7b6w5b5w白白4w"
        vis = {0: 1, 1: 1, 2: 1, 3: 1, 6: 1, 7: 3, 8: 3, 9: 3, 11: 1, 17: 3,
               18: 1, 20: 2, 22: 1, 23: 2, 24: 1, 25: 1, 26: 3, 27: 4, 28: 2,
               29: 3, 30: 3, 31: 2, 32: 4, 33: 1}
        melds = (_meld("chi", "5t6t7t"), _meld("peng", "9b9b9b"))
        ctx = _ctx(hand, melds=melds, wall=23, drawn="4w", visible=vis, pb=True)
        self.assertEqual(hu_decision(ctx), "hu")

    def test_nonpb_one_white_k1_hu(self):
        """白=1 且只能 k1（再摸一张才到爆头）-> 胡（玄武实测 96% 直接胡）。"""
        hand = "4t2b6t6b6b1b白3b"
        vis = {0: 4, 5: 2, 8: 3, 16: 2, 18: 1, 19: 3, 20: 1, 21: 1, 23: 1,
               25: 1, 26: 2, 27: 2, 28: 3, 29: 1, 30: 2, 31: 2}
        ctx = _ctx(hand, melds=(_meld("peng", "南南南"), _meld("peng", "1w1w1w")),
                   wall=61, drawn="3b", visible=vis)
        self.assertEqual(hu_decision(ctx), "hu")

    def test_nonpb_two_white_k1_needs_both_gates(self):
        """白=2 k1：活墙>=44 且 进张>=12 才追。"""
        hand = "5t白白3b1b7t4b7t8t5b2t4t6t1b"
        vis = {27: 1}
        r = hu_decision(_ctx(hand, wall=82, drawn="1b", visible=vis))
        self.assertEqual(_act(r), "pass")            # 活墙 62、进张 15

        hand2 = "发3w4w1t发1t白白"
        vis2 = {4: 3, 8: 3, 10: 2, 11: 1, 12: 1, 15: 1, 18: 1, 19: 1, 20: 1,
                21: 1, 22: 3, 23: 1, 24: 2, 25: 1, 26: 1, 27: 2, 28: 1, 29: 2,
                31: 4}
        # 活墙 49 >=44，但进张只有 7 -> 胡
        self.assertEqual(
            hu_decision(_ctx(hand2, melds=(_meld("chi", "2b3b4b"),
                                           _meld("peng", "5w5w5w")),
                             wall=69, drawn="白", visible=vis2)),
            "hu")

    def test_nonpb_three_white_k1_chases(self):
        """白=3 且 k1 -> 追（走飘财链路）。"""
        hand = "1b3b6t5t5w6b白5w6t7t7b4t白白"
        vis = {0: 3, 1: 1, 2: 1, 3: 1, 14: 1, 15: 1, 16: 2, 18: 1, 22: 1, 26: 1,
               27: 1, 28: 2, 29: 3, 30: 2, 31: 3, 32: 2}
        self.assertEqual(_act(hu_decision(_ctx(hand, wall=60, drawn="白",
                                               visible=vis))), "pass")

    def test_catch_play_always_hu(self):
        ctx = _ctx(self.P3_HAND, melds=self.P3_MELDS, wall=54, drawn="4w",
                   visible=self.P3_VIS, pb=True, chain=2, catch=True)
        self.assertEqual(hu_decision(ctx), "hu")

    def test_wall_floor_blocks_chase_when_no_tile_left(self):
        """生产实证（2026-10-03 · b3 桌第 8 局）：活墙只剩 2 张仍弃胡追爆头 → 该局**流局**。

        结构 = 3 副露 + 手 `3b2t3t4t白`（摸 2t）；弃 `3b` 即进爆头（k0）。
        弃张后要轮到自己再摸，中间三家各摸一张 → **活墙 ≥4** 才有意义；
        不足 4 张一律直接胡（这条闸门旧 `chase_baotou` 有，重写 `hu_decision` 时漏了）。
        """
        melds = (_meld("peng", "8t8t8t"), _meld("peng", "8b8b8b"), _meld("peng", "4w4w4w"))
        for wall, want in ((22, "hu"),    # live=2（真服事故点）
                           (23, "hu"),    # live=3
                           (24, "pass")):  # live=4 → 允许追
            ctx = _ctx("3b2t3t4t白", melds=melds, wall=wall, drawn="2t")
            r = hu_decision(ctx)
            self.assertEqual(_act(r), want, f"wall={wall} (live={wall - 20})")
            if want == "pass":
                self.assertEqual(_disc(r), parse(["3b"])[0])


class HuSharedSourceTest(unittest.TestCase):
    """v3/v5/v6/v8 必须走同一条判胡链（v6 的 hu_align 分叉默认已删）。"""

    def _same(self, ctx):
        outs = [p.decide_hu(ctx) for p in
                (SmartV3Policy(), SmartV5Policy(), SmartV6Policy(), SmartV8Policy())]
        for o in outs[1:]:
            self.assertEqual(o, outs[0])
        return outs[0]

    def test_chain_protection_shared(self):
        ctx = _ctx(HuChainCoreTest.P3_HAND, melds=HuChainCoreTest.P3_MELDS,
                   wall=54, drawn="4w", visible=HuChainCoreTest.P3_VIS,
                   pb=True, chain=1)
        self.assertEqual(self._same(ctx), "hu")

    def test_pb_three_white_wait_shared(self):
        ctx = _ctx(HuChainCoreTest.P3_HAND, melds=HuChainCoreTest.P3_MELDS,
                   wall=54, drawn="4w", visible=HuChainCoreTest.P3_VIS, pb=True)
        r = self._same(ctx)
        self.assertEqual(_act(r), "pass")
        self.assertEqual(_disc(r), parse(["4w"])[0])


class ScoringChainTest(unittest.TestCase):
    """`compute_fan_tally(seat_chain=...)`：整条未断链 2^chain（断链部分不再计）。"""

    _WIN = ["1w", "1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
            "9w", "东", "东"]

    def test_chain_overrides_monotonic_gangs_and_drift(self):
        t = compute_fan_tally(self._WIN, [], seat_baotou=False, seat_drift=3,
                              seat_chain=1, seat_is_dealer=False)
        self.assertEqual(t.fan, 2)                   # 2^1，不是 2^3
        self.assertIn("链1×2", t.breakdown)
        self.assertEqual(t.chain, 1)

    def test_no_chain_keeps_legacy_formula(self):
        t = compute_fan_tally(self._WIN, [], seat_baotou=False, seat_drift=2,
                              seat_is_dealer=False)
        self.assertEqual(t.fan, 4)                   # 旧公式：飘2 -> ×4
        self.assertIn("飘2×2", t.breakdown)
        self.assertEqual(t.chain, 0)


class _RecHu(TsumogiriPolicy):
    """桩：自身可暗杠、记录 decide_hu 调用次数（验证杠后补摸胡也走判胡点）。"""

    name = "rechu"
    hu_on_win = True
    gangs = True

    def __init__(self):
        self.hu_calls = 0

    def decide_gang(self, ctx):
        return {"kind": "gang_an", "tile": "东"}

    def decide_hu(self, ctx):
        self.hu_calls += 1
        return "hu"


class SimChainTest(unittest.TestCase):
    """sim 侧：断链清零 / 飘与杠 +1 / 快照往返 / 杠后补摸胡走判胡点。"""

    _PENG_MELD = {"kind": "peng", "tiles": ["中"] * 3}
    _CONC10 = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "白"]

    def _game(self, cls=TsumogiriPolicy, dealer=0):
        return G._Game(random.Random(1), [cls() for _ in range(4)], dealer, 1,
                       TAIL_TILES)

    def test_ordinary_discard_breaks_chain(self):
        g = self._game()
        g.seats[0].conc = ["1w", "2w", "3w", "4t"]
        g.seats[0].chain = 2
        g._discard(0, "4t")
        self.assertEqual(g.seats[0].chain, 0)

    def test_piao_increments_chain_and_drift(self):
        g = self._game()
        g.seats[0].melds = [dict(self._PENG_MELD)]
        # 弃牌前 11 张（14-3M，含 2 白）；切掉一张白后剩 `_CONC10`（碰 中 + 三顺 + 白）
        # = 「摸任意即胡」→ 记为一次飘。
        g.seats[0].conc = list(self._CONC10) + ["白"]
        g._discard(0, "白")
        self.assertEqual(g.seats[0].chain, 1)
        self.assertEqual(g.seats[0].drift, 1)

    def test_gang_increments_chain(self):
        g = self._game()
        g.seats[0].conc = ["东"] * 4 + ["1w", "2w"]
        g._do_gang(0, "东", "gang_an", 4)
        self.assertEqual(g.seats[0].chain, 1)

    def test_snapshot_roundtrip_carries_chain(self):
        g = self._game()
        g.seats[0].chain = 3
        snap = g.snapshot()
        self.assertEqual(snap.seats[0].chain, 3)
        g2 = G._Game.from_snapshot(snap, [TsumogiriPolicy() for _ in range(4)])
        self.assertEqual(g2.seats[0].chain, 3)

    def test_gang_replenish_win_routes_through_decide_hu(self):
        """杠后补摸成胡必须走判胡点（门户 2026-09-13「杠后补牌同构」）。"""
        pols = [_RecHu() for _ in range(4)]
        g = G._Game(random.Random(1), pols, 0, 1, TAIL_TILES)
        g.seats[0].conc = ["东"] * 4 + list(self._CONC10)
        res = g._run(dealer=0, start_seat=0, post_draw=True)
        self.assertEqual(res.winner, 0)
        self.assertGreaterEqual(pols[0].hu_calls, 1)


if __name__ == "__main__":
    unittest.main()
