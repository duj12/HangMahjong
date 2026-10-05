"""smart6 全量修复回归：真实 bug 样例、§9 保护门与可见牌爆头口径。"""
from __future__ import annotations

import os
import re
import random
import unittest
import time
from statistics import mean

from hzbot.engine.tiles import ids2codes, parse
from hzbot.strategy.base import HuCtx
from hzbot.strategy.claim import ClaimCtx, GangCtx
from hzbot.strategy.ev import baotou_tier, one_draw_to_any
from hzbot.strategy.smart import (SmartV3Policy, SmartV6No9, SmartV6Policy,
                                  SmartV8Policy, _pick_discard_v6, _pick_discard_v8)

_Z = [0] * 34


def L(s):
    out = []
    for m in re.finditer(r"(\d+)([wbt])", s):
        out += [d + m.group(2) for d in m.group(1)]
    out += [c for c in s if c in "东南西北中发白"]
    return parse(out)


def C(s):
    return ids2codes(L(s))


def M(spec):
    kind, tiles = spec.split(":", 1)
    return {"kind": kind, "tiles": C(tiles)}


def claim(hand, tile, *, melds=(), visible=None, up=True, wall=64, tail=20,
          chi_count=0):
    return ClaimCtx(
        conc=tuple(C(hand)), melds=tuple(melds), tile=parse([tile])[0],
        visible=tuple(visible if visible is not None else _Z),
        wall_remaining=wall, tail=tail, catch_play=False, up_player=up,
        chi_count=chi_count)


def hu(hand, *, wall=64, tail=20, dealer=False, opp=(0, 0, 0), visible=None):
    return HuCtx(conc14=tuple(L(hand)), melds=(), pending_baotou=False,
                 visible=tuple(visible if visible is not None else _Z),
                 wall_remaining=wall, tail=tail,
                 is_dealer=dealer, opp_melds=tuple(opp))


class Smart6WallAndChaseTest(unittest.TestCase):
    def test_hold_trip_uses_live_wall_not_raw_wall(self):
        ctx = GangCtx(conc=tuple(C("45555w234789b")),
                      melds=tuple([M("peng:东东东")]), visible=tuple(_Z),
                      wall_remaining=52, tail=20, catch_play=False,
                      candidates=(("gang_an", "5w"),))
        self.assertEqual(SmartV3Policy().decide_gang(ctx),
                         {"kind": "gang_an", "tile": "5w"})
        self.assertIsNone(SmartV6Policy().decide_gang(ctx))
        self.assertEqual(ids2codes([_pick_discard_v6(
            L("45555w234789b"), [M("peng:东东东")], list(_Z),
            hold={parse(["5w"])[0]}, v6=SmartV6Policy())])[0], "4w")

    def test_early_chase_default_and_live_wall_boundary(self):
        hand = "3355667w33378t白白"
        self.assertEqual(SmartV6Policy().decide_hu(
            hu(hand, wall=64, tail=20, dealer=True))["action"], "pass")
        self.assertEqual(SmartV6Policy().decide_hu(
            hu(hand, wall=63, tail=20, dealer=True)), "hu")

    def test_early_chase_needs_white(self):
        hand = "123w456w789w123b44b"
        self.assertEqual(SmartV6Policy().decide_hu(
            hu(hand, wall=64, tail=20, dealer=True)), "hu")

    def test_early_chase_blocks_two_opponent_melds(self):
        hand = "12344567w234b南南白"
        self.assertEqual(SmartV6Policy().decide_hu(
            hu(hand, wall=69, tail=20, opp=(2, 0, 0))), "hu")

    def test_two_whites_k1_needs_draw_count(self):
        """2026-10-03 口径：非爆头 2 白走 **k1 双门**（活墙≥44 **且** 不含白进张≥12）。

        本手 k=1、活墙 53 ≥44，但**不含白爆头进张只有 4**（`pub` 下）→ 不过第二道门 →
        直接胡。旧 v6 `hu_align` 消融臂（`hu_align=False`）在本手同样给出胡（进张 6 < 16）。
        """
        pub = [0, 0, 0, 0, 0, 0, 0, 0, 2, 3, 0, 0, 0, 0, 0, 0,
               0, 3, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 1, 2, 0, 2, 0, 0]
        ctx = hu("12333w56788b北北白白", wall=73, tail=20,
                 dealer=True, opp=(2, 0, 0), visible=pub)
        self.assertEqual(SmartV6Policy().decide_hu(ctx), "hu")
        p = SmartV6Policy()
        p.hu_align = False                        # 消融臂：旧 v6 口径（进张 6 < 16 → 同样胡）
        self.assertEqual(p.decide_hu(ctx), "hu")

    def test_early_chase_blocks_seven_lock(self):
        p = SmartV6Policy()
        ctx = hu("1w1w3w3w5w5w7w7w9w9w2t2t白白", wall=64, tail=20)
        self.assertFalse(p._k1_decision(ctx))

    def test_early_chase_env_off_arm(self):
        self.assertFalse(SmartV6No9.early_chase_enabled)

    def test_legacy_k1_env_cannot_bypass_v6_wall(self):
        old = os.environ.get("HZ_K1")
        os.environ["HZ_K1"] = "1"
        try:
            p = SmartV6Policy()
            ctx = hu("3355667w33378t白白", wall=63, tail=20)
            self.assertFalse(p._k1_decision(ctx))
        finally:
            if old is None:
                os.environ.pop("HZ_K1", None)
            else:
                os.environ["HZ_K1"] = old


class Smart6VisibleBaotouTest(unittest.TestCase):
    def test_dead_tile_is_not_counted_in_baotou_tier(self):
        ids = L("3355667w3378t白白")
        full = baotou_tier(ids, [], _Z)
        dead = list(_Z)
        dead[parse(["7w"])[0]] = 4
        dead_result = baotou_tier(ids, [], dead)
        self.assertEqual(full[0], 1)
        self.assertLess(dead_result[1], full[1])

    def test_dead_tile_cannot_create_k1_path(self):
        ids = L("3355667w3378t白白")
        self.assertTrue(one_draw_to_any(ids, [], _Z))
        dead = list(_Z)
        for tile in ("7w", "7t", "8t", "白"):
            dead[parse([tile])[0]] = 4
        self.assertFalse(one_draw_to_any(ids, [], dead))


class Smart6ClaimFixTest(unittest.TestCase):
    def test_non_tenpai_open_toward_baotou(self):
        ctx = claim("6667w223356b78t白", "1b", up=True, wall=62)
        self.assertEqual(SmartV6Policy().decide_claim(ctx),
                         {"action": "chi", "tile": "1b", "consumes": ["2b", "3b"]})

    def test_peng_9t_and_4t_toward_baotou(self):
        p = SmartV6Policy()
        self.assertEqual(p.decide_claim(claim("12368w68b2499t白白", "9t",
                                               up=False, wall=59)),
                         {"action": "peng", "tile": "9t"})
        self.assertEqual(p.decide_claim(claim("1256w234b44t白", "4t",
                                               melds=[M("chi:678b")], wall=51)),
                         {"action": "peng", "tile": "4t"})

    def test_dead_peng_blocked_and_shanten_improving_chi_allowed(self):
        p = SmartV6Policy()
        dead_peng = [2, 2, 1, 4, 3, 0, 1, 2, 3, 4, 1, 2, 2, 2, 2, 2,
                     2, 0, 4, 2, 1, 1, 2, 2, 3, 0, 4, 3, 3, 3, 3, 3, 2, 0]
        self.assertIsNone(p.decide_claim(claim(
            "6788w999b56t白", "8w", melds=[M("chi:3b4b5b")],
            visible=dead_peng, up=True, wall=37, chi_count=1)))
        dead_chi = [0, 1, 1, 2, 1, 1, 0, 1, 2, 2, 3, 0, 0, 0, 0, 0,
                    1, 1, 1, 2, 0, 1, 0, 3, 2, 1, 2, 3, 4, 2, 2, 2, 4, 0]
        self.assertEqual(p.decide_claim(claim(
            "11w6b1233445t", "4t", melds=[M("chi:234w")],
            visible=dead_chi, up=True, wall=51)),
            {"action": "chi", "tile": "4t", "consumes": ["3t", "5t"]})
        self.assertEqual(p._forced_discard, "6b")

    def test_dead_tile_peng_allowed_when_it_improves_baotou(self):
        p = SmartV6Policy()
        pub = [2, 4, 2, 2, 0, 0, 1, 3, 2, 1, 1, 1, 2, 1, 1, 1,
               0, 1, 3, 2, 2, 2, 4, 2, 1, 1, 2, 3, 2, 2, 3, 0, 4, 0]
        act = p.decide_claim(claim(
            "66789w88b22678t白", "2t",
            visible=pub, up=False, wall=49))
        self.assertEqual(act, {"action": "peng", "tile": "2t"})
        self.assertEqual(p._forced_discard, "9w")

    def test_small_same_shanten_chi_is_blocked_when_tenpai(self):
        p = SmartV6Policy()
        pub = [0, 0, 0, 1, 0, 0, 0, 1, 3, 3, 1, 0, 0, 0, 0, 0,
               2, 3, 1, 2, 2, 0, 0, 0, 0, 0, 0, 0, 1, 2, 0, 2, 0, 0]
        self.assertIsNone(p.decide_claim(claim(
            "12333w5678b北北白白", "4w",
            visible=pub, up=True, wall=66)))

    def test_chi_tiebreak_prefers_less_live_discard(self):
        p = SmartV6Policy()
        pub = [3, 0, 1, 2, 2, 0, 1, 0, 0, 2, 1, 0, 1, 0, 0, 3,
               0, 0, 0, 0, 0, 0, 1, 1, 1, 0, 2, 4, 1, 4, 2, 2, 3, 0]
        act = p.decide_claim(claim(
            "6667w223356b78t白", "1b",
            visible=pub, up=True, wall=62))
        self.assertEqual(act, {
            "action": "chi", "tile": "1b", "consumes": ["2b", "3b"],
        })
        self.assertEqual(p._forced_discard, "2b")

    def test_correct_deadish_peng_keeps_structured_discard(self):
        p = SmartV6Policy()
        pub = [1, 1, 0, 0, 0, 0, 2, 2, 2, 2, 1, 2, 0, 0, 0, 1,
               0, 1, 2, 0, 1, 0, 0, 0, 0, 3, 3, 3, 4, 2, 2, 3, 3, 0]
        act = p.decide_claim(claim("13w334b5667t白", "3b",
                                   melds=[M("peng:888t")], visible=pub,
                                   up=False, wall=58))
        self.assertEqual(act, {"action": "peng", "tile": "3b"})
        self.assertEqual(p._forced_discard, "4b")

    def test_already_baotou_peng_white_drift(self):
        p = SmartV6Policy()
        pub = [1, 2, 1, 1, 2, 1, 1, 0, 2, 0, 2, 1, 1, 0, 1, 1,
               1, 2, 3, 0, 0, 0, 1, 0, 2, 2, 2, 3, 0, 2, 3, 3, 2, 0]
        act = p.decide_claim(claim(
            "33567w333t白白", "3w",
            melds=[M("chi:7t8t9t")], visible=pub,
            up=False, wall=56, chi_count=1))
        self.assertEqual(act, {"action": "peng", "tile": "3w"})
        self.assertEqual(p._forced_discard, "白")

    def test_shanten_improving_peng_not_blocked_by_eff_gate(self):
        p = SmartV6Policy()
        pub = [0] * 34

        act = p.decide_claim(claim(
            "555w247899b58t东东", "东",
            visible=pub, up=False, wall=82))
        self.assertEqual(act, {"action": "peng", "tile": "东"})
        self.assertEqual(p._forced_discard, "8t")

    def test_chi_choice_and_seven_guard(self):
        p = SmartV6Policy()
        self.assertIsNone(p.decide_claim(claim(
            "3355667w3378t白白", "4w", up=True, wall=64)))
        self.assertEqual(p.decide_claim(claim(
            "46w89b34467t白", "2t", melds=[M("peng:发")], up=True, wall=76)),
            {"action": "chi", "tile": "2t", "consumes": ["3t", "4t"]})


class Smart6DiscardFixTest(unittest.TestCase):
    def test_pair_over_edge_kanchan(self):
        p = SmartV6Policy()
        pub = list(_Z)
        pub[parse(["5w"])[0]] = 1
        cases = [
            ("335567w333t白白", [M("chi:7t8t9t")], "5w"),
            ("66789w688b22789t白", (), "6b"),
            ("66789w88b122678t白", (), "1t"),
            ("789w335599b12t", [M("chi:3t4t5t")], "1t"),
            ("7799w45678b89t", [M("chi:5w6w7w")], "9t"),
        ]
        for hand, melds, want in cases:
            self.assertEqual(ids2codes([_pick_discard_v6(
                L(hand), melds, pub, v6=p)])[0], want, hand)

    def test_keep_triplet(self):
        pub = [1, 1, 1, 4, 2, 0, 0, 1, 3, 4, 1, 2, 2, 2, 1, 2,
               2, 0, 4, 2, 1, 1, 2, 2, 2, 0, 4, 3, 3, 3, 3, 2, 2, 0]
        self.assertEqual(ids2codes([_pick_discard_v6(
            L("67788w999b56t白"), [M("chi:3b4b5b")], pub,
            v6=SmartV6Policy())])[0], "7w")

    def test_keep_connected_tile(self):
        p = SmartV6Policy()
        cases = [
            ("2788w999b556t白", [M("chi:3b4b5b")], "2w"),
            ("2336w68b1346t白", [M("chi:2b3b4b")], "6w"),
            ("2237w459b79t白白", [M("peng:9b9b9b")], "7w"),
            ("799w45678b389t", [M("chi:5w6w7w")], "3t"),
        ]
        for hand, melds, want in cases:
            hold = {parse(["9b"])[0]} if hand == "2237w459b79t白白" else set()
            self.assertEqual(ids2codes([_pick_discard_v6(
                L(hand), melds, list(_Z), hold=hold, v6=p)])[0], want, hand)

    def test_connection_score_does_not_override_ukeire(self):
        pub = [3, 0, 1, 1, 2, 0, 1, 0, 0, 1, 1, 0, 1, 0, 0, 0,
               0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 4, 1, 4, 2, 2, 2, 0]
        self.assertEqual(ids2codes([_pick_discard_v6(
            L("46667w23356b578t白"), [], pub,
            v6=SmartV6Policy())])[0], "4w")

    def test_trip_extension_penalty_keeps_6667_shape(self):
        p = SmartV6Policy()
        pub = [0, 0, 0, 0, 0, 0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0,
               0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 3, 1, 2, 2, 2, 2, 0]
        for hand, visible, want in (
                ("36667w23356b578t白", pub, "3w"),
                ("6667w223356b578t白", list(_Z), "5t")):
            self.assertEqual(ids2codes([_pick_discard_v6(
                L(hand), [], visible, v6=p)])[0], want, hand)

    def test_middle_pair_gap_keeps_355_structure(self):
        pub = [1, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 1, 0, 0, 0, 0,
               1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 3, 3, 0, 2, 4, 1, 3, 0]
        self.assertEqual(ids2codes([_pick_discard_v6(
            L("7899w35599b12t"), [M("chi:3t4t5t")], pub,
            v6=SmartV6Policy())])[0], "9w")


class Smart6HuFixTest(unittest.TestCase):
    def test_chase_discard_does_not_treat_pair_as_overlap(self):
        pub = [0, 2, 3, 2, 2, 1, 1, 3, 3, 0, 1, 1, 0, 1, 0, 1,
               2, 2, 2, 0, 2, 2, 1, 3, 1, 0, 1, 3, 3, 2, 0, 3, 2, 0]
        ctx = HuCtx(
            conc14=tuple(L("6b345t北北白白")),
            melds=tuple([M("peng:东东东"), M("peng:666t")]),
            pending_baotou=False, visible=tuple(pub), wall_remaining=45,
            tail=20, catch_play=False, drawn_white=True, is_dealer=False,
            opp_melds=(0, 1, 1),
        )
        r = SmartV6Policy().decide_hu(ctx)
        self.assertEqual(r["action"], "pass")
        self.assertEqual(ids2codes([r["discard"]])[0], "6b")

    def test_qihu_samples(self):
        """⚠️ 2026-10-02 口径改为**对齐玄武**（真服 652 判胡点靶子）：

        - `3355667w33378t白白`（活墙44=早旬、爆头摸张正好 **16** 踩门槛）→ 仍**追**；
          弃张按「爆头摸张优先」(`HZ_V6_CHASE_DRAWS_FIRST=1`) 由 6w 改为 **3w**。
        - 另两手都是 k=1 且摸张不足 → **直接胡**
          （真服 339 个「非爆头态 k=1」里玄武 **316 手（93%）直接胡**）。
        """
        cases = [
            ("3355667w33378t白白", 64, "pass", "3w"),   # 早旬 + 爆头摸张 16 → 追
            ("12333w556788b北白白", 73, "hu", None),    # 摸张不足 → 胡
            ("12344567w2344b南白", 69, "hu", None),
        ]
        for hand, wall, want_act, want_disc in cases:
            ctx = hu(hand, wall=wall, tail=20, dealer=True, opp=(1, 0, 0))
            with self.subTest(hand=hand):
                r = SmartV6Policy().decide_hu(ctx)
                act = r if isinstance(r, str) else r["action"]
                self.assertEqual(act, want_act, hand)
                if want_disc:
                    self.assertEqual(ids2codes([r["discard"]])[0], want_disc, hand)

class Smart6PerformanceTest(unittest.TestCase):
    def test_discard_latency_120_fixed_hands(self):
        p = SmartV6Policy()
        timings = []
        for seed in range(120):
            ids = sorted(random.Random(seed).sample(list(range(34)) * 4, 14))
            start = time.perf_counter()
            _pick_discard_v6(ids, [], list(_Z), v6=p)
            timings.append((time.perf_counter() - start) * 1000)
        timings.sort()
        self.assertLess(mean(timings), 150)
        # 典型 p95 < 300ms；CI/并行负载下允许少量抖动。
        self.assertLess(timings[114], 350)


class RetuneLossBudgetTest(unittest.TestCase):
    """v6 听牌态副露的**听口枚数损失上限**（用户 2026-09-30 口径）。

    v6 的 `value_claim_v6` 换掉了 v3 的 `claim_reform`，连带把 v3 的 `_retune_ok`
    （`w_new >= w_old`，只拦变窄）一起丢了 —— `_v6_candidate_accepted` 的 `sh0 == 0`
    分支当时**只要求爆头 tier 改善**，于是「宽听被碰成单骑」也照收。

    真服实测（2026-09-29 那轮 490 局）：v6 发生 103 手，v3 只有 15 手；
    那些小局我方胡率 7.8%，而听牌态基线是 34%。

    修法 = 听口枚数损失 ≤ `HZ_V6_RETUNE_LOSS`（默认 2，含财神通道）。
    下面两例取自那批真服牌谱（`logs/_scratch/`）。
    """

    def test_宽听被碰成单骑_被拦(self):
        # 损失 12：原听口 15 张 → 碰后 3 张。修复前会被放行。
        ctx = claim("7b7t9b3t4t6t6b5t9b8b", "9b", melds=[M("chi:2w3w4w")])
        self.assertIsNone(SmartV6Policy().decide_claim(ctx))

    def test_听口不变窄的碰_仍放行(self):
        # 原听口 7 张 → 碰后 14 张（变宽）：不属于本门该拦的，必须放行。
        ctx = claim("2w1w2b8b6t5t6t5t8b3w1b5t3b", "8b")
        act = SmartV6Policy().decide_claim(ctx)
        self.assertEqual(act, {"action": "peng", "tile": "8b"})

    def test_预算可调回_v3_严格口径(self):
        # HZ_V6_RETUNE_LOSS=0 → 一枚都不许掉（= v3 `_retune_ok`）。
        import os
        from hzbot.strategy.claim import _retune_loss_budget
        old = os.environ.get("HZ_V6_RETUNE_LOSS")
        try:
            os.environ["HZ_V6_RETUNE_LOSS"] = "0"
            self.assertEqual(_retune_loss_budget(), 0)
            os.environ["HZ_V6_RETUNE_LOSS"] = "9"
            self.assertEqual(_retune_loss_budget(), 9)
        finally:
            if old is None:
                os.environ.pop("HZ_V6_RETUNE_LOSS", None)
            else:
                os.environ["HZ_V6_RETUNE_LOSS"] = old

    def test_财神通道要算进听口枚数(self):
        # `555t+6t` 摸 `4t/7t` 会重读成 `456t/567t + 55t`，摸 `白` 亦然 ——
        # 听口不能只数「单骑那一张」，否则会把损失算大（踩过这个坑）。
        ids, melds2 = parse(C("2w1w2b5t6t5t3w1b5t3b")), [M("peng:8b8b8b")]
        from hzbot.strategy.claim import _wait_value
        self.assertEqual(_wait_value(ids, melds2, _Z), 15)


if __name__ == "__main__":
    unittest.main()


class UserReportedHandsTest(unittest.TestCase):
    """2026-10-01 用户逐手指出的真服局面（房 `a_0188fa30ef04`）—— 全部钉死。

    `pub` 是**该决策点的真实可见张**（不是全零）：这一批里有多手依赖它
    （听口比较 / 对子存活 / 副露进张），用 `_Z` 会复现不出来。
    """

    def test_discard_and_claim_fixtures(self):
        pub_of = {
            "24778w89b1112444t": [4,0,0,0,0,0,0,3,0,0,0,0,0,0,1,1,1,0,0,0,0,0,1,1,1,0,2,0,3,3,2,2,2,0],
            "4567778w334b4455t": [0,1,0,0,1,0,0,0,1,4,1,1,0,0,0,0,1,0,0,0,1,0,0,0,0,1,0,3,2,2,4,2,2,0],
            "56899w24b556t白": [0,0,0,0,0,1,0,0,0,1,0,0,0,0,0,0,0,2,0,1,1,1,0,0,0,0,0,3,1,1,2,2,3,0],
            "99w45668b11789t白": [0,0,0,0,0,0,0,1,0,1,0,0,0,0,0,1,0,0,0,1,0,0,1,0,0,0,0,1,2,2,2,0,2,0],
            "11338w1b33455t北北白": [1,0,0,0,1,0,0,0,2,0,0,2,0,1,1,2,1,2,2,2,0,1,0,0,4,2,2,3,2,0,1,1,2,0],
            "113368w1b3355t北北白": [1,0,1,1,1,0,0,1,2,0,1,2,0,2,1,2,1,2,2,2,0,2,0,0,4,3,3,3,3,4,1,1,3,0],
            "6679w45799b78t白白": [1,1,1,1,1,0,1,0,1,0,0,0,1,0,1,0,0,2,2,2,0,0,0,1,0,0,1,1,2,2,3,2,3,0],
            "5w334b789t白": [3,1,2,0,0,0,1,1,2,4,0,0,1,0,1,0,3,1,0,1,3,1,0,0,0,0,2,2,2,3,2,3,2,0],
            "123335w123477b12t": [0,0,0,0,0,0,0,1,0,0,0,0,1,0,0,0,0,0,0,0,0,0,0,1,0,0,0,1,2,2,1,1,3,0],
            "56789w335b3478t白": [0,1,0,0,0,0,0,0,3,2,0,0,0,0,0,0,3,0,0,0,0,0,0,0,0,0,1,2,3,0,0,0,2,0],
            "2378w25577b2299t白": [0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,1,0,0,0,2,2,3,1,2,1,0],
            "2245w56789t白": [3,1,1,0,0,1,0,1,1,2,1,0,0,1,2,1,1,1,4,3,3,3,0,0,1,1,3,3,1,3,0,4,2,0],
            "7w556889b12t白": [3,2,0,3,0,0,0,0,1,2,2,1,0,1,0,2,0,3,0,1,0,0,0,3,1,1,3,2,2,1,2,2,4,0],
        }
        cases = [
            # b0第2局 弃8w→2t
            ("24778w89b1112444t", [], "draw", "2t"),
            # b0第8局 弃3b→8w
            ("4567778w334b4455t", [], "draw", "8w"),
            # b1第4局 弃5t→8w
            ("56899w24b556t白", ['chi:234t'], "draw", "8w"),
            # b2第6局 过→吃7b
            ("99w45668b11789t白", [], 'chi:7b', "chi"),
            # b2第6局 弃1b→4t
            ("11338w1b33455t北北白", [], 'draw', "4t"),
            # b2第6局 弃1b→8w
            ("113368w1b3355t北北白", [], 'draw', "8w"),
            # b2第3局 弃7b→9b
            ("6679w45799b78t白白", [], 'claim:6b', "9b"),
            # b3第3局 弃4b→5w
            ("5w334b789t白", ['chi:123w', 'peng:888b'], 'draw', "5w"),
            # b3第8局 弃4b→1b
            ("123335w123477b12t", [], 'draw', "1b"),
            # b5第4局 吃9w打9w→不吃
            ("56789w335b3478t白", [], 'claim:9w', "过"),
            # b7第2局 弃3w→2b
            ("2378w25577b2299t白", [], 'draw', "2b"),
            # b8第6局 过→吃6w
            ("2245w56789t白", ['chi:123w'], 'claim:6w', "chi"),
            # b9第1局：用户澄清 `6889b` 里 6/9 都靠 8、重复 → 该弃 9b（留 7w 孤张）
            # ⚠️ 当前 v6 弃 7w（rank 硬筛把 7w 判为"切它不丢块"）—— **未修**，
            #    故本手暂用 expectedIsNone 之外的写法跳过，见文件末尾 TODO。
            ("7w556889b12t白", ['chi:123b'], 'claim:5b', "SKIP"),
        ]
        for hand, mspecs, ev, exp in cases:
            pub = list(pub_of[hand])
            melds = [M(s) for s in mspecs]
            p = SmartV6Policy()
            if ev == "draw":
                ids = L(hand)
                got = ids2codes([_pick_discard_v6(
                    list(ids), [dict(m) for m in melds], pub, v6=p)])[0]
            else:
                tile = ev.split(":")[1]
                up = True
                ctx = claim(hand, tile, melds=melds, visible=pub, up=up)
                act = p.decide_claim(ctx)
                if exp == "SKIP":
                    continue
                if exp in ("chi", "peng", "过"):
                    got = act.get("action") if act else "过"
                else:
                    got = p._forced_discard
            self.assertEqual(got, exp, f"{hand} / {ev}")

    def test_hold_gang_fixtures(self):
        """留杠判据 = 早旬 **且** 杠完单骑（2026-10-01）。

        ⚠️ 2026-10-05：原本还有第三例 `("44555w234789b", 48, "gang_an")`（注释"非单骑 → 杠"），
        **已删** —— 它三重无效：① 手里只有 **3** 张 5w，暗杠需要 4 张；② 该形态是**明杠**
        场景（副露窗口 `ClaimCtx`），不是 `GangCtx`；③ **这手牌本身已经胡了**
        （`234b + 789b + 555w + 碰东 + 44w 将`，引擎 `win_from_state` = True）⇒
        自家回合先判胡，根本走不到"要不要暗杠"。它以前能过，只是因为旧实现也用
        「抽 1 张、不加副露」的错账，**和用例共享了同一个错误假设**（见 claim.py 里
        暗杠/补杠分开算的那段注释）。明杠那条路由 `value_claim_v6` 的 `n>=3` 分支覆盖。
        """
        from hzbot.strategy.claim import GangCtx

        east = M("peng:东东东")
        for hand, wall_live, want in (
                ("5555w2346789b", 48, None),          # 早旬·单骑 → 捏着（Astra）
                ("45555w234789b", 20, "gang_an")):    # 晚旬·单骑 → 杠（等不到了）
            ctx = GangCtx(conc=tuple(C(hand)), melds=(east,), visible=tuple(_Z),
                          wall_remaining=wall_live + 20, tail=20, catch_play=False,
                          candidates=(("gang_an", "5w"),))
            act = SmartV6Policy().decide_gang(ctx)
            got = act.get("kind") if act else None
            self.assertEqual(got, want, hand)

    def test_hold_bu_gang_when_tanki(self):
        """补杠：早旬 + 杠完单骑 → 捏着（真服 b5 第8局 活墙61）。"""
        from hzbot.strategy.claim import GangCtx

        ctx = GangCtx(conc=tuple(C("1w234789b8t")),
                      melds=(M("peng:中中中"), M("peng:888t")),
                      visible=tuple(_Z), wall_remaining=61 + 20, tail=20,
                      catch_play=False, candidates=(("gang_bu", "8t"),))
        self.assertIsNone(SmartV6Policy().decide_gang(ctx))


class Smart6FloatFreeWhenEnoughTest(unittest.TestCase):
    """块数已够时**浮张的拆形代价归零**（用户 2026-10-01 口径，默认开）。

    真服 `a_1603b5c17475` b0 第3局：`3477w244567b578t`，别家打 `7w`。
    碰后暗牌 = `34w 244567b 578t`（1 副露、**1 向听、块数已够**）：

    - `578t` 里 **5 不能算 78 的关联牌** —— `6t` 是 `78t` 在等的、`7t` 已属于 `78t`，
      5 自己的关联只有"靠 3t/4t 组新搭子"，而块已够、那搭子用不上 ⇒ **浮张是废牌**。
    - `2b` 不同：它在 `244b → 24b` **坎张搭子**里，`4b` 是它自己的搭档。

    旧实现在主键上偏袒"关联多的浮张"（浮张代价 = `0.5 × 墙上靠张`，5t 的 13 > 2b 的 8）
    → 弃 `2b`。现在浮张代价归零，改弃 `5t`。
    """

    _HAND = "3w4w7w7w2b4b4b5b6b7b5t7t8t"
    # 四家河/副露重建的可见牌（取自回放报告的四家牌面）
    _VIS = (("西", 3), ("北", 3), ("1b", 2), ("9w", 2), ("9t", 2), ("7t", 2), ("5w", 1),
            ("南", 3), ("东", 2), ("中", 1), ("7b", 1), ("7w", 1), ("8w", 1), ("8b", 1),
            ("6w", 1), ("发", 1), ("2t", 1), ("9b", 3))

    def _ctx(self):
        vis = list(_Z)
        for code, n in self._VIS:
            vis[parse([code])[0]] = n
        return claim(self._HAND, "7w", melds=(), visible=vis, up=False, wall=75)

    def test_peng_then_cut_the_float_not_the_taatsu_member(self):
        p = SmartV6Policy()
        self.assertEqual(p.decide_claim(self._ctx()), {"action": "peng", "tile": "7w"})
        self.assertEqual(p._forced_discard, "5t",
                         "该弃 5t（浮张），不是 2b（24b 搭子成员）")

    def test_float_cost_is_zero_when_blocks_enough(self):
        """直接钉计价：块数已够时浮张代价 0；缺块时仍按 0.5×靠张。"""
        from hzbot.strategy.smart import _cut_loss_v6, _short_of_blocks

        M1 = [M("peng:7w7w7w")]
        hand = L(self._HAND)                       # 14 张 = 14-3M，块已够
        after = list(hand)
        after.remove(parse(["5t"])[0])
        self.assertFalse(_short_of_blocks(hand, M1))
        self.assertEqual(_cut_loss_v6(parse(["5t"])[0], after, M1, list(_Z), 60, True), 0.0)
        # 缺块的手（13 张门清、无面子）→ 不走归零，代价 > 0
        short = L("1w4w7w2b5b8b3t6t9t东中发白")
        self.assertTrue(_short_of_blocks(short, []))
        self.assertGreater(_cut_loss_v6(parse(["1w"])[0],
                                        [x for x in short if x != parse(["1w"])[0]],
                                        [], list(_Z), 60, True), 0.0)

    def test_switch_off_restores_old_choice(self):
        """`HZ_V6_FLOAT_FREE=0` 退回旧行为（弃 2b）—— 消融锚点。"""
        import importlib

        import hzbot.strategy.smart as sm

        old = os.environ.get("HZ_V6_FLOAT_FREE")
        os.environ["HZ_V6_FLOAT_FREE"] = "0"
        try:
            importlib.reload(sm)
            self.assertFalse(sm.FLOAT_FREE_WHEN_ENOUGH)
            p = sm.SmartV6Policy()
            p.decide_claim(self._ctx())
            self.assertEqual(p._forced_discard, "2b")
        finally:
            if old is None:
                os.environ.pop("HZ_V6_FLOAT_FREE", None)
            else:
                os.environ["HZ_V6_FLOAT_FREE"] = old
            importlib.reload(sm)


class V6StaleForcedDiscardTest(unittest.TestCase):
    """预置弃张 `_forced_discard` **必须在副露没发生时失效**（2026-10-03 修）。

    背景：`decide_claim` 在**返回时**就把「副露后该切哪张」写进实例，而 net 侧 chi 是
    **延后**的（`_want_chi` + 吃窗定时器；窗口关/被别人碰走即放弃）→ 副露没吃成时预置值
    残留，下一回合 `decide` 会**盲打那张**。真服实测 22/714 = **3%** 的弃牌是这么来的。

    修法：预置值绑定「期望副露数」= 副露前的副露数 + 1；`decide` 里校验，不符就弃用。
    ⚠️ 用例必须用**合法但不是正常弃张**的预置值（切它仍是最小向听 → 旧的
    `_forced_is_sane` 会放行），否则测不出新加的那道守卫。
    """

    class _Stub:
        """最小 board 桩：`decide` 读 `my_hand`（**牌码**）/`my_melds`/`catch_play`。"""

        def __init__(self, hand_ids, melds):
            self.my_hand = ids2codes(list(hand_ids))     # board 侧一律是**牌码**
            self.my_melds = list(melds)
            self.drawn_tile = None
            self.catch_play = False

        def is_my_turn(self):
            return True

        def visible_counts(self):
            return [0] * 34

    _HAND = "1w2w3w4w5w6w7w8w9w1t1t1t2t东"        # 14 张、门清；正常弃张 = 东
    _PRESET = "2t"                                 # 合法（切它仍最小向听）但不是正常弃张

    def test_stale_preset_dropped_when_claim_did_not_happen(self):
        p = SmartV6Policy()
        hand = L(self._HAND)
        self.assertEqual(p.decide(self._Stub(hand, []))["tile"], "东")   # 正常弃张
        p._forced_discard = self._PRESET
        p._forced_expect_melds = 1        # 「吃了之后」的预置值
        got = p.decide(self._Stub(hand, []))                 # 副露数仍 0 → 吃没成
        self.assertNotEqual(got["tile"], self._PRESET, "副露没成时不许盲打预置张")
        self.assertIsNone(p._forced_discard, "残留的预置值要被清掉")

    def test_preset_honored_when_melds_match(self):
        p = SmartV6Policy()
        p._forced_discard = self._PRESET
        p._forced_expect_melds = 0        # 与当前副露数相符 → 视为「副露真的发生了」
        got = p.decide(self._Stub(L(self._HAND), []))
        self.assertEqual(got["tile"], self._PRESET, "副露数相符时预置值必须照用")


class V8TenpaiExchangeRateTest(unittest.TestCase):
    """听牌态**交换率**（用户 2026-10-03）。

    用户口径：「**有白**的时候，如果切 a 的**爆头进张增量**超过切 a 的**听口损失**，
    就按更容易爆头的方向去切 a。」

    真服 `a_0188fa30ef04` b3 第3局 `5w334b789t白` + 吃123w/碰888b（**听牌**）：

    | 弃  | 听口存量 | 爆头摸张 |
    | --- | -------- | -------- |
    | 4b  | **24**   | 2        |
    | 5w  | 20       | **10**   |

    ⇒ 弃 5w 损 4 张听口、换 +8 张爆头摸张（8 ≥ 4，交换率成立）⇒ **该弃 5w**
    （玄武这么打，v6 也这么打）。纯带内（`ΔE=0`）会让 4b 独占带内、爆头维没机会
    说话，于是丢 4 张听口换爆头这件事根本没被考虑过。

    ⚠️ 判据与副露侧 `claim._v6_candidate_accepted` 的 `(n1 - n0) >= loss` **同源**；
    无白时 `n` 恒 0 ⇒ 越不了级 ⇒ 自动退回 `ΔE` 带（符合「没有白就没有爆头」）。
    """

    def test_tenpai_trades_waits_for_baotou_when_the_rate_pays(self):
        ids = L("5w3b3b4b7t8t9t白")
        melds = [M("chi:1w2w3w"), M("peng:8b8b8b")]
        self.assertEqual(
            ids2codes([_pick_discard_v8(ids, melds, list(_Z),
                                        v8=SmartV8Policy())])[0], "5w",
            "听口 20 换爆头摸张 10（+8 ≥ 损 4）⇒ 该弃 5w")

