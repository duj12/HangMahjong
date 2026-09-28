"""搭子精确切分（engine/blocks.py）回归。

两组断言：
1. **复合型读法**——旧贪心实现读错的那几个型，按标准牌效读法写死期望。
2. **穷举对拍**——独立的暴力枚举全部读法取 Σ RANK 最大，与 DFS 结果一致
   （验证记忆化/最优性没写错）。
"""
from __future__ import annotations

import random
import unittest

from hzbot.engine import blocks
from hzbot.engine.blocks import (FACE, FLOAT, KANCHAN, PAIR, PENCHAN, RYANMEN, Block)
from hzbot.engine.tiles import BAI, ids2codes, parse, suit_of


def _skeleton(conc_ids):
    """把读法归一成可比较的形状串，如 ``face:789b``（用牌码好看懂）。"""
    return blocks.format_blocks(blocks.decompose(conc_ids))


class CompoundShapeTest(unittest.TestCase):
    """复合型：同一组牌有多个读法，必须取标准牌效读法而非贪心读法。"""

    CASES = (
        # 旧贪心 → face 345t + 孤张 4t；标准 → 两面 34 + 两面 45
        ("3t4t4t5t", "ryanmen:3t4t ryanmen:4t5t"),
        # 旧贪心 → 对子 22 + 对子 33；标准 → 两面 23 + 两面 23
        ("2t2t3t3t", "ryanmen:2t3t ryanmen:2t3t"),
        # 三面张
        ("4t5t5t6t6t7t", "ryanmen:4t5t ryanmen:5t6t ryanmen:6t7t"),
        ("3t4t4t5t5t6t", "ryanmen:3t4t ryanmen:4t5t ryanmen:5t6t"),
        ("2t3t3t4t4t5t", "ryanmen:2t3t ryanmen:3t4t ryanmen:4t5t"),
        # 刻 + 两面（不该把 111 拆成 11 + 1x）
        ("1t1t1t2t3t4t5t", "face:1t1t1t ryanmen:2t3t ryanmen:4t5t"),
        # 成型面子：789 必须读成面子（RANK face=10 < 两面+坎张=11.5 不构成拆它的理由——
        # 78+89 需要两张 8，这里只有一张）
        ("7b8b9b", "face:7b8b9b"),
        # 3456 是两面+两面（标准），不是 345 + 孤张 6
        ("3t4t5t6t", "ryanmen:3t4t ryanmen:5t6t"),
    )

    def test_compound_readings(self):
        for hand, want in self.CASES:
            with self.subTest(hand=hand):
                self.assertEqual(_skeleton(parse(hand)), want)

    def test_edge_taatsu_not_read_as_ryanmen(self):
        # 12 / 89 是边张，不是两面
        self.assertEqual(blocks.decompose(parse(["1t", "2t"]))[0].kind, PENCHAN)
        self.assertEqual(blocks.decompose(parse(["8t", "9t"]))[0].kind, PENCHAN)
        # 13 是坎张
        self.assertEqual(blocks.decompose(parse(["1t", "3t"]))[0].kind, KANCHAN)
        # 23 是两面
        self.assertEqual(blocks.decompose(parse(["2t", "3t"]))[0].kind, RYANMEN)

    def test_joker_excluded_from_split(self):
        # 财神不参与切分：55b + 白白 与 55b 的读法一致（白张数对候选间排序无影响）
        self.assertEqual(_skeleton(parse(["5b", "5b", "白", "白"])),
                         _skeleton(parse(["5b", "5b"])))


class V6DecomposeTest(unittest.TestCase):
    def test_face_before_ryanmen_pair(self):
        got = blocks.format_blocks(
            blocks.decompose_v6(parse(["7w", "8w", "9w", "9w"])))
        self.assertEqual(got, "face:7w8w9w float:9w")

    def test_pair_splits_into_kanchan(self):
        got = blocks.format_blocks(
            blocks.decompose_v6(parse(["3b", "5b", "5b", "9b", "9b"])))
        self.assertEqual(got, "kanchan:3b5b float:5b pair:9b9b")

    def test_every_isolated_neighbor_uses_pair_as_taatsu(self):
        for suit in "wbt":
            base = {"w": 0, "b": 9, "t": 18}[suit]
            for y in range(9):
                for d in (-2, -1, 1, 2):
                    x = y + d
                    if not 0 <= x < 9:
                        continue
                    tiles = [base + x, base + y, base + y]
                    got = blocks.decompose_v6(tiles)
                    with self.subTest(suit=suit, x=x + 1, y=y + 1):
                        self.assertEqual(
                            [b.kind for b in got].count(blocks.FLOAT), 1)
                        self.assertEqual(
                            [b.kind for b in got].count(blocks.PAIR), 0)
                        self.assertEqual(sum(
                            b.kind in (blocks.RYANMEN, blocks.KANCHAN,
                                       blocks.PENCHAN) for b in got), 1)


class BruteForceExactnessTest(unittest.TestCase):
    """独立暴力枚举对拍：DFS 的 Σ RANK 必须等于全部读法的最大值。"""

    @staticmethod
    def _all_readings(tiles):
        tiles = sorted(t for t in tiles if t != BAI)
        if not tiles:
            yield ()
            return
        i = tiles[0]
        rest = tiles[1:]
        honor = suit_of(i) is None
        lo = i % 9
        branches = [(FLOAT, (i,), ())]
        if not honor and lo <= 6 and i + 1 in rest and i + 2 in rest:
            branches.append((FACE, (i, i + 1, i + 2), (i + 1, i + 2)))
        if rest.count(i) >= 2:
            branches.append((FACE, (i, i, i), (i, i)))
        if rest.count(i) >= 1:
            branches.append((PAIR, (i, i), (i,)))
        if not honor and lo <= 7 and i + 1 in rest:
            branches.append((PENCHAN if lo in (0, 7) else RYANMEN, (i, i + 1), (i + 1,)))
        if not honor and lo <= 6 and i + 2 in rest:
            branches.append((KANCHAN, (i, i + 2), (i + 2,)))
        for kind, tl, drop in branches:
            r2 = list(rest)
            for d in drop:
                r2.remove(d)
            for sub in BruteForceExactnessTest._all_readings(r2):
                yield (Block(kind, tl),) + sub

    def test_rank_sum_is_optimal(self):
        random.seed(20260912)
        for _ in range(200):
            n = random.randint(2, 7)
            tiles = [random.randrange(0, 9) for _ in range(n)]      # 单花色，控制枚举规模
            if random.random() < 0.3:
                tiles += [random.randrange(27, 33)]
            ids = sorted(tiles)
            want = max(blocks.rank_sum(r) for r in self._all_readings(ids))
            with self.subTest(ids=ids2codes(ids)):
                self.assertAlmostEqual(blocks.rank_sum(blocks.decompose(ids)), want)

    def test_v6_shape_vector_is_optimal(self):
        random.seed(20260928)
        for _ in range(200):
            n = random.randint(2, 7)
            tiles = [random.randrange(0, 9) for _ in range(n)]
            if random.random() < 0.3:
                tiles += [random.randrange(27, 33)]
            ids = sorted(tiles)
            want = max(blocks._v6_shape(r) for r in self._all_readings(ids))
            with self.subTest(ids=ids2codes(ids)):
                self.assertEqual(
                    blocks._v6_shape(blocks.decompose_v6(ids)), want)


class ProperCountTest(unittest.TestCase):
    """真搭子计数（不含孤张）+ 副露面子计入。"""

    def test_float_excluded_from_proper(self):
        bs = blocks.decompose(parse(["1t", "2t", "3t", "5b"]))
        self.assertEqual(len(blocks.proper_blocks(bs)), 1)          # 只有 face
        self.assertEqual(blocks.proper_count(bs), 1)

    def test_melds_count_as_proper(self):
        ids = parse(["1t", "2t", "3t"])
        self.assertEqual(blocks.proper_count(blocks.decompose(ids)), 1)
        self.assertEqual(blocks.proper_count(blocks.decompose(ids), [{"kind": "peng"}] * 2), 3)


class NarrowCandidatesTest(unittest.TestCase):
    """真搭子 > 5 → 收窄到「最差的几搭 + 全部孤张」；未超额不触发。"""

    def test_over_blocks_narrows_to_weakest(self):
        # 2 面子 + 对子 99b + 对子 55b + 两面 67t + 坎张 24t = 6 真搭子
        ids = parse(["1w", "2w", "3w", "4w", "5w", "6w", "9b", "9b",
                     "5b", "5b", "6t", "7t", "2t", "4t"])
        self.assertEqual(set(ids2codes(blocks.narrowed_candidates(ids))), {"2t", "4t"})

    def test_over_blocks_narrows_edge_taatsu(self):
        ids = parse(["1w", "2w", "3w", "4w", "5w", "6w", "9b", "9b",
                     "5b", "5b", "6t", "7t", "1t", "2t"])
        self.assertEqual(set(ids2codes(blocks.narrowed_candidates(ids))), {"1t", "2t"})

    def test_floats_do_not_count_as_blocks(self):
        # 5 真搭子（3 面子 + 两面 + 孤张 5t/9w/中）→ 未超额，不触发收窄。
        # 若把孤张也算搭子会误判超额 → 把候选砍到 {9w,中}（会切中而非 8b），与
        # test_discard_order.test_smart_equal_shanten_maximizes_ukeire 冲突。
        ids = parse(["1w", "2w", "3w", "4w", "5w", "6w", "7b", "8b", "9b",
                     "5t", "6t", "8b", "中", "9w"])
        self.assertEqual(blocks.proper_count(blocks.decompose(ids)), 5)
        self.assertIsNone(blocks.narrowed_candidates(ids))


class BonusOrderingTest(unittest.TestCase):
    """打分量取向（BONUS 单位＝进张「张」）：对碰 > 坎张 > 边张；孤张不参与（恒 0）。"""

    def _bonus(self, hand):
        return blocks.best_bonus(parse(hand))

    def test_pair_beats_kanchan_and_penchan(self):
        self.assertGreater(self._bonus(["5b", "5b"]), self._bonus(["2t", "4t"]))   # 对碰 > 坎张
        self.assertGreater(self._bonus(["5b", "5b"]), self._bonus(["1t", "2t"]))   # 对碰 > 边张
        self.assertGreater(self._bonus(["2t", "4t"]), self._bonus(["1t", "2t"]))   # 坎张 > 边张

    def test_taatsu_never_loses_to_lone_tiles(self):
        """任何搭子 ≥ 任何孤张——曾是错切的主因（拆坎张去留孤张字牌）。

        孤张价值是「留这张牌值多少」，搭子是「形状溢价」，两套语义混在一个和里就会反转。
        """
        for taatsu in (["1t", "2t"], ["2t", "4t"], ["2t", "3t"], ["2b", "3b"]):
            for lone in (["5t"], ["2t"], ["1t"], ["中"], ["9w"]):
                with self.subTest(taatsu=taatsu, lone=lone):
                    self.assertGreaterEqual(self._bonus(taatsu), self._bonus(lone))

    def test_pair_count_is_reading_independent(self):
        """对子按张数数，不受读法影响：`2234b` 里 22b 的对子 credit 不该被面子读法吃掉。"""
        self.assertEqual(blocks.pair_count(parse(["2b", "2b", "3b", "4b"])), 1)
        self.assertEqual(blocks.pair_count(parse(["2t", "2t", "3t", "3t"])), 2)
        self.assertEqual(blocks.pair_count(parse(["5b"] * 4)), 2)          # 四张＝两对
        self.assertEqual(blocks.pair_count(parse(["2b", "2b", "3b", "4b"])),
                         blocks.pair_count(parse(["2b", "2b", "3b"])))     # 3b/4b 不影响 22b


if __name__ == "__main__":
    unittest.main()
