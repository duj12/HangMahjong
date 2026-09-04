"""P4 前置：sim 快照 / 中途续跑单测。

- 中途（round 末尾前一步）快照 → from_snapshot → play_after 与整局直跑逐字节一致；
- 同快照不同策略组可续跑到底（rollout 用）；
- 确定性：同快照 + 同策略 → 同结果。
"""
from __future__ import annotations

import random
import unittest
from dataclasses import replace

from hzbot.engine.tiles import ids2codes
from hzbot.sim import game as G
from hzbot.sim.game import TAIL_TILES, _can_win, play_round
from hzbot.strategy.hz import HzPolicy
from hzbot.strategy.smart import SmartPolicy


class ResumeTest(unittest.TestCase):
    def _policies(self, cls):
        return [cls() for _ in range(4)]

    def test_midround_resume_equals_full_run(self):
        checked = 0
        for seed in range(12):
            dealer = seed % 4
            for cls in (HzPolicy, SmartPolicy):
                ref = play_round(random.Random(seed), self._policies(cls), dealer=dealer)
                if ref.winner is None or ref.moves < 2:
                    continue
                limit = ref.moves - 1          # 在制胜一手前一步做快照
                g = G._Game(random.Random(seed), self._policies(cls), dealer, 0, TAIL_TILES)
                seat = g.dealer
                while g.moves < limit:
                    r = g._one_iteration(seat, False)
                    if isinstance(r, tuple) or r == "draw_end":
                        break
                    seat = r
                    if g.wall.remaining() <= g.tail:
                        break
                snap = g.snapshot()
                res = G._Game.from_snapshot(snap, self._policies(cls)).play_after(seat)
                self.assertEqual(res.winner, ref.winner)
                self.assertEqual(res.delta, ref.delta)
                self.assertEqual(res.winner_detail, ref.winner_detail)
                self.assertEqual(res.reason, ref.reason)
                checked += 1
        self.assertGreater(checked, 0)

    def test_resume_deterministic_same_snapshot(self):
        for seed in (3, 8):
            dealer = seed % 4
            ref = play_round(random.Random(seed), self._policies(HzPolicy), dealer=dealer)
            if ref.winner is None or ref.moves < 2:
                continue
            g = G._Game(random.Random(seed), self._policies(HzPolicy), dealer, 0, TAIL_TILES)
            seat = g.dealer
            while g.moves < ref.moves - 1:
                r = g._one_iteration(seat, False)
                if isinstance(r, tuple) or r == "draw_end":
                    break
                seat = r
            snap = g.snapshot()
            a = G._Game.from_snapshot(snap, self._policies(HzPolicy)).play_after(seat)
            b = G._Game.from_snapshot(snap, self._policies(HzPolicy)).play_after(seat)
            self.assertEqual((a.winner, a.delta, a.moves), (b.winner, b.delta, b.moves))

    def test_resume_other_policies_run_to_end(self):
        # 同快照换策略组（rollout 场景）也能打到底、不抛错
        for seed in (1, 5):
            dealer = seed % 4
            ref = play_round(random.Random(seed), self._policies(SmartPolicy), dealer=dealer)
            g = G._Game(random.Random(seed), self._policies(SmartPolicy), dealer, 0, TAIL_TILES)
            seat = g.dealer
            limit = max(1, ref.moves - 2)
            while g.moves < limit:
                r = g._one_iteration(seat, False)
                if isinstance(r, tuple) or r == "draw_end":
                    break
                seat = r
                if g.wall.remaining() <= g.tail:
                    break
            snap = g.snapshot()
            res = G._Game.from_snapshot(snap, self._policies(HzPolicy)).play_after(seat)
            self.assertIn(res.reason, ("tsumo", "draw"))

    def test_postdraw_resume_equals_full_run(self):
        """MC 用的续跑形态：把下一张该摸的牌先塞进手（已摸完态）→ post_draw 续打，
        与整局直跑逐字节一致（这是 rollout 估值的地基）。"""
        checked = 0
        for seed in range(10):
            dealer = seed % 4
            for cls in (HzPolicy, SmartPolicy):
                ref = play_round(random.Random(seed), self._policies(cls), dealer=dealer)
                if ref.winner is None or ref.moves < 3:
                    continue
                # 快照取“制胜前 2 步”：此刻下一步摸牌必非制胜张（否则会提前结束）
                g = G._Game(random.Random(seed), self._policies(cls), dealer, 0, TAIL_TILES)
                seat = g.dealer
                while g.moves < ref.moves - 2:
                    r = g._one_iteration(seat, False)
                    if isinstance(r, tuple) or r == "draw_end":
                        break
                    seat = r
                snap = g.snapshot()
                if not snap.wall_tiles:
                    continue
                top = snap.wall_tiles[-1]                      # seat 下一步本应摸的牌
                conc = list(snap.seats[seat].conc) + [ids2codes([top])[0]]
                if _can_win(conc, list(snap.seats[seat].melds)):
                    continue          # 兜底：“摸即胡”不是 MC 决策点
                ss = list(snap.seats)
                ss[seat] = replace(ss[seat], conc=tuple(conc))
                pdsnap = replace(snap, wall_tiles=snap.wall_tiles[:-1], seats=tuple(ss))
                res = G._Game.from_snapshot(pdsnap, self._policies(cls)) \
                    .play_after(seat, post_draw=True)
                self.assertEqual(res.winner, ref.winner)
                self.assertEqual(res.delta, ref.delta)
                self.assertEqual(res.winner_detail, ref.winner_detail)
                self.assertEqual(res.reason, ref.reason)
                checked += 1
        self.assertGreater(checked, 0)


if __name__ == "__main__":
    unittest.main()
