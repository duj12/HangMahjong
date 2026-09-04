"""P0 本地模拟器单测（python -m unittest discover -s tests）。

覆盖：确定性、发牌与墙底纪律、纯 baseline 流局、hz vs 基线区分度、
吃碰杠/抓打圈 等纪律的定向小场景。
"""
from __future__ import annotations

import random
import unittest

from hzbot.engine.tiles import parse
from hzbot.sim import game as G
from hzbot.sim.game import RoundResult, play_round
from hzbot.sim.wall import TAIL_TILES, Wall
from hzbot.strategy.base import BaselinePolicy, RandomPolicy
from hzbot.strategy.hz import HzPolicy


class _Dumb:
    """只出最后一张的桩策略（不胡不杠不碰），用于引擎纪律定向测试。"""

    name = "dumb"
    hu_on_win = False
    claims = False
    gangs = False

    def decide(self, board):
        if board.is_my_turn():
            return {"action": "discard", "tile": board.my_hand[-1]}
        return None


def _res(seed, policy_cls=HzPolicy):
    return play_round(random.Random(seed), [policy_cls() for _ in range(4)],
                      dealer=seed % 4)


class DeterminismTest(unittest.TestCase):
    def test_same_seed_same_result(self):
        a = _res(123)
        b = _res(123)
        self.assertEqual(a.winner, b.winner)
        self.assertEqual(a.delta, b.delta)
        self.assertEqual(a.reason, b.reason)
        self.assertEqual(a.winner_detail, b.winner_detail)

    def test_wall_deal_consumes_52(self):
        w = Wall(random.Random(7))
        self.assertEqual(len(w), 136)
        for _ in range(52):
            w.draw()
        self.assertEqual(w.remaining(), 84)


class FlowTest(unittest.TestCase):
    def test_all_baseline_never_win_and_draw(self):
        for seed in range(5):
            res = play_round(random.Random(seed), [BaselinePolicy() for _ in range(4)],
                             dealer=seed % 4)
            self.assertIsNone(res.winner)
            self.assertEqual(res.reason, "draw")
            self.assertLessEqual(res.wall_left, TAIL_TILES)
            self.assertEqual(res.delta, [0, 0, 0, 0])

    def test_hz_vs_random_hz_wins_sometimes(self):
        # 每个 seed：seat0=hz，其余 random；hz 应至少能自摸胡若干局
        hu = 0
        for seed in range(60):
            random.seed(seed)
            pols = [HzPolicy()] + [RandomPolicy() for _ in range(3)]
            res = play_round(random.Random(seed), pols, dealer=seed % 4)
            if res.winner == 0:
                hu += 1
        self.assertGreater(hu, 0)
        # random/baseline hu_on_win=False，模拟器不会替他们提交胡 → 永远不赢
        for seed in range(30):
            random.seed(seed)
            pols = [RandomPolicy() for _ in range(4)]
            res = play_round(random.Random(seed), pols, dealer=seed % 4)
            self.assertIsNone(res.winner)

    def test_random_reproducible_with_seed(self):
        r1 = []
        random.seed(5)
        for i in range(20):
            res = play_round(random.Random(100 + i), [RandomPolicy() for _ in range(4)], dealer=i % 4)
            r1.append((res.winner, res.reason))
        random.seed(5)
        r2 = []
        for i in range(20):
            res = play_round(random.Random(100 + i), [RandomPolicy() for _ in range(4)], dealer=i % 4)
            r2.append((res.winner, res.reason))
        self.assertEqual(r1, r2)


class DisciplineTest(unittest.TestCase):
    """抓打圈 / 财神不吃碰杠 / 绝张不碰 的引擎纪律（定向构造）。"""

    def _game_with_hands(self, hands, dealer=0):
        g = G._Game(random.Random(1), [_Dumb() for _ in range(4)], dealer, 1, TAIL_TILES)
        # 直接注入固定手牌，便于定向断言
        for i, h in enumerate(hands):
            g.seats[i].conc = list(h)
        return g

    def test_white_discard_sets_catch(self):
        g = self._game_with_hands([["白"] + ["1w"] * 12] + [["2b"] * 13] * 3)
        g._discard(0, "白")
        self.assertEqual(g.catch_discarder, 0)
        self.assertTrue(g.catch_active)

    def test_gang_structural_win_after_replacement(self):
        # 结构性判胡：暗杠(1组面子) + 补摸后 concealed 11 张能凑 3面子1将 → 杠上花应判胡
        # （与 net 侧 hu.win_from_state 默认 gang_extra_credit=True 的"判不出杠上花"差异在此校正）
        conc = ["2w", "3w", "4w", "5t", "6t", "7t", "2b", "3b", "4b", "东", "东"]
        melds = [{"kind": "gang_an", "tiles": ["1w", "1w", "1w", "1w"]}]
        self.assertTrue(G._can_win(conc, melds))

    def test_scan_claim_prefers_nearest_gang(self):
        g = self._game_with_hands([[None]] * 4, dealer=0)
        # seat0 打出 5b；seat1 有 3 张 → 明杠；seat2 有 2 张
        g.seats[0].conc = ["5b"] + ["1w"] * 12
        g.seats[1].conc = ["5b", "5b", "5b"] + ["1b"] * 10
        g.seats[2].conc = ["5b", "5b"] + ["1b"] * 11
        g._discard(0, "5b")
        self.assertEqual(g._scan_claim(), 1)

    def test_last_copy_claim_forbidden(self):
        # 绝张不碰：5b 已亮 2 张 + 自己 2 张 = 4 → 不碰
        g = self._game_with_hands([[None]] * 4, dealer=0)
        g.seats[0].conc = ["5b"] + ["1w"] * 12
        g.seats[1].conc = ["5b", "5b"] + ["1b"] * 11
        g.pub[parse(["5b"])[0]] = 2
        g._discard(0, "5b")
        self.assertIsNone(g._scan_claim())


class ChiConsumesTest(unittest.TestCase):
    def test_three_positions(self):
        from hzbot.sim.game import chi_consumes

        hand = ["3w", "4w", "6w", "7w"] + ["1b"] * 9
        got = set(chi_consumes("5w", hand))
        self.assertEqual(got, {("3w", "4w"), ("4w", "6w"), ("6w", "7w")})

    def test_edge_one_and_nine(self):
        from hzbot.sim.game import chi_consumes

        hand = ["1w", "2w", "8w", "9w"] + ["1b"] * 9
        self.assertEqual(set(chi_consumes("3w", hand)), {("1w", "2w")})
        self.assertEqual(set(chi_consumes("7w", hand)), {("8w", "9w")})

    def test_honor_and_white_not_chi(self):
        from hzbot.sim.game import chi_consumes

        hand = ["东", "中", "发", "白"] + ["1b"] * 9
        self.assertEqual(chi_consumes("白", hand), [])
        self.assertEqual(chi_consumes("东", hand), [])

    def test_missing_partner_no_chi(self):
        from hzbot.sim.game import chi_consumes

        hand = ["3w", "4w"] + ["1b"] * 11
        self.assertEqual(chi_consumes("6w", hand), [])  # 只缺一张 5w 的右搭


if __name__ == "__main__":
    unittest.main()
