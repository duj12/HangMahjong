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


class _SSEResp:
    """最小 SSE 响应替身：async 上下文管理器 + aiter_lines。"""

    def __init__(self, lines):
        self._lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        for l in self._lines:
            yield l


class _SSEStubHTTP:
    def __init__(self, lines):
        self.lines = lines
        self.base_url = _BaseURL()
        self.timeout_seen = "UNSET"

    def stream(self, method, url, timeout=None):
        self.timeout_seen = timeout
        return _SSEResp(self.lines)


class SseTimeoutTest(unittest.IsolatedAsyncioTestCase):
    """SSE（/notify）**必须带有限读超时**（2026-09-13）。

    `timeout=None` 会在 TCP 半开（经代理尤其常见）时让 `aiter_lines()` 永久阻塞——
    不抛错、不返回、不触发重连。实测通宵轮：10 桌都打完终局后客户端静默挂住，
    进程活着但 %CPU 0、日志一行不出，socket 停在代理的 CLOSED 连接上，
    而整晚 `NETWORK` 错误 0 次（是静默阻塞，不是断网）。
    """

    async def test_sse_stream_timeout_is_finite(self):
        stub = _SSEStubHTTP([': keepalive', '', 'data: {"seq": 7}'])
        c = H.Client.__new__(H.Client)
        c._client = stub

        frames = [f async for f in c.sse_frames("/api/games/x/notify")]

        self.assertEqual(frames, [{"seq": 7}], "非 data: 行（keepalive/空行）应被忽略")
        self.assertIsNotNone(
            stub.timeout_seen,
            "SSE 流不能传 timeout=None：TCP 半开时会永久阻塞整局（不报错、不触发重连）")
        read = stub.timeout_seen.read
        self.assertIsNotNone(read, "SSE 必须配有限读超时")
        self.assertGreater(read, 0)

    def test_default_sse_read_timeout_is_finite(self):
        self.assertGreater(H.SSE_READ_TIMEOUT, 0)
