"""net 手牌自洽门（2026-10-07）：真服偶发投递"事务中间态"快照 ⇒ 崩桌。

事故（1006 夜场自由对战 `logs/free_prod_1006_1741/run.log`，49 局）：**5 次**
`ValueError('conc 张数须为 13-3M，得 12 (M=0)')`（其中一次是 `得 9 (M=1)`）→
`单桌异常退出 → 立即重连` → **重连期间服务端摸切**（真丢分）。

共同点（5/5）：
  * **刚好少 1 张**：`暗牌 + 3×副露 = 12`（合法只有 **13**=待摸 / **14**=我方回合）；
  * 都紧跟在 `[net-health] <gid> cursor 补拉回 N 条（跳过 M 条，来源=全量快照）` 之后
    —— 即刚吃过一张这样的快照；
  * 抛点在 `decide_claim → shanten(parse(ctx.conc), melds)`，`13-3M` 是硬校验。

两道闸（都只做"更保守"的事，不改变正常路径）：
  ① `_sync` 自洽门：快照不自洽就**不采纳**它的手牌/副露（保留本地那份），告警 + 排重同步；
  ② `_try_claim` 硬闸：副露决策前若本地仍不自洽 → 弃这一手副露，**绝不崩桌**。
"""
from __future__ import annotations

import unittest
from collections import Counter

from hzbot.net.game_loop import GamePlayer
from hzbot.net.state import Board


def _hand(n: int, base: str = "") -> list[str]:
    """造 n 张码（内容不重要，只数张数）。"""
    codes = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "1b", "2b", "3b", "4b", "5b"]
    return (codes * 2)[:n]


def _snap(**kw) -> Board:
    base = {"seat": 0, "phase": "draw", "turn": 0, "round_no": 1, "wall_remaining": 80,
            "my_hand": [], "melds": [[], [], [], []],
            "discards": {"0": [], "1": [], "2": [], "3": []}}
    base.update(kw)
    return Board(base)


class _Stub:
    """只带 `_sync` / `_try_claim` 真正会碰的字段。"""

    cfg = type("C", (), {"role": "t"})()
    gid = "g"
    _rebuild_pub = GamePlayer._rebuild_pub
    _claim_was_available = GamePlayer._claim_was_available

    def _claim_ctx(self, ev, tile):
        """替身：真实现要 `_visible34`/活墙/尾牌，本测试只关心"有没有放行到策略"。"""
        return None

    def __init__(self, hand, melds=()):
        self.seat = 0
        self.round_no = 1
        self._reset_kyoku = False
        self.hand = list(hand)
        self.melds = [dict(m) for m in melds]
        self.last_drawn = None
        self._pending_draw = False
        self._need_discard = False
        self._needs_resync = False
        self._snap_bad_streak = 0
        self._pub = Counter()
        self._pub_pond = Counter()
        self._pub_meld = Counter()
        self._pub_self_booked = Counter()
        self._pub_discards_field = None
        self._wall_rem = 0
        self._wall_anchor = 0
        self._wall_consumed = 0
        self._own_draw_pending = 0
        self._baotou = False
        self._chain = 0
        self._meld_cnt = [0, 0, 0, 0]
        self._initial13 = []
        self._tr = []
        self._tr_ok = False
        self._dealer = 0
        self._last_disc_actor = -1
        self._last_disc_tile = ""
        self._last_self_draw = None
        self._dec_seq = -1
        self._claimed = set()
        self._claimed_tile = (-1, "")
        self.catch_discarder = -1
        self._await_self_discard = False
        # Phase 2.2：三结局分计的计数器（`_try_claim` 里"策略不要"那一支会碰它们）
        self._n_claim_skip = 0
        self._n_claim_skip_logged = 0
        self.policy = _Pol()


class _Pol:
    claims = True

    def decide_claim(self, ctx):                       # pragma: no cover - 不该被调用
        raise AssertionError("坏手牌下不该进入副露决策（decide_claim 会抛 ValueError 崩桌）")


class SyncSanityGateTest(unittest.TestCase):
    """① `_sync`：不自洽快照不采纳。"""

    def test_illegal_snapshot_not_adopted(self):
        # 崩溃现场复刻：本地 13 张待摸；快照给 12 张（13−1，事务中间态）
        s = _Stub(_hand(13))
        before = list(s.hand)
        GamePlayer._sync(s, _snap(my_hand=_hand(12)))
        self.assertEqual(s.hand, before, "坏快照的手牌不该被采纳")
        self.assertEqual(s.melds, [])
        self.assertTrue(s._needs_resync, "不自洽快照应排一次重同步")
        self.assertEqual(s._snap_bad_streak, 1)

    def test_illegal_snapshot_with_meld_not_adopted(self):
        # 5 次崩溃里的 `得 9 (M=1)`：9 + 1×3 = 12，同样少 1 张
        m = [{"kind": "chi", "tiles": ["3b", "5b"]}]
        s = _Stub(_hand(10), m)
        GamePlayer._sync(s, _snap(my_hand=_hand(9), melds=[[m[0]], [], [], []]))
        self.assertEqual(len(s.hand), 10)
        self.assertEqual(len(s.melds), 1)
        self.assertTrue(s._needs_resync)

    def test_legal_snapshots_adopted(self):
        # 13=待摸 / 14=我方回合 / 10+副露1=13 三种合法形态都要照常采纳
        s = _Stub(_hand(13))
        GamePlayer._sync(s, _snap(my_hand=_hand(13)))
        self.assertEqual(len(s.hand), 13)
        self.assertFalse(s._needs_resync)
        self.assertEqual(s._snap_bad_streak, 0)

        s = _Stub(_hand(13))
        GamePlayer._sync(s, _snap(my_hand=_hand(14)))       # 庄家开牌/摸牌后
        self.assertEqual(len(s.hand), 14)
        self.assertFalse(s._needs_resync)

        m = [{"kind": "chi", "tiles": ["3b", "4b", "5b"]}]
        s = _Stub(_hand(13))
        GamePlayer._sync(s, _snap(my_hand=_hand(10), melds=[[m[0]], [], [], []]))
        self.assertEqual(len(s.hand), 10)
        self.assertEqual(len(s.melds), 1)
        self.assertFalse(s._needs_resync)

    def test_bad_streak_recovers_and_resync_is_bounded(self):
        s = _Stub(_hand(13))
        for i in range(5):
            s._needs_resync = False
            GamePlayer._sync(s, _snap(my_hand=_hand(12)))
            self.assertEqual(s._snap_bad_streak, i + 1)
            if i < 3:
                self.assertTrue(s._needs_resync, "前 3 次坏快照要排重同步")
            else:
                self.assertFalse(s._needs_resync, "持续坏值不该打成重同步风暴")
        # 好快照一来就复位
        GamePlayer._sync(s, _snap(my_hand=_hand(13)))
        self.assertEqual(s._snap_bad_streak, 0)
        self.assertEqual(len(s.hand), 13)

    def test_empty_my_hand_kept_as_before(self):
        # 快照没带 `my_hand`（局末/终局形态）→ 不拦，按原行为采纳空手
        s = _Stub(_hand(13))
        GamePlayer._sync(s, _snap(bogus=True))
        self.assertEqual(s.hand, [])
        self.assertFalse(s._needs_resync)


class ClaimGuardTest(unittest.IsolatedAsyncioTestCase):
    """② `_try_claim`：本地不自洽 → 弃这一手，不崩桌。"""

    async def test_illegal_hand_skips_claim_without_raising(self):
        s = _Stub(_hand(12))                       # 12 ≠ 13-3×0
        ev = {"seat": 1, "tile": "5t", "seq": 7}
        await GamePlayer._try_claim(s, ev)         # 不得抛异常
        self.assertTrue(s._needs_resync)

    async def test_illegal_hand_with_meld_skips_claim(self):
        m = [{"kind": "chi", "tiles": ["3b", "4b", "5b"]}]
        s = _Stub(_hand(9), m)                     # 9 ≠ 13-3×1=10
        await GamePlayer._try_claim(s, {"seat": 1, "tile": "5t", "seq": 8})
        self.assertTrue(s._needs_resync)

    async def test_legal_hand_reaches_policy(self):
        # 13 张（无副露）是本闸放行的形态：真分歧在这里才进 strategy
        s = _Stub(_hand(13))
        s.policy = _Recording()
        await GamePlayer._try_claim(s, {"seat": 1, "tile": "5t", "seq": 9})
        self.assertTrue(s.policy.called, "自洽手牌必须照常进副露决策")
        self.assertFalse(s._needs_resync)


class _Recording(_Pol):
    def __init__(self):
        self.called = False

    def decide_claim(self, ctx):
        self.called = True
        return None


if __name__ == "__main__":
    unittest.main()
