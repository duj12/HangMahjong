"""http.Client 并发闸行为（2026-09-12，M10 碰窗专项）。

背景：10 桌各挂一条长轮询（一挂就是几秒）会把 `MAX_CONC` 槽位长期占满。若动作 POST 也老实
排队，claim 就被排到 1s 窗口外 —— 实测房 a_d7d0c400dbbc 的 `[claim-probe]` 里 POST 往返
587 / 1202 / 2336ms（正常只要 ~120ms）。故动作 POST 只等 `ACT_CONC_WAIT`，拿不到就超发。
"""
from __future__ import annotations

import asyncio
import time
import unittest
from unittest import mock

from hzbot.net import http as H


class _Resp:
    status_code = 200
    headers: dict = {}

    def json(self):
        return {"ok": True}


class _StubHTTP:
    """最小 httpx.AsyncClient 替身：记调用次数，每次 sleep 一小段模拟网络。"""

    def __init__(self, delay=0.05):
        self.n = 0
        self.delay = delay
        self.base_url = _BaseURL()

    async def request(self, method, url, json=None, timeout=None):
        self.n += 1
        await asyncio.sleep(self.delay)
        return _Resp()

    async def aclose(self):
        pass


class _BaseURL:
    def join(self, path):
        return path


def _mk_client(conc: int, delay=0.05):
    c = H.Client.__new__(H.Client)          # 不走 __init__（避免真建 httpx/令牌）
    c._client = _StubHTTP(delay)
    c._conc = asyncio.Semaphore(conc)
    c._probes = {}                           # 分段探针容器（http._probe 用）
    c._tok_lock = asyncio.Lock()
    c._tokens = 10 ** 6                      # 令牌桶给足，隔离出"并发闸"这一个变量
    c._tok_last = time.monotonic()
    # 分层桶（Phase 1.2）同样给足：这些用例量的是**并发闸/退避**，不是限流。
    c._hot_tokens = c._bg_tokens = 10 ** 6
    c._hot_last = c._bg_last = time.monotonic()
    c._n_hot_over = c._n_wall_gated = 0
    c._429_t = []
    c._wall_until = 0.0
    c._n_by_gid = {}
    c._attempt_t = []
    c._stat_at = time.monotonic()
    c._n_get = c._n_post = c._n_429 = c._n_seq0 = 0
    c.max_429_retries = 0
    return c


class _Stub429:
    """前 n 次返回 429（带 retry-after: 1），之后 200。"""

    def __init__(self, n=2):
        self.left, self.n = n, n
        self.base_url = _BaseURL()

    async def request(self, method, url, json=None, timeout=None):
        if self.left > 0:
            self.left -= 1
            r = _Resp()
            r.status_code = 429
            r.headers = {"retry-after": "1"}
            return r
        return _Resp()


class Backoff429Test(unittest.IsolatedAsyncioTestCase):
    """429 后的退避必须**分档**（2026-09-12 起，2026-10-07 Phase 1.3 收紧普通档）。

    服务端建议退避 `Retry-After: 1s`，但碰/吃窗口只有 1s —— 动作老实退 1s 等于判死刑
    （实测 M10 下 429 达 ~9/分钟，每次让那一桌瞎掉 1 秒）。故动作走 `ACT_429_BACKOFF`（0.1s）。

    **普通档从 1.0~1.5s 收到 `NORM_429_BACKOFF`（0.35s，封顶 0.6s）**，理由：桶以 ~12/s 回填，
    0.35s ≈ 4 个令牌，够重试；而 1s 对 1s 的碰窗等于判死刑。
    ⚠️ 旧注释说"删退避 429 翻倍"，那是在**严格记账（Phase 1.1）之前**测的 ⇒ R2 必须重测；
    真翻倍就回退到 0.5。这条测试只锁"分档结构"，不锁具体数字。
    """

    async def test_action_backoff_is_short(self):
        c = _mk_client(conc=2)
        c.max_429_retries = 2
        c._client = _Stub429(2)          # 前两次 429
        t0 = time.monotonic()
        r = await c.request("POST", "/x", body={}, urgent=True)
        dt = time.monotonic() - t0
        self.assertEqual(r, {"ok": True})
        self.assertLess(dt, 1.0, f"动作 429 退避太长：{dt:.2f}s（应≈0.2s，非 2s）")
        self.assertEqual(c._n_429, 2)

    async def test_poll_backoff_is_bounded_not_a_second(self):
        """普通档退避必须**明显短于服务端建议的 1s**，且不超上限（Phase 1.3）。"""
        c = _mk_client(conc=2)
        c.max_429_retries = 1
        c._client = _Stub429(1)
        t0 = time.monotonic()
        await c.request("GET", "/x", timeout=45)
        dt = time.monotonic() - t0
        self.assertGreaterEqual(dt, H.NORM_429_BACKOFF * 0.8,
                                f"普通档退避比设定还短：{dt:.2f}s —— 那会把 429 打成风暴")
        self.assertLess(dt, 0.9,
                        f"普通档 429 退避仍≈1s：{dt:.2f}s —— 1s 碰窗等不起（Phase 1.3 要的是短退避）")


class TokenBucketTest(unittest.IsolatedAsyncioTestCase):
    """分层令牌桶 + 严格记账（2026-10-07 Phase 1.1 / 1.2，同日按 R2/R2b 实测改正）。

    这三件事分开测，因为它们在真服上**错得看不出来**：
    · 超发不记账 ⇒ `rps1s` 越过墙而日志里一切正常；
    · `bg` 不封顶 ⇒ 全量快照/补拉把开窗的 GET 饿在后面（`GET_bucket` p99 1651ms）；
    · 没有墙守卫 ⇒ "顶满"和"撞墙"之间没有刹车，越撞越退避、越退避越超窗。

    ★ 还有第四条，**是这一版新增的**：超发权**只能给 `action`**。
      曾经 `hot` 也能超发、且 `hot` 是 `get()` 的默认档 ⇒ 每一条普通 `/state` 轮询都在超发
      ⇒ R2 实测 `rps1s` 21~27、`GET_bucket` p99 1651→2622ms、碰/吃超窗率 11.9%→14.2%、
      代打 24→84，**比不改还差**。下面 `test_poll_never_over_issues` 锁死这一点。
    """

    async def test_action_over_issue_records_debt(self):
        """`action` 拿不到令牌而超发 ⇒ 桶必须扣成**负数**（负债），否则总量会越墙。

        ⚠️ 必须把桶的回填压到接近 0 才测得到：`TOTAL_RPS=15` × `HOT_WAIT=0.15s` = 等待窗内
        就回填 2.2 个令牌 ⇒ **单个**请求几乎总能等到令牌，超发只发生在**多桌同时抢**时。
        所以这里显式模拟"10 桌一起来"的争抢（回填 ≈0）。
        """
        c = _mk_client(conc=2)
        c._hot_tokens = 0.0
        c._hot_last = time.monotonic()
        with mock.patch.object(H, "TOTAL_RPS", 0.01), mock.patch.object(H, "HOT_WAIT", 0.05):
            await c._acquire(True, "action")
        self.assertEqual(c._n_hot_over, 1)
        self.assertLessEqual(c._hot_tokens, 0.0,
                             "超发没记账 = 白送请求，rps1s 会越墙（Phase 1.1 修的正是这个）")

    async def test_poll_never_over_issues(self):
        """★ 普通轮询（`hot` / `normal`）**永远不许超发** —— R2 回归的根因就是它。

        判据用"桶被抽干后必须**阻塞**"来锁：超发的话 `_acquire` 会立刻返回；
        严格排队就会一直等（这里 0.3s 后仍未结束）。
        """
        for prio in ("hot", "normal"):
            c = _mk_client(conc=2)
            c._hot_tokens = 0.0
            c._hot_last = time.monotonic()
            with mock.patch.object(H, "TOTAL_RPS", 0.01), mock.patch.object(H, "HOT_WAIT", 0.05):
                task = asyncio.create_task(c._acquire(False, prio))
                try:
                    await asyncio.sleep(0.3)
                    self.assertFalse(task.done(),
                                     f"`{prio}` 超发了 —— 普通轮询又拿到了超发权（R2 回归）")
                    self.assertEqual(c._n_hot_over, 0)
                finally:
                    task.cancel()

    async def test_strict_off_restores_free_over_issue(self):
        """`HZ_STRICT_TOKENS=0` 必须精确恢复"白送"行为（对拍臂），针对仍有超发权的 `action`。"""
        c = _mk_client(conc=2)
        c._hot_tokens = 0.0
        c._hot_last = time.monotonic()
        with mock.patch.object(H, "TOTAL_RPS", 0.01), mock.patch.object(H, "HOT_WAIT", 0.05), \
                mock.patch.object(H, "STRICT_TOKENS", False):
            await c._acquire(True, "action")
        self.assertEqual(c._n_hot_over, 1)
        self.assertGreaterEqual(c._hot_tokens, 0.0, "关掉记账后不该留下负债")

    async def test_split_off_restores_phase0_for_polls(self):
        """★ `HZ_PRIO_SPLIT=0` 必须真的恢复 Phase 0 —— 普通轮询严格排队。

        这个开关曾经**回不掉** R2 的回归（它只换桶，`get()` 的 `priority="hot"` 默认还在），
        于是对拍臂量出来的"分桶的功劳"其实是"超发的锅"。这条测试锁住"回得掉"。
        """
        c = _mk_client(conc=2)
        c._tokens = 0.0
        c._tok_last = time.monotonic()
        c._hot_tokens = 0.0
        c._hot_last = time.monotonic()
        with mock.patch.object(H, "PRIO_SPLIT_ON", False), \
                mock.patch.object(H, "TOTAL_RPS", 0.01), mock.patch.object(H, "HOT_WAIT", 0.05):
            task = asyncio.create_task(c._acquire(False, "normal"))
            try:
                await asyncio.sleep(0.3)
                self.assertFalse(task.done(), "单桶臂下普通轮询仍在超发 —— 这不是 Phase 0")
            finally:
                task.cancel()

    async def test_bg_passes_both_gates(self):
        """`bg` 是**附加**上限：主桶令牌充足、bg 桶没令牌时，仍然要等（不能绕过天花板）。"""
        c = _mk_client(conc=2)
        c._hot_tokens = 10 ** 6                 # 主桶给足 —— 这条量的是 bg 自己的天花板
        c._hot_last = time.monotonic()
        c._bg_tokens = 0.0
        c._bg_last = time.monotonic()
        task = asyncio.create_task(c._acquire(False, "bg"))
        try:
            await asyncio.sleep(0.2)
            self.assertFalse(task.done(), "bg 超发了 —— 全量快照会来抢令牌")
        finally:
            task.cancel()

    async def test_bg_does_not_steal_main_bucket_quota(self):
        """`bg` 先过自己的闸、**再**过主桶 ⇒ bg 排队时不该白占着主桶额度。

        顺序写反（先扣主桶再等 bg）会让一次 bg 排队顺手吃掉一个主桶令牌，
        增量轮询的额度就被"正在排队的 bg"偷走了 —— 正是本次要修的那类浪费。
        """
        c = _mk_client(conc=2)
        c._bg_tokens = 0.0
        c._bg_last = time.monotonic()
        c._hot_tokens = 10 ** 6
        c._hot_last = time.monotonic()
        before = c._hot_tokens
        task = asyncio.create_task(c._acquire(False, "bg"))
        try:
            await asyncio.sleep(0.2)
        finally:
            task.cancel()
        self.assertGreaterEqual(c._hot_tokens, before,
                                "bg 在等自己的闸时就扣了主桶令牌（两道闸的顺序反了）")

    async def test_bg_refill_rate_is_capped(self):
        """`bg` 桶按 `BG_RPS` 回填：0.2s 只该攒到 ~0.6 个令牌（不足 1 ⇒ 仍等）。"""
        c = _mk_client(conc=2)
        c._bg_tokens = 0.0
        c._bg_last = time.monotonic()
        await asyncio.sleep(0.2)
        self.assertLess(c._bg_tokens + 0.2 * H.BG_RPS, 1.0 + 0.25,
                        "bg 回填速率明显超过 BG_RPS")

    async def test_wall_guard_blocks_over_issue(self):
        """5s 内 429 超阈值 ⇒ 关掉超发（改成老实等令牌），冷却期后自动恢复。"""
        c = _mk_client(conc=2)
        c._429_t = [time.monotonic()] * (H.WALL_429_GUARD + 1)
        c._hot_tokens = 0.0
        c._hot_last = time.monotonic()
        self.assertTrue(c._wall_blocked(), "429 超阈值却没触发守卫")
        until = c._wall_until
        self.assertTrue(c._wall_blocked(), "冷却期内应继续返回 True")
        self.assertEqual(c._wall_until, until, "重复判定把冷却期**越延越长**了")
        # 冷却期内：老实等令牌，不许超发
        await asyncio.wait_for(
            c._acquire(True, "action"), timeout=2.0)
        self.assertEqual(c._n_hot_over, 0, "撞墙期间还在超发 —— 守卫形同虚设")
        self.assertEqual(c._n_wall_gated, 1)

    async def test_retries_go_through_bucket(self):
        """429 重试也是**真实尝试**，必须过桶（Phase 1.1）。"""
        c = _mk_client(conc=2)
        c.max_429_retries = 2
        c._client = _Stub429(2)
        c._hot_tokens = 10 ** 6
        c._hot_last = time.monotonic()
        before = c._hot_tokens
        await c.request("POST", "/x", body={}, urgent=True)
        # 1 次首发 + 2 次重试 = 3 个令牌；旧版只有首发扣令牌（重试白送）。
        self.assertLessEqual(c._hot_tokens, before - 3.0 + 0.5,
                             f"重试没过桶：只扣了 {before - c._hot_tokens:.1f} 个令牌")


class ConcGateTest(unittest.IsolatedAsyncioTestCase):
    async def test_urgent_action_does_not_wait_for_saturated_slots(self):
        # 槽位被占满（模拟 10 条长轮询抢 6 个槽）→ 动作仍要立刻发出去
        c = _mk_client(conc=1)
        await c._conc.acquire()               # 占掉唯一槽位
        try:
            t0 = time.monotonic()
            r = await c.request("POST", "/api/games/g/action", body={"action": "peng"},
                                urgent=True)
            dt = time.monotonic() - t0
        finally:
            c._conc.release()
        self.assertEqual(r, {"ok": True})
        self.assertLess(dt, 0.30, f"动作被并发闸挡住了 {dt:.2f}s")

    async def test_non_urgent_get_still_waits(self):
        # 对照：普通长轮询仍然老实排队（并发闸本身就该管住它们）
        c = _mk_client(conc=1)
        await c._conc.acquire()
        try:
            t0 = time.monotonic()
            task = asyncio.create_task(c.request("GET", "/api/games/g/state?seq=1", timeout=45))
            await asyncio.sleep(0.25)
            self.assertFalse(task.done(), "普通 GET 不该绕过并发闸")
        finally:
            c._conc.release()
        await task

    async def test_urgent_releases_slot_when_it_got_one(self):
        c = _mk_client(conc=2)
        await c.request("POST", "/x", body={}, urgent=True)
        # 拿到的槽位要还回去：连发 conc 次后仍能继续拿
        for _ in range(4):
            await c.request("POST", "/x", body={}, urgent=True)
        self.assertEqual(c._conc._value, 2)


if __name__ == "__main__":
    unittest.main()


class _StreamCtx:
    """`async with client.stream(...)` 的替身：立刻 EOF（一帧都没有）。"""

    def __init__(self, seen, timeout):
        self._seen, self._timeout = seen, timeout
        seen["timeout"] = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_lines(self):
        for _ in ():
            yield _


class _StreamStub:
    def __init__(self, seen):
        self.base_url = _BaseURL()
        self._seen = seen

    def stream(self, method, url, timeout=None):
        return _StreamCtx(self._seen, timeout)


class SSETransportTest(unittest.IsolatedAsyncioTestCase):
    """SSE 流的传输参数（2026-09-14）。

    旧写法 `stream("GET", url, timeout=None)` 的语义是"**没有任何超时**"：httpx 会把
    connect/read/pool 一起关掉，TCP 半开时 `aiter_lines()` 永久阻塞 —— 不抛错、不返回、
    不触发重连（实测 2026-09-13 通宵轮第 37 轮就这样静默卡死到天亮）。
    `ccc393e` 的教训是"读超时不能取小"（60s 会把空闲但健康的流反复掐断），
    但"完全不给"是另一个极端。这里锁死：read 必须是有限值，且 pool/connect 都有限。
    """

    async def test_sse_stream_gets_explicit_finite_timeout(self):
        c = _mk_client(conc=2)
        c._sse_slots = asyncio.Semaphore(H.MAX_SSE)
        seen: dict = {}
        c._client = _StreamStub(seen)
        async for _ in c.sse_frames("/api/games/g/notify"):
            pass
        to = seen.get("timeout")
        self.assertIsNotNone(to, "SSE 流拿到了 timeout=None —— connect/read/pool 全裸奔")
        for field in ("connect", "read", "write", "pool"):
            self.assertIsNotNone(getattr(to, field), f"SSE 的 {field} 超时不能为 None")
        self.assertGreaterEqual(to.read, 60.0,
                                "SSE 读超时取得太小会把空闲但健康的流反复掐断（见 ccc393e）")

    async def test_sse_releases_slot_on_eof(self):
        c = _mk_client(conc=2)
        c._sse_slots = asyncio.Semaphore(1)
        c._client = _StreamStub({})
        async for _ in c.sse_frames("/api/games/g/notify"):
            pass
        self.assertEqual(c._sse_live, 0, "流结束后必须把槽位还回去")
        self.assertEqual(c._sse_slots._value, 1)


class ConcWaitBoundTest(unittest.IsolatedAsyncioTestCase):
    """非 urgent 请求等并发槽也要**有上限**（2026-09-14）。

    旧写法是裸 `async with self._conc`：只要 MAX_CONC 个请求卡在网络上，其余请求
    永久排队、主循环再也转不动（实测 0914 夜場冻结期那两桌触发 `心跳僵死 60s/74s`）。
    """

    async def test_non_urgent_gives_up_instead_of_hanging_forever(self):
        c = _mk_client(conc=1)
        await c._conc.acquire()               # 占满，且测试期间不放
        c._client = _StubHTTP(delay=0.0)
        old = H.CONC_WAIT
        H.CONC_WAIT = 0.2
        try:
            t0 = time.monotonic()
            with self.assertRaises(H.ApiError) as cm:
                await c.request("GET", "/api/games/g/state?seq=1", timeout=45)
            dt = time.monotonic() - t0
        finally:
            H.CONC_WAIT = old
            c._conc.release()
        self.assertEqual(cm.exception.status, 0)
        self.assertLess(dt, 1.0, f"并发槽等太久（{dt:.2f}s）—— 又变成无限期阻塞了")


class LinkGateTest(unittest.IsolatedAsyncioTestCase):
    """链路级共享退避闸**不得拦 urgent（出牌/吃/碰/杠）**（2026-09-14 实测教训）。

    实测房 `a_f7da20bbc114_r1_b1_t0` 第 3 局第一手：13:29:39 决策出 1t，
    POST 被这个闸压到 13:29:43 才发出（连续 5 次 ConnectTimeout → 退避 4s）→
    409 INVALID_ACTION → 服务端代打，把刚摸到的**白（财神）**打了出去。
    出牌窗只有 3s —— 退避是按 2^(连续失败数) 涨的，随手就盖住整个窗口。
    """

    async def test_urgent_bypasses_link_gate(self):
        c = _mk_client(conc=2)
        c._client = _StubHTTP(delay=0.0)
        c._link_until = time.monotonic() + 10.0     # 闸压满 10 秒
        t0 = time.monotonic()
        await c.request("POST", "/api/games/g/action", body={"action": "discard"},
                        urgent=True)
        dt = time.monotonic() - t0
        self.assertLess(dt, 0.5, f"出牌 POST 被链路闸压了 {dt:.2f}s —— 窗口只有 3s")

    async def test_non_urgent_gated_when_explicitly_enabled(self):
        """闸**默认关**；显式 `HZ_LINK_GATE=1` 时才压轮询（削重试风暴）。"""
        old = H.LINK_GATE_ON
        H.LINK_GATE_ON = True
        try:
            c = _mk_client(conc=2)
            c._client = _StubHTTP(delay=0.0)
            c._link_until = time.monotonic() + 0.4
            t0 = time.monotonic()
            await c.request("GET", "/api/games/g/state?seq=1", timeout=45)
            self.assertGreater(time.monotonic() - t0, 0.3)
        finally:
            H.LINK_GATE_ON = old

    async def test_gate_off_by_default(self):
        """默认不压轮询 —— 压轮询就是压摄入，直接换来过牌窗的超时摸切。"""
        self.assertFalse(H.LINK_GATE_ON)
