"""R10 的两条不变量：出牌兜底与重同步**不许自伤**（2026-10-09）。

背景（R9 三轮实测，`logs/free_prod_1008_r9_longpoll_pure`）：中局摸切里
**88% 前面 4 秒内有一次动作 409、84% 有一次 `seq=0` 全量快照**；最大的一类 409 是
`cannot discard in phase 2`，机制 = **兜底定时器在首枪还在网络上飞的时候把同一张又打一遍**
（`_discard_owed` 原先只在**提交成功**时才清）。

这两条一破，R9 那个 0.53% 的摸切率就会退回去，而且退回去的方式很隐蔽（表现为
`cannot discard in phase N` 的 409 变多，而不是直接报错）。所以在这里钉死：
  ① `_submit` 出去的是出牌 ⇒ **POST 发出前**就必须把兜底表撤掉（POST 期间不许再开火）；
  ② 只有"确定没落地"的失败（网络中断 / 429 退避耗尽）才补挂兜底；
     409 不补 —— 那说明服务端已受理或相位已过，补枪只会再吃一发同样的 409；
  ③ 重同步用**当前 cursor** 拉快照，不把游标归零（协议 v10：seq 落后当前局会立即返回
     全量快照，语义等价但不卷走本局已消费的事件）。
"""
from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace

from hzbot.net.game_loop import GamePlayer, _Turn
from hzbot.net.http import ApiError
from hzbot.strategy.hz import HzPolicy


class _NullClient:
    """只满足构造：这两条用例只验"开不开窗"，不会真的提交。"""

    async def post(self, path, body, **kw):
        return {}

    async def get(self, path, **kw):
        raise AssertionError("不该拉快照")


def _mk(client) -> GamePlayer:
    cfg = SimpleNamespace(role="测", rules={"config": {"M": 2}})
    p = GamePlayer(client, "g1", HzPolicy(), cfg)
    p.seat = 0
    p.round_no = 1
    p.hand = ["1w"] * 14          # `_submit` 不读手牌，只要非空
    return p


class _SlowPostClient:
    """post 会**卡住**直到测试放行 —— 用来观察"POST 在飞期间"本地状态。"""

    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.posts: list = []

    async def post(self, path, body, **kw):
        self.entered.set()
        await self.release.wait()
        self.posts.append(body)
        return {}

    async def get(self, path, **kw):
        raise AssertionError("本用例不该拉快照")


class FallbackCannotDoubleFireTest(unittest.IsolatedAsyncioTestCase):
    async def test_submit_retires_fallback_before_the_post_returns(self):
        """核心：POST 还在飞的时候，`_discard_owed` 必须**已经是 False**。

        旧行为是"POST 成功返回后才撤"，于是服务端响应尾巴（p99 可到 2s+）够兜底定时器
        醒一次，同一张牌被打两遍 —— 那一枪必吃 `cannot discard in phase 2`。
        """
        cli = _SlowPostClient()
        p = _mk(cli)
        p._discard_owed = True                      # 模拟"还欠一次出牌"
        task = asyncio.create_task(p._submit({"action": "discard", "tile": "1w"}))
        await asyncio.wait_for(cli.entered.wait(), timeout=1.0)   # POST 已发出、尚未返回
        self.assertFalse(p._discard_owed,
                         "POST 在飞时兜底表必须已撤，否则会重复开火吃 cannot discard in phase")
        cli.release.set()
        self.assertTrue(await task)
        self.assertFalse(p._discard_owed)


class _FailClient:
    def __init__(self, status):
        self.status = status
        self.posts: list = []

    async def post(self, path, body, **kw):
        self.posts.append(body)
        raise ApiError(self.status, {"error": "E"})

    async def get(self, path, **kw):
        raise AssertionError("不该拉快照")


class FailedDiscardRearmTest(unittest.IsolatedAsyncioTestCase):
    async def _run_failure(self, status) -> GamePlayer:
        p = _mk(_FailClient(status))
        p._discard_owed = True
        ok = await p._submit({"action": "discard", "tile": "1w"})
        self.assertFalse(ok)
        return p

    async def test_network_failure_rearms_the_fallback(self):
        """网络中断 = 这一枪**确定没落地** ⇒ 必须补挂兜底，否则这一手没人管、服务端摸切。"""
        p = await self._run_failure(0)
        self.assertTrue(p._discard_owed, "网络失败后没补兜底 —— 服务端会替我们摸切")

    async def test_429_exhaustion_rearms_the_fallback(self):
        p = await self._run_failure(429)
        self.assertTrue(p._discard_owed)

    async def test_409_does_not_rearm(self):
        """409 = 服务端已受理 / 相位已过 ⇒ 补枪只会再吃一发同样的 409（自伤链的起点）。"""
        p = await self._run_failure(409)
        self.assertFalse(p._discard_owed, "409 后又把兜底挂回去了 —— 会重复开火")


class _SnapClient:
    def __init__(self, fail_first=False):
        self.paths: list = []
        self.fail_first = fail_first

    async def get(self, path, **kw):
        self.paths.append(path)
        if self.fail_first and len(self.paths) == 1:
            raise ApiError(0, {"error": "NETWORK"})
        if "seq=0" in path:
            return {"seq": 9, "snapshot": {"phase": "deal", "round_no": 1}}
        return {"seq": 120, "snapshot": {"phase": "response_peng", "round_no": 1}}


class ResyncByCursorTest(unittest.IsolatedAsyncioTestCase):
    async def test_uses_current_cursor_not_zero(self):
        cli = _SnapClient()
        p = _mk(cli)
        p.cursor = 117
        b = await p._resync_board()
        self.assertEqual(cli.paths, ["/api/games/g1/state?seq=117"])
        self.assertEqual(b.phase, "response_peng")
        self.assertEqual(p.cursor, 120, "重同步后游标应跟到快照水位")

    async def test_falls_back_to_full_snapshot_on_failure(self):
        """cursor 那次拉失败（网络）要能退回 seq=0 —— 不能把异常抛进主循环。"""
        cli = _SnapClient(fail_first=True)
        p = _mk(cli)
        p.cursor = 117
        b = await p._resync_board()
        self.assertEqual(len(cli.paths), 2)
        self.assertIn("seq=0", cli.paths[1])
        self.assertEqual(b.phase, "deal")
class ChiDuplicateGuardTest(unittest.IsolatedAsyncioTestCase):
    """R15（2026-10-09）：**同一张牌刚吃到，不许为它重新开窗**。

    现场（`logs/ab_r14/B_1`）：一个吃窗打了 4 枪 —— 第一枪 ok=True，随后同一秒内又出现
    `试次=0` 的新枪（`_want_chi` 被重新设了一次）+ 两发补枪，3 枪必败。
    根因 = **同一张弃牌被投递两次**（seq 不同 ⇒ `_claimed` 的 `(round, seq)` 键挡不住）。
    它把**枪口径失败率灌水 3~4 倍**（A/B 两臂枪口径都 ~70%，净丢口径却是 61.4% vs 35.4%）。
    """

    async def test_no_reopen_after_success_on_same_tile(self):
        from unittest import mock
        p = _mk(_NullClient())
        p.hand = ["7t", "8t", "1w", "1w", "2w", "3w", "4w", "5w", "6w",
                  "7w", "8w", "9w", "东"]
        # 刚成功吃过 8t
        p._chi_done = ((p.round_no, "8t"), time.monotonic())
        with mock.patch.object(p.policy, "decide_claim",
                               return_value={"action": "chi", "tile": "8t",
                                             "consumes": ["7t", "6t"]}):
            await p._try_claim({"seq": 99, "type": "tile_discarded",
                                "seat": 3, "tile": "8t"})
        self.assertIsNone(p._want_chi, "重复开窗没被挡住 —— 会再打一枪必败的废枪")

    async def test_reopen_allowed_for_a_different_tile(self):
        """不同牌不该被误伤（守卫按 (局号, 牌) 精确匹配）。"""
        from unittest import mock
        p = _mk(_NullClient())
        p.hand = ["6w", "7w", "1w", "1w", "2w", "3w", "4w", "5w", "6b",
                  "7b", "8b", "9b", "东"]
        p._chi_done = ((p.round_no, "8t"), time.monotonic())
        with mock.patch.object(p.policy, "decide_claim",
                               return_value={"action": "chi", "tile": "8w",
                                             "consumes": ["6w", "7w"]}):
            await p._try_claim({"seq": 100, "type": "tile_discarded",
                                "seat": 3, "tile": "8w"})
        self.assertIsNotNone(p._want_chi, "换了牌还挡 —— 守卫误伤")
class ResyncMustNotKillTableTest(unittest.IsolatedAsyncioTestCase):
    """R17（2026-10-10）：**重同步两条路都失败时必须返回 None，绝不许把异常抛穿**。

    现场（`logs/free_prod_1010_r16_verify` 11:59:59 / 12:00:09，两张桌）：
        run → _apply_events → _decide → _resync_board → _full_snapshot(seq=0)
            → `ApiError: 429 RATE_LIMITED … exhausted retries` → **抛穿 → 整张桌被打死**
    一次 `seq=0` 快照撞上 429 风暴，代价是**这桌剩下几局全由服务端代打** ——
    比"这一手先不打、下一圈再重同步"贵得多。
    """

    class _Always429:
        async def get(self, path, **kw):
            raise ApiError(429, {"error": "RATE_LIMITED", "message": "exhausted retries"})

        async def post(self, path, body, **kw):
            return {}

    async def test_returns_none_instead_of_raising(self):
        p = _mk(ResyncMustNotKillTableTest._Always429())
        p.cursor = 42
        b = await p._resync_board()          # 不许抛
        self.assertIsNone(b, "重同步失败必须返回 None，交给调用方择机重试")

    async def test_decide_marks_resync_and_returns(self):
        """`_decide` 拿到 None 时应置 `_needs_resync` 并优雅返回（而不是崩）。"""
        from unittest import mock
        p = _mk(ResyncMustNotKillTableTest._Always429())
        p.cursor = 42
        with mock.patch.object(p, "_submit", new=mock.AsyncMock(return_value=False)), \
             mock.patch.object(p, "_plan_action",
                               return_value={"action": "discard", "tile": "1w"}):
            p.hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                      "9w", "1b", "2b", "3b", "东", "白"]
            await p._decide(_Turn(list(p.hand), "白", False, []))
        self.assertTrue(p._needs_resync, "重同步失败后必须留下重试标记")
