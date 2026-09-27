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
| §9 | 早旬弃胡追爆头 | `HZ_V6_EARLY_CHASE`（**默认关**） |

⚠️ **本文件分批写**：批 1（§3/§5/§8，弃牌评分）已实现，下面对应的用例是活的；
§1/§2/§4/§6/§7/§9 的开关**已声明但尚未接线**，它们的用例等实现后再补。
"""
from __future__ import annotations

import random
import unittest

from hzbot.engine import blocks
from hzbot.engine.tiles import parse, ids2codes
from hzbot.strategy.smart import (SmartV3Policy, SmartV6No3, SmartV6No5, SmartV6No8,
                                  SmartV6Policy, _cut_loss_v6, _pick_discard_v3,
                                  _pick_discard_v6, _primary_score, _primary_score_v6)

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
        p.connect_w = 0.0         # v3 里 _connection_score 排在 tiebreak 末位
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
        self.assertEqual(
            ids2codes([_pick_discard_v6(list(ids), self._MELDS, list(_Z),
                                        v6=SmartV6No5())])[0], "9b")

    def test_penalty_is_what_flips_it(self):
        """单独调 `trip_wait_penalty` 就能翻转 —— 隔离出 §5 的因果。

        边界在 **2**：9b 的听口存量 18、7w 是 17，罚 1 张时两边打平（17 = 17），
        随后按 v3 的 `cut_priority` 破平 —— `9b`(4) > `7w`(2) 所以仍是 9b。
        要真正翻转需要罚到 `18 − p < 17`，即 p ≥ 2。
        """
        ids = L(self._HAND)
        for penalty, want in ((0, "9b"), (1, "9b"), (2, "7w"), (5, "7w")):
            p = SmartV6Policy()
            p.trip_wait_penalty = penalty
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
        """两例都靠 §8 翻正；关掉 §8 必须退回 v3。"""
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
            self.assertEqual(
                ids2codes([_pick_discard_v6(list(ids), melds, list(_Z),
                                            v6=SmartV6No8())])[0], v3_pick,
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


if __name__ == "__main__":
    unittest.main()
