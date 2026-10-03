"""v6（smart6）单测 —— v3 + 九条针对 Astra-0 复盘结论的改动。

口径来源：`bugs/` 的九份用户复盘（每份都带真实牌谱样例）；完整说明见 docs/STRATEGY §10。

九条与开关（**每条一个独立开关**，可单独消融）：

| § | 内容 | 开关 |
|---|---|---|
| §1 | 非听牌同级副露 | `HZ_V6_OPEN_SAME` |
| §2 | 吃法跨吃法比较 | `HZ_V6_CHI_BEST` |
| §3 | 对子 > 边坎 | `HZ_V6_PAIR_W` |
| §4 | 早旬暗刻留手 | `HZ_V6_HOLD_TRIP` |
| §5 | 刻子不拆 | `HZ_V6_TRIP_LOSS` / `HZ_V6_TRIP_WAIT_PENALTY` |
| §6 | 碰的对错 | `HZ_V6_PENG_GATE` |
| §7 | 七对/豪七 | `HZ_V6_SEVEN` |
| §8 | 保留有关联的牌 | `HZ_V6_CONNECT_W` |
| §9 | 早旬弃胡追爆头 | `HZ_V6_EARLY_CHASE`（**默认开，活墙 >= 44**） |

九条**全部已接线**（2026-09-27 一次写完）。
"""
from __future__ import annotations

import random
import unittest

from hzbot.engine import blocks
from hzbot.engine.tiles import BAI, parse, ids2codes
from hzbot.strategy.base import HuCtx
from hzbot.strategy.smart import (SmartV3Policy, SmartV6No1, SmartV6No3, SmartV6No4,
                                  SmartV6No5, SmartV6No6, SmartV6No8, SmartV6Policy,
                                  _cut_loss_v6, _pick_discard_v3, _pick_discard_v6,
                                  _primary_score, _primary_score_v6)


def _claim(conc_codes, tile, melds=(), visible=None, up=True, wall=84, tail=20,
           catch=False, cc=0, is_dealer=False):
    """`conc_codes` 收**码串列表**（与 `C()` 配套）。"""
    from hzbot.strategy.claim import ClaimCtx

    return ClaimCtx(conc=tuple(conc_codes), melds=tuple(melds),
                    tile=parse([tile])[0], visible=tuple(visible or _Z),
                    wall_remaining=wall, tail=tail, catch_play=catch,
                    up_player=up, chi_count=cc, is_dealer=is_dealer)


def _hu(hand, *, wall=84, tail=20, is_dealer=False, pending=False, drawn_white=False,
        catch=False):
    """`hand` 可传紧凑码串或 **id 列表**。

    ⚠️ `HuCtx.conc14` 要的是 **id**（`chase_baotou` 内部按 id 比较，含 `BAI`），
    传码串会让 `BAI not in ids` 恒成立 → 判胡路径静默退化成「直接胡」，
    等价类用例会**空转通过**。
    """
    codes = tuple(hand) if isinstance(hand, (list, tuple)) else L(hand)
    return HuCtx(conc14=codes, melds=(), pending_baotou=pending,
                 visible=tuple(_Z), wall_remaining=wall, tail=tail,
                 is_dealer=is_dealer, drawn_white=drawn_white, catch_play=catch)

_Z = [0] * 34


def L(s):
    """紧凑码串 -> id 列表（含字牌）。

    ⚠️ 必须展开**连写**：`test_v5.py` 的 `L()` 用 `[1-9][wbt]` 逐张匹配，
    在 `67788w` 这种连写上只会吃到 `7w`、把 6/7/8/8 全丢掉 —— 本文件的手牌
    都取自 `bugs/`，全是连写格式，照抄那个正则会**静默解析成残缺手牌**。
    """
    import re

    out = []
    for m in re.finditer(r"(\d+)([wbt])", s):
        out += [d + m.group(2) for d in m.group(1)]
    out += [c for c in s if c in "东南西北中发白"]
    return parse(out)


def C(s):
    """紧凑码串 -> **码串列表**（melds 的 tiles 要的是码串，不是 id）。"""
    return ids2codes(L(s))


def _melds(*runs):
    """`"chi:3b4b5b"` → `{"kind": "chi", "tiles": ["3b", "4b", "5b"]}`。"""
    out = []
    for grp in runs:
        kind, tiles = grp.split(":", 1)
        out.append({"kind": kind, "tiles": C(tiles)})
    return out


class V6FallbackTest(unittest.TestCase):
    """**最重要的回归网**：三条系数退回 v3 值后，v6 必须与 v3 逐字节一致。

    这条是「v6 = v3 + 可控增量」这个前提的锚点 —— 它一旦破了，后面所有 A/B 都不可信。
    """

    @staticmethod
    def _v3_equivalent():
        """把 §3/§5/§8 三项系数调回 v3 的值（其余 § 尚未接线，无需处理）。"""
        p = SmartV6Policy()
        p.pair_w = 1.5            # v3 = blocks.PAIR_VALUE
        p.trip_loss = 30          # v3 = blocks.FACE_LOSS
        p.trip_wait_penalty = 0   # v3 听牌分支没有这一项
        p.pair_wait_penalty = 0   # v3 听牌分支没有这一项
        p.connect_wait_penalty = 0
        p.connect_w = 0.0         # v3 里 _connection_score 排在 tiebreak 末位
        p.trip_extension_penalty = 0.0
        p.shape_decomp = False    # v3 使用通用 decompose，不使用 v6 先面子后搭子
        p.seven_enabled = False
        return p

    _HANDS = [
        "1w2w3w4w5w6w7b8b9b5t5t2t3t",      # 听牌（多面）
        "3355667w3378t白白",                # 听牌（含白）
        "67788w999b56t白",                  # 听牌 + 刻子（bugs/kezi+danqi）
        "789w335599b12t",                   # 听牌 + 对子/边坎（bugs/duizi>biankan）
        "2237w459b79t白白",                 # 一向听（bugs/qiecuo）
        "2336w68b1346t白",                  # 一向听（bugs/qiecuo）
        "1w1w3w3w5w5w7w7w9w9w2t2t5t",      # 七对承诺态
        "19w19b19t东1w1b1t白发白中",        # 全孤张
    ]

    def test_discard_equals_v3_when_coefficients_reverted(self):
        p = self._v3_equivalent()
        for s in self._HANDS:
            ids = L(s)
            self.assertEqual(
                _pick_discard_v6(list(ids), [], list(_Z), v6=p),
                _pick_discard_v3(list(ids), [], list(_Z)),
                f"退回 v3 系数后应逐字节一致: {s}")

    def test_discard_equals_v3_random_hands(self):
        """随机手牌上也要一致 —— 固定 8 手可能漏掉分支。"""
        p = self._v3_equivalent()
        bad = []
        for seed in range(150):
            ids = sorted(random.Random(seed).sample(list(range(34)) * 4, 14))
            if _pick_discard_v6(list(ids), [], list(_Z), v6=p) != \
                    _pick_discard_v3(list(ids), [], list(_Z)):
                bad.append(seed)
        self.assertEqual(bad, [], f"这些 seed 上 v6 与 v3 不一致: {bad[:10]}")

    def test_v6_none_degrades_to_v3(self):
        ids = L("67788w999b56t白")
        self.assertEqual(_pick_discard_v6(list(ids), [], list(_Z), v6=None),
                         _pick_discard_v3(list(ids), [], list(_Z)))

    @staticmethod
    def _all_off():
        """九个开关**全部**退回 v3 口径（含尚未被上面 `_v3_equivalent` 覆盖的那些）。"""
        p = V6FallbackTest._v3_equivalent()
        p.open_same_enabled = False
        p.chi_best_enabled = False
        p.hold_trip_enabled = False
        p.peng_gate_enabled = False
        p.early_chase_enabled = False
        return p

    _CLAIM_CTX_ARGS = dict(melds=(), visible=None, wall=60, tail=20, catch=False,
                           up=True, cc=0, is_dealer=False)

    def test_claim_equals_v3_when_all_off(self):
        """副露决策也要等价 —— §1/§2/§6/§7 全在 `decide_claim` 这条路上。"""
        p = self._all_off()
        v3 = SmartV3Policy()
        bad = []
        for seed in range(60):
            rng = random.Random(seed)
            ids = sorted(rng.sample(list(range(34)) * 4, 13))
            ctx = _claim(ids2codes(ids), ids2codes([rng.choice(ids)])[0],
                         up=bool(seed % 2), cc=0, is_dealer=bool(seed % 3 == 0))
            if v3.decide_claim(ctx) != p.decide_claim(ctx):
                bad.append(seed)
        self.assertEqual(bad, [], f"这些 seed 上副露决策与 v3 不一致: {bad[:10]}")

    def test_gang_equals_v3_when_all_off(self):
        """杠决策也要等价 —— §4 在 `value_gang` 里。"""
        from collections import Counter

        from hzbot.strategy.claim import GangCtx
        p = self._all_off()
        v3 = SmartV3Policy()
        bad = []
        for seed in range(60):
            rng = random.Random(seed + 9000)
            ids = sorted(rng.sample(list(range(34)) * 4, 14))
            cands = [("gang_an", ids2codes([t])[0])
                     for t, n in Counter(ids).items() if t != BAI and n >= 4]
            if not cands:
                continue
            ctx = GangCtx(conc=tuple(ids2codes(ids)), melds=(), visible=tuple(_Z),
                          wall_remaining=60, tail=20, catch_play=False,
                          candidates=tuple(cands))
            if v3.decide_gang(ctx) != p.decide_gang(ctx):
                bad.append(seed)
        self.assertEqual(bad, [], f"这些 seed 上杠决策与 v3 不一致: {bad[:10]}")

    def test_hu_equals_v3_when_all_off(self):
        """判胡决策也要等价 —— §9 经 `_k1_decision` 钩子。"""
        p = self._all_off()
        v3 = SmartV3Policy()
        bad = []
        for seed in range(60):
            rng = random.Random(seed + 7000)
            ids = sorted(rng.sample(list(range(34)) * 4, 14))
            ctx = _hu(ids, wall=60, tail=20, drawn_white=bool(seed % 2),
                      is_dealer=bool(seed % 3 == 0))
            if v3.decide_hu(ctx) != p.decide_hu(ctx):
                bad.append(seed)
        self.assertEqual(bad, [], f"这些 seed 上判胡与 v3 不一致: {bad[:10]}")


class V6TripLossTest(unittest.TestCase):
    """§5 刻子不拆（`bugs/kezi+danqi.txt`）。

    用户口径：「不需要为了多几张胡牌去拆刻子 …… 保留刻子也是为了单骑的形状，
    有爆头甚至杠爆的机会」。
    """

    # 用户样例：67788w999b56t白 + 吃345b —— v3 弃 9b 拆刻子，Astra 弃 7w
    _HAND = "67788w999b56t白"
    _MELDS = _melds("chi:3b4b5b")

    def test_cut_loss_distinguishes_trip_from_run(self):
        """v3 的 `blocks.cut_loss` 对**刻子和顺子同价**（都是 FACE_LOSS）—— 这是根因。"""
        ids = L(self._HAND)
        pub = list(_Z)
        for pick, want_v3, want_v6 in (("9b", 30.0, 60.0),     # 拆 999b 刻子
                                       ("7w", 30.0, 30.0)):     # 拆 678w 顺子
            t = parse([pick])[0]
            after = list(ids)
            after.remove(t)
            self.assertEqual(blocks.cut_loss(t, after + [t], pub), want_v3, pick)
            self.assertEqual(_cut_loss_v6(t, after, self._MELDS, pub, 60), want_v6, pick)

    def test_defaults_to_v3_cost_when_trip_loss_is_none(self):
        ids = L(self._HAND)
        t = parse(["9b"])[0]
        after = list(ids)
        after.remove(t)
        self.assertEqual(_cut_loss_v6(t, after, self._MELDS, list(_Z), None),
                         blocks.cut_loss(t, after + [t], list(_Z)))

    def test_keeps_triplet_in_tenpai(self):
        """听牌态的破刻子罚：v3 弃 9b（听口存量 18 > 7w 的 17）—— 只多 1 张就拆刻子。"""
        ids = L(self._HAND)
        self.assertEqual(ids2codes([_pick_discard_v3(list(ids), self._MELDS, list(_Z))])[0], "9b")
        self.assertEqual(
            ids2codes([_pick_discard_v6(list(ids), self._MELDS, list(_Z),
                                        v6=SmartV6Policy())])[0], "7w")
        # 关掉 §5 必须退回 v3 的选择
        # ⚠️ 2026-10-01：`smart6n5` 之外还有「不拆干净面子」那条（默认开），
        # 它同样会把 9b 挡下 —— 本用例要隔离的是 §5，故两边都关上。
        p5 = SmartV6No5()
        p5.break_face_w = False
        p5.tenpai_baotou = False      # 本用例隔离 §5：关掉「爆头潜力」项（2026-10-01 新增）
        self.assertEqual(
            ids2codes([_pick_discard_v6(list(ids), self._MELDS, list(_Z),
                                        v6=p5)])[0], "9b")

    def test_penalty_is_what_flips_it(self):
        """单独调 `trip_wait_penalty` 就能翻转 —— 隔离出 §5 的因果。

        这里把 §3/§8 的听牌罚一并置 0，只隔离 §5：
        9b 是 `18 − p`、7w 是 `17`，因此 p >= 2 即翻转。
        """
        ids = L(self._HAND)
        for penalty, want in ((0, "9b"), (1, "9b"), (2, "7w"), (5, "7w")):
            p = SmartV6Policy()
            p.trip_wait_penalty = penalty
            p.pair_wait_penalty = 0
            p.connect_wait_penalty = 0
            p.connect_w = 0.0
            p.break_face_w = False        # 隔离 §5：关掉「不拆干净面子」（见上个用例）
            p.tenpai_baotou = False       # 隔离 §5：关掉「爆头潜力」项
            self.assertEqual(
                ids2codes([_pick_discard_v6(list(ids), self._MELDS, list(_Z), v6=p)])[0],
                want, f"penalty={penalty}")


class V6PairWeightTest(unittest.TestCase):
    """§3 对子 > 边坎（`bugs/duizi>biankan.txt`）。

    用户口径：「只看进张数，不看对子带来的碰的自由度（可以碰三家，吃只能吃上家）」。
    """

    def test_pair_w_enters_primary_score(self):
        ids = L("789w335599b12t")
        melds = _melds("chi:3t4t5t")
        after = list(ids)
        after.remove(parse(["3b"])[0])
        t = parse(["3b"])[0]
        base = _primary_score(t, after, melds, list(_Z))
        bumped = _primary_score_v6(t, after, melds, list(_Z), None, pair_w=2.5)
        # 拆对子 3b 之后手里还剩几对 × 权重差
        self.assertAlmostEqual(bumped - base, (2.5 - 1.5) * blocks.pair_count(after), places=6)

    def test_pair_w_is_the_only_knob(self):
        """`pair_w` 调回 1.5 时 §3 完全消失（与 trip/connect 都无关）。"""
        ids = L("789w335599b12t")
        melds = _melds("chi:3t4t5t")
        after = list(ids)
        after.remove(parse(["3b"])[0])
        t = parse(["3b"])[0]
        self.assertAlmostEqual(
            _primary_score_v6(t, after, melds, list(_Z), None, pair_w=1.5),
            _primary_score(t, after, melds, list(_Z)), places=6)


class V6SevenEfficiencyTest(unittest.TestCase):
    """§7：七对只在普通牌效同级时接管；**打平时还要按「由内向外」破平**（2026-10-01）。"""

    def test_normal_route_wins_when_more_efficient(self):
        from hzbot.strategy.seven import pick_discard_seven_v5, seven_lock

        ids = L("6w5b6b55t66t77t中中中发白")
        self.assertTrue(seven_lock(ids))
        self.assertEqual(
            ids2codes([pick_discard_seven_v5(ids, list(_Z))])[0], "5b")
        self.assertEqual(
            ids2codes([_pick_discard_v6(ids, [], list(_Z),
                                        v6=SmartV6Policy())])[0], "发")

    def test_v5_order_breaks_efficiency_tie(self):
        from hzbot.strategy.seven import pick_discard_seven_v5, seven_lock

        ids = L("1w9w1b1b2b3b4b4b8t8t西中中白")
        seven_t = pick_discard_seven_v5(ids, list(_Z))
        self.assertTrue(seven_lock(ids))
        self.assertEqual(ids2codes([seven_t])[0], "3b")
        # ⚠️ 2026-10-01 口径变更：`(向听, 进张)` 打平时**不再无条件让七对接管** ——
        # 用户「保七对的时候也要看牌效 …… 进张平的情况，再按照**由内向外**的顺序」。
        # 「由内向外 / 筋牌留靠里」由 `blocks.cut_priority` 表达（字牌 > 1/9 > 2/8 > …）。
        # 本手向听1/进张15 的一组是 `1w 9w 2b 3b 西`，`西` 是最外侧 → 改弃 `西`。
        self.assertEqual(
            ids2codes([_pick_discard_v6(ids, [], list(_Z),
                                        v6=SmartV6Policy())])[0], "西")


class V6ConnectTest(unittest.TestCase):
    """§8 保留有关联的牌（`bugs/qiecuo.txt`）。

    用户口径：「在孤张和有关联的牌二择的时候，会去拆掉有关联的牌，留下纯孤张
    （因为周边靠张没有自己拿着的牌，枚数会更多）」。
    v3 里 `_connection_score` 排在 tiebreak **最后一位**，基本不起作用。
    """

    _HANDS = [
        ("2788w999b556t白", "chi:3b4b5b"),   # 用户样例：v3 弃 8w / Astra 弃 2w
        ("789w335599b12t", "chi:3t4t5t"),    # 用户样例：v3 弃 3b / Astra 弃 1t
    ]

    def test_connect_w_enters_primary_score(self):
        ids = L("2788w999b556t白")
        melds = _melds("chi:3b4b5b")
        t = parse(["8w"])[0]
        after = list(ids)
        after.remove(t)
        from hzbot.strategy.smart import _connection_score
        self.assertAlmostEqual(
            _primary_score_v6(t, after, melds, list(_Z), None, connect_w=1.0)
            - _primary_score_v6(t, after, melds, list(_Z), None, connect_w=0.0),
            _connection_score(after), places=6)

    def test_connect_w_flips_the_user_samples(self):
        """关 §8 且关闭 v6 新拆法后必须退回 v3；新拆法本身可独立改第二例。"""
        from hzbot.engine.tiles import parse as _p
        for hand, meldspec, v3_pick, v6_pick in (
                ("2788w999b556t白", "chi:3b4b5b", "8w", "2w"),
                ("789w335599b12t", "chi:3t4t5t", "3b", "1t")):
            melds = _melds(meldspec)
            ids = L(hand)
            self.assertEqual(
                ids2codes([_pick_discard_v3(list(ids), melds, list(_Z))])[0], v3_pick, hand)
            self.assertEqual(
                ids2codes([_pick_discard_v6(list(ids), melds, list(_Z),
                                            v6=SmartV6Policy())])[0], v6_pick, hand)
            if hand == "789w335599b12t":
                # ⚠️ 2026-10-01：`ukeire` 的自持改为**含副露**后（修"牌进副露→存量虚增"
                # 那个 bug），本手在「关 §8」臂上不再退回 v3 的 `3b`（改判 `1t`，
                # 与全量 v6 同）—— 即这手上 §8 已不是决定因素。第一例仍退回 v3。
                continue
            no_connect = SmartV6No8()
            no_connect.shape_decomp = False
            self.assertEqual(
                ids2codes([_pick_discard_v6(list(ids), melds, list(_Z),
                                            v6=no_connect)])[0], v3_pick,
                f"{hand}: 关掉 §8 应退回 v3")


class V6RegistryTest(unittest.TestCase):
    """策略名与 dispatch 接线（`main.py` / `bench.py` 的注册在别处钉）。"""

    def test_names_and_efficiency(self):
        self.assertEqual(SmartV6Policy.name, "smart6")
        self.assertEqual(SmartV6Policy().efficiency, "v6")
        for i, cls in enumerate((SmartV6No3, SmartV6No5, SmartV6No8), start=1):
            self.assertEqual(cls().efficiency, "v6")

    def test_switches_are_class_level(self):
        """开关必须**类级读 env** —— 每桌重建走 `type(policy)()`，实例级会丢。"""
        import importlib
        import os

        import hzbot.strategy.smart as sm
        old = {k: os.environ.get(k) for k in
               ("HZ_V6_PAIR_W", "HZ_V6_TRIP_LOSS", "HZ_V6_CONNECT_W")}
        try:
            os.environ.update({"HZ_V6_PAIR_W": "300", "HZ_V6_TRIP_LOSS": "99",
                               "HZ_V6_CONNECT_W": "50"})
            importlib.reload(sm)
            p = sm.SmartV6Policy()
            self.assertEqual(p.pair_w, 3.0)
            self.assertEqual(p.trip_loss, 99)
            self.assertEqual(p.connect_w, 0.5)
            q = type(p)()                     # 每桌重建
            self.assertEqual(q.pair_w, 3.0)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            importlib.reload(sm)


class V6ClaimTest(unittest.TestCase):
    """§1 同级副露 / §2 吃法比较 / §6 碰门（`bugs/baotou.txt` / `chicuo.txt` / `pengcuo.txt`）。"""

    def test_open_same_shanten_when_worth_it(self):
        """§1：非听牌同级吃，只要**进张不亏**就收（`bugs/baotou.txt` 的 `1b` 那手）。

        v3 的吃要求**严格推进向听**（吃分支没传 `allow_same_shanten`），所以过；
        v6 按「进张不亏」放行。
        """
        from hzbot.strategy.claim import ClaimCtx
        hand = "6667w223356b78t白"                       # 用户样例：v3 过 / Astra 吃 2b3b
        ctx = _claim(C(hand), "1b", up=True, wall=70)
        self.assertIsNone(SmartV3Policy().decide_claim(ctx))
        self.assertEqual(SmartV6Policy().decide_claim(ctx),
                         {"action": "chi", "tile": "1b", "consumes": ["2b", "3b"]})
        self.assertIsNone(SmartV6No1().decide_claim(ctx))

    def test_peng_gate_blocks_dead_tile(self):
        """§6：绝张不碰 —— `bugs/pengcuo.txt` 的 `8w` 那手。

        v3 的 `claim_reform` 碰分支**没有绝张检查**，会碰掉一对死牌并拆走 `999b` 刻子；
        Astra 过。可见张必须给真实的（河里已有两张 8w），全零 `pub` 下它不是绝张。
        """
        hand = "6788w999b56t白"
        pub = list(_Z)
        pub[parse(["8w"])[0]] = 2
        ctx = _claim(C(hand), "8w", melds=_melds("chi:3b4b5b"), visible=pub,
                     up=True, cc=1, wall=37)
        self.assertEqual(SmartV3Policy().decide_claim(ctx), {"action": "peng", "tile": "8w"})
        self.assertIsNone(SmartV6Policy().decide_claim(ctx))
        self.assertEqual(SmartV6No6().decide_claim(ctx), {"action": "peng", "tile": "8w"})

    def test_chi_best_compares_consumes(self):
        """§2 的机制 + §7 的保护 —— `bugs/chicuo.txt` 的 `3355667w3378t白白` 打 `4w`。

        这手值得说明：**Astra 是「过」**，而 v3 吃了 `3w/5w`（`chi_consumes` 的**首个通过项**；
        另一个吃法 `5w/6w` 的听口存量是 34 比它更好，却**从没被算过** —— 这就是 §2 要修的缺陷）。
        v6 在这手上也过。当前由“已听牌的小幅同级副露不值得开手”门拦住；
        即使关闭 §7，也不会为了多 1~2 张进张吃这一手。

        所以本用例钉两件事：① v3 的「首个通过即返回」确实取了较差的吃法；
        ② v6 端到端结果 = Astra。§2 的跨吃法比较本身在 `claim_reform` 内生效
        （`compare=True` 时收集全部吃法再取 `_chi_key` 最优），单测在此手上观察不到差异。
        """
        hand = "3355667w3378t白白"
        ctx = _claim(C(hand), "4w", up=True, wall=64)
        v3_act = SmartV3Policy().decide_claim(ctx)
        self.assertEqual(v3_act["consumes"], ["3w", "5w"], "v3 取首个通过项")
        self.assertIsNone(SmartV6Policy().decide_claim(ctx), "v6 = Astra 的过")
        # 关掉 §7 也一样；同级小增益仍不副露。
        off7 = SmartV6Policy()
        off7.seven_enabled = False
        # ⚠️ 2026-10-01 口径变更：听牌态副露新增「换听」门（听口至少多
        # `HZ_V6_RETUNE_LOSS`=2 张即可，见 `claim._tenpai_retune_enabled`）。
        # 本手实测：过 = 听 9 种/存量 27；吃后 = 听 10 种/**存量 34（+7）** ——
        # 远超门槛，属该吃。开着 §7 时仍过（上一行，与 Astra 一致）；此处钉的是
        # 关 §7 后的行为：吃，且取 §2 比较出的吃法。
        act7 = off7.decide_claim(ctx)
        self.assertEqual(act7, {"action": "chi", "tile": "4w", "consumes": ["3w", "5w"]})


class V6GangTest(unittest.TestCase):
    """§4 早旬暗刻留手（`bugs/gang.txt`）。"""

    def test_hold_trip_early(self):
        """早旬（活墙 ≥ `hold_trip_wall`）捏暗刻等摸白杠爆；Astra 也是留。

        用户原话：「如果牌墙还比较深，可以考虑先留着不暗杠，**等摸到白板**进行杠爆」
        —— 注意是「等着摸到」，**不要求手里已经有白**。
        """
        from hzbot.strategy.claim import GangCtx
        ctx = GangCtx(conc=tuple(C("45555w234789b")), melds=tuple(_melds("peng:东东东")),
                      visible=tuple(_Z), wall_remaining=52, tail=20, catch_play=False,
                      candidates=(("gang_an", "5w"),))
        self.assertEqual(SmartV3Policy().decide_gang(ctx), {"kind": "gang_an", "tile": "5w"})
        self.assertIsNone(SmartV6Policy().decide_gang(ctx))
        self.assertEqual(SmartV6No4().decide_gang(ctx), {"kind": "gang_an", "tile": "5w"})

    def test_gang_when_wall_shallow(self):
        """晚旬不走 §4，退回 v3 的「已听就杠」。"""
        from hzbot.strategy.claim import GangCtx
        ctx = GangCtx(conc=tuple(C("45555w234789b")), melds=tuple(_melds("peng:东东东")),
                      visible=tuple(_Z), wall_remaining=40, tail=20,  # 活墙 20 < 40
                      catch_play=False, candidates=(("gang_an", "5w"),))
        self.assertEqual(SmartV6Policy().decide_gang(ctx),
                         SmartV3Policy().decide_gang(ctx))


class V6EarlyChaseTest(unittest.TestCase):
    """§9 早旬弃胡追爆头（`bugs/qihu.txt`）—— 默认开，活墙 >= 44。"""

    def test_on_by_default(self):
        self.assertTrue(SmartV6Policy().early_chase_enabled)

    def test_early_chase_when_enabled(self):
        """`3355667w33378t白白` 摸 3t（活墙 44）：**2026-10-03 起 v3/v6/v8 同口径** ——
        2 白 + 早旬（活墙≥44）+ 进张够 → 都弃胡追（v6 的 `hu_align` 分叉已删）。"""
        ctx = _hu("3355667w33378t白白", wall=64, tail=20, is_dealer=True)
        self.assertEqual(SmartV3Policy().decide_hu(ctx)["action"], "pass")
        self.assertEqual(SmartV6Policy().decide_hu(ctx)["action"], "pass")
        p = SmartV6Policy()
        p.early_chase_enabled = True
        self.assertEqual(p.decide_hu(ctx)["action"], "pass")

    def test_catch_play_still_guards(self):
        """抓打圈必胡这道保护不受 §9 影响。"""
        ctx = _hu("3355667w33378t白白", wall=83, tail=20, catch=True)
        p = SmartV6Policy()
        p.early_chase_enabled = True
        self.assertEqual(p.decide_hu(ctx), "hu")


if __name__ == "__main__":
    unittest.main()
