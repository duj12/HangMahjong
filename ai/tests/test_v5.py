"""v5（smart5）策略层单测 —— 在 v3 之上叠的 5 条策略，每条独立钉住。

口径来源：用户 2026-09-14。完整说明见 docs/STRATEGY.md §9。

- §1 七对保护（副露侧）：5 对 / 4 对+白 → 不副露，**取消**「有刻子且无白可碰」例外
- §2 七对弃牌：存量优先（先弃存量最少的）+ 分档 + 保刻子（仅绝张刻子例外切刻子）
- §3 听牌单骑转化：活墙 ≥32 时碰雀头/吃成面子 → 拆一搭转单骑
- §4 k1 分档门：白≥3 活墙≥32（庄闲）；白 1~2 活墙≥43（仅闲家）
- §5 爆头听飘财副露：爆头听 + 副露后切白仍任意即胡 + 有摸牌机会 → 吃/碰记飘

**本文件只新增断言**——v3 的既有期望值（tests/test_badcases.py 的 `DealerNoK1ChaseTest`
等）一律不动：它们钉的是 `SmartV3Policy`，而 v5 是它的子类、不改父类行为。
「两条策略在同一手牌上给出不同结果」本身就是这里要钉住的事实。

⚠️ 墙深必须显式给：`test_badcases.py` 用的 `_WALL=60/_TAIL=30` → **活墙 30**，低于 §3/§4a
的门限 32；照抄会让闲家 k1 静默不触发、断言 `=="hu"` 假通过。
"""
from __future__ import annotations

import os
import random
import unittest

from hzbot.engine.eval_hand import shanten, tenpai_waits
from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.strategy.base import HuCtx
from hzbot.strategy.claim import (ClaimCtx, _tanki_wait, claim_reform, drift_claim,
                                  reform_to_tanki)
from hzbot.strategy.ev import (K1_LIVE_HALF, K1_LIVE_THIRD, TOTAL_LIVE_WALL,
                                chase_baotou, k1_allowed)
from hzbot.strategy.seven import (pair_units, pick_discard_seven_v5,
                                   seven_committed, seven_lock)
from hzbot.strategy.smart import (SmartV3Policy, SmartV5Policy, SmartV5NoDrift,
                                  SmartV5NoK1, SmartV5NoSevenDiscard,
                                  SmartV5NoSevenLock, SmartV5NoTanki,
                                  _pick_discard_v3, _pick_discard_v5,
                                  _wait_nonwhite, _wait_quality)

_Z = [0] * 34
# 活墙 = 84 − 20 = 64（局初满墙）→ §3/§4a 的门限 32、§4b 的 43 都满足
_WALL_FULL, _WALL_FULL_REM = 20, 84
# 活墙 31（差 1 张够不着 §3 的门限）
_WALL_31 = 20, 51


def L(s):
    """紧凑码串 -> id 列表（含字牌）。"""
    import re

    return parse(re.findall(r"[1-9][wbt]|东|南|西|北|中|发|白", s))


def C(s):
    """紧凑码串 -> 码串列表。"""
    return ids2codes(L(s))


def _claim(conc, tile, melds=(), visible=None, up=True, wall=84, tail=20,
           catch=False, cc=0, is_dealer=False) -> ClaimCtx:
    """`conc` 可传紧凑码串（``"5b5b7b7b"``）或码串列表。"""
    codes = conc if isinstance(conc, (list, tuple)) else C(conc)
    return ClaimCtx(conc=tuple(codes), melds=tuple(melds),
                    tile=parse([tile])[0], visible=tuple(visible or _Z),
                    wall_remaining=wall, tail=tail, catch_play=catch,
                    up_player=up, chi_count=cc, is_dealer=is_dealer)


def _v5_tanki():
    """§3 转单骑（副露侧 + 弃牌侧）自 2026-09-17 起**默认关** → 测 §3 行为必须显式打开。

    ⚠️ 别退回裸 `SmartV5Policy()`：默认关之后，期望"有动作"的断言会失败，
    而期望"过 / 回退 v3"的断言会**假通过**（同类坑见 §4 k1 的 `_v5_k1`）。
    """
    p = SmartV5Policy()
    p.tanki_reform_enabled = True
    return p


def _m(*runs):
    """按码串列表造副露。"""
    return [{"kind": "chi", "tiles": list(r)} for r in runs]


_M2 = _m(["1w", "2w", "3w"], ["4w", "5w", "6w"])
_M3 = _m(["1w", "2w", "3w"], ["4w", "5w", "6w"], ["7w", "8w", "9w"])
_M1 = _m(["4w", "5w", "6w"])


def _hu(hand, *, wall=84, tail=20, is_dealer=False, pending=False, drawn_white=False,
        catch=False):
    return HuCtx(conc14=tuple(L(hand)), melds=(), pending_baotou=pending,
                 visible=tuple(_Z), wall_remaining=wall, tail=tail,
                 is_dealer=is_dealer, drawn_white=drawn_white, catch_play=catch)


class _Board:
    """`decide(board)` 的最小桩：够 `SmartPolicy.decide` 走完 `_forced_discard` 分支。

    `seat`/`dealer` 默认「本座 0、庄家 -1」= **非庄**，与加这两个字段之前的
    `_board_is_dealer` 取不到值 → False 的行为一致，既有用例不受影响。
    """

    def __init__(self, hand_codes, melds=(), seat=0, dealer=-1):
        self.my_hand = list(hand_codes)
        self.my_melds = list(melds)
        self.catch_play = False
        self.drawn_tile = None
        self.seat = seat
        self.dealer = dealer

    def is_my_turn(self):
        return True

    def visible_counts(self):
        return list(_Z)


# ---------------------------------------------------------------- §1 七对保护

class V5SevenLockTest(unittest.TestCase):
    """§1：5 对 / 4 对+白 → 不副露；取消旧的「有刻子且无白可碰」例外。"""

    def test_lock_truth_table(self):
        cases = [
            ("1w1w3w3w5w5w7w7w9w9w2t2t5t", True, "5 对"),
            ("1w1w3w3w5w5w7w7w9w9w2t5t白", True, "5 对 + 白"),
            ("5w5w5w1w1w3w3w7w7w9w9w2t2t", True, "刻子 + 5 对单位（追豪七）"),
            ("1w1w4w4w7w7w1b1b3t5t7t9t2b", False, "4 对无白（旧口径 True）"),
            ("1w1w4w4w7w7w1b4b7b2t5t9t白", False, "3 对+白无好型（旧口径 True）"),
        ]
        for hand, want, why in cases:
            self.assertEqual(seven_lock(L(hand)), want, f"{why}: {hand}")

    def test_lock_differs_from_committed_exactly_at_two_states(self):
        """与 seven_committed 的真分歧点 = 旧的两条扩展规则（必须钉住）。"""
        for hand in ("1w1w4w4w7w7w1b1b3t5t7t9t2b", "1w1w4w4w7w7w1b4b7b2t5t9t白"):
            self.assertTrue(seven_committed(L(hand)), hand)
            self.assertFalse(seven_lock(L(hand)), hand)

    def test_lock_false_when_melded(self):
        self.assertFalse(seven_lock(L("1w1w3w3w5w5w7w7w9w9w2t2t5t"), has_meld=True))

    def test_v5_refuses_peng_where_v3_allows_it(self):
        """v5 的 §1 闸门在副露层**真的有可观测差异**（实测采样搜出来的手牌）。

        两态各一例：5 对、以及「4 对 + 1 白 + 刻子」（后者正是要留着追豪七的形）。
        v3 默认（HZ_SEVEN_GUARD 未开）会碰，v5 一律过。
        """
        cases = [
            ("2b2b7b7b1t1t4t6t6t6t9t中中", "2b", "5 对"),
            ("3w3w4b1t1t2t6t6t8t西西西白", "3w", "4 对 + 1 白 + 刻子"),
        ]
        for hand, tile, why in cases:
            self.assertTrue(seven_lock(L(hand)), why)
            ctx = _claim(hand, tile)
            self.assertEqual(SmartV5Policy().decide_claim(ctx), None, why)
            self.assertIsNotNone(SmartV3Policy().decide_claim(ctx),
                                 f"{why}: v3 默认应当碰")

    def test_v5_refuses_chi_on_locked_hand(self):
        """吃也一样拦（门清 5 对 + 孤张；上家打 6b 能凑 5b6b7b）。"""
        hand = "5b5b7b7b1w1w3w3w9w9w2t2t4t"
        self.assertTrue(seven_lock(L(hand)))
        ctx = _claim(hand, "6b", up=True)
        self.assertIsNone(SmartV5Policy().decide_claim(ctx))


# ---------------------------------------------------------------- §2 七对弃牌

class V5SevenDiscardTest(unittest.TestCase):
    """§2：存量优先 → 分档（= cut_priority 升序）→ 平手随机；刻子默认保留。"""

    # 刻子 5w + 5 对 + 刚摸到的 5t（14 张）
    _TRIP = "5w5w5w1w1w3w3w7w7w9w9w2t2t5t"

    def _cut(self, hand, pub):
        return ids2codes([pick_discard_seven_v5(L(hand), pub)])[0]

    def test_keeps_triplet_by_default(self):
        """刻子第 4 张还活 → 保留刻子（等豪七），弃孤张 5t。v3 则拆刻子弃 5w。"""
        ids = L(self._TRIP)
        self.assertEqual(self._cut(self._TRIP, list(_Z)), "5t")
        self.assertEqual(ids2codes([_pick_discard_v3(ids, [], list(_Z))])[0], "5w")
        self.assertEqual(ids2codes([_pick_discard_v5(ids, [], list(_Z),
                                                     v5=SmartV5Policy())])[0], "5t")

    def test_triplet_exception_when_dead(self):
        """刻子第 4 张已被打出（pub≥1）+ 无白 + 已七对听牌 → 切刻子改单骑。"""
        pub = list(_Z)
        pub[parse(["5w"])[0]] = 1
        self.assertEqual(self._cut(self._TRIP, pub), "5w")
        pub[parse(["5w"])[0]] = 3          # 可见再多也一样切
        self.assertEqual(self._cut(self._TRIP, pub), "5w")

    def test_triplet_kept_when_white_in_hand(self):
        """有白 → 不做刻子交换（白能补对）。"""
        hand = "5w5w5w1w1w3w3w7w7w9w9w2t白5t"   # 13 张的七对听 + 白？用宽松断言
        ids = L(hand)
        pub = list(_Z)
        pub[parse(["5w"])[0]] = 1
        got = pick_discard_seven_v5(ids, pub)
        self.assertNotEqual(ids2codes([got])[0], "5w")

    def test_stock_first(self):
        """存量优先：4t 绝张（存量 0）→ 先切它，哪怕 北 是字牌。"""
        hand = "1w1w3w3w5w5w7w7w9w9w2t2t4t北"      # 6 对 + 4t + 北
        self.assertEqual(pair_units(L(hand)), 6)
        pub = list(_Z)
        pub[parse(["4t"])[0]] = 3                  # 4t 只剩 0 张
        self.assertEqual(self._cut(hand, pub), "4t")

    def test_tier_break_when_stock_ties(self):
        """存量相同 → 比档：5t（切优先级 0）先于 北（字牌 5）。"""
        hand = "1w1w3w3w5w5w7w7w9w9w2t2t5t北"
        self.assertEqual(self._cut(hand, list(_Z)), "5t")

    def test_tie_is_reproducible_and_random(self):
        """同档同存量 → 随机；同种子同结果、且落在候选集内。"""
        hand = "1w1w3w3w7w7w9w9w2t2t4t4t5w5t"      # 6 对 + 单张 5w / 5t（同档同存量）
        ids = L(hand)
        a = pick_discard_seven_v5(ids, list(_Z), rng=random.Random(0))
        b = pick_discard_seven_v5(ids, list(_Z), rng=random.Random(0))
        self.assertEqual(a, b, "同种子必须同结果")
        self.assertIn(ids2codes([a])[0], ("5w", "5t"))

    def test_none_on_degenerate_hand(self):
        """无孤张可切 → None（调用方回退 v3，绝不拆对）。"""
        self.assertIsNone(pick_discard_seven_v5(L("1w1w1w2w2w2w3w3w3w4w4w4w"), list(_Z)))

    def test_falls_back_to_v3_when_seven_discard_off(self):
        ids = L(self._TRIP)
        p = SmartV5Policy()
        p.seven_discard_enabled = False
        self.assertEqual(ids2codes([_pick_discard_v5(ids, [], list(_Z), v5=p)])[0],
                         ids2codes([_pick_discard_v3(ids, [], list(_Z))])[0])


# ---------------------------------------------------------------- §3 单骑转化

class V5TankiReformTest(unittest.TestCase):
    """§3：活墙 ≥32 的听牌态，碰雀头 / 吃成面子 → 拆一搭转单骑。"""

    def test_peng_head_pair_double_pong(self):
        """双碰听：出现哪个都碰，碰后拆另一对成单骑。"""
        hand = "5b5b7b7b"
        r5 = reform_to_tanki(_claim(hand, "5b", _M3))
        self.assertEqual(r5[0], {"action": "peng", "tile": "5b"})
        self.assertEqual(ids2codes([parse([r5[1]])[0]]), ["7b"])

        r7 = reform_to_tanki(_claim(hand, "7b", _M3))
        self.assertEqual(r7[0], {"action": "peng", "tile": "7b"})
        self.assertEqual(ids2codes([parse([r7[1]])[0]]), ["5b"])

    def test_peng_head_pair_plus_taatsu(self):
        """雀头 55b + 边搭 89b（听 7b）→ 碰 5b 后单骑 9b。"""
        act, d = reform_to_tanki(_claim("5b5b8b9b", "5b", _M3))
        self.assertEqual(act, {"action": "peng", "tile": "5b"})
        self.assertIn(ids2codes([parse([d])[0]])[0], ("8b", "9b"))

    def test_v3_refuses_where_v5_accepts(self):
        """同一手 v3 的 claim_reform 返回 None（听口变窄被 _accept_open 拦掉）。"""
        ctx = _claim("5b5b7b7b", "5b", _M3)
        self.assertEqual(claim_reform(ctx), (None, None))
        self.assertIsNotNone(reform_to_tanki(ctx)[0])

    def test_chi_to_tanki(self):
        """上家打 8b，用 6b7b 吃成面子 → 弃 5b 单骑。"""
        act, d = reform_to_tanki(_claim("5b5b6b7b", "8b", _M3))
        self.assertEqual(act["action"], "chi")
        self.assertEqual(act["consumes"], ["6b", "7b"])
        self.assertEqual(ids2codes([parse([d])[0]]), ["5b"])

    def test_m2_head_pair_plus_taatsu(self):
        """M=2：面子 + 雀头 + 搭子 → 碰雀头转单骑。"""
        act, d = reform_to_tanki(_claim("1b2b3b5b5b6b7b", "5b", _M2))
        self.assertEqual(act, {"action": "peng", "tile": "5b"})
        self.assertIsNotNone(d)

    def test_refuses_when_wall_too_shallow(self):
        """活墙 31 < 门限 32 → 不做。"""
        self.assertEqual(reform_to_tanki(_claim("5b5b7b7b", "5b", _M3,
                                                wall=_WALL_31[1], tail=_WALL_31[0])),
                         (None, None))

    def test_refuses_when_already_baotou(self):
        """已在爆头听 → 不拆（飘的例外由 drift_claim 负责）。"""
        self.assertEqual(reform_to_tanki(_claim("5b5b白白", "5b", _M3)), (None, None))

    def test_refuses_in_catch_play(self):
        self.assertEqual(reform_to_tanki(_claim("5b5b7b7b", "5b", _M3, catch=True)),
                         (None, None))

    def test_refuses_when_not_tenpai(self):
        """雀头 + 两张真孤张（1 向听）→ 不做转化（§3 只在听牌态）。"""
        self.assertEqual(reform_to_tanki(_claim("5b5b1t4t", "5b", _M3)), (None, None))

    def test_44b_34568t_peng_to_wider_tanki(self):
        """用户 2026-09-15 手①：`44b 34568t`（M=2，听 7t/白）→ **碰 4b 弃 8t**。

        吃/碰后的 `3456t` 听 `3t/6t`（+白）比原听更宽；再摸到白拆 `3t` 即 `456t + 白`
        = 摸任意即胡（爆头）。旧实现里这一手被 `_single_wait` 的「听口恰一种」误杀。
        """
        from hzbot.engine.eval_hand import win_any_draw

        ctx = _claim("4b4b3t4t5t6t8t", "4b", _M2)
        act, d = reform_to_tanki(ctx)
        self.assertEqual(act, {"action": "peng", "tile": "4b"})
        self.assertEqual(d, "8t")
        # 碰成 + 弃 8t 之后 `3456t`，摸白再拆 3t → 爆头
        m3 = _M2 + [{"kind": "peng", "tiles": ["4b"] * 3}]
        self.assertTrue(win_any_draw(L("4t5t6t白"), m3))

    def test_44b_34567t_peng(self):
        """用户 2026-09-15 手②：`44b 34567t`（M=2，听 2t/5t/8t/白）→ 也碰 4b 转单骑。

        （v3 在这手不碰 —— 它每个弃法都比原听窄；v5 的 §3 刻意不要求变宽。）
        """
        ctx = _claim("4b4b3t4t5t6t7t", "4b", _M2)
        act, d = reform_to_tanki(ctx)
        self.assertEqual(act, {"action": "peng", "tile": "4b"})
        self.assertIsNotNone(d)
        self.assertEqual(_v5_tanki().decide_claim(ctx), act)

    def test_tanki_wait_helper(self):
        """`_tanki_wait` 只收**真单骑**（去掉一张后剩下恰好全是完整面子）。"""
        from hzbot.strategy.claim import _tanki_wait

        # 真单骑：`3456t`（34t+56t 两个两面）听 3t/6t —— **不是**"听口恰一种"，
        # 但确实是单骑形（丢一张剩下的正是 面子 + 单张）。用户 2026-09-15 的手就靠这条。
        self.assertIsNotNone(_tanki_wait(L("3t4t5t6t"), _M3))
        # 嵌张：`2b2b3b3b3b5b7b` 听 6b（5b_7b）—— 听口只有一种，却**不是**单骑 → 必须拦
        self.assertIsNone(_tanki_wait(L("2b2b3b3b3b5b7b"), _M2))
        # 平级：两张孤张
        self.assertIsNone(_tanki_wait(L("1b4b7b9b"), _M3))

    def test_discard_must_leave_a_true_tanki(self):
        """真服回归（`a_2d04715ac66b` b7 桌第 3 局）：上家打 `7t`，手是

            `chi:4w5w6w` + `3b3b3b` + `2b2b`(将) + `5b6b7b`(面子) + `5t6t`(听 4t/7t/白)

        旧实现的坏处是「吃 5t6t+7t → 弃 `6b`」—— 那是**嵌张 `6b`**（5b_7b），
        把两面听打成一种死听。`_tanki_wait` 只收真单骑，嵌张自然被拦。
        现在改弃 `2b` —— 那一手听 `1b/2b/4b/白`（存量 15）**比原听（12）更宽**。
        """
        from hzbot.strategy.claim import _tanki_wait

        ctx = _claim("2b2b3b3b3b5b6b7b5t6t", "7t", _M1)
        act, d = reform_to_tanki(ctx)
        self.assertEqual(act["action"], "chi")
        self.assertEqual(d, "2b", "应改弃 2b（真单骑且更宽），不是弃 6b 那个嵌张")
        m2 = _M1 + [{"kind": "chi", "tiles": ["5t", "6t", "7t"]}]
        self.assertIsNone(_tanki_wait(L("2b2b3b3b3b5b7b"), m2), "嵌张 6b 仍在黑名单")

    def test_end_to_end_forced_discard(self):
        """副露**真的成了**：decide_claim 后 decide(board) 必须打出算好的那张。

        碰成之后暗牌只剩 `7b7b`（14-3×4），副露 4 摊 —— 桩必须按这个状态建，
        否则 `_forced_is_sane` 会判它过期（这正是它的职责）。
        """
        p = _v5_tanki()
        act = p.decide_claim(_claim("5b5b7b7b", "5b", _M3))
        self.assertEqual(act["action"], "peng")
        d = p._forced_discard
        self.assertEqual(d, "7b")
        m4 = _M3 + [{"kind": "peng", "tiles": ["5b"] * 3}]
        got = p.decide(_Board(C("7b7b"), melds=m4))
        self.assertEqual(got, {"action": "discard", "tile": d})
        self.assertIsNone(p._forced_discard)


# ---------------------------------------------------------------- §3 弃牌侧（真单骑优先）

class V5TankiDiscardTest(unittest.TestCase):
    """§3 弃牌侧：闲家听牌态「真单骑优先」，为后手「摸白 → 爆头」保住 4面子+白。

    判据 = ``ratio × 单骑非白存量 >= 最优非白存量``（用户 2026-09-16 口径），
    口径与取舍见 docs/STRATEGY §9.3。
    """

    # 用户 2026-09-16 原例：雀头 5t5t 自摸到第 3 张成刻子
    _CASE = "1w2w3w4w5w6w7b8b9b5t5t5t2t3t"
    _CASE_TANKI = "1w2w3w4w5w6w7b8b9b5t5t5t3t"   # 弃 2t 之后的 13 张单骑形

    def _pick(self, hand, *, is_dealer=False, pub=None, v5=None):
        p = v5 if v5 is not None else _v5_tanki()
        t = _pick_discard_v5(L(hand), [], list(pub if pub is not None else _Z),
                             v5=p, is_dealer=is_dealer)
        return ids2codes([t])[0]

    def _v3(self, hand):
        return ids2codes([_pick_discard_v3(L(hand), [], list(_Z))])[0]

    def test_non_dealer_prefers_tanki(self):
        """闲家弃 2t → 保留 5t5t5t 成面子、走 4面子+3t 真单骑；v3 弃 5t 走两面。"""
        self.assertEqual(self._pick(self._CASE), "2t")
        self.assertEqual(self._v3(self._CASE), "5t")

    def test_dealer_exempt(self):
        """庄家豁免（庄胡 ×8 求稳）→ 与 v3 同选，不追单骑。"""
        self.assertEqual(self._pick(self._CASE, is_dealer=True), "5t")

    def test_tanki_is_off_by_default(self):
        """2026-09-17 口径：§3 转单骑默认关（真服牌谱显示它在宽听上开刀）。"""
        self.assertFalse(SmartV5Policy().tanki_reform_enabled)
        self.assertEqual(
            ids2codes([_pick_discard_v5(L(self._CASE), [], list(_Z))])[0], "5t")

    def test_switch_off_falls_back_to_v3(self):
        p = SmartV5Policy()
        p.tanki_reform_enabled = False
        self.assertEqual(self._pick(self._CASE, v5=p), self._v3(self._CASE))

    def test_white_dead_falls_back(self):
        """白绝张 → 爆头路径不存在 → 回退 v3。"""
        pub = list(_Z)
        pub[BAI] = 4
        self.assertEqual(self._pick(self._CASE, pub=pub), "5t")

    def test_non_tenpai_falls_back(self):
        """非听牌手（向听 1）→ 回退 v3。"""
        hand = "1w2w3w5w6w7b8b9b5t5t5t2t3t东"   # 缺一张，1 向听
        self.assertEqual(self._pick(hand), self._v3(hand))

    def test_claim_side_dealer_exempt(self):
        """§3 副露侧同样豁免庄家：同一手牌闲家碰、庄家不碰。"""
        tile = "5b"
        for want_dealer, label in ((False, "闲家应转单骑"), (True, "庄家应豁免")):
            ctx = _claim("5b5b7b7b", tile, _M3, is_dealer=want_dealer)
            act = _v5_tanki().decide_claim(ctx)
            if want_dealer:
                self.assertIsNone(act, label)
            else:
                self.assertEqual(act, {"action": "peng", "tile": tile}, label)

    def test_board_plumbing_carries_dealer(self):
        """`decide(board)` → `_discard_kwargs(board)` 必须真把庄位传进弃牌函数。

        这是本次改动最易漏的一环：`_board_is_dealer` 取不到值就回落 False（不豁免），
        所以「线上庄家漏豁免」不会报错、只会静默少豁免。此处走完整 `decide` 路径钉住。
        """
        p = _v5_tanki()
        hand = C(self._CASE)
        # 闲家（seat=0, dealer=1）→ 追单骑
        got = p.decide(_Board(hand, seat=0, dealer=1))
        self.assertEqual(got, {"action": "discard", "tile": "2t"})
        # 庄家（seat=0, dealer=0）→ 豁免，回退 v3
        got = p.decide(_Board(hand, seat=0, dealer=0))
        self.assertEqual(got, {"action": "discard", "tile": "5t"})

    def test_board_without_seat_falls_back_unexempted(self):
        """板子没有 `seat`/`dealer`（老桩/离线直调）→ 视为非庄，不豁免。"""
        class _NoSeat:
            my_hand = C(V5TankiDiscardTest._CASE)
            my_melds = ()
            catch_play = False
            drawn_tile = None

            def is_my_turn(self):
                return True

            def visible_counts(self):
                return list(_Z)

        got = _v5_tanki().decide(_NoSeat())
        self.assertEqual(got, {"action": "discard", "tile": "2t"})

    def test_wait_nonwhite_excludes_white(self):
        """`_wait_nonwhite` 必须排除白 —— 判据口径的根。

        含白口径下同一形是 11 vs 12，`2×11>=12` 成立 → 会把「两面满 8 张」也判成
        该换单骑，与用户「两面 8 张 / 单骑 3 张 → 不换」的口径相反（见 §9.3）。
        """
        after = L(self._CASE_TANKI)
        self.assertEqual(_wait_nonwhite(after, [], _Z), 7)    # 3t×3 + 4t×4
        self.assertEqual(_wait_quality(after, [], _Z), 11)    # 再加 白×4

    @staticmethod
    def _best_nonwhite(ids):
        """与 `_pick_discard_v3` 同口径的最优候选非白存量（只取 0 向听候选）。"""
        best, keep = 1 << 30, []
        for t in sorted(set(ids)):
            if t == BAI:
                continue
            after = list(ids)
            after.remove(t)
            if len(after) != 13:
                continue
            s = shanten(after, []).best
            if s < best:
                best, keep = s, [after]
            elif s == best:
                keep.append(after)
        return max((_wait_nonwhite(a, [], _Z) for a in keep), default=0)

    def test_followup_never_breaks_tenpai_and_respects_formula(self):
        """后继摸牌：规则要么不触发（回退 v3），要么触发时必须过判据公式。

        防「换单骑后锁死 / 为单骑牺牲过多」这类回归（用户 2026-09-16 追问：
        后续会不会更新成更宽的听口）。同时钉住「规则不是空转」——至少触发一次。
        """
        p = _v5_tanki()
        fired = 0
        for code in ids2codes(range(34)):
            if code == BAI:
                continue
            ids = L(self._CASE_TANKI + code)
            got = _pick_discard_v5(ids, [], list(_Z), v5=p, is_dealer=False)
            after = list(ids)
            after.remove(got)
            self.assertEqual(shanten(after, []).best, 0,
                             f"摸 {code} 后规则破坏了听牌")
            if got == _pick_discard_v3(ids, [], _Z):
                continue
            fired += 1
            self.assertIsNotNone(_tanki_wait(after, []),
                                 f"摸 {code}：非真单骑候选却改选")
            self.assertGreaterEqual(2 * _wait_nonwhite(after, [], _Z),
                                    self._best_nonwhite(ids),
                                    f"摸 {code}：触发但不满足判据公式")
        self.assertGreater(fired, 0, "规则一次都没触发 —— 该测试失去意义")

    def test_ratio_is_env_tunable(self):
        """`HZ_V5_TANKI_RATIO` 类级读入 `_tanki_ratio`（消融/调参用）。"""
        import importlib
        import os

        import hzbot.strategy.smart as sm
        old = os.environ.get("HZ_V5_TANKI_RATIO")
        os.environ["HZ_V5_TANKI_RATIO"] = "3"
        try:
            importlib.reload(sm)
            self.assertEqual(sm.SmartV5Policy()._tanki_ratio, 3)
        finally:
            if old is None:
                os.environ.pop("HZ_V5_TANKI_RATIO", None)
            else:
                os.environ["HZ_V5_TANKI_RATIO"] = old
            importlib.reload(sm)


# ---------------------------------------------------------------- §4 k1 分档门

class V5K1GateTest(unittest.TestCase):
    """§4：k1 的「白数 × 墙深 × 庄闲」门。"""

    def test_total_live_wall_constants(self):
        self.assertEqual(TOTAL_LIVE_WALL, 64)
        self.assertEqual(K1_LIVE_HALF, 32)
        self.assertEqual(K1_LIVE_THIRD, 43)

    def test_k1_allowed_table(self):
        cases = [
            # (白, 活墙, 庄, 期望)
            (3, 32, False, True), (3, 31, False, False),
            (3, 32, True, True), (3, 31, True, False),
            (4, 32, True, True),
            (2, 43, False, True), (2, 42, False, False),
            (1, 43, False, True), (1, 43, True, False),
            (2, 43, True, False), (2, 64, True, False),
            (0, 64, False, False), (0, 64, True, False),
        ]
        for nw, live, dealer, want in cases:
            self.assertEqual(k1_allowed(nw, live, dealer), want,
                             f"白={nw} 活墙={live} 庄={dealer}")

    # 仅 k1（无 k0）的平胡听手，2 白（沿用 test_badcases 的 _K1 fixture）
    _K1 = "1w1w1w4b5b6b8b9b3t3t7t8t白白"

    @staticmethod
    def _v5_k1():
        """k1 自 2026-09-16 起**默认关** → 测 k1 行为必须显式打开。

        ⚠️ 别再退回裸 `SmartV5Policy()`：默认关之后，所有「期望弃胡」的断言会因
        k1 静默不触发而**假通过**（本文件头部第 16 行记过同类坑）。
        """
        p = SmartV5Policy()
        p.k1_enabled = True
        return p

    def test_k1_is_off_by_default(self):
        """**2026-10-03 口径反转**：`k1_enabled`（HZ_V5_K1）这一档开关**不再管 k1** ——
        k1 的白数/墙深/进张分档统一由 `ev.hu_decision` 负责
        （用户拍板：1白一律胡 / 2白早旬+进张双门 / 3白以上追飘财链路）。
        属性仍在（供旧代码/文档引用），但 `decide_hu` 不再读它。
        """
        self.assertFalse(SmartV5Policy().k1_enabled)
        # 2 白 + 活墙 64 + 进张 12 → 过双门 → 追（与 k1_enabled=False 无关）
        self.assertEqual(SmartV5Policy().decide_hu(_hu(self._K1))["action"], "pass")

    def test_v5_does_k1_for_non_dealer(self):
        """闲家 2 白 + 活墙 64 + 进张 12 → 弃胡追；**v3 现在同口径**（也追）。"""
        r = self._v5_k1().decide_hu(_hu(self._K1))
        self.assertEqual(r["action"], "pass")
        self.assertEqual(SmartV3Policy().decide_hu(_hu(self._K1))["action"], "pass")

    def test_dealer_no_longer_exempt_from_k1(self):
        """**2026-10-03**：庄家的 k1 豁免取消 —— 2 白 + 早旬 + 进张够，庄家也追。"""
        self.assertEqual(self._v5_k1().decide_hu(_hu(self._K1, is_dealer=True))["action"],
                         "pass")

    def test_v5_respects_wall_gate_for_two_white(self):
        """闲家 2 白但活墙 42 <43 → 直接胡。"""
        self.assertEqual(self._v5_k1().decide_hu(
            _hu(self._K1, wall=62, tail=20)), "hu")     # 活墙 42

    def test_v3_unchanged_by_default(self):
        """v3 不再「默认恒胡」：2 白 + 活墙 64 + 进张 12 → 追（与 v5/v6/v8 同口径）。"""
        for dealer in (False, True):
            r = SmartV3Policy().decide_hu(_hu(self._K1, is_dealer=dealer))
            self.assertEqual(r["action"], "pass", f"dealer={dealer}")

    def test_k1_min_white_default_keeps_v3_semantics(self):
        """`chase_baotou` 的白数下限默认 2 → 旧调用逐字节不变。"""
        ids = L(self._K1)
        self.assertIsNone(chase_baotou(ids, [], pending_baotou=False,
                                       wall_remaining=64, tail=20, allow_k1=False))
        self.assertIsNotNone(chase_baotou(ids, [], pending_baotou=False,
                                          wall_remaining=64, tail=20, allow_k1=True))

    # ---- §4 附加门：对手副露（用户 2026-09-14）----

    def _hu_opp(self, opp, wall=64):
        return HuCtx(conc14=tuple(L(self._K1)), melds=(), pending_baotou=False,
                     visible=(0,) * 34, wall_remaining=wall + 20, tail=20,
                     opp_melds=tuple(opp))

    def test_max_opp_melds_defaults_to_zero(self):
        self.assertEqual(HuCtx(conc14=(), melds=()).max_opp_melds, 0)
        self.assertEqual(self._hu_opp((1, 2, 3)).max_opp_melds, 3)

    def test_k1_blocked_when_an_opponent_has_over_two_melds(self):
        """对手有人 3 副露及以上 → 自摸直接胡；最多 2 副露 → 照常追。"""
        for opp, want_chase in [((0, 0, 0), True), ((2, 1, 0), True), ((2, 2, 2), True),
                                ((3, 0, 0), False), ((2, 2, 3), False), ((0, 0, 4), False)]:
            got = self._v5_k1().decide_hu(self._hu_opp(opp))
            if want_chase:
                self.assertEqual(got["action"], "pass", f"opp={opp}")
            else:
                self.assertEqual(got, "hu", f"opp={opp}")

    def test_opp_gate_overrides_wall_depth(self):
        """**不管还剩多少牌墙**：活墙 84（局初满墙）但对手 3 副露 → 也必须直接胡。"""
        self.assertEqual(self._v5_k1().decide_hu(self._hu_opp((3, 0, 0), wall=84)), "hu")
        self.assertEqual(self._v5_k1().decide_hu(self._hu_opp((2, 2, 2), wall=84))["action"],
                         "pass")

    def test_opp_gate_does_not_touch_v3(self):
        """v3 不带「对手副露」这道 v5 风控 → 2 白 + 早旬 + 进张够照常追。"""
        self.assertEqual(SmartV3Policy().decide_hu(self._hu_opp((4, 4, 4)))["action"],
                         "pass")

    def test_opp_gate_env_escape(self):
        """`HZ_V5_K1_OPP=0` 关掉这道附加门（消融用）。

        k1 本身自 2026-09-16 默认关，这里要一并 `HZ_V5_K1=1` 才谈得上「门是否生效」。
        """
        import importlib

        import hzbot.strategy.smart as sm
        old = {k: os.environ.get(k) for k in ("HZ_V5_K1_OPP", "HZ_V5_K1")}
        os.environ.update({"HZ_V5_K1_OPP": "0", "HZ_V5_K1": "1"})
        try:
            importlib.reload(sm)
            p = sm.SmartV5Policy()
            self.assertTrue(p.k1_enabled)
            self.assertFalse(p.k1_opp_gate)
            self.assertEqual(p.decide_hu(self._hu_opp((4, 4, 4)))["action"], "pass")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            importlib.reload(sm)


class K1OppMeldWiringTest(unittest.TestCase):
    """引擎接线：`HuCtx.opp_melds` 必须真被填上（sim 与 net 两条路各一测）。"""

    def test_sim_hu_ctx_carries_opp_melds(self):
        import random as _r

        from hzbot.sim import game as G
        from hzbot.sim.wall import TAIL_TILES
        from hzbot.strategy.base import TsumogiriPolicy

        g = G._Game(_r.Random(1), [TsumogiriPolicy() for _ in range(4)], 0, 1, TAIL_TILES)
        g.seats[1].melds = [{"kind": "peng", "tiles": ["1w"] * 3}]
        g.seats[2].melds = [{"kind": "chi", "tiles": ["1b", "2b", "3b"]},
                            {"kind": "chi", "tiles": ["4b", "5b", "6b"]}]
        ctx = g._hu_ctx(0)
        self.assertEqual(tuple(ctx.opp_melds), (1, 2, 0), "本座自己那副不该算进去")
        self.assertEqual(ctx.max_opp_melds, 2)

    def test_net_count_meld_skips_bu(self):
        """net 侧计数：补杠是把已有的碰升格 → **不另计一副**。"""
        from hzbot.net.game_loop import GamePlayer

        class _Stub:
            _meld_cnt = [0, 0, 0, 0]

        s = _Stub()
        for ev in ({"type": "peng", "seat": 1},
                   {"type": "chi", "seat": 2},
                   {"type": "gang", "seat": 3, "data": {"kind": "an"}},
                   {"type": "gang", "seat": 1, "data": {"kind": "bu"}},   # 补杠：不计
                   {"type": "gang", "seat": 2, "data": {"kind": "ming"}},
                   {"type": "peng", "seat": -1}):                        # 未就座：忽略
            GamePlayer._count_meld(s, ev)
        # seat1: peng 记 1、补杠跳过 → 1；seat2: chi + 明杠 → 2；seat3: 暗杠 → 1
        self.assertEqual(s._meld_cnt, [0, 1, 2, 1])


# ---------------------------------------------------------------- §5 飘财副露

class V5DriftClaimTest(unittest.TestCase):
    """§5：爆头听 + 副露后切白仍任意即胡 + 有摸牌机会 → 允许吃/碰记飘。"""

    # 实测缺口：M=2，conc=1b2b3b5b6b白白 打 4b；三种吃法里**只有** (5b,6b) 能飘，
    # v3 的 claim_reform 在第一种吃法 (2b,3b) 上就 return 了。
    _GAP_CONC = "1b2b3b5b6b白白"

    def test_gap_case_now_covered_by_both(self):
        """实测缺口：M=2，conc=1b2b3b5b6b白白 打 4b —— 三种吃法里**只有** (5b,6b) 能飘。

        2026-09-14 前 v3 的 `claim_reform` 在第一种吃法 (2b,3b) 上就 `return None` 了
        （循环内早退，实测漏 3/73 例）；修掉后 v3 与 v5 都能找出来、结果一致。
        选中第 3 种吃法这件事本身，就证明了「不早退」。
        """
        ctx = _claim(self._GAP_CONC, "4b", _M2)
        want = ({"action": "chi", "tile": "4b", "consumes": ["5b", "6b"]}, "白")
        self.assertEqual(claim_reform(ctx), want)
        self.assertEqual(drift_claim(ctx), want)

    def test_no_chance_to_draw_kills_the_drift_path(self):
        """前提：**还有摸牌机会**（活墙 >=4）。摸不到牌时飘也是白搭。"""
        ctx = _claim(self._GAP_CONC, "4b", _M2, wall=23, tail=20)   # 活墙 3
        self.assertEqual(claim_reform(ctx), (None, None))
        self.assertEqual(drift_claim(ctx), (None, None))

    def test_refuses_without_draw_chance(self):
        """活墙 3 <4 → 副露后摸不到牌，飘是白搭。"""
        self.assertEqual(drift_claim(_claim(self._GAP_CONC, "4b", _M2,
                                            wall=23, tail=20)), (None, None))

    def test_refuses_in_catch_play(self):
        self.assertEqual(drift_claim(_claim(self._GAP_CONC, "4b", _M2, catch=True)),
                         (None, None))

    def test_refuses_when_not_baotou(self):
        """非爆头听 → 不走这条（交回 value_claim/claim_reform）。"""
        self.assertEqual(drift_claim(_claim("1b2b3b5b6b5t5t白白", "4b", _M2)),
                         (None, None))

    def test_peng_branch(self):
        """碰分支：爆头听 + 碰掉一对后切白仍任意即胡 → 碰并切白。"""
        ctx = _claim("1w1w白白", "1w", _M3)
        act, d = drift_claim(ctx)
        self.assertEqual(act, {"action": "peng", "tile": "1w"})
        self.assertEqual(d, "白")

    def test_v5_decide_claim_orders_drift_first(self):
        """v5 的 decide_claim 能把飘的副露交出去（并记下要切的「白」）。"""
        ctx = _claim(self._GAP_CONC, "4b", _M2)
        p = SmartV5Policy()
        act = p.decide_claim(ctx)
        self.assertEqual(act["action"], "chi")
        self.assertEqual(p._forced_discard, "白")

    def test_v5_chip_gate_still_applies(self):
        """HZ_NO_CHI=1 必须仍然管得住 v5 自建的 chi 返回。"""
        p = SmartV5Policy()
        p.enable_chi = False
        self.assertIsNone(p.decide_claim(_claim(self._GAP_CONC, "4b", _M2)))


# ---------------------------------------------------------------- §1 不许挡爆头升级

class SevenLockVsBaotouUpgradeTest(unittest.TestCase):
    """§1 七对保护**不许挡住「副露一口直接进爆头听」**（用户 2026-09-15 口径）。

    反例：`1w1w 444t 78899t 中 白白` —— 4 对 + 2 白 ⇒ `seven_lock` 为真，
    但别家打 `7t` 时「吃 `7t`（付 `8t9t`）再弃 `中`」就是**摸任意即胡**。
    旧写法被 §1 的硬 `return None` 吃掉（v3 的 `claim_reform` ② 本来会做这一手）。

    **爆头比七对更大** —— 保护闸门只该拦"平级/降级"的副露，不该拦升级。
    """

    _H = "1w1w4t4t4t7t8t8t9t9t中白白"
    _M_CHI = [{"kind": "chi", "tiles": ["7t", "8t", "9t"]}]

    def test_meld_reaches_baotou_helper(self):
        from hzbot.strategy.claim import any_meld_reaches_baotou

        self.assertTrue(any_meld_reaches_baotou(_claim(self._H, "7t")))
        # 不爆头的七对态 → False
        self.assertFalse(any_meld_reaches_baotou(_claim("2b2b7b7b1t1t4t6t6t6t9t中中", "2b")))

    def test_v5_now_takes_the_baotou_upgrade(self):
        """你报的那手：v5 必须吃 `7t` 并切 `中`（与 v3 一致），且切完确实爆头。"""
        ctx = _claim(self._H, "7t")
        p = SmartV5Policy()
        act = p.decide_claim(ctx)
        self.assertEqual(act, {"action": "chi", "tile": "7t", "consumes": ["8t", "9t"]})
        self.assertEqual(p._forced_discard, "中")
        self.assertEqual(SmartV3Policy().decide_claim(ctx), act, "v5 应与 v3 同选")

        # 吃成 + 弃中之后确实是「摸任意即胡」
        from hzbot.engine.eval_hand import win_any_draw

        after = L(self._H)
        for c in ("8t", "9t"):
            after.remove(parse([c])[0])
        after.remove(parse(["中"])[0])
        self.assertTrue(win_any_draw(after, self._M_CHI))

    def test_seven_lock_still_blocks_non_upgrade_melds(self):
        """不爆头的七对态照旧不副露（§1 没被打死）。"""
        for hand, tile, melds in [("2b2b7b7b1t1t4t6t6t6t9t中中", "2b", ()),
                                  ("5b5b7b7b1w1w3w3w9w9w2t2t4t", "6b", ())]:
            self.assertTrue(seven_lock(L(hand)), hand)
            self.assertIsNone(SmartV5Policy().decide_claim(_claim(hand, tile, melds)),
                              f"{hand}/{tile}")

    def test_reaches_baotou_false_in_catch_play(self):
        from hzbot.strategy.claim import any_meld_reaches_baotou

        self.assertFalse(any_meld_reaches_baotou(_claim(self._H, "7t", catch=True)))


# ---------------------------------------------------------------- 复合形不许开刀

class CompoundShapeClaimTest(unittest.TestCase):
    """§3 只许碰**独立成块**的对子（双碰 / 雀头），不许碰复合形里的对子；
    且副露换听**不得把听口变窄**。

    真服回归（用户 2026-09-14 报）：`chi:678w + 别的面子 + 88w 6778b 白`（M=2），
    原听 **7 种**（`8w/5b6b7b8b9b/白`）。别家打 `7b` 时旧实现碰（或改走吃）`6778b`
    的一块、再弃 `8w`，听口只剩 `7b/8w` 两种且都快绝。
    **正解是过** —— 等 `8w` 碰掉直接爆头（碰 8w → 弃 7b → `678b + 白` = 摸任意即胡）。
    """

    _CONC = "8w8w6b7b7b8b白"
    _M2 = [{"kind": "chi", "tiles": ["6w", "7w", "8w"]},
           {"kind": "chi", "tiles": ["1b", "2b", "3b"]}]

    def test_standalone_pair_helper(self):
        from hzbot.strategy.claim import _standalone_pair

        T = lambda s: parse([s])[0]                       # noqa: E731
        self.assertFalse(_standalone_pair(L(self._CONC), T("7b")),
                         "6778b 里的 7b7b 被读成 67b+78b 两个两面，不是独立对子")
        self.assertTrue(_standalone_pair(L(self._CONC), T("8w")), "88w 是独立雀头")
        self.assertTrue(_standalone_pair(L("5b5b7b7b"), T("5b")))     # 双碰听
        self.assertTrue(_standalone_pair(L("5b5b7b7b"), T("7b")))
        self.assertTrue(_standalone_pair(L("5b5b6b7b"), T("5b")))     # 雀头 + 两面
        self.assertTrue(_standalone_pair(L("5b5b8b9b"), T("5b")))     # 雀头 + 边搭

    def test_passes_on_the_compound_pair(self):
        """打 7b（上家与否）→ **过**。旧实现会碰/吃 `6778b` 再弃 8w。"""
        for up in (True, False):
            ctx = _claim(self._CONC, "7b", self._M2, up=up)
            self.assertEqual(reform_to_tanki(ctx), (None, None), f"up={up}")
            self.assertEqual(claim_reform(ctx), (None, None), f"up={up}")
            self.assertIsNone(SmartV3Policy().decide_claim(ctx), f"up={up}")
            self.assertIsNone(SmartV5Policy().decide_claim(ctx), f"up={up}")

    def test_still_pengs_the_head_pair_into_baotou(self):
        """打 8w → 碰 8w 弃 7b —— 这就是用户说的「正常碰8w去爆头」。"""
        ctx = _claim(self._CONC, "8w", self._M2)
        act, d = claim_reform(ctx)
        self.assertEqual(act, {"action": "peng", "tile": "8w"})
        self.assertEqual(d, "7b")
        self.assertEqual(SmartV5Policy().decide_claim(ctx), {"action": "peng", "tile": "8w"})

    def test_retune_never_narrows_the_wait(self):
        """`_retune_ok`：副露换听只收「持平/变宽」，变窄一律拦。"""
        from hzbot.strategy.claim import _retune_ok

        ids = L(self._CONC)
        vis = tuple(_Z)
        peng = {"kind": "peng", "tiles": ["7b"] * 3}
        rem = list(ids)
        for _ in range(2):
            rem.remove(parse(["7b"])[0])
        # 弃 8w 后听口只剩 7b/8w（窄）→ 拦
        self.assertFalse(_retune_ok(ids, self._M2, rem, parse(["8w"])[0], vis, 3, peng))


# ---------------------------------------------------------------- 预置弃张残留防护

class StaleForcedDiscardTest(unittest.TestCase):
    """`_forced_discard` 的**消费时向听校验**（挂在 `SmartV3Policy`，v5 同样受益）。

    真服回归：net 侧 chi 是**延后**提交的（`_want_chi` + 吃窗定时器，窗口关 / 被别人碰走
    即放弃，见 `game_loop._try_claim`），而 `_forced_discard` 在 `decide_claim` **返回时**
    就已写进实例 → 下一回合 `decide` 会盲打这张。实测 `a_2d04715ac66b` b7 桌第 3 局：
    为「吃 7t 之后」预置的 `6b` 被用在**没吃成**的那手牌上，拆了 `567b` 面子还退了听。
    """

    # 上面那手的 14-3M（吃成与否都灌同一个 board，只有 hand 不同）
    _STALE_HAND = "4w2b2b3b3b3b5b6b7b5t6t"      # 没吃成（11 张 + 1 副露）
    _M1 = [{"kind": "chi", "tiles": ["4w", "5w", "6w"]}]

    def _decide(self, policy, hand, melds):
        return policy.decide(_Board(C(hand), melds=melds))

    def test_stale_preset_is_rejected_when_it_worsens_shanten(self):
        """残留的 6b 切了会退向听 → 必须丢弃预置值、走正常弃牌。"""
        p = SmartV5Policy()
        p._forced_discard = "6b"
        got = self._decide(p, self._STALE_HAND, self._M1)
        self.assertNotEqual(got, {"action": "discard", "tile": "6b"})
        self.assertEqual(got, {"action": "discard", "tile": "4w"})
        # v3 同样受保护
        p3 = SmartV3Policy()
        p3._forced_discard = "6b"
        self.assertEqual(self._decide(p3, self._STALE_HAND, self._M1),
                         {"action": "discard", "tile": "4w"})

    def test_preset_is_honored_when_still_optimal(self):
        """副露真成了的场合：预置值仍是 0 向听 → 照旧生效（机制没被打死）。"""
        p = SmartV5Policy()
        p._forced_discard = "7b"
        got = self._decide(p, "7b7b", [])          # 碰 5b 之后：暗牌 7b7b（2 张）
        self.assertEqual(got, {"action": "discard", "tile": "7b"})
        self.assertIsNone(p._forced_discard)       # 消费后清空

    def test_preset_cleared_even_when_rejected(self):
        p = SmartV5Policy()
        p._forced_discard = "6b"
        self._decide(p, self._STALE_HAND, self._M1)
        self.assertIsNone(p._forced_discard)


# ---------------------------------------------------------------- 回退网

class V5FallbackTest(unittest.TestCase):
    """关掉全部 v5 开关后必须与 v3 **逐字节**一致 —— 最重要的回归网。"""

    # 覆盖：普通多搭手 / 七对态 / 带白 / 听牌态 / 刻子手
    _HANDS = [
        "1w2w3w4w5w6w7w8w9w1b2b3b5t",
        "1w1w3w3w5w5w7w7w9w9w2t2t5t",
        "5w5w5w1w1w3w3w7w7w9w9w2t2t5t",
        "3w6w8w9w4b5b7b9b1t1t8t9t南南",
        "1w1w2b2b3t3t中中发发5w9w1t北",
        "334456699b567t南南8w",
        "1w1w1w4b5b6b8b9b3t3t7t8t白白",
    ]

    def _v5(self):
        p = SmartV5Policy()
        p.seven_lock_enabled = False
        p.seven_discard_enabled = False
        p.tanki_reform_enabled = False
        p.drift_claim_enabled = False
        p.k1_enabled = False
        return p

    def test_discard_equals_v3_when_disabled(self):
        p = self._v5()
        for s in self._HANDS:
            ids = L(s)
            pub = list(_Z)
            self.assertEqual(
                _pick_discard_v5(ids, [], pub, v5=p),
                _pick_discard_v3(ids, [], pub), f"关开关后应等价 v3: {s}")

    def test_discard_equals_v3_without_policy(self):
        for s in self._HANDS:
            ids = L(s)
            pub = list(_Z)
            self.assertEqual(_pick_discard_v5(ids, [], pub, v5=None),
                             _pick_discard_v3(ids, [], pub), s)

    def test_claim_equals_v3_when_disabled(self):
        p = self._v5()
        v3 = SmartV3Policy()
        for hand, tile, melds in [("5b5b7b7b", "5b", _M3),
                                  ("5b5b6b7b", "8b", _M3),
                                  ("1b2b3b5b6b白白", "4b", _M2),
                                  ("5b5b5b7b7b1w1w3w3w9w9w东东", "5b", ())]:
            ctx = _claim(hand, tile, melds)
            self.assertEqual(p.decide_claim(ctx), v3.decide_claim(ctx),
                             f"关开关后副露应等价 v3: {hand}/{tile}")

    def test_no_global_random_consumed(self):
        """§2 的平手随机**不许**碰全局 random 流（否则 bench 同 seed 结果会漂）。"""
        hand = "1w1w3w3w7w7w9w9w2t2t4t4t5w5t"
        random.seed(12345)
        expect = random.random()
        random.seed(12345)
        _pick_discard_v5(L(hand), [], list(_Z), v5=SmartV5Policy())
        self.assertEqual(random.random(), expect)

    def test_ablation_subclasses_pin_their_switches(self):
        self.assertFalse(SmartV5NoSevenLock.seven_lock_enabled)
        self.assertFalse(SmartV5NoSevenDiscard.seven_discard_enabled)
        self.assertFalse(SmartV5NoTanki.tanki_reform_enabled)
        self.assertFalse(SmartV5NoK1.k1_enabled)
        self.assertFalse(SmartV5NoDrift.drift_claim_enabled)
        for cls in (SmartV5NoSevenLock, SmartV5NoSevenDiscard, SmartV5NoTanki,
                    SmartV5NoK1, SmartV5NoDrift):
            self.assertEqual(cls.efficiency, "v5")
            self.assertEqual(cls().efficiency, "v5")

    def test_env_switches_are_class_level(self):
        """类级读 env：重建（type(p)()）后开关保持 —— 见 SmartPolicy.enable_chi 的坑。"""
        old = {k: os.environ.get(k) for k in
               ("HZ_V5_SEVEN", "HZ_V5_TANKI", "HZ_V5_K1", "HZ_V5_DRIFT")}
        try:
            os.environ.update({"HZ_V5_SEVEN": "0", "HZ_V5_TANKI": "0",
                               "HZ_V5_K1": "0", "HZ_V5_DRIFT": "0"})
            import importlib

            import hzbot.strategy.smart as sm
            importlib.reload(sm)
            p = sm.SmartV5Policy()
            self.assertFalse(p.seven_lock_enabled)
            self.assertFalse(p.tanki_reform_enabled)
            self.assertFalse(p.k1_enabled)
            self.assertFalse(p.drift_claim_enabled)
            q = type(p)()                       # 每桌重建
            self.assertFalse(q.seven_lock_enabled)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            import importlib

            import hzbot.strategy.smart as sm
            importlib.reload(sm)


if __name__ == "__main__":
    unittest.main()
