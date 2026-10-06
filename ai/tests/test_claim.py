"""P3b claim/gang 决策层单测（strategy/claim + sim 接线）。

覆盖用户口径（2026-09-10）：
- 暗刻(手 3 张)+别家打第 4 张：听牌圈(0向听)→直接明杠；未听→先碰(留 1 张浮张)；
  legacy 无条件明杠=对照
- 对子(2 张)+别家打第 3 张：远态也碰(明刻=补杠种子)；绝张不碰
- 吃：严格推进向听即吃、深浅不限；chi 保守（只上家、≤2 摊）
- 护七对不 open（碰杀七对）
- 暗杠分情况（七对/远态捏、已听杠）
- 补杠等窗口（已听→补杠博杠上花；远态捏 + 弃牌保护第 4 张）
- sim 接线：听圈杠张 resolve 为 gang_ming；Smart 整局确定性
"""
from __future__ import annotations

import random
import unittest
from dataclasses import replace

from hzbot.engine.eval_hand import win_any_draw
from hzbot.engine.tiles import parse
from hzbot.sim import game as S
from hzbot.sim.game import play_round
from hzbot.strategy.claim import (ClaimCtx, GangCtx, claim_reform, protected_tiles,
                                   value_claim, value_claim_v6, value_gang)
from hzbot.strategy.hz import HzPolicy
from hzbot.strategy.smart import SmartPolicy, SmartV3Policy, SmartV8Policy

_Z = [0] * 34
_5B = parse(["5b"])[0]


def _claim(hand, tile, melds=None, visible=None, up=True, wall=80, tail=20,
           catch=False, cc=0) -> ClaimCtx:
    return ClaimCtx(conc=tuple(hand), melds=tuple(melds or ()),
                    tile=parse([tile])[0], visible=tuple(visible or _Z),
                    wall_remaining=wall, tail=tail, catch_play=catch,
                    up_player=up, chi_count=cc)


def _gang(hand, melds, cands, catch=False, wall=80, tail=20) -> GangCtx:
    return GangCtx(conc=tuple(hand), melds=tuple(melds), visible=tuple(_Z),
                   wall_remaining=wall, tail=tail, catch_play=catch,
                   candidates=tuple(cands))


# 常见牌型 fixture（已在引擎上核对向听值）
_NEAR_3X5B = ["5b"] * 3 + ["1w", "2w", "3w", "4w", "5w", "6w",
                           "7b", "8b", "9b", "东"]       # 13，n(5b)=3，十听态
_CHI_1SHANTEN = ["4w", "5w", "1w", "2w", "3w", "7w", "8w", "9w",
                 "1b", "2b", "3b", "东", "北"]           # 13，1 向听
_SEVEN5 = ["1w", "1w", "2b", "2b", "3t", "3t", "中", "中", "发", "发",
           "9w", "1t", "北"]                             # 13，5 对（承诺七对）
_TWOCHI_MELDS = [{"kind": "chi", "tiles": ["1w", "2w", "3w"]},
                 {"kind": "chi", "tiles": ["4w", "5w", "6w"]}]

_PENG_5B = {"kind": "peng", "tiles": ["5b"] * 3}
_BU_TENPAI = ["5b"] + ["1w", "2w", "3w", "4w", "5w", "6w",
                       "1b", "2b", "3b", "东"]           # M=1 peng5b + 11 张已听
_BU_FAR = ["5b"] + ["9w", "1t", "7b", "北", "中", "发", "2t", "9b", "4t", "6w"]
_AN_SEVEN = ["1t"] * 4 + ["2w", "2w", "3b", "3b", "4t", "4t", "北", "北", "9w"]
_AN_TENPAI = ["5w"] * 4 + ["1w", "2w", "3w", "4b", "5b", "6b",
                           "1t", "2t", "3t", "东"]       # 14 menqing 已听
_AN_FAR = ["9w"] * 4 + ["1t", "7b", "北", "中", "发", "2t", "9b", "4t", "6w", "3t"]


class ClaimValueTest(unittest.TestCase):
    def test_n3_tenpai_claims_ming_gang(self):
        # n==3 且已听(单钓东)、杠后仍听 → Smart 直接明杠（=补杠口径，不再是"先碰留第 4 张"）
        act = value_claim(_claim(_NEAR_3X5B, "5b"))
        self.assertEqual(act, {"action": "gang_ming", "tile": "5b"})

    def test_kong_breaks_tenpai_then_peng(self):
        # 0 向听、明杠会拆听 → 不杠；改碰（碰后不退向听就收，用户 2026-09-12 全牌效口径）
        hand = ["4b", "5b", "6b", "5b", "5b", "1w", "2w", "3w",
                "7w", "8w", "9w", "3b", "4b"]
        self.assertEqual(value_claim(_claim(hand, "5b")),
                         {"action": "peng", "tile": "5b"})

    def test_kong_breaks_tenpai_old_limit_rejects(self):
        # HZ_CLAIM_LIMITS=1 恢复旧门控：已听(s0==0)不碰暗刻 → 过（消融对照臂）
        import os
        hand = ["4b", "5b", "6b", "5b", "5b", "1w", "2w", "3w",
                "7w", "8w", "9w", "3b", "4b"]
        old = os.environ.get("HZ_CLAIM_LIMITS")
        os.environ["HZ_CLAIM_LIMITS"] = "1"
        try:
            self.assertIsNone(value_claim(_claim(hand, "5b")))
        finally:
            if old is None:
                os.environ.pop("HZ_CLAIM_LIMITS", None)
            else:
                os.environ["HZ_CLAIM_LIMITS"] = old

    def test_nontenpai_independent_trip_claims_peng(self):
        # 未听(1 向听)、独立死刻 + 别家打第 4 张 → **先碰**(收明刻、多出那张留手当浮张)，不直接明杠
        hand = ["5b"] * 3 + ["1w", "2w", "3w", "4w", "5w", "6w", "东", "东", "北", "9t"]
        act = value_claim(_claim(hand, "5b"))
        self.assertEqual(act, {"action": "peng", "tile": "5b"})

    def test_far_independent_trip_claims_peng(self):
        # 2 向听、555b 独立死刻 → 先碰（浮张留着，不退向听即可收）
        hand = ["5b"] * 3 + ["1w", "2w", "3w", "4w", "5w", "6w", "东", "北", "中", "发"]
        act = value_claim(_claim(hand, "5b"))
        self.assertEqual(act, {"action": "peng", "tile": "5b"})

    def test_far_pair_peng_any_shanten(self):
        # 远态(≥3 向听)对子也碰——碰成明刻=补杠种子（远态不设浅态上限）
        h3 = ["2w", "2w", "4b", "5b", "6b", "7w", "8w", "9w", "东", "北", "中", "1t", "9t"]
        h4 = ["2w", "2w", "1b", "3b", "5b", "7b", "9b", "1t", "3t", "5t", "东", "北", "中"]
        for h in (h3, h4):
            act = value_claim(_claim(h, "2w"))
            self.assertEqual(act, {"action": "peng", "tile": "2w"}, h)

    def test_far_penchan_chi_taken(self):
        # 远态(3 向听)愚形(边张 12→123)也能吃：只要严格推进向听(向听-1)
        hand = ["1w", "2w", "2t", "3t", "3t", "1t", "4b", "3b", "9b", "6t", "5w", "4w", "北"]
        act = value_claim(_claim(hand, "3w", up=True))
        self.assertEqual(act["action"], "chi")
        self.assertEqual(act["consumes"], ["1w", "2w"])

    def test_far_kanchan_chi_taken(self):
        # 远态(3 向听)愚形(坎张 79→789)也能吃
        hand = ["7b", "4b", "3t", "5t", "西", "2t", "1w", "7t", "西", "4b", "北", "7w", "9w"]
        act = value_claim(_claim(hand, "8w", up=True))
        self.assertEqual(act["action"], "chi")

    def test_far_ryanmen_chi_taken(self):
        # 全牌效（用户 2026-09-12）：两面好型远态也吃——"好型留着"的旧启发式已取消
        hand = ["南", "6t", "9b", "3t", "1w", "7t", "2w", "4t", "4b", "8b", "8b", "3w", "4w"]
        act = value_claim(_claim(hand, "5w", up=True))
        self.assertEqual(act["action"], "chi")

    def test_far_ryanmen_chi_blocked_old_limit(self):
        # HZ_CLAIM_LIMITS=1 恢复旧门控：两面好型远态不吃（消融对照臂）
        import os
        hand = ["南", "6t", "9b", "3t", "1w", "7t", "2w", "4t", "4b", "8b", "8b", "3w", "4w"]
        old = os.environ.get("HZ_CLAIM_LIMITS")
        os.environ["HZ_CLAIM_LIMITS"] = "1"
        try:
            self.assertIsNone(value_claim(_claim(hand, "5w", up=True)))
        finally:
            if old is None:
                os.environ.pop("HZ_CLAIM_LIMITS", None)
            else:
                os.environ["HZ_CLAIM_LIMITS"] = old

    def test_near_ryanmen_chi_taken(self):
        # 近态(1 向听)两面好型可以吃(推进进听)
        hand = ["8t", "3t", "9t", "1t", "2t", "2w", "7t", "6b", "6b", "1w", "1b", "3w", "4w"]
        act = value_claim(_claim(hand, "5w", up=True))
        self.assertEqual(act["action"], "chi")

    def test_chi_only_from_up_player(self):
        self.assertEqual(value_claim(_claim(_CHI_1SHANTEN, "3w", up=True))["action"], "chi")
        self.assertIsNone(value_claim(_claim(_CHI_1SHANTEN, "3w", up=False)))

    def test_smart_enable_chi_gate(self):
        p = SmartPolicy()
        ctx = _claim(_CHI_1SHANTEN, "3w", up=True)
        self.assertEqual(p.decide_claim(ctx)["action"], "chi")
        p.enable_chi = False
        self.assertIsNone(p.decide_claim(ctx))          # 关 chi：该吃的不吃
        p.enable_chi = True

    def test_chi_respects_two_meld_cap(self):
        hand = _CHI_1SHANTEN
        self.assertIsNone(value_claim(
            _claim(hand, "3w", melds=_TWOCHI_MELDS, cc=2, up=True)))

    def test_seven_commit_no_claim(self):
        # 5 对（承诺七对）被提出 1w → 不碰（杀七对）
        self.assertIsNone(value_claim(_claim(_SEVEN5, "1w")))

    def test_last_copy_peng_forbidden_n2(self):
        # 只 1 对 + 亮出 2 → 绝张不碰（n==2）
        hand = ["1w", "1w", "2w", "3w", "4w", "5w", "6w",
                "1b", "2b", "3b", "东", "中", "发"]
        vis = list(_Z)
        vis[parse(["1w"])[0]] = 2
        self.assertIsNone(value_claim(_claim(hand, "1w", visible=vis)))


class ChiDisciplineTest(unittest.TestCase):
    """用户口径（2026-09-05）：不推进向听的吃一律不吃（听牌态非爆头不吃）；
    能吃碰去爆头的一定吃碰（绝张启发式不作废）。"""

    # 13 已听手，上家打 2w 时能 chi(付 1w+3w) 同级换听——非爆头 → 不吃
    _TENPAI_CHI = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "7w", "7w",
                   "1b", "1b", "3w", "4w"]
    # 门清已听，上家打绝张东、碰成明刻后弃 1t 即 3 顺+白 = 爆头
    _PONG_BAOTOU = ["东", "东", "1w", "2w", "3w", "4w", "5w", "6w",
                    "7w", "8w", "9w", "白", "1t"]
    # m=1(碰中) 已听，上家打 3b、吃 1b+2b 后弃东 = 2 顺+白(7)= 爆头（含副露）
    _CHI_BAOTOU_MELDS = [{"kind": "peng", "tiles": ["中"] * 3}]
    _CHI_BAOTOU = ["4w", "5w", "6w", "7w", "8w", "9w", "白", "1b", "2b", "东"]

    def test_chi_at_tenpai_retune_taken(self):
        # 全牌效（用户 2026-09-12）：听牌态同级换听也吃（"非爆头一律不吃"的旧门控已取消）
        act = value_claim(_claim(self._TENPAI_CHI, "2w", up=True))
        self.assertIsNotNone(act)
        self.assertEqual(act["action"], "chi")

    def test_chi_at_tenpai_old_limit_rejects(self):
        # HZ_CLAIM_LIMITS=1 恢复旧门控：已听(0向听)非爆头不吃（消融对照臂）
        import os
        old = os.environ.get("HZ_CLAIM_LIMITS")
        os.environ["HZ_CLAIM_LIMITS"] = "1"
        try:
            self.assertIsNone(value_claim(_claim(self._TENPAI_CHI, "2w", up=True)))
        finally:
            if old is None:
                os.environ.pop("HZ_CLAIM_LIMITS", None)
            else:
                os.environ["HZ_CLAIM_LIMITS"] = old

    def test_chi_ok_when_strictly_advancing(self):
        # 1 向听吃 3w → 0 向听（严格推进向听）→ 仍吃
        act = value_claim(_claim(_CHI_1SHANTEN, "3w", up=True))
        self.assertIsNotNone(act)
        self.assertEqual(act["action"], "chi")

    def test_chi_to_baotou_still_taken_at_tenpai(self):
        # 已听态若吃了能成爆头(含副露"任意摸即胡") → 例外仍吃
        act = value_claim(_claim(self._CHI_BAOTOU, "3b", melds=self._CHI_BAOTOU_MELDS,
                                 up=True))
        self.assertIsNotNone(act)
        self.assertEqual(act["action"], "chi")
        self.assertEqual(act["consumes"], ["1b", "2b"])

    def test_peng_to_baotou_taken_even_dead_tile(self):
        # 能碰去爆头 → 一定碰：即便该张是绝张(亮 2、手 2) 也不拦
        vis = list(_Z)
        vis[parse(["东"])[0]] = 2
        act = value_claim(_claim(self._PONG_BAOTOU, "东", visible=vis))
        self.assertIsNotNone(act)
        self.assertEqual(act["action"], "peng")
        self.assertEqual(act["tile"], "东")

    def test_dead_peng_without_baotou_still_forbidden(self):
        # 非爆头情形绝张仍不碰（原纪律保留）
        hand = ["1w", "1w", "2w", "3w", "4w", "5w", "6w",
                "1b", "2b", "3b", "东", "中", "发"]
        vis = list(_Z)
        vis[parse(["1w"])[0]] = 2
        self.assertIsNone(value_claim(_claim(hand, "1w", visible=vis)))



class SelfDiscardCountTest(unittest.TestCase):
    """用户口径（2026-10-06，真服 `a_132ad955fdbd_r1_b9_t0` 第 5 局）：
    **即将切出的那张必须计入「切后」的已现计数**（它马上进自己牌河，不可能再摸到）。

    局面：暗牌 `3b 4b 5b · 4w 5w · 4t 4t` + 吃 `1t2t3t` + 碰 `9b9b9b`，上家打 `3w`。
    吃 `3w` 后只剩 `3b`（或 `6b`）可切，等于「把已成型的 `345b` 面子拆回 `4b5b` 搭子，
    把 `4w5w` 两面升成面子」——面子块数原地不动，只换听口，却要付出一副露 + 自己那次摸牌。

    旧口径把「自己刚切出的 `3b`」仍算 4 枚 → 听口 `9 → 11`（+2）恰好压线过
    `_retune_loss_budget()` → 收下；真实只有 3 枚 → `9 → 10`（+1）→ 拒收。
    """

    _CONC = ["3b", "4b", "4t", "4t", "4w", "5b", "5w"]
    _MELDS = ({"kind": "chi", "tiles": ["1t", "2t", "3t"]},
              {"kind": "peng", "tiles": ["9b", "9b", "9b"]})
    # 该局切牌前一刻的四家牌河 + 四家副露（含自家，口径同真服 `_pub`）
    _VISIBLE = {"1w": 4, "2w": 3, "3w": 2, "4w": 1, "6w": 1, "7w": 3, "8w": 3,
                "9w": 5, "1b": 3, "2b": 3, "4b": 1, "5b": 4, "6b": 1, "7b": 2,
                "8b": 4, "9b": 5, "1t": 1, "2t": 3, "3t": 2, "5t": 1, "7t": 1,
                "8t": 2, "9t": 1, "东": 3, "南": 5, "西": 2, "北": 4, "发": 1}

    def _ctx(self, v6=None):
        vis = list(_Z)
        for code, n in self._VISIBLE.items():
            vis[parse([code])[0]] = n
        ctx = _claim(self._CONC, "3w", melds=self._MELDS, visible=vis, up=True, cc=1)
        return replace(ctx, v6=v6) if v6 is not None else ctx

    def test_chi_that_pays_a_face_for_one_wait_not_taken(self):
        self.assertIsNone(value_claim_v6(self._ctx(v6=SmartV8Policy())))

    def test_gain_is_one_not_two(self):
        # 钉住算错的量：切 `3b` 后听 `3b/6b/白`，`3b` 只有 3 枚（自己刚切出去一张）
        from hzbot.strategy.claim import _wait_value
        ctx = self._ctx()
        ids = sorted(parse(self._CONC))
        melds = list(self._MELDS)
        after = [t for t in ids if t not in (parse(["4w"])[0], parse(["5w"])[0])]
        d = parse(["3b"])[0]
        after.remove(d)
        melds2 = melds + [{"kind": "chi", "tiles": ["3w", "4w", "5w"]}]
        v_after = list(ctx.visible)
        v_after[d] += 1
        self.assertEqual(_wait_value(ids, melds, list(ctx.visible)), 9)   # 3w:2+6w:3+白:4
        self.assertEqual(_wait_value(after, melds2, v_after), 10)         # 3b:3+6b:3+白:4


class GangValueTest(unittest.TestCase):
    def test_bu_at_tenpai(self):
        # 补杠等窗口：已听 → 补杠博杠上花
        self.assertEqual(
            value_gang(_gang(_BU_TENPAI, [_PENG_5B], [("gang_bu", "5b")])),
            {"kind": "gang_bu", "tile": "5b"})

    def test_bu_held_while_far(self):
        self.assertIsNone(value_gang(_gang(_BU_FAR, [_PENG_5B], [("gang_bu", "5b")])))

    def test_bu_blocked_in_catch(self):
        self.assertIsNone(value_gang(
            _gang(_BU_TENPAI, [_PENG_5B], [("gang_bu", "5b")], catch=True)))

    def test_an_menqing_seven_holds(self):
        # 4×1t 可当 2 对、seven 路径不劣 → 不杠
        self.assertIsNone(value_gang(_gang(_AN_SEVEN, [], [("gang_an", "1t")])))

    def test_an_at_tenpai_gangs(self):
        self.assertEqual(
            value_gang(_gang(_AN_TENPAI, [], [("gang_an", "5w")])),
            {"kind": "gang_an", "tile": "5w"})

    def test_an_far_holds(self):
        # 远态死刻 → 用户口径“离听远捏着”不杠
        self.assertIsNone(value_gang(_gang(_AN_FAR, [], [("gang_an", "9w")])))


class ProtectTest(unittest.TestCase):
    def test_protect_bu_fourth_near_tenpai(self):
        self.assertIn(_5B, protected_tiles(_BU_TENPAI, [_PENG_5B]))

    def test_protect_bu_fourth_kept_until_tenpai(self):
        """★ 2026-10-05（用户口径）：补杠种子**一路保到听牌** —— 远态也保。

        原断言是 `assertEqual(protected_tiles(_BU_FAR, [_PENG_5B]), set())`
        （口径「深态不保护，死张照打、不长期占槽」）。那条把**种子**和普通死张混为一谈：
        种子是「已成碰 + 手里第 4 张」的**确定杠**（+番 + 补摸），价值与向听深浅无关；
        深态本来就有的是烂牌可打，不差这一张槽。用户原话：「远态也要保护的，先碰了
        留着杠张，反正有很多烂牌可以打出去的」「应该是保护到需要补杠的决策点」——
        即保到**听牌**，之后由 `value_gang` 的补杠判据决定什么时机补。
        真服 `a_2117008b5e35` b9 第 1 局即此：碰「中」后 3 向听，旧写法下每巡都被切。
        """
        prot = protected_tiles(_BU_FAR, [_PENG_5B])
        self.assertIn(_5B, prot)                       # 种子要保
        # 但**只保种子**、不是把整手锁住 —— 烂牌照打
        self.assertEqual({x for x in prot if x != _5B}, set())


class SimHookTest(unittest.TestCase):
    """sim 接线：已听杠张 resolve 为 gang_ming；对照 hz 无条件明杠。"""

    def _make(self, seat1_policy):
        g = S._Game(random.Random(3), [HzPolicy(), seat1_policy, HzPolicy(), HzPolicy()],
                    0, 1, 20)
        g.seats[0].conc = ["5b"] + ["1w"] * 12
        g.seats[1].conc = list(_NEAR_3X5B)
        g.seats[2].conc = ["2b"] * 13
        g.seats[3].conc = ["3t"] * 13
        return g

    def test_smart_claim_ming_gang_when_tenpai_quad(self):
        # Smart 已听(n(5b)==3、杠后仍听) → resolve 为 gang_ming；apply 只删手 3、挂 1 副杠（无重复计副）
        g = self._make(SmartPolicy())
        g._discard(0, "5b")
        r = g._resolve_claims()
        self.assertIsNotNone(r)
        seat, act = r
        self.assertEqual(act, {"action": "gang_ming", "tile": "5b"})
        g._do_gang(seat, "5b", "gang_ming", 3)
        self.assertEqual(g.seats[seat].conc.count("5b"), 0)          # 3 张全上，不留第 4
        self.assertEqual(len(g.seats[seat].melds), 1)
        self.assertEqual(g.seats[seat].melds[-1],
                         {"kind": "gang_ming", "tiles": ["5b"] * 4})

    def test_legacy_hz_ming_gang_control(self):
        g = self._make(HzPolicy())
        g._discard(0, "5b")
        r = g._resolve_claims()
        self.assertIsNotNone(r)
        _, act = r
        self.assertEqual(act["action"], "gang_ming")           # 对照臂仍明杠

    def test_smart_round_deterministic(self):
        def run():
            return play_round(random.Random(42), [SmartPolicy() for _ in range(4)], dealer=1)
        a, b = run(), run()
        self.assertEqual((a.winner, a.delta, a.winner_detail), (b.winner, b.delta, b.winner_detail))


class ChiWhiteDriftTest(unittest.TestCase):
    """爆头圈 上家打 2/5/8b → V3 吃并弃白飘（保持任意即胡），sim 记一飘。"""

    HAND = None

    @staticmethod
    def _codes(s):
        import re as _re
        from hzbot.engine.tiles import ids2codes

        toks = _re.findall(r"[1-9][wbt]|白", s)
        return [x for x in toks]

    def setUp(self):
        self.HAND = self._codes("2w3w4w1b2b3b3b4b5b6b7b白白")   # 任意即胡(爆头)、2 白

    def _ctx(self, tile_code):
        import types
        return types.SimpleNamespace(conc=tuple(self.HAND), melds=(), tile=parse([tile_code])[0],
                                     catch_play=False, up_player=True, chi_count=0,
                                     wall_remaining=80, tail=20)   # 活墙 60 ≥4：有摸牌机会

    def test_claim_reform_prefers_white_drift(self):
        from hzbot.strategy.claim import claim_reform

        for t in ("2b", "5b", "8b"):
            act, d = claim_reform(self._ctx(t))
            self.assertIsNotNone(act, t)
            self.assertEqual(act["action"], "chi", t)
            self.assertEqual(d, "白", t)          # 弃白保爆头=财飘优先，而不是弃 3w

    def test_sim_claim_white_drift_credits(self):
        from hzbot.strategy.smart import SmartV3Policy

        g = S._Game(random.Random(3), [HzPolicy(), SmartV3Policy(), HzPolicy(), HzPolicy()],
                    0, 1, 20)
        g.seats[0].conc = ["2b"] + ["1w"] * 12
        g.seats[1].conc = list(self.HAND)
        g.seats[2].conc = ["2w"] * 13
        g.seats[3].conc = ["3b"] * 13
        g._discard(0, "2b")
        r = g._resolve_claims()
        self.assertIsNotNone(r)
        seat, act = r
        self.assertEqual(seat, 1)
        self.assertEqual(act["action"], "chi")
        g._apply_chi(seat, act["consumes"])
        disc = g._choose_discard(seat)
        self.assertEqual(disc, "白")               # 吃完切白飘
        g._discard(seat, disc)
        self.assertEqual(g.seats[seat].drift, 1)   # sim 记一飘


class DrawChanceGateTest(unittest.TestCase):
    """摸牌机会闸门（用户 2026-09-12）：活墙 = wall_remaining − tail，≥4 才有下一次摸牌。

    4 的来源：弃张后要轮到自己再摸，中间下家/对家/上家各摸一张。
    """

    # 门清已听，上家打绝张东、碰成明刻后弃 1t 即 3 顺+白 = 爆头
    _PONG_BAOTOU = ["东", "东", "1w", "2w", "3w", "4w", "5w", "6w",
                    "7w", "8w", "9w", "白", "1t"]

    def test_has_draw_chance_boundary(self):
        from hzbot.strategy.claim import has_draw_chance

        self.assertTrue(has_draw_chance(_claim(["1w"], "9w", wall=24, tail=20)))   # 活墙 4
        self.assertFalse(has_draw_chance(_claim(["1w"], "9w", wall=23, tail=20)))  # 活墙 3

    def test_baotou_peng_needs_draw_chance(self):
        # 碰绝张东能进爆头听（亮 2 手 2 = 绝张）：有摸牌机会 → 碰（绝张纪律让位于爆头）
        vis = list(_Z)
        vis[parse(["东"])[0]] = 2
        act = value_claim(_claim(self._PONG_BAOTOU, "东", visible=vis, wall=80, tail=20))
        self.assertEqual(act["action"], "peng")
        # 活墙不足（3）→ 进了爆头听也摸不到 → 退回"绝张不碰"
        self.assertIsNone(value_claim(_claim(self._PONG_BAOTOU, "东", visible=vis,
                                             wall=23, tail=20)))

    def test_claim_reform_needs_draw_chance(self):
        from hzbot.strategy.claim import claim_reform
        import types

        hand = tuple(["2w", "3w", "4w", "1b", "2b", "3b", "3b", "4b",
                      "5b", "6b", "7b", "白", "白"])      # conc 是**牌码串**，非 id

        def ctx(wall, tail):
            return types.SimpleNamespace(conc=hand, melds=(), tile=parse(["2b"])[0],
                                         catch_play=False, up_player=True, chi_count=0,
                                         wall_remaining=wall, tail=tail)

        self.assertIsNotNone(claim_reform(ctx(80, 20))[0])      # 活墙 60 → 改听
        self.assertIsNone(claim_reform(ctx(23, 20))[0])         # 活墙 3 → 不改听

    def test_full_claim_switch_default_on(self):
        import os
        from hzbot.strategy.claim import full_claim

        self.assertTrue(full_claim())                          # 默认关旧门控
        old = os.environ.get("HZ_CLAIM_LIMITS")
        os.environ["HZ_CLAIM_LIMITS"] = "1"
        try:
            self.assertFalse(full_claim())
        finally:
            if old is None:
                os.environ.pop("HZ_CLAIM_LIMITS", None)
            else:
                os.environ["HZ_CLAIM_LIMITS"] = old

    def test_accept_open_baotou_also_needs_draw_chance(self):
        # _accept_open 的爆头早返回也必须吃"摸牌机会"这道门 —— 否则它绕过了
        # value_claim 里 _reaches_baotou 的同一道门（一条路拦、一条路放）。
        from hzbot.engine.eval_hand import win_any_draw
        from hzbot.strategy.claim import _accept_open

        ha = parse(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "白"])
        conc13 = parse(["1w", "1w", "2w", "2w", "3w", "3w",
                        "4b", "4b", "5b", "5b", "6b", "6b", "东"])
        self.assertTrue(win_any_draw(ha, [{"kind": "_eval", "tiles": []}]))
        self.assertFalse(_accept_open(conc13, [], tuple(_Z), 0, ha, 1, draw_chance=False))
        self.assertTrue(_accept_open(conc13, [], tuple(_Z), 0, ha, 1, draw_chance=True))


class TenpaiKeepDrawTest(unittest.TestCase):
    """听牌态不得拿唯一摸牌机会换副露（用户 2026-09-12）。

    关键机制：**吃只可能来自上家**，而那时正是你马上要摸牌的时点 —— 不吃就轮到你摸
    （活墙 ≥1 即有），吃了则把这次摸牌顶掉、下次要等 4 张之后（3 家各摸一张才轮回）。
    所以听牌态副露后必须仍摸得到牌（活墙 ≥4），否则宁可不吃 —— 保住那次自摸机会。
    非听牌不受限；明杠豁免（杠后立刻补摸，不占摸牌机会）。
    """

    # 已有自然 1t2t3t 的听牌手（吃 4w 也成立）
    _TENPAI = ["2w", "3w", "4w", "4w", "6w", "2b", "3b", "4b", "5b",
               "1t", "2t", "3t", "白"]
    # 非听牌（3 向听）两面可吃
    _FAR = ["南", "6t", "9b", "3t", "1w", "7t", "2w", "4t", "4b",
            "8b", "8b", "3w", "4w"]
    # 听牌 + 可明杠（手 3 张 5b，杠后仍听）
    _GANG = ["5b", "5b", "5b", "1w", "2w", "3w", "4w", "5w", "6w",
             "1b", "2b", "3b", "东"]

    def test_tenpai_no_meld_when_no_draw_left(self):
        # 听牌 + 活墙 60（副露后仍摸得到）→ 照常副露
        self.assertIsNotNone(value_claim(_claim(self._TENPAI, "4w", wall=80, tail=20)))
        # 听牌 + 活墙 3（副露后摸不到了）→ 保住这次摸牌，不吃不碰
        self.assertIsNone(value_claim(_claim(self._TENPAI, "4w", wall=23, tail=20)))

    def test_non_tenpai_claims_regardless_of_wall(self):
        # 非听牌：还没到能胡的形 → 牌效推进优先，活墙 3 也吃
        self.assertIsNotNone(value_claim(_claim(self._FAR, "5w", wall=23, tail=20)))

    def test_tenpai_ming_gang_exempt(self):
        # 明杠豁免：杠后立刻补摸，不占摸牌机会 → 听牌 + 活墙 3 仍杠
        self.assertEqual(value_claim(_claim(self._GANG, "5b", wall=23, tail=20)),
                         {"action": "gang_ming", "tile": "5b"})
        # 牌底（活墙 0）仍禁杠
        self.assertIsNone(value_claim(_claim(self._GANG, "5b", wall=20, tail=20)))

    def test_baotou_chi_blocked_when_no_draw_in_tenpai(self):
        # 吃→爆头：活墙不足时，爆头摸不到、且吃还顶掉唯一摸牌 → 不吃（早先的漏洞）
        m = [{"kind": "peng", "tiles": ["中"] * 3}]
        h = ["4w", "5w", "6w", "7w", "8w", "9w", "白", "1b", "2b", "东"]
        self.assertEqual(
            value_claim(_claim(h, "3b", melds=m, wall=80, tail=20))["action"], "chi")
        self.assertIsNone(value_claim(_claim(h, "3b", melds=m, wall=23, tail=20)))


class TenpaiChiNoOpTest(unittest.TestCase):
    """听牌态"零收益吃"必须被拒（用户 2026-09-12 发现）。

    反例：手里**已有自然顺子 1t2t3t**，别家打其中一张 → 用另外两张吃进来，等于
    把自然顺子换成明副露，再把刚吃的那张打回去（"吃哪张打哪张"）——听口一模一样，
    白烧一次吃额度(≤2 摊) + 破门清(杀七对) + 暴露手牌。
    实测旧 `allow_tenpai_retune=True` 下听牌态 33 次被接受的吃里，5 次属此类、
    3 次"吃哪张打哪张"；`strict_retune`（听口须**严格变宽**）后归零。
    """

    _HAND = ["2w", "3w", "4w", "4w", "6w", "2b", "3b", "4b", "5b", "1t", "2t", "3t", "白"]

    def test_eat_own_natural_run_rejected(self):
        for t in ("1t", "2t", "3t"):
            self.assertIsNone(value_claim(_claim(self._HAND, t, up=True)),
                              f"吃 {t} 是零收益（听口不变）应被拒")

    def test_baotou_chi_unaffected_by_strict_retune(self):
        # 吃→爆头走 `_reaches_baotou`（在 `_accept_open` **之前**返回）→ strict_retune 管不到，
        # 有摸牌机会就照吃（用户 2026-09-12 确认）。
        m = [{"kind": "peng", "tiles": ["中"] * 3}]
        h = ["4w", "5w", "6w", "7w", "8w", "9w", "白", "1b", "2b", "东"]
        act = value_claim(_claim(h, "3b", melds=m, wall=80, tail=20))
        self.assertEqual(act["action"], "chi")

    def test_drift_chi_unaffected_by_strict_retune(self):
        # 吃 + 切白 = 财飘走 `claim_reform`，完全不经过 `_accept_open` / strict_retune
        from hzbot.strategy.claim import claim_reform

        h = ["2w", "3w", "4w", "1b", "2b", "3b", "3b", "4b",
             "5b", "6b", "7b", "白", "白"]
        act, d = claim_reform(_claim(h, "2b", wall=80, tail=20))
        self.assertIsNotNone(act)
        self.assertEqual(act["action"], "chi")
        self.assertEqual(d, "白")            # 弃白保爆头 = 财飘

    def test_old_limit_mode_also_rejects_but_for_other_reason(self):
        # 旧口径靠"听牌态一律不吃"挡住；新口径靠"必须严格变宽"挡住 —— 两者都拒，
        # 差别在新口径允许**真正变宽**的吃（见 test_chi_at_tenpai_retune_taken）。
        import os
        old = os.environ.get("HZ_CLAIM_LIMITS")
        os.environ["HZ_CLAIM_LIMITS"] = "1"
        try:
            self.assertIsNone(value_claim(_claim(self._HAND, "1t", up=True)))
        finally:
            if old is None:
                os.environ.pop("HZ_CLAIM_LIMITS", None)
            else:
                os.environ["HZ_CLAIM_LIMITS"] = old


class AlreadyBaotouNoClaimTest(unittest.TestCase):
    """**已在爆头听 → 不吃不碰**（保住马上到手的那次摸牌 = 必胡）。用户 2026-09-12 发现。

    现场：暗牌 `456w 345678b 白`（M=1），本就"摸任意即胡"。上家切 9b → 旧代码吃 789b、弃 3b，
    吃后**仍是爆头** —— 但吃只可能来自上家，不吃就**立刻轮到自己摸、必胡**；吃了则把这次
    摸牌顶掉、下次要等 4 张之后。等于拿必胡换一个不确定的延后。

    要拦两条路：`claim_reform` 的"②弃非白进爆头听"与 `value_claim` 的吃碰。
    **豁免**：①切白记飘（×2 升级）；明杠（杠后立刻补摸，不占摸牌机会且带杠上花）。
    """

    _CONC = ["4w", "5w", "6w", "3b", "4b", "5b", "6b", "7b", "8b", "白"]
    _MELDS = [{"kind": "peng", "tiles": ["中"] * 3}]

    def _ctx(self, tile, conc=None, melds=None, wall=80, tail=20):
        return ClaimCtx(conc=tuple(self._CONC if conc is None else conc),
                        melds=tuple(self._MELDS if melds is None else melds),
                        tile=parse([tile])[0], visible=tuple(_Z),
                        wall_remaining=wall, tail=tail, catch_play=False,
                        up_player=True, chi_count=0)

    def test_setup_is_baotou(self):
        self.assertTrue(win_any_draw(parse(self._CONC), self._MELDS))

    def test_no_claim_while_baotou(self):
        # 三条路都不该动：claim_reform（②进爆头听）/ value_claim / smart3 整体
        self.assertEqual(claim_reform(self._ctx("9b")), (None, None))
        self.assertIsNone(value_claim(self._ctx("9b")))
        self.assertIsNone(SmartV3Policy().decide_claim(self._ctx("9b")))

    def test_ming_gang_exempt(self):
        # 明杠不占摸牌机会（杠后立刻补摸、补摸必胡）→ 仍应杠
        conc = ["5b", "5b", "5b", "4w", "5w", "6w", "7w", "8w", "9w", "白"]
        self.assertTrue(win_any_draw(parse(conc), self._MELDS))
        self.assertEqual(SmartV3Policy().decide_claim(self._ctx("5b", conc=conc)),
                         {"action": "gang_ming", "tile": "5b"})

    def test_normal_chi_unaffected_when_not_baotou(self):
        # 非爆头手：正常吃不受影响（别把这个闸门做成"一律不吃"）
        h = ["南", "6t", "9b", "3t", "1w", "7t", "2w", "4t", "4b", "8b", "8b", "3w", "4w"]
        self.assertFalse(win_any_draw(parse(h), []))
        act = SmartV3Policy().decide_claim(self._ctx("5w", conc=h, melds=[]))
        self.assertEqual(act["action"], "chi")


if __name__ == "__main__":
    unittest.main()


class DriftNotGatedByPairShapeTest(unittest.TestCase):
    """副露窗口的「白富余飘」**不受 `_standalone_pair` 限制**（2026-09-16 修）。

    飘是 ×2 的**升级**，跟"那对子是不是独立块"毫无关系 —— 只要"副露后切白仍爆头"就该做。
    曾把 §3 的单骑口径（「只碰双碰/雀头」）连带套到飘上：复合形对子改走吃还能兜住，
    但**chi 不可用时（非上家 / 已吃满 2 摊）飘就直接丢了**。

    反例：`白白白6b7b7b8b`（M=2，**爆头听**，`7b7b` 是复合形 `6778b` 的一块）
    别家打 `7b` → 碰掉再弃 1 白仍任意即胡（`白白 + 678b`）⇒ 必须碰并记飘。
    """

    _M2 = [{"kind": "chi", "tiles": ["1w", "2w", "3w"]},
           {"kind": "chi", "tiles": ["4w", "5w", "6w"]}]

    def test_drift_survives_when_chi_unavailable(self):
        for up, cc, why in ((True, 0, "上家可吃"), (False, 0, "非上家不能吃"),
                            (True, 2, "已吃满 2 摊")):
            ctx = _claim(["白", "白", "白", "6b", "7b", "7b", "8b"], "7b",
                         melds=self._M2, up=up, cc=cc, wall=104)
            act, d = claim_reform(ctx)
            self.assertEqual(act, {"action": "peng", "tile": "7b"}, why)
            self.assertEqual(d, "白", why)

    def test_non_drift_melds_still_respect_pair_shape(self):
        """不飘的场合（②③）**仍然**只碰独立对子 —— §3 口径没被打死。"""
        # `88w + 6778b + 白` 打 7b：既不飘也不该换听 → 过
        ctx = _claim(["8w", "8w", "6b", "7b", "7b", "8b", "白"], "7b",
                     melds=self._M2, wall=104)
        self.assertEqual(claim_reform(ctx), (None, None))
