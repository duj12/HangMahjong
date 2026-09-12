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
