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

# 每令牌请求上限（指南 §2.3：state 轮询与 action 同桶、跨对局聚合；notify SSE 不占额度）。
# 实测顶到文档上限 16/s 会打出 409~1216 次 429/轮（每次退避 sleep 1s），反而拖慢摄入；
# 收到 10/s 时 429 只有 47~111。故默认 10——速率不是并发那条约束，别顶满。
# 令牌桶速率。**门户 §2.3 配额表**（权威）：state 轮询 16 次/秒、每用户并发挂起轮询 ≤32、
# 自动匹配 10 次/分。曾经这里写 10、"并发上限 ~8"——那是**旧架构下的经验推断**，不是门户规定；
# 按门户我们可以用满 16/s（留一点余量取 15），且 10 条长轮询远在 32 并发之内。
TOTAL_RPS = float(os.environ.get("HZ_TOTAL_RPS", "15"))
# 2026-09-12 M10 专项：并发 6→10（10 桌各挂一条长轮询，6 个槽位意味着永远有 4 桌在排队）。
# 速率同步 10→12：10 桌 × ~1 轮询/s 恰好占满 10/s，零余量；不提则测试结果会被令牌桶掩盖。
TOTAL_BURST = float(os.environ.get("HZ_TOTAL_BURST", "1"))
# 并发在飞上限：服务端掐的是"并发在飞请求"，实测 >~8 即 429（顶到 10 会打出一千多次 429，
# 每次退避 sleep 1s，反而把摄入拖慢）。默认 6——配合下方 SSE 驱动摄入（不再常挂长轮询）时
# 根本用不满；HZ_MAX_CONC 可调。
MAX_CONC = int(os.environ.get("HZ_MAX_CONC", "10"))   # 门户 §2.3：并发挂起轮询 ≤32
# 动作 POST 为并发槽位最多等多久（秒）。见 request() 里的说明：绝不为槽位久等。
ACT_CONC_WAIT = float(os.environ.get("HZ_ACT_CONC_WAIT", "0.15"))
# 动作 POST 吃到 429 后的退避（秒）。服务端给的建议退避是 1s，但碰/吃窗口只有 1s
# —— 老实退 1s 等于判死刑（实测 M10 下 429 达 ~9/分钟，每次瞎 1 秒）。故动作改短退避。
ACT_429_BACKOFF = float(os.environ.get("HZ_ACT_429_BACKOFF", "0.1"))
# SSE（/notify）的读超时（秒）——**两次数据之间**的上限，不是整条流的寿命。
# 必须有限：`timeout=None` 会在 TCP 半开时让 `aiter_lines()` 永久阻塞 —— 不抛错、不返回、
# 不触发重连，整局静默卡死。实测 2026-09-13 通宵轮：10 桌都打完终局后日志再无一行、
# 进程 %CPU 0、socket 停在代理的 CLOSED 连接上，而整晚 NETWORK 错误 0 次。
# 服务端会发 ':' keepalive，正常流远不会触发；真超时也只是让 `_notify_loop` 退避 1s 重连。
SSE_READ_TIMEOUT = float(os.environ.get("HZ_SSE_READ_TIMEOUT", "60"))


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
        self._probes: dict[str, list[float]] = {}
        self._tok_lock = asyncio.Lock()
        self._conc = asyncio.Semaphore(MAX_CONC)   # 并发在飞上限（服务端 >~8 即 429）
        self._tokens = TOTAL_BURST           # 令牌桶：全请求(GET+POST)共享，容量=BURST
        self._tok_last = 0.0
        # ---- 每秒请求剖面（429/代打归因用；每 5s 一行）----
        self._attempt_t = []     # 最近请求尝试的 monotonic 时刻
        self._stat_at = 0.0      # 上次统计时刻
        self._n_get = 0
        self._n_post = 0
        self._n_429 = 0
        self._n_seq0 = 0

    def _probe(self, key: str, ms: float):
        """按段记请求耗时（M10 排查用）：桶等待 / 并发槽等待 / 实际网络往返。

        M10 每桌一条长轮询 → 需要 10 个并发槽，而槽位与速率都是共享的。到底卡在哪一层，
        靠这一个分段探针直接看出来（每 300 样本打一行分位数）。
        """
        buf = self._probes.setdefault(key, [])
        buf.append(ms)
        if len(buf) >= 300:
            s = sorted(buf)

            def q(p):
                return s[min(int(len(s) * p), len(s) - 1)]

            log.info("[http-probe] %s n=%d p50=%.0f p90=%.0f p99=%.0f max=%.0f",
                     key, len(s), q(.5), q(.9), q(.99), s[-1])
            buf.clear()

    async def _acquire(self, urgent: bool):
        """全请求令牌桶 10/s；urgent(POST 碰/杠/吃/出牌) 等 ≤0.10s 即放行。

        实测：把 urgent 也严格排队会让 claim 提交排到窗口外，吃碰反而丢更多；给动作留
        0.10s 优先口子，争取“窗口内发出”，代价是零星 429（退避兜底、且非 claim 丢失主因）。
        """
        max_wait = 0.10 if urgent else None
        t0 = time.monotonic()
        while True:
            async with self._tok_lock:
                now = time.monotonic()
                self._tokens = min(TOTAL_BURST, self._tokens + (now - self._tok_last) * TOTAL_RPS)
                self._tok_last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
            if max_wait is not None and (time.monotonic() - t0) >= max_wait:
                return
            await asyncio.sleep(0.02)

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
                      urgent: bool = False):
        url = self._client.base_url.join(path)
        # 全请求(GET+POST)走共享令牌桶；urgent(POST 动作)最多等 0.10s 即放行。
        _t0 = time.monotonic()
        await self._acquire(urgent)
        self._probe(f"{method}_bucket", (time.monotonic() - _t0) * 1000.0)
        for attempt in range(self.max_429_retries + 1):
            self._tick_request(method, path)
            try:
                r = await self._send(method, url, body, timeout, urgent)
            except httpx.HTTPError as e:
                raise ApiError(0, {"error": "NETWORK", "message": str(e)}) from e
            if r.status_code == 429:
                self._n_429 += 1
                retry_after = float(r.headers.get("retry-after", 1))
                if urgent:
                    # 动作（碰/吃/杠/出牌）：窗口只有 1s，服务端建议的 1s 退避等于判死刑。
                    # 改短退避 + 用满重试次数，把"被挡一下"变成"还能赶上"。
                    # 动作总量很小（一轮会话 ~150 次），多打几次不会把服务端压出更多 429。
                    backoff = ACT_429_BACKOFF
                    log.warning("429 RATE_LIMITED on %s %s (动作 attempt %d/%d); 快退避 %.2fs",
                                method, path, attempt + 1, self.max_429_retries + 1, backoff)
                else:
                    # 长轮询：不卡窗口，猛重试只会打出更多 429（实测删退避 429 翻倍）→ 保持长退避。
                    backoff = min(retry_after, 1.5)
                    log.warning("429 RATE_LIMITED on %s %s (attempt %d); backoff %.1fs",
                                method, path, attempt + 1, backoff)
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

    async def _send(self, method: str, url, body, timeout, urgent: bool):
        """发请求；并发在飞 ≤MAX_CONC（服务端 >~8 即 429 的根治）。

        **动作 POST 绝不为了并发槽位久等**（2026-09-12，M10 碰窗专项）：10 桌各挂一条长轮询
        （一挂几秒）会把 MAX_CONC 槽位长期占满，动作若老实排队就等于排到碰/吃窗口外——
        实测 claim 的 POST 被拖到 587 / 1202 / 2336ms（正常只要 ~120ms）。故 urgent 只等
        ``ACT_CONC_WAIT``（默认 0.15s），拿不到就**超发一个**：短暂 MAX_CONC+1 在飞，
        远好过丢窗（429 有退避兜底，且窗口丢了不可追）。
        """
        if not urgent:
            t0 = time.monotonic()
            async with self._conc:
                self._probe(f"{method}_conc", (time.monotonic() - t0) * 1000.0)
                t1 = time.monotonic()
                r = await self._client.request(
                    method, str(url), json=body if body is not None else None, timeout=timeout
                )
            self._probe(f"{method}_net", (time.monotonic() - t1) * 1000.0)
            return r
        acquired = False
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(self._conc.acquire(), timeout=ACT_CONC_WAIT)
            acquired = True
        except asyncio.TimeoutError:
            pass                                  # 槽位被长轮询占满 → 超发，不排队
        self._probe(f"{method}_conc", (time.monotonic() - t0) * 1000.0)
        t1 = time.monotonic()
        try:
            return await self._client.request(
                method, str(url), json=body if body is not None else None, timeout=timeout
            )
        finally:
            self._probe(f"{method}_net", (time.monotonic() - t1) * 1000.0)
            if acquired:
                self._conc.release()

    async def get(self, path: str, *, timeout: float | None = None):
        return await self.request("GET", path, timeout=timeout)

    async def post(self, path: str, body=None, *, timeout: float | None = None):
        return await self.request("POST", path, body=body, timeout=timeout, urgent=True)

    async def sse_frames(self, path: str):
        """消费 /api/games/{id}/notify 的 SSE 流，逐帧 yield（dict 或原样 payload）。

        **必须带有限读超时**（`SSE_READ_TIMEOUT`）：`timeout=None` 时 TCP 半开（经代理尤其常见）
        会让 `aiter_lines()` 永久阻塞——不抛错、不返回、不触发重连，整局静默卡死（见常量注释）。
        超时抛 `httpx.ReadTimeout`，由 `_notify_loop` 的 `except Exception` 接住并退避重连。
        """
        url = self._client.base_url.join(path)
        _t = httpx.Timeout(SSE_READ_TIMEOUT, connect=10.0)
        async with self._client.stream("GET", str(url), timeout=_t) as resp:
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
