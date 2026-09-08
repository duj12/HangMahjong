"""异步 HTTP(S) JSON 客户端：Bearer 认证 + 自签证书 + 429 退避。

服务端为 caddy 自签证书，需 verify=False；429 按 2s 退避重试（上限数次），
其余非 2xx 抛 ApiError（body 里通常是 {"error": CODE, "message": 中文}）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import httpx

log = logging.getLogger("hzbot.http")

# 每令牌 state 轮询上限 v11 起 16/s（指南 §2.3）。留余量节流到 ~10/s，
# 兼顾 M=10~16 多桌时的窗口响应速度。HZ_PACE 可调——诊断“压负载看停顿是否负载诱发”。
PACE_SECONDS = float(os.environ.get("HZ_PACE", "0.10"))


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
        self._pace_lock = asyncio.Lock()
        self._next_slot = 0.0  # 令牌桶：均匀节流 ≤ 1/PACE_SECONDS
        # ---- 每秒请求剖面（429/代打归因用；每 5s 一行）----
        self._attempt_t = []     # 最近请求尝试的 monotonic 时刻
        self._stat_at = 0.0      # 上次统计时刻
        self._n_get = 0
        self._n_post = 0
        self._n_429 = 0
        self._n_seq0 = 0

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

    async def _pace(self):
        """把本客户端的请求起始均匀错开，避免 M 桌同时追赶触发 429。"""
        async with self._pace_lock:
            now = time.monotonic()
            wait = self._next_slot - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._next_slot = max(now, self._next_slot) + PACE_SECONDS

    async def request(self, method: str, path: str, *, body=None, timeout: float | None = None,
                      urgent: bool = False):
        url = self._client.base_url.join(path)
        for attempt in range(self.max_429_retries + 1):
            self._tick_request(method, path)
            # 动作提交(urgent)跳过排队，避免高并发下被轮询挤超窗代打；429 由下方退避兜底
            if not urgent:
                await self._pace()
            try:
                r = await self._client.request(
                    method, str(url), json=body if body is not None else None, timeout=timeout
                )
            except httpx.HTTPError as e:
                raise ApiError(0, {"error": "NETWORK", "message": str(e)}) from e
            if r.status_code == 429:
                self._n_429 += 1
                retry_after = float(r.headers.get("retry-after", 1))
                log.warning("429 RATE_LIMITED on %s %s (attempt %d); backoff %.1fs",
                            method, path, attempt + 1, retry_after)
                await asyncio.sleep(min(retry_after, 1.5))
                continue
            try:
                payload = r.json()
            except Exception:
                payload = r.text
            if r.status_code >= 400:
                raise ApiError(r.status_code, payload)
            return payload
        raise ApiError(429, {"error": "RATE_LIMITED", "message": "exhausted retries"})

    async def get(self, path: str, *, timeout: float | None = None):
        return await self.request("GET", path, timeout=timeout)

    async def post(self, path: str, body=None, *, timeout: float | None = None):
        return await self.request("POST", path, body=body, timeout=timeout, urgent=True)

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
