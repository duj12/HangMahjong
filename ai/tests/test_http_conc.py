"""http.Client 并发闸行为（2026-09-12，M10 碰窗专项）。

背景：10 桌各挂一条长轮询（一挂就是几秒）会把 `MAX_CONC` 槽位长期占满。若动作 POST 也老实
排队，claim 就被排到 1s 窗口外 —— 实测房 a_d7d0c400dbbc 的 `[claim-probe]` 里 POST 往返
587 / 1202 / 2336ms（正常只要 ~120ms）。故动作 POST 只等 `ACT_CONC_WAIT`，拿不到就超发。
"""
from __future__ import annotations

import asyncio
import time
import unittest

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
    """429 后的退避必须**按 urgent 分开**（2026-09-12）。

    服务端建议退避 `Retry-After: 1s`，但碰/吃窗口只有 1s —— 动作老实退 1s 等于判死刑
    （实测 M10 下 429 达 ~9/分钟，每次让那一桌瞎掉 1 秒）。故动作改 0.1s 快退避；
    长轮询不卡窗口，保持长退避（猛重试只会打出更多 429）。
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

    async def test_poll_backoff_stays_long(self):
        c = _mk_client(conc=2)
        c.max_429_retries = 1
        c._client = _Stub429(1)
        t0 = time.monotonic()
        await c.request("GET", "/x", timeout=45)
        dt = time.monotonic() - t0
        self.assertGreater(dt, 0.9, f"长轮询 429 退避被改短了：{dt:.2f}s（应≈1s）")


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
