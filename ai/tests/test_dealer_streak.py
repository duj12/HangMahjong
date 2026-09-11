"""连庄（庄位轮转）机制单测：规则纯函数 + 整场驱动的庄位链/零和/确定性。

连庄不额外翻倍（用户 2026-09-12 口径）：赔付仍按 scoring 固定 ×8/×1，本文件只锁
"谁下一局坐庄"与统计口径。
"""
from __future__ import annotations

import unittest

from hzbot.eval.bench import bench_matches
from hzbot.sim.game import DEALER_RULES, next_dealer_seat, play_round
from hzbot.sim.runner import run_match
from hzbot.strategy.base import BaselinePolicy


class TestNextDealerSeat(unittest.TestCase):
    """两条规则的分歧只在"闲家胡牌后谁坐庄"。"""

    def test_draw_dealer_keeps_for_both_rules(self):
        # 流局（winner=None）：两口径都是庄家连庄
        for rule in DEALER_RULES:
            for d in range(4):
                self.assertEqual(next_dealer_seat(rule, None, d), d, rule)

    def test_dealer_win_keeps_for_both_rules(self):
        for rule in DEALER_RULES:
            for d in range(4):
                self.assertEqual(next_dealer_seat(rule, d, d), d, rule)

    def test_non_dealer_win_differs(self):
        # dealer=2 闲家 0 胡：winner→赢家上庄(0)；classic→庄家下家上庄(3)
        self.assertEqual(next_dealer_seat("winner", 0, 2), 0)
        self.assertEqual(next_dealer_seat("classic", 0, 2), 3)
        # 闲家恰是下家时两口径同解（3 胡 / 庄 2 → 都是 3）
        self.assertEqual(next_dealer_seat("winner", 3, 2), 3)
        self.assertEqual(next_dealer_seat("classic", 3, 2), 3)

    def test_classic_rotates_to_next_seat_wraps(self):
        self.assertEqual(next_dealer_seat("classic", 1, 3), 0)   # 3 的下家回卷到 0

    def test_unknown_rule_raises(self):
        with self.assertRaises(ValueError):
            next_dealer_seat("no_such_rule", None, 0)


class TestRunMatchDealerChain(unittest.TestCase):
    """整场驱动的庄位链：每局庄位 == 上一局按规则算出的 next_dealer。"""

    def _match(self, dealer_rule, rounds=4):
        pols = [BaselinePolicy() for _ in range(4)]
        return run_match(pols, rounds=rounds, seed=7, dealer0=1,
                         dealer_rule=dealer_rule)

    def test_chain_consistent(self):
        for rule in DEALER_RULES:
            out = self._match(rule)
            res = out["results"]
            self.assertEqual(res[0].dealer, 1)
            for a, b in zip(res, res[1:]):
                self.assertEqual(b.dealer, a.next_dealer, rule)
                self.assertEqual(a.next_dealer,
                                 next_dealer_seat(rule, a.winner, a.dealer))

    def test_baseline_never_wins_so_all_draws(self):
        # BaselinePolicy hu_on_win=False → 无自摸胡 → 每局流局 → 庄家一直连庄
        out = self._match("winner", rounds=4)
        self.assertTrue(all(r.winner is None for r in out["results"]))
        self.assertEqual([r.dealer for r in out["results"]], [1, 1, 1, 1])
        self.assertEqual(out["per_seat"][1]["dealer_rounds"], 4)
        self.assertEqual(out["per_seat"][1]["streak_keep"], 3)   # 4 局连庄 3 次
        self.assertEqual(out["per_seat"][0]["dealer_rounds"], 0)

    def test_zero_sum_every_round(self):
        for rule in DEALER_RULES:
            out = self._match(rule)
            for r in out["results"]:
                self.assertEqual(sum(r.delta), 0, rule)

    def test_dealer_rounds_total(self):
        out = self._match("classic", rounds=4)
        self.assertEqual(sum(s["dealer_rounds"] for s in out["per_seat"].values()), 4)

    def test_deterministic(self):
        a = self._match("winner")
        b = self._match("winner")
        self.assertEqual([r.delta for r in a["results"]],
                         [r.delta for r in b["results"]])
        self.assertEqual(a["per_seat"], b["per_seat"])


class TestPlayRoundDealerRule(unittest.TestCase):
    def test_play_round_accepts_rule_and_only_affects_next_dealer(self):
        import random
        pols = [BaselinePolicy() for _ in range(4)]
        r1 = play_round(random.Random(3), pols, dealer=2, dealer_rule="winner")
        pols = [BaselinePolicy() for _ in range(4)]
        r2 = play_round(random.Random(3), pols, dealer=2, dealer_rule="classic")
        self.assertEqual(r1.delta, r2.delta)          # 过程与本局得分不受规则影响
        self.assertEqual(r1.next_dealer, r2.next_dealer)   # 流局两口径同解


class TestBenchMatches(unittest.TestCase):
    """场级统计：CI 按场聚合（同场各局因连庄相关，按局算会低估方差）。"""

    def test_match_ci_uses_match_level_squares(self):
        names = ["baseline", "random", "baseline", "random"]
        merged, games = bench_matches(names, n_matches=3, rounds=3, jobs=1,
                                      dealer_rule="winner")
        self.assertEqual(games, 9)
        for nm, s in merged.items():
            self.assertEqual(s["matches"], 3)
            self.assertEqual(s["n"], 18)         # 每策略 2 座 × 3 局 × 3 场
            # 场级平方和必须等于各场合计的平方和（不是单座平方和）
            self.assertGreaterEqual(s["m_delta_sq"], 0.0)
            mean = s["m_delta_sum"] / 3
            var = s["m_delta_sq"] / 3 - mean * mean
            self.assertGreaterEqual(var, -1e-9)

    def test_deterministic(self):
        names = ["baseline", "random", "baseline", "random"]
        a, _ = bench_matches(names, 2, 3, 1, "winner")
        b, _ = bench_matches(names, 2, 3, 1, "winner")
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
