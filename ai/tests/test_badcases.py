"""追番 badcase 样例回归集 —— 每个样例都是真实复盘/决策拍板过的牌型。

目的：以后任何改动都回归这些用例，确保不破坏：
  正常胡牌 / 财飘(切白飘) / 有爆必爆(追爆头) / 追七对爆头 / 单白七对爆头 /
  副露白富余飘 / 副露后弃孤张进爆头听 / k1 双白拒胡的“弃张选择(切字牌保两面)”。

跑法（纳入全量 unittest 自动执行）：
  python -m unittest tests.test_badcases
"""
from __future__ import annotations

import re
import types
import unittest

from hzbot.engine.tiles import ids2codes, parse
from hzbot.strategy.ev import chase, chase_baotou, find_gang_baotou
from hzbot.strategy.claim import claim_reform


def L(s):
    """紧凑码串 -> id 列表（含字牌）。"""
    return parse(re.findall(r"[1-9][wbt]|东|南|西|北|中|发|白", s))


def C(s):
    """紧凑码串 -> 码串列表（副露/ctx 用）。"""
    return ids2codes(L(s))


_WALL = 60
_TAIL = 30
# 常见 meld 容器
_M2_W = [{"kind": "chi", "tiles": ["1w", "2w", "3w"]}, {"kind": "chi", "tiles": ["6w", "7w", "8w"]}]


class HuBadcaseTest(unittest.TestCase):
    """判胡点（chase/chase_baotou）与直接胡的样例。"""

    # 1) 正常胡牌：无白平胡 → 直接 hu（ev 两函数都 None）
    def test_normal_hu_no_white(self):
        h = L("1w2w3w4w5w6w7w8w9w1b2b3b1t1t")     # 无白 4面子+将
        self.assertIsNone(chase(h, [], pending_baotou=False, wall_remaining=_WALL, tail=_TAIL))
        self.assertIsNone(chase_baotou(h, [], pending_baotou=False, wall_remaining=_WALL, tail=_TAIL))

    # 2) 财飘：4 面子 + 2 白，切白后仍任意即胡 → 无脑切白飘
    def test_drift_two_white_cut(self):
        h = L("1w2w3w4w5w6w7w8w9w1b2b3b白白")
        self.assertEqual(chase(h, [], pending_baotou=False, wall_remaining=_WALL, tail=_TAIL),
                         {"action": "pass", "discard": parse(["白"])[0]})

    # 4) 有爆必爆 · 普通平胡成功样例（1d6ee16 文档）111w45689b3378t白白 → 拒胡拆差搭追爆头
    #    （弃张具体是谁交给 §4E“切法”，这里只锁“仍会拒胡”；保两面/切字牌的判据由 test_chase_k1_* 锁）
    def test_chase_baotou_plain_success(self):
        # 平胡双白"拆搭再摸一把"(k1) —— 用户 2026-09-12 口径：**开关关掉**，不追直接胡
        h = L("1w1w1w4b5b6b8b9b3t3t7t8t白白")
        self.assertIsNone(chase_baotou(h, [], pending_baotou=False,
                                       wall_remaining=_WALL, tail=_TAIL))
        # 代码未删：allow_k1=True 仍可复现旧行为（消融对照臂）
        r = chase_baotou(h, [], pending_baotou=False, wall_remaining=_WALL,
                         tail=_TAIL, allow_k1=True)
        self.assertIsNotNone(r)
        self.assertEqual(r["action"], "pass")
        self.assertIn(r["discard"], (parse([x])[0] for x in ("8b", "9b", "3t")))

    # 5) 追七对爆头：7788w8b116t799t白白 摸 6t（白补两单）→ 弃 8b 进任意即胡
    def test_chase_seven_pairs_baotou(self):
        h = L("7w7w8w8w8b1t1t6t6t7t9t9t白白")
        r = chase_baotou(h, [], pending_baotou=False, wall_remaining=_WALL, tail=_TAIL)
        self.assertEqual(r, {"action": "pass", "discard": parse(["8b"])[0]})

    # 6) 单白七对（6自然对+孤张+白）→ 弃孤张 7t 进任意即胡
    def test_chase_single_white_seven(self):
        h = L("1w1w2w2w3w3w4w4w5w5w6w6w7t白")
        r = chase_baotou(h, [], pending_baotou=False, wall_remaining=_WALL, tail=_TAIL)
        self.assertEqual(r, {"action": "pass", "discard": parse(["7t"])[0]})

    # 7) k1 双白拒胡的“弃张选择”：6t7t西西北北白白 + 2 chi —— 切字牌(西/北)保 67 两面，不拆 6t/7t
    def test_chase_k1_cut_honor_keep_two_sided(self):
        # k1（再摸一把收紧）默认关 → 直接胡；开关打开仍保留旧行为（切字牌保两面）
        h = L("6t7t西西北北白白")
        self.assertIsNone(chase_baotou(h, _M2_W, pending_baotou=False,
                                       wall_remaining=_WALL, tail=_TAIL))
        r = chase_baotou(h, _M2_W, pending_baotou=False, wall_remaining=_WALL,
                         tail=_TAIL, allow_k1=True)
        self.assertIsNotNone(r)
        self.assertIn(r["discard"], (parse(["西"])[0], parse(["北"])[0]))


class ClaimBadcaseTest(unittest.TestCase):
    """副露窗口样例。"""

    def _ctx(self, hand_codes, melds, tile_code, *, up=False):
        return types.SimpleNamespace(conc=tuple(hand_codes), melds=list(melds),
                                     tile=parse([tile_code])[0], catch_play=False,
                                     up_player=up, chi_count=0,
                                     wall_remaining=80, tail=20)   # 活墙 60 ≥4：有摸牌机会

    # 9) 副露白富余飘：234w12334567b白白 上家打 2b → 吃 + 弃白（保持任意即胡=飘）
    def test_claim_white_drift_prefer(self):
        hand = C("2w3w4w1b2b3b3b4b5b6b7b白白")
        for t in ("2b", "5b", "8b"):
            act, d = claim_reform(self._ctx(hand, [], t, up=True))
            self.assertEqual(act["action"], "chi", t)
            self.assertEqual(d, "白", t)

    # 8) 碰北后该弃孤张 7t 进爆头听，不再弃西西：7t西西 北北白白 + 2chi 碰北
    def test_claim_after_meld_cut_to_baotou(self):
        hand = C("7t西西北北白白")
        act, d = claim_reform(self._ctx(hand, _M2_W, "北"))
        self.assertEqual(act["action"], "peng")
        self.assertEqual(d, "7t")          # 弃 7t → 剩西西白白 = 任意即胡(爆头听)

    # 真服第19局：碰东 + 吃5w(567w) 前手 1b2b3b4t5t6t8t6w7w白 → 吃后该弃孤张 8t 进爆头听
    # （旧代码弃 2b 拆了 123b → 丢爆头；② 修后弃 8t 留 123b+456t+白 = 任意即胡）
    def test_claim_chi5w_keep_123b_cut_8t(self):
        pre = C("1b2b3b4t5t6t8t6w7w白")
        act, d = claim_reform(self._ctx(pre, [{"kind": "peng", "tiles": ["东"] * 3}],
                                            "5w", up=True))
        self.assertEqual(act["action"], "chi")
        self.assertEqual(d, "8t")
        # 弃 8t 后 123b+456t+白(单)+碰东+吃567w → 任意即胡
        from hzbot.strategy.claim import claim_reform as _cr  # noqa
        from hzbot.engine.eval_hand import win_any_draw
        after = L("1b2b3b4t5t6t白")
        melds = [{"kind": "peng", "tiles": ["东"] * 3},
                 {"kind": "chi", "tiles": ["5w", "6w", "7w"]}]
        self.assertTrue(win_any_draw(after, melds))


class GangBaotouTest(unittest.TestCase):
    """杠爆先杠：摸到可杠(补杠/暗杠)且抽掉后仍任意即胡(补摸必胡=杠上花+爆头) → 应杠而非胡。"""

    _MELD = [{"kind": "peng", "tiles": ["南"] * 3}, {"kind": "peng", "tiles": ["8b"] * 3}]

    def test_bu_gang_baotou_found(self):
        # 现场：南南南+888b(碰)，手里第 4 张 8b；摸白成胡但补杠8b=杠爆必成
        conc = ["2w", "3w", "4w", "5b", "6b", "8b", "白", "白"]
        self.assertEqual(find_gang_baotou(conc, self._MELD), ("gang_bu", "8b"))

    def test_catch_play_forbids_bu_gang(self):
        # 别家抓打圈里禁补杠（只许暗杠）→ 该 8b 补杠杠爆不可用
        conc = ["2w", "3w", "4w", "5b", "6b", "8b", "白", "白"]
        self.assertIsNone(find_gang_baotou(conc, self._MELD, allow_bu=False))

    def test_no_gang_no_baotou(self):
        # 无碰可补杠/无四张 → None（不会误杠）
        conc = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                "1b", "2b", "3b", "白", "白"]
        self.assertIsNone(find_gang_baotou(conc, []))


class NetGangBuBookkeepingTest(unittest.TestCase):
    """net 本地补杠记账：碰 X 后补杠(X) 应把 peng 升格为 gang_bu，不重复计一副。

    真服 b0：碰1t→暗杠1w→摸1t补杠后，本地却留着 peng:1t + gang_bu:1t 两副 →
    手/听全算错 → 乱拆 2w。sim 已对，net 之前漏删 peng。
    """

    def _player(self):
        from hzbot.net.game_loop import GamePlayer

        p = object.__new__(GamePlayer)
        p.hand = []
        p.melds = []
        p.cfg = types.SimpleNamespace(role="R", gid="G")
        return p

    def test_gang_bu_replaces_peng(self):
        p = self._player()
        p._book_meld({"type": "peng", "tile": "1t", "data": {}})
        p.hand = ["2w", "2w", "2b", "2b", "6b", "7b", "8b", "1t"]
        p._book_meld({"type": "gang", "tile": "1t", "data": {"kind": "bu"}})
        self.assertEqual(p.melds, [{"kind": "gang_bu", "tiles": ["1t"] * 4}])
        self.assertNotIn("1t", p.hand)
        self.assertNotIn({"kind": "peng", "tiles": ["1t"] * 3}, p.melds)


class CatchPlayForceHuTest(unittest.TestCase):
    """别家飘财后的抓打圈里，摸到能胡必须护（不许无脑飘/追爆头再放飘家跑）。"""

    def _hu(self, hand, *, catch):
        from hzbot.strategy.base import HuCtx
        from hzbot.strategy.smart import SmartV3Policy

        ctx = HuCtx(conc14=tuple(L(hand)), melds=(), pending_baotou=False,
                    visible=(0,) * 34, wall_remaining=_WALL, tail=_TAIL, catch_play=catch)
        return SmartV3Policy().decide_hu(ctx)

    def test_catch_force_hu_even_driftable(self):
        # 财飘牌型（平时会切白飘）→ 抓打圈里必须胡
        self.assertEqual(self._hu("1w2w3w4w5w6w7w8w9w1b2b3b白白", catch=True), "hu")

    def test_catch_force_hu_even_chaseable(self):
        # 追爆头牌型（平时会拒胡追爆头）→ 抓打圈里必须胡
        self.assertEqual(self._hu("7w7w8w8w8b1t1t6t6t7t9t9t白白", catch=True), "hu")

    def test_no_catch_still_drift(self):
        # 非抓打圈 → 照旧无脑切白飘
        self.assertEqual(self._hu("1w2w3w4w5w6w7w8w9w1b2b3b白白", catch=False),
                         {"action": "pass", "discard": parse(["白"])[0]})


class BaotouDrawMustHuTest(unittest.TestCase):
    """已在爆头听(pending_baotou)：摸真牌=爆头必须胡；只有摸白才财飘（§4A）。"""

    def _hu(self, hand, *, pending, drawn_white):
        from hzbot.strategy.base import HuCtx
        from hzbot.strategy.smart import SmartV3Policy

        ctx = HuCtx(conc14=tuple(L(hand)), melds=(), pending_baotou=pending,
                    visible=(0,) * 34, wall_remaining=_WALL, tail=_TAIL,
                    drawn_white=drawn_white)
        return SmartV3Policy().decide_hu(ctx)

    def test_baotou_draw_real_tile_must_hu(self):
        # 真服 case：爆头听摸到北（真牌）→ 必须 hu，不许拒胡去追爆头
        self.assertEqual(self._hu("4b5b6b3t4t5t北白", pending=True, drawn_white=False), "hu")

    def test_baotou_draw_white_still_drift(self):
        # 爆头听摸到白 → 照旧财飘（切白记飘）
        self.assertEqual(self._hu("1w2w3w4w5w6w7w8w9w1b2b3b白白", pending=True, drawn_white=True),
                         {"action": "pass", "discard": parse(["白"])[0]})


class DealerNoK1ChaseTest(unittest.TestCase):
    """判胡点口径（**2026-10-03 用户重定**）：k1 按**白数**分档，不再是「一律关 / 仅闲家」。

    - 白 ≤1 → 直接胡；白 =2 → 早旬（活墙≥44）**且** 不含白爆头进张 ≥12 才追；
      白 ≥3 → 追（走飘财链路）。
    - k0（弃一张立即任意即胡）与财飘（切白仍任意即胡）都是确定性收益，庄闲都照追。
    - 旧的 `HZ_K1` / `HZ_V5_K1` / 庄闲不对称**不再是 k1 的判据**（统一由 `ev.hu_decision` 管）。
    """

    def _decide(self, hand, is_dealer):
        from hzbot.strategy.base import HuCtx
        from hzbot.strategy.smart import SmartV3Policy

        ctx = HuCtx(conc14=tuple(L(hand)), melds=(), pending_baotou=False,
                    visible=(0,) * 34, wall_remaining=_WALL, tail=_TAIL,
                    is_dealer=is_dealer)
        return SmartV3Policy().decide_hu(ctx)

    # 111w45689b3378t白白：仅 k1（无 k0），非爆头听
    _K1 = "1w1w1w4b5b6b8b9b3t3t7t8t白白"

    def test_k1_off_hu_for_both_dealer_and_non_dealer(self):
        # 活墙 30 < 早旬 44 → 2 白也不追；庄闲同
        self.assertEqual(self._decide(self._K1, is_dealer=False), "hu")
        self.assertEqual(self._decide(self._K1, is_dealer=True), "hu")

    def test_k1_now_chases_early_for_both_dealer_and_non_dealer(self):
        """2026-10-03：**早旬（活墙≥44）+ 2 白 + 进张够** → 庄闲都弃胡追（旧的庄家豁免取消）。

        同一手把活墙抬到 64（wall=84, tail=20）即过门 → 返回 pass。
        旧的 `HZ_K1` 开关**不再**影响判据（这是与 2026-09-12 口径的明确反转）。
        """
        import os

        from hzbot.strategy.base import HuCtx
        from hzbot.strategy.smart import SmartV3Policy

        def decide(is_dealer, wall=84):
            ctx = HuCtx(conc14=tuple(L(self._K1)), melds=(), pending_baotou=False,
                        visible=(0,) * 34, wall_remaining=wall, tail=_TAIL,
                        is_dealer=is_dealer)
            return SmartV3Policy().decide_hu(ctx)

        old = os.environ.get("HZ_K1")
        os.environ["HZ_K1"] = "1"
        try:
            self.assertEqual(decide(False)["action"], "pass")
            self.assertEqual(decide(True)["action"], "pass")
        finally:
            if old is None:
                os.environ.pop("HZ_K1", None)
            else:
                os.environ["HZ_K1"] = old

    def test_k0_immediate_dealer_still_chases(self):
        # 可弃一张立即任意即胡(k0)：庄家也追（确定性）
        h = "7w7w8w8w8b1t1t6t6t7t9t9t白白"
        r = self._decide(h, is_dealer=True)
        self.assertEqual(r["action"], "pass")

    def test_drift_dealer_still_chases(self):
        # 财飘(切白仍任意即胡) 确定性：庄家也追
        r = self._decide("1w2w3w4w5w6w7w8w9w1b2b3b白白", is_dealer=True)
        self.assertEqual(r, {"action": "pass", "discard": parse(["白"])[0]})


if __name__ == "__main__":
    unittest.main()
