"""异步 HTTP(S) JSON 客户端：Bearer 认证 + 自签证书 + 分通道并发调度。

状态请求和动作请求使用独立并发槽，避免 state 轮询占满连接、把 1s 副露窗中
的动作 POST 排在队尾。其余非 2xx 抛 ApiError。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import httpx

log = logging.getLogger("hzbot.http")

# 每令牌请求速率上限。notify SSE 不占额度。
TOTAL_RPS = float(os.environ.get("HZ_TOTAL_RPS", "10"))
TOTAL_BURST = float(os.environ.get("HZ_TOTAL_BURST", "1"))
# 压测实证：服务端掐的是“并发在飞请求”，>~8 即 429。
MAX_CONC = int(os.environ.get("HZ_MAX_CONC", "6"))
ACTION_CONC = int(os.environ.get("HZ_ACTION_CONC", "2"))
STATE_CONC = max(1, MAX_CONC - ACTION_CONC)


class ApiError(Exception):
    def __init__(self, status: int, body):
        self.status = status
        self.body = body
        self.code = ""
        if isinstance(body, dict):
            self.code = body.get("error") or body.get("code") or ""
        super().__init__(f"HTTP {status} {self.code} {body}")


class Client:
    def __init__(
        self,
        server: str,
        token: str,
        *,
        timeout: float = 45.0,
        max_429_retries: int = 2,
    ):
        self.server = server.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.max_429_retries = max_429_retries
        self._client = httpx.AsyncClient(
            base_url=self.server,
            verify=False,  # 自签证书
            timeout=httpx.Timeout(timeout, connect=10.0),
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        )
        self._tok_lock = asyncio.Lock()
        self._action_conc = asyncio.Semaphore(ACTION_CONC)
        self._state_conc = asyncio.Semaphore(STATE_CONC)
        self._tokens = TOTAL_BURST           # 令牌桶：全请求(GET+POST)共享，容量=BURST
        self._tok_last = 0.0
        # ---- 每秒请求剖面（429/代打归因用；每 5s 一行）----
        self._attempt_t = []     # 最近请求尝试的 monotonic 时刻
        self._stat_at = 0.0      # 上次统计时刻
        self._n_get = 0
        self._n_post = 0
        self._n_429 = 0
        self._n_seq0 = 0

    @staticmethod
    def _remaining(deadline: float | None) -> float | None:
        if deadline is None:
            return None
        return deadline - time.monotonic()

    @classmethod
    def _expired(cls, deadline: float | None) -> bool:
        remain = cls._remaining(deadline)
        return remain is not None and remain <= 0

    @staticmethod
    def _deadline_error():
        return ApiError(408, {"error": "CLIENT_DEADLINE_EXCEEDED"})

    async def _wait_slot(self, sem: asyncio.Semaphore, deadline: float | None):
        remain = self._remaining(deadline)
        if remain is None:
            await sem.acquire()
            return
        if remain <= 0:
            raise self._deadline_error()
        try:
            await asyncio.wait_for(sem.acquire(), timeout=remain)
        except asyncio.TimeoutError as e:
            raise self._deadline_error() from e

    async def _acquire(self, urgent: bool, deadline: float | None):
        """全请求令牌桶 10/s；urgent(POST 碰/杠/吃/出牌) 等 ≤0.10s 即放行。

        实测：把 urgent 也严格排队会让 claim 提交排到窗口外，吃碰反而丢更多；给动作留
        0.10s 优先口子，争取“窗口内发出”，代价是零星 429（退避兜底、且非 claim 丢失主因）。
        """
        max_wait = 0.10 if urgent else None
        t0 = time.monotonic()
        while True:
            if self._expired(deadline):
                raise self._deadline_error()
            async with self._tok_lock:
                now = time.monotonic()
                self._tokens = min(TOTAL_BURST, self._tokens + (now - self._tok_last) * TOTAL_RPS)
                self._tok_last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
            if max_wait is not None and (time.monotonic() - t0) >= max_wait:
                return
            remain = self._remaining(deadline)
            await asyncio.sleep(min(0.02, remain) if remain is not None else 0.02)

    def _tick_request(self, method: str, path: str):
        now = time.monotonic()
        self._attempt_t.append(now)
        # 只留 5s 窗口
        cutoff = now - 5.0
        while self._attempt_t and self._attempt_t[0] < cutoff:
            self._attempt_t.pop(0)
        if method == "POST":
            self._n_post += 1
        else:
            self._n_get += 1
            if "seq=0" in path:
                self._n_seq0 += 1
        if now - self._stat_at >= 5.0:
            n1 = sum(1 for t in self._attempt_t if t > now - 1.0)
            log.info("[req] rps1s=%d rps5s=%.1f GET=%d seq0=%d POST=%d 429=%d",
                     n1, len(self._attempt_t) / 5.0, self._n_get,
                     self._n_seq0, self._n_post, self._n_429)
            self._stat_at = now

    async def close(self):
        await self._client.aclose()

    async def request(self, method: str, path: str, *, body=None, timeout: float | None = None,
                      urgent: bool = False, deadline: float | None = None):
        url = self._client.base_url.join(path)
        # 全请求(GET+POST)走共享令牌桶；urgent(POST 动作)最多等 0.10s 即放行。
        await self._acquire(urgent, deadline)
        for attempt in range(self.max_429_retries + 1):
            if self._expired(deadline):
                raise self._deadline_error()
            self._tick_request(method, path)
            try:
                sem = self._action_conc if urgent else self._state_conc
                await self._wait_slot(sem, deadline)
                try:
                    r = await self._client.request(
                        method, str(url), json=body if body is not None else None, timeout=timeout
                    )
                finally:
                    sem.release()
            except httpx.HTTPError as e:
                raise ApiError(0, {"error": "NETWORK", "message": str(e)}) from e
            if r.status_code == 429:
                self._n_429 += 1
                retry_after = float(r.headers.get("retry-after", 1))
                log.warning("429 RATE_LIMITED on %s %s (attempt %d); backoff %.1fs",
                            method, path, attempt + 1, retry_after)
                backoff = min(retry_after, 1.5)
                remain = self._remaining(deadline)
                if remain is not None and backoff >= remain:
                    raise ApiError(429, {"error": "RATE_LIMITED_WINDOW_EXPIRED"})
                await asyncio.sleep(backoff)
                continue
            try:
                payload = r.json()
            except Exception:
                payload = r.text
            if r.status_code >= 400:
                raise ApiError(r.status_code, payload)
            return payload
        raise ApiError(429, {"error": "RATE_LIMITED", "message": "exhausted retries"})

    async def get(self, path: str, *, timeout: float | None = None,
                  deadline: float | None = None):
        return await self.request("GET", path, timeout=timeout, deadline=deadline)

    async def post(self, path: str, body=None, *, timeout: float | None = None,
                   deadline: float | None = None):
        return await self.request("POST", path, body=body, timeout=timeout, urgent=True,
                                  deadline=deadline)

    async def sse_frames(self, path: str):
        """消费 /api/games/{id}/notify 的 SSE 流，逐帧 yield（dict 或原样 payload）。"""
        url = self._client.base_url.join(path)
        async with self._client.stream("GET", str(url), timeout=None) as resp:
            async for line in resp.aiter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue                       # ':' keepalive / 空行忽略
                payload = line[5:].strip()
                if not payload:
                    continue
                try:
                    import json  # noqa: PLC0415
                    yield json.loads(payload)
                except Exception:  # noqa: BLE001
                    yield payload
