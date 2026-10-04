"""E 追番门单测：strategy/ev.py EV 决策 + sim 判胡点 pass(弃胡切白=飘) 接线。

- ev：无白/墙浅不追；切白后仍任意即胡(两白)且墙深 → 弃胡切白飘；
  切白后退听(白是承载牌)不追；普通胡恒 hu。
- sim：判胡点 decide_hu 返回 {"action":"pass","discard":"白"} → 不判胡、drift+1、
  白入河（抓打圈）、走弃牌窗口继续本局；drift 随快照往返。
"""
from __future__ import annotations

import random
import unittest

from hzbot.engine.scoring import FanFactors
from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.sim import game as G
from hzbot.sim.wall import TAIL_TILES, Wall
from hzbot.strategy.ev import EvConfig, chase, chase_baotou

# 4 面子 + 2 白（= 白对成将）的门清 14 胡；切一张白剩 4 面子 + 1 白 = 爆头
_WIN_2BAI = parse("1w2w3w4w5w6w7w8w9w1b2b3b白白")
# 4 面子 + 1t白对（白是唯一将的一半）：切白即退听（白承载听）
_WIN_BAI_ESSENTIAL = parse("1w2w3w4w5w6w7w8w9w1b2b3b1t白")
_PLAIN = parse("1w2w3w4w5w6w7w8w9w1b2b3b1t1t")      # 无白
# 现场：7788w8b116t799t白白 摸 6t → 白补两单的七对；弃 8b/7t 即任意即胡
_WIN7_WHITE_PATCH = parse("7w7w8w8w8b1t1t6t6t7t9t9t白白")
# 单白七对：6 自然对 + 7t 孤张 + 1 白（白补 7t 成对）；弃 7t 即“6对+1白”任意即胡
_WIN7_ONE_WHITE = parse("1w1w2w2w3w3w4w4w5w5w6w6w7t白")
# 高番七对参照：5 自然对 + 4 白（豪华，无“弃一张即任意即胡”）
_WIN7_RICH = parse("1w1w2w2w3w3w4w4w5w5w白白白白")
_Z = (0,) * 34


class EvChaseTest(unittest.TestCase):
    def _c(self, hand, *, wall=60, tail=20, pending=True, ff=None, cfg=None):
        return chase(hand, [], pending_baotou=pending, visible=_Z,
                     wall_remaining=wall, tail=tail,
                     factors=ff, cfg=cfg)

    def test_plain_hu_no_white_hu(self):
        self.assertIsNone(self._c(_PLAIN))

    def test_shallow_wall_hu(self):
        self.assertIsNone(self._c(_WIN_2BAI, wall=20, tail=18))   # wall-tail=2 < 10

    def test_two_bai_baotou_deep_wall_passes_to_cut_white(self):
        # 两白 + 墙深：切白后仍任意即胡 → 弃胡切白（飘×2×爆头×2 明显 > 现爆头×2）
        r = self._c(_WIN_2BAI, wall=60, tail=20, pending=True)
        self.assertEqual(r, {"action": "pass", "discard": BAI})

    def test_white_essential_not_anywin_hu(self):
        # 切白后只剩普通听（非任意即胡）→ 飘的前提不满足 → 不追，恒胡
        self.assertIsNone(self._c(_WIN_BAI_ESSENTIAL, wall=60, tail=20, pending=False))

    def test_conservative_cfg_can_force_hu(self):
        # 更保守阈值（墙要更深、margin 更高）→ 不追
        cfg = EvConfig(min_wall_after_tail=50, hu_margin=3.0, p_anywin=0.5)
        self.assertIsNone(self._c(_WIN_2BAI, wall=60, tail=20, cfg=cfg))

    def test_no_ev_gate_drift_when_structural(self):
        # 无脑飘：结构性可飘(切白后仍任意即胡)且墙够 → 无条件弃胡切白；fan/drift 因子不再决定
        ff = FanFactors(drift_coef=1, baotou_coef=1)
        self.assertEqual(self._c(_WIN_2BAI, wall=60, tail=20, pending=True, ff=ff),
                         {"action": "pass", "discard": BAI})


class EvChaseBaotouSevenTest(unittest.TestCase):
    """chase_baotou “有爆必爆”：任意牌型(含七对/白补对)，弃一张能**立即**任意即胡就追爆头；
    唯一不追 = 墙太浅没有摸牌机会；无立即爆头机会则直接胡。"""

    def _cb(self, hand, *, wall=60, tail=30, cfg=None, allow_k1=False):
        return chase_baotou(hand, [], pending_baotou=False,
                            wall_remaining=wall, tail=tail, cfg=cfg,
                            allow_k1=allow_k1)

    def test_two_white_seven_pairs_chase_baotou(self):
        # 现场：7788w8b116t799t白白 摸 6t = 白补两单的七对；弃 8b 立即任意即胡 → 追爆头
        r = self._cb(_WIN7_WHITE_PATCH)
        self.assertEqual(r, {"action": "pass", "discard": parse("8b")[0]})

    def test_one_white_seven_pairs_chase_baotou(self):
        # 单白七对：弃 7t 剩 6自然对+1白 → 任意即胡 → 也追（不要求 ≥2 白）
        r = self._cb(_WIN7_ONE_WHITE)
        self.assertEqual(r, {"action": "pass", "discard": parse("7t")[0]})

    def test_five_pairs_four_white_can_chase_baotou(self):
        # 5 自然对 + 4 白（14 张）：弃 1w 后剩 `1w 22w 33w 44w 55w 白白白白`（13 张）**是任意即胡**。
        # 平台 fan-calc 神谕实测：该 13 张手摸 9b/1w/东/5t 全部 `hu=True, baotou=True`
        #（fan 8~16）→ 所以这里应当**弃胡追爆头**，而不是直接胡。
        # 旧断言是 None —— 那是"4 白不算爆头"的错误硬排除导致的（2026-09-12 已删）。
        r = self._cb(_WIN7_RICH, wall=60, tail=30)
        self.assertEqual(r, {"action": "pass", "discard": parse("1w")[0]})

    def test_four_white_not_immediate_still_hu(self):
        # 反面对照：手上有白但**弃一张到不了**任意即胡 → 仍直接胡（不是无脑追）。
        # 平台神谕核定：该形态的 13 张手（`4对+3单+2白`）`baotou=False`。
        h = parse("1w1w2w2w3w3w4w4w9b8b7t6t白白")   # 14 张
        self.assertIsNone(self._cb(h, wall=60, tail=30))

    def test_shallow_wall_hu(self):
        # 活墙(wall−tail) < 4 → 轮不到自己再摸，不追直接胡
        # （4 = 弃张后还要经下家/对家/上家各摸一张才轮到自己，用户 2026-09-12 口径）
        self.assertIsNone(self._cb(_WIN7_WHITE_PATCH, wall=4, tail=1))    # 活墙 3
        self.assertEqual(EvConfig().min_wall_after_tail, 4)

    def test_exactly_four_live_tiles_still_chases(self):
        # 活墙恰 4 → 确定还能摸到自己 → 追（边界含等号）
        r = self._cb(_WIN7_WHITE_PATCH, wall=24, tail=20)                 # 活墙 4
        self.assertEqual(r["action"], "pass")

    def test_min_wall_after_tail_configurable(self):
        # 闸门可配：调到 10 后同样的活墙 4 就不追了
        r = self._cb(_WIN7_WHITE_PATCH, wall=24, tail=20,
                     cfg=EvConfig(min_wall_after_tail=10))
        self.assertIsNone(r)


class _PassHuStub:
    """判胡点恒弃胡切白（能胡时把手里白切掉=飘），用于驱动 sim 接线测试。"""

    name = "passstub"
    hu_on_win = True
    gangs = False
    claims = False

    def decide(self, board):
        return {"action": "discard", "tile": board.my_hand[-1]}

    def decide_hu(self, ctx):
        if BAI in ctx.conc14:
            return {"action": "pass", "discard": BAI}
        return "hu"


def _codes(s: str) -> list[str]:
    """牌码串（如 "1w2w3w白"）→ 牌码列表（seat.conc 用）。"""
    return ids2codes(parse(s))


class SimPassHuTest(unittest.TestCase):
    def test_pass_hu_cuts_white_records_drift(self):
        # 门清 13 = 4 面子 + 1 白（爆头听）；墙顶下一张 = 白 → 摸成 4面子+2白可胡。
        # stub 判胡点弃胡切白 → 不判胡、drift+1、白入河、进弃牌窗口。
        g = G._Game(random.Random(1), [_PassHuStub() for _ in range(4)], 0, 1, TAIL_TILES)
        g.seats[0].conc = _codes("1w2w3w4w5w6w7w8w9w1b2b3b白")
        # 固定墙序：末尾即下一张摸到的牌 = 白（再留足量余墙）
        filler = [parse(["9w"])[0]] * 39
        g.wall = Wall.from_tiles(filler + [BAI])
        out = g._draw_and_check(0)
        self.assertEqual(out, "claim")            # 弃胡切白 → 进弃牌窗口
        s = g.seats[0]
        self.assertEqual(s.drift, 1)
        self.assertEqual(s.discards[-1], "白")
        self.assertTrue(g.catch_active)           # 打白触发抓打圈
        self.assertIn(s.conc.count("白"), (0, 1))  # 已把一张白打掉（原 2 → 剩 ≤1）

    def test_normal_hu_still_wins_when_decide_hu_returns_hu(self):
        # decide_hu 默认 hu（base/hz/smart）→ 判胡点照常判胡
        from hzbot.strategy.hz import HzPolicy

        g = G._Game(random.Random(1), [HzPolicy() for _ in range(4)], 0, 1, TAIL_TILES)
        g.seats[0].conc = _codes("1w2w3w4w5w6w7w8w9w1b2b3b白")
        g.wall = Wall.from_tiles([parse(["9w"])[0]] * 39 + [BAI])
        out = g._draw_and_check(0)
        self.assertEqual(out, ("win", 0))
        self.assertEqual(g.seats[0].drift, 0)

    def test_cut_white_not_anywin_no_drift(self):
        # 白承载听：切白后只是普通听（非任意即胡）→ 引擎守卫：不记飘，白照打(仅弃胡)
        g = G._Game(random.Random(1), [_PassHuStub() for _ in range(4)], 0, 1, TAIL_TILES)
        g.seats[0].conc = _codes("1w2w3w4w5w6w7w8w9w1b2b3b1t")   # 4面子+孤 1t
        g.wall = Wall.from_tiles([parse(["9w"])[0]] * 39 + [BAI])  # 下一张 = 白 → 可胡
        out = g._draw_and_check(0)
        self.assertEqual(out, "claim")
        s = g.seats[0]
        self.assertEqual(s.drift, 0)               # 切后非任意即胡 → 不记飘
        self.assertEqual(s.discards[-1], "白")

    def test_drift_in_snapshot_roundtrip(self):
        g = G._Game(random.Random(1), [_PassHuStub() for _ in range(4)], 0, 1, TAIL_TILES)
        g.seats[0].drift = 2
        snap = g.snapshot()
        self.assertEqual(snap.seats[0].drift, 2)
        g2 = G._Game.from_snapshot(snap, [_PassHuStub() for _ in range(4)])
        self.assertEqual(g2.seats[0].drift, 2)


class Smart3DecideHuTest(unittest.TestCase):
    def test_smart3_chase_decision_and_toggle(self):
        from hzbot.strategy.base import HuCtx
        from hzbot.strategy.smart import SmartV3Policy

        p = SmartV3Policy()
        ctx = HuCtx(conc14=tuple(_WIN_2BAI), melds=(), pending_baotou=True,
                    visible=_Z, wall_remaining=60, tail=20, drawn_white=True)
        self.assertEqual(p.decide_hu(ctx), {"action": "pass", "discard": BAI})
        p.enable_chase = False
        self.assertEqual(p.decide_hu(ctx), "hu")


class HuDecisionReasonTest(unittest.TestCase):
    """`hu_decision_ex`（2026-10-04 加，供对拍文档写「smart8 为什么胡/弃胡」）：

    **决策必须与 `hu_decision` 逐字节一致**（它就是取本函数的 `[0]`），
    且每条分支都要给出非空的中文依据 —— 依据是给复盘看的，不许参与分支。
    """

    def _ctx(self, hand, **kw):
        from hzbot.strategy.base import HuCtx

        kw.setdefault("melds", ())
        kw.setdefault("visible", _Z)
        kw.setdefault("wall_remaining", 60)
        kw.setdefault("tail", 20)
        return HuCtx(conc14=tuple(hand), **kw)

    def test_reason_matches_decision_on_many_states(self):
        from hzbot.strategy.ev import hu_decision, hu_decision_ex

        states = [
            self._ctx(_WIN_2BAI, pending_baotou=True, drawn_white=True),
            self._ctx(_WIN_2BAI),
            self._ctx(_PLAIN),
            self._ctx(_WIN7_WHITE_PATCH),
            self._ctx(_WIN7_ONE_WHITE),
            self._ctx(_WIN7_RICH),
            self._ctx(_WIN_2BAI, catch_play=True),
            self._ctx(_WIN_2BAI, wall_remaining=22),          # 活墙 2 < piao_wall(4)
            self._ctx(_WIN_2BAI, chain=2),
        ]
        for ctx in states:
            dec, reason = hu_decision_ex(ctx)
            self.assertEqual(dec, hu_decision(ctx), f"决策不一致: {ctx.conc14}")
            self.assertIsInstance(reason, str)
            self.assertTrue(reason.strip(), f"依据为空: {ctx.conc14}")

    def test_reason_names_the_gate_that_fired(self):
        from hzbot.strategy.ev import hu_decision_ex

        _d, r = hu_decision_ex(self._ctx(_WIN_2BAI, catch_play=True))
        self.assertIn("抓打圈", r)
        _d, r = hu_decision_ex(self._ctx(_WIN_2BAI, wall_remaining=22))
        self.assertIn("活墙", r)                              # 活墙 2 < 4 → 直接胡


if __name__ == "__main__":
    unittest.main()
