"""net 活墙计数（2026-10-03）：**不能数自己的 `tile_drawn`**，要用可见事件推总摸牌。

真服事件流是私有的（门户 §2.1「私有信息：事件流只含自己的摸牌」），所以
`tile_drawn` 只有自己那 1/4 在流里；按它递减会让活墙每轮只掉 1 张（真实掉 4 张），
越往后越虚高（日志实测：第 6 次摸牌报 live=57，真值 ≈41；第 15 次报 48，真值 ≈5）。

恒等式（赛后真值 8 局 × 2338 个摸牌点逐点验证，零误差）：

    总摸牌 D = X(全场 tile_discarded 数) − (peng + chi 数) + (暗杠/补杠 数)
"""
from __future__ import annotations

import glob
import json
import os
import unittest

from hzbot.net.game_loop import wall_delta


def _ev(t, **kw):
    return {"type": t, **kw}


_CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "_replay_cache")


def _cache_files() -> list[str]:
    """赛后真值样例（不在库里时测试自动跳过）。"""
    if not os.path.isdir(_CACHE_DIR):
        return []
    return sorted(glob.glob(os.path.join(_CACHE_DIR, "a_5fdfeea2b728_*.json")))


def _assert_identity(case: unittest.TestCase, path: str) -> None:
    """把生产函数 `wall_delta` 跑在真实事件流上：每个摸牌点的 consumed 必须 == 真值摸牌数。"""
    events = {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    for blk in data.get("blocks") or []:
        for e in blk.get("events") or []:
            events[e.get("seq")] = e
    consumed = draws = 0
    checked = 0
    for seq in sorted(events):
        e = events[seq]
        t = e.get("type")
        if t == "round_ended":
            consumed = draws = 0
            continue
        if t == "tile_drawn":
            draws += 1                      # 真值：全场摸牌（赛后流四家都有）
            case.assertEqual(consumed, draws, f"{path} seq={seq}")
            checked += 1
            continue
        consumed += wall_delta(e)
    case.assertGreater(checked, 50, "样例太小，没验到东西")


class WallDeltaTest(unittest.TestCase):
    def test_discard_counts_claims_subtract_gangs_add(self):
        self.assertEqual(wall_delta(_ev("tile_discarded", tile="1w")), 1)
        self.assertEqual(wall_delta(_ev("tile_discarded", tile=None)), 0)
        self.assertEqual(wall_delta(_ev("peng")), -1)
        self.assertEqual(wall_delta(_ev("chi")), -1)
        # 明杠：占一张河牌（−1）+ 补摸一张（+1）→ 抵消
        self.assertEqual(wall_delta(_ev("gang", data={"kind": "ming"})), 0)
        # 暗杠 / 补杠：额外补摸一张、没有对应打出 → +1
        self.assertEqual(wall_delta(_ev("gang", data={"kind": "an"})), 1)
        self.assertEqual(wall_delta(_ev("gang", data={"kind": "bu"})), 1)
        # 其它事件不影响牌墙
        for t in ("tile_drawn", "pass", "timeout", "round_ended"):
            self.assertEqual(wall_delta(_ev(t)), 0)

    def test_identity_holds_on_real_replay(self):
        """恒等式在真服牌谱上逐点成立（赛后数据含四家摸牌，可当"真值"）。"""
        for path in _cache_files():
            with self.subTest(cache=os.path.basename(path)):
                _assert_identity(self, path)


class LiveWallTest(unittest.TestCase):
    """`_live_wall() = 快照锚 − 消耗量`（用一个最小桩把两个字段接起来）。"""

    def test_live_wall_uses_consumed_not_own_draws(self):
        from hzbot.net.game_loop import GamePlayer

        class _Stub:
            _wall_anchor = 83
            _wall_consumed = 0
            _own_draw_pending = 0

        s = _Stub()
        self.assertEqual(GamePlayer._live_wall(s), 83)
        for ev in (_ev("tile_discarded", tile="1w"), _ev("tile_discarded", tile="2w"),
                   _ev("peng"), _ev("tile_discarded", tile="3w"),
                   _ev("gang", data={"kind": "an"})):
            s._wall_consumed += wall_delta(ev)
        # 3 张打出 − 1 碰 + 1 暗杠 = 3（= 3 次摸牌）
        self.assertEqual(s._wall_consumed, 3)
        self.assertEqual(GamePlayer._live_wall(s), 80)

    def test_live_wall_clamped_at_zero(self):
        from hzbot.net.game_loop import GamePlayer

        class _Stub:
            _wall_anchor = 5
            _wall_consumed = 9
            _own_draw_pending = 0

        self.assertEqual(GamePlayer._live_wall(_Stub()), 0)


    def test_pending_own_draw_keeps_wall_honest(self):
        """我方**刚摸、尚未打出**那张：活墙要立刻 −1，且打出时不能重复扣。

        `wall_delta` 按"这一手结束"记账（我们的摸牌要等弃牌事件才 +1），而牌谱/真值是
        `tile_drawn` 一到就记 → 判胡那一刻两边恒差 +1（2026-10-03 实测 4/4 条正差）。
        `_own_draw_pending` 就是这个欠账：摸牌 +1、弃牌清零，与恒等式**交接不跳变**。
        """
        from hzbot.net.game_loop import GamePlayer

        class _Stub:
            _wall_anchor = 83
            _wall_consumed = 0
            _own_draw_pending = 0

        s = _Stub()
        self.assertEqual(GamePlayer._live_wall(s), 83)
        s._own_draw_pending = 1                     # 我方摸到一张，还没打出去
        self.assertEqual(GamePlayer._live_wall(s), 82)      # 立刻就少一张
        # 打出之后：恒等式 +1、欠账清零 → 仍是 82（交接不跳变、不重复扣）
        s._wall_consumed += wall_delta(_ev("tile_discarded", tile="1w"))
        s._own_draw_pending = 0
        self.assertEqual(GamePlayer._live_wall(s), 82)


if __name__ == "__main__":
    unittest.main()
