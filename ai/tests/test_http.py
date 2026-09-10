"""HTTP 调度回归：窗口动作不能跨 deadline 排队或重试。"""
from __future__ import annotations

import asyncio
import time
import unittest
from unittest.mock import patch

import httpx

from hzbot.net.http import ApiError, Client


class _Response:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.text = str(self._body)

    def json(self):
        return self._body


class _Transport:
    def __init__(self):
        self.base_url = httpx.URL("https://test.invalid")
        self.long_started = asyncio.Event()
        self.release_long = asyncio.Event()
        self.long_count = 0
        self.calls = []

    async def request(self, method, url, *, json, timeout):
        self.calls.append((method, url))
        if "/long-" in url:
            self.long_count += 1
            if self.long_count == 4:
                self.long_started.set()
            await self.release_long.wait()
        return _Response()

    async def aclose(self):
        pass


class HttpSchedulingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patchers = [
            patch("hzbot.net.http.TOTAL_RPS", 1_000_000),
            patch("hzbot.net.http.TOTAL_BURST", 10),
            patch("hzbot.net.http.MAX_CONC", 6),
            patch("hzbot.net.http.ACTION_CONC", 2),
            patch("hzbot.net.http.STATE_CONC", 4),
        ]
        for p in self.patchers:
            p.start()
        self.client = Client("https://test.invalid", "token", max_429_retries=0)
        self.transport = _Transport()
        await self.client._client.aclose()
        self.client._client = self.transport

    async def asyncTearDown(self):
        self.transport.release_long.set()
        await self.client.close()
        for p in reversed(self.patchers):
            p.stop()

    async def test_action_uses_reserved_slot_while_state_requests_run(self):
        polls = [
            asyncio.create_task(self.client.get(f"/long-{i}"))
            for i in range(4)
        ]
        await asyncio.wait_for(self.transport.long_started.wait(), timeout=0.5)

        # 四条状态请求占满状态槽后，POST 仍可立即占用预留动作槽。
        await asyncio.wait_for(self.client.post("/action", {"action": "peng"}), timeout=0.2)

        self.transport.release_long.set()
        await asyncio.gather(*polls)

    async def test_expired_deadline_does_not_wait_for_slot(self):
        self.client._action_conc = asyncio.Semaphore(0)
        with self.assertRaises(ApiError) as ctx:
            await self.client.post("/action", {"action": "peng"},
                                   deadline=time.monotonic() + 0.01)
        self.assertEqual(ctx.exception.status, 408)
        self.assertEqual(ctx.exception.code, "CLIENT_DEADLINE_EXCEEDED")

    async def test_rate_limited_action_does_not_retry_past_deadline(self):
        async def rate_limited(method, url, *, json, timeout):
            self.transport.calls.append((method, url))
            return _Response(429, {"error": "RATE_LIMITED"}, {"retry-after": "1"})

        self.transport.request = rate_limited
        with self.assertRaises(ApiError) as ctx:
            await self.client.post("/action", {"action": "peng"},
                                   deadline=time.monotonic() + 0.05)
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.code, "RATE_LIMITED_WINDOW_EXPIRED")
        self.assertEqual(len(self.transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
