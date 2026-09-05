"""弃牌顺序回归：孤张字牌 → 一九 → 中张单张（用户口径）与向听不自损。

修复背景：同向听 tie-break 曾把“孤张字牌单张”价值估高（keep→后切），
导致该先切的字牌/一九被留下、先切了中张。
"""
from __future__ import annotations

import unittest

from hzbot.engine.eval_hand import shanten
from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.strategy.discard import pick_discard
from hzbot.strategy.smart import _pick_discard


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


if __name__ == "__main__":
    unittest.main()
