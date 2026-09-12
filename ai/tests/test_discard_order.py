"""弃牌顺序回归：孤张字牌 → 一九 → 中张单张（用户口径）与向听不自损。

修复背景：同向听 tie-break 曾把“孤张字牌单张”价值估高（keep→后切），
导致该先切的字牌/一九被留下、先切了中张。
"""
from __future__ import annotations

import unittest

from hzbot.engine.eval_hand import shanten
from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.strategy.discard import pick_discard
from hzbot.strategy.smart import _eff_total, _pick_discard, _pick_discard_v3


def _effective(ids):
    from hzbot.engine.eval_hand import ukeire

    return sum(v["weight"] for v in ukeire(ids, [], visible=[0] * 34).values())


def _best_shanten_after_one_discard(ids):
    best = 8
    for t in set(ids):
        if t == BAI:
            continue
        a = list(ids)
        a.remove(t)
        if len(a) != 13:
            continue
        best = min(best, shanten(a, []).best)
    return best

# 3 面子 + 56t 搭子 + 中张单 8b + 一九单 9w + 孤张字牌 中（弃谁都 1 向听）
_HAND1 = ["1w", "2w", "3w", "4w", "5w", "6w", "7b", "8b", "9b",
          "5t", "6t", "8b", "中", "9w"]
# 3 面子 + 搭子 + 孤张字牌 中 + 一九单 9w + 中张单 5t（弃谁都同向听）
_HAND2 = ["1w", "2w", "3w", "4w", "5w", "6w", "7b", "8b", "9b",
          "2t", "3t", "9w", "中", "5t"]


class DiscardOrderTest(unittest.TestCase):
    def _keeps_best(self, d, ids, melds=()):
        after = list(ids)
        after.remove(d)
        return shanten(after, list(melds)).best

    def _ukeire(self, ids):
        return _effective(ids)

    def test_smart_equal_shanten_maximizes_ukeire(self):
        # 同向听候选里，必须挑“弃后进张数最大”的手（含 _HAND1 这类两 8b 成对的杂型）
        ids = parse(_HAND1)
        rows = []
        for t in set(ids):
            if t == BAI:
                continue
            a = list(ids)
            a.remove(t)
            if len(a) != 13:
                continue
            rows.append((shanten(a, []).best, a))
        mb = min(s for s, _ in rows)
        d = _pick_discard(ids, [], [0] * 34)
        after = list(ids)
        after.remove(d)
        self.assertEqual(shanten(after, []).best, mb)
        best_uke = max(self._ukeire(a) for s, a in rows if s == mb)
        self.assertEqual(self._ukeire(after), best_uke)

    def test_smart_cuts_honor_when_honor_terminal_middle_present(self):
        ids = parse(_HAND2)
        d = _pick_discard(ids, [], [0] * 34)
        self.assertEqual(ids2codes([d])[0], "中")

    def test_hz_also_cuts_lone_honor_first(self):
        ids = parse(_HAND1)
        self.assertEqual(ids2codes([pick_discard(ids)])[0], "中")

    def test_terminals_before_isolated_middle_when_no_honor(self):
        # 无字牌：一九孤张应比中张孤张先切（同为向听最优时）
        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7b", "8b", "9b",
                "2t", "3t", "9w", "5t", "8b"]
        ids = parse(hand)
        d = _pick_discard(ids, [], [0] * 34)
        self.assertNotEqual(ids2codes([d])[0], "5t")   # 不先切中张单
        after = list(ids)
        after.remove(d)
        self.assertEqual(shanten(after, []).best, _best_shanten_after_one_discard(ids))


class UkeireBlockTest(unittest.TestCase):
    """非听态同向听按“弃后有效进张数”最大化（5-block/进张取向）。"""

    def _ukeire(self, ids):
        from hzbot.engine.eval_hand import ukeire

        return sum(v["weight"] for v in ukeire(ids, [], visible=[0] * 34).values())

    def test_over_blocks_cuts_weakest_edge_taatsu(self):
        # 2 面子 + 将 99b + 三组搭子(23b/67b/12t) → 6 block over，应拆最弱边张搭 12t
        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "9b", "9b",
                "2b", "3b", "6b", "7b", "1t", "2t"]
        ids = parse(hand)
        d = _pick_discard(ids, [], [0] * 34)
        self.assertIn(ids2codes([d])[0], {"1t", "2t"})
        after = list(ids)
        after.remove(d)
        # 进张须达“同向听候选”里的最大值
        rows = []
        for t in set(ids):
            if t == BAI:
                continue
            a = list(ids)
            a.remove(t)
            if len(a) != 13:
                continue
            rows.append((shanten(a, []).best, a))
        mb = min(s for s, _ in rows)
        best_uke = max(self._ukeire(a) for s, a in rows if s == mb)
        self.assertEqual(self._ukeire(after), best_uke)


class ShapeTieBreakTest(unittest.TestCase):
    """进张数打平时按**搭子好坏**拆（不是按牌序）——两面 > 对碰 > 边/坎。

    修复背景：`_struct_score` 是逐张求和而非逐搭子比较，其存量项让「两张相邻中张」
    （一个坎张，仅 4 张进张）打分 ≈292、对子只有 96 → 排序层**系统性拆对子、留弱搭**。
    下面两手的 6 个候选弃张进张数**全部打平**，故完全由形状层决定。
    """

    # 2 面子 + 对子 99b + 对子 55b + 两面 67t + 坎张 24t = 6 真搭子 → 拆坎张
    H1 = ["1w", "2w", "3w", "4w", "5w", "6w", "9b", "9b", "5b", "5b", "6t", "7t", "2t", "4t"]
    # 同上，但最弱搭子是边张 12t → 拆边张
    H2 = ["1w", "2w", "3w", "4w", "5w", "6w", "9b", "9b", "5b", "5b", "6t", "7t", "1t", "2t"]

    def _min_shanten_candidates(self, ids):
        rows = []
        for t in set(ids):
            if t == BAI:
                continue
            a = list(ids)
            a.remove(t)
            if len(a) != 13:
                continue
            rows.append((shanten(a, []).best, t, a))
        best = min(r[0] for r in rows)
        return [(t, a) for s, t, a in rows if s == best]

    def _assert_pair_cut_ties_at_max(self, ids):
        """守住前提：**进张数最大的候选里同时包含「拆对子」的选法**。

        这正是旧键翻车的局面——进张数分不出高下，只能靠 `_struct_score` 拆，
        而它逐张求和（坎张 ≈292 分 vs 对子 96 分）必然去拆对子。
        主指标一变本用例就空转了，所以把它钉死。
        """
        rows = self._min_shanten_candidates(ids)
        effs = {t: _eff_total(a, [], [0] * 34) for t, a in rows}
        top = max(effs.values())
        top_cuts = [t for t, e in effs.items() if e == top]
        self.assertGreater(len(top_cuts), 1,
                           f"进张数不再打平（最大 eff={top} 只有 {len(top_cuts)} 个）——请重挑用例")
        pair_cuts = [t for t in top_cuts if ids.count(t) >= 2]
        self.assertTrue(pair_cuts, f"最大进张组里没有拆对子的候选（{ids2codes(top_cuts)}）——请重挑用例")

    def test_over_blocks_cuts_kanchan_not_pair(self):
        ids = parse(self.H1)
        self._assert_pair_cut_ties_at_max(ids)
        d = _pick_discard_v3(ids, [], [0] * 34)
        self.assertIn(ids2codes([d])[0], {"2t", "4t"})

    def test_over_blocks_cuts_penchan_not_pair(self):
        ids = parse(self.H2)
        self._assert_pair_cut_ties_at_max(ids)
        d = _pick_discard_v3(ids, [], [0] * 34)
        self.assertIn(ids2codes([d])[0], {"1t", "2t"})

    def test_pair_bonus_is_tile_equivalent(self):
        """对碰加成与进张同尺度（单位＝张）：一对 vs 一个坎张差 1.25 张当量。

        对子 1.5、坎张 0.25 —— 用户口径 2026-09-12：**对子只压过 1 张进张**（原来 2.5 会压 2 张，
        实测 #2 因此宁可拆两面留对子，判错）。
        """
        from hzbot.engine import blocks

        keep_pair = blocks.best_bonus(parse(["9b", "9b"]))
        keep_kanchan = blocks.best_bonus(parse(["2t", "4t"]))
        self.assertGreater(keep_pair, keep_kanchan)
        self.assertAlmostEqual(keep_pair - keep_kanchan, 1.25)

    def test_shape_key_disabled_falls_back(self):
        """HZ_SHAPE_KEY=0 → 退回旧字典序（A/B 对照臂），且开关确实改变行为。"""
        from unittest import mock

        import hzbot.strategy.smart as smart

        on = [smart._pick_discard_v3(parse(h), [], [0] * 34) for h in (self.H1, self.H2)]
        with mock.patch.object(smart, "SHAPE_KEY_ENABLED", False):
            off = [smart._pick_discard_v3(parse(h), [], [0] * 34) for h in (self.H1, self.H2)]
        for d in on + off:
            self.assertIsNotNone(d)
            self.assertNotEqual(d, BAI)          # 两种口径都永不出财神
        self.assertNotEqual(on, off)             # 开关有效：退役口径在这两手上会拆对子


class UserJudgedFixtureTest(unittest.TestCase):
    """用户逐手判定的弃张靶（2026-09-12，共 40 例）。

    来源：从随机手里筛出「同向听、进张打平或接近、新旧口径分歧」的局面，逐例人工判定该切哪张。
    全部无财神、便于核对。**这是本层唯一有意义的验收标准**——胜率 A/B 的信噪比根本测不出
    这类微调（n=4000/臂时 CI 仍有 ±1.1 分/局）。

    当前口径：`进张 + 1.5×对子数 − 0.25×靠张(存量)`，破平键＝弃张优先级 → 自持靠张 → 结构分，
    5 搭收窄默认关。得分 **35/40**（原始 v3 15/32，只对子 35/40）。
    """

    # 原始触发用例（第一批，2026-09-12 早）：六搭超额时拆最弱搭、不拆对子
    ORIG = (
        ("1w2w3w4w5w6w9b9b5b5b6t7t2t4t", {"2t", "4t"}),
        ("1w2w3w4w5w6w9b9b5b5b6t7t1t2t", {"1t", "2t"}),
        ("1w2w3w4w5w6w9b9b2b3b6b7b1t2t", {"1t", "2t"}),
    )

    # 字牌翻切 + 高向听判定（第一批 10 例 + 第二批 7 例 + 手牌 A/B）
    MAIN = (
        ("3w4w4w5w6w8w9w6b6b7b1t8t9t东", "东"),
        ("1w6w7w4b5b6b6b4t5t5t6t北北北", "1w"),
        ("6w6w8w2b2b3b4b4t7t8t8t东西北", "东"),
        ("1w1w8w4b8b1t3t3t4t4t5t7t8t9t", "1t"),
        ("4w4w5w5w7w1b9b9b1t6t6t7t8t东", "东"),
        ("4w9w9w2b8b8b1t1t2t4t9t南北中", "南"),
        ("6w9w3b4b4b7b7b8b3t4t4t6t东南", "东"),
        ("3w5w5w6w7w7w2b5b8b3t9t东北中", "东"),
        ("1w3w3w3w5w1b3b5b8b2t3t4t6t9t", "9t"),
        ("7w8w2b3b6b7b8b8b3t8t9t东东西", "西"),
        ("1w2w3w3w4w6w1b3b1t2t6t8t8t9t", "9t"),
        ("1w3w7w3b4b6b7b8b8b1t3t7t9t9t", "8b"),
        ("2w2w3w6w7w8w9w1b2b3b4b5b6b6t", "9w"),
        ("1w3w5w7w7b8b9b1t3t4t5t6t西西", "1w"),
        ("1w2w7w2b4b5b7b8b8b3t7t8t8t9t", "8t"),
        ("4w7w8w9w1b2b3b5b7t7t8t9t发发", "7t"),
        ("5w6w8w9w1b2b5b6b7b1t3t5t6t7t", "9w"),
        ("1w1w2w3w3b4b5b1t2t3t6t7t7t8t", "7t"),
        ("2w3w5w7w1b3b6b7b7b9b3t7t8t9t", "9b"),
        ("2w3w3w5w7w8w8w9w2b3b7b5t9t发", "发"),
        ("1w2w5w7w6b8b9b1t2t2t3t5t6t北", "北"),
        ("1w3w6w8w9w5b6b6b7b2t3t6t9t西", "西"),
        ("2w3w9w1b2b3b3b9b1t2t3t4t6t发", "发"),
        ("2w4w6w9w2b4b7b7b8b9b2t4t9t东", "东"),
        ("1w2w3w3w7w8w2b3b7b9b2t4t5t北", "北"),
        ("1w3w8w9w1b2b2b3b7b8b1t9t东北", "东"),
        ("1w2w3w3w9w3b4b7b8b2t5t7t北中", "北"),
        ("3w5w7w8w1b7b8b4t5t5t6t9t东中", "东"),
        ("1w3w4w6w7w7w8w3b6b7b8t9t东发", "东"),
    )

    # 进张打平时的纯换张之争（#1 两种都算对，故取并集）
    TIE = (
        ("1w2w2w7w8w8w9w4b4b7b2t5t东东", {"1w", "2t"}),
        ("1w2w6w8w8w9w6b7b8b4t8t9t西西", {"9w"}),
        ("2w3w7w1b1b2b6b8b5t5t西西发发", {"7w"}),
        ("1w2w4w5w4b8b8b8b9b2t4t8t8t9t", {"9b"}),
        ("1w1w4w5w8w6b7b9b1t2t4t6t8t9t", {"9b"}),
        ("5w6w8w3b7b8b9b3t4t5t8t9t中中", {"8w"}),
        ("1w2w3w5w7w2b5b7b9b6t7t9t西西", {"9t"}),
        ("3w6w8w9w4b5b7b9b1t1t8t9t南南", {"9w"}),
    )

    # 已知未过（5 例）：都要动 `ukeire` 本身才能修 ——
    #   9t→1w / 8b→7t / 2b→8t：4 连形（6789）的待牌被 `ukeire` 重复计成进张；
    #   {1w,2t}→9w：`#2` 那手 88w9w 的 9w 该算多余；
    #   {7w}→2b：`#3` 那手 245b 的 2b 该算多余。
    # 用户 2026-09-12 明确「先不动 ukeire」，故记为已知差异而非回归。
    KNOWN_MISS = {"1w3w3w3w5w1b3b5b8b2t3t4t6t9t", "1w3w7w3b4b6b7b8b8b1t3t7t9t9t",
                  "1w2w2w7w8w8w9w4b4b7b2t5t东东",
                  "2w3w7w1b1b2b6b8b5t5t西西发发"}

    def test_original_over_blocks(self):
        """六搭超额：拆最弱搭（坎张/边张），不拆对子。"""
        for hand, want in self.ORIG:
            with self.subTest(hand=hand):
                self.assertIn(ids2codes([_pick_discard_v3(parse(hand), [], [0] * 34)])[0], want)

    def test_user_judged(self):
        bad, known = [], []
        for hand, want in self.MAIN:
            got = ids2codes([_pick_discard_v3(parse(hand), [], [0] * 34)])[0]
            if got != want:
                (known if hand in self.KNOWN_MISS else bad).append(f"{hand}: 要 {want} 得 {got}")
        for hand, want in self.TIE:
            got = ids2codes([_pick_discard_v3(parse(hand), [], [0] * 34)])[0]
            if got not in want:
                (known if hand in self.KNOWN_MISS else bad).append(f"{hand}: 要 {want} 得 {got}")
        self.assertEqual(bad, [], "非已知差异的误切：" + "; ".join(bad))

    def test_known_miss_count_unchanged(self):
        """盯住已知差异的**数量**：一旦有改动意外修好或打挂别的手，这里会响。"""
        miss = 0
        for hand, want in self.MAIN:
            got = ids2codes([_pick_discard_v3(parse(hand), [], [0] * 34)])[0]
            if got != want:
                miss += 1
        for hand, want in self.TIE:
            got = ids2codes([_pick_discard_v3(parse(hand), [], [0] * 34)])[0]
            if got not in want:
                miss += 1
        self.assertEqual(miss, 4, f"误切总数变了（{miss}，应为 4）——若确有改进请同步更新本数")


if __name__ == "__main__":
    unittest.main()
