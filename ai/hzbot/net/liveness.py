"""独立的链路活性探针：**单独一套 httpx client**，只打 `/api/me`。

为什么需要它
------------
0914 夜場出现过两段 6~7 分钟的「服务端零响应」：我们的 state 轮询全部超时、
连 429 都没有、`[req]` 计数却还在缓慢爬（10 桌 × 每 2.5s 各重试一次）。
那段时间**服务端其实在正常发牌打牌**（终局响应 `seq=1487` vs 我们 `cursor=743`），
只是我们的请求拿不到响应 → 我方座位全程由服务端代打（一场约 690 个回合）。

当时**无法判断**是哪一环断了：
  · 本地代理路径（平台走 ClashX TUN）整体挂了？
  · 平台整体不可达？
  · 只有我们 token 的 game 请求被掐（比如每用户并发连接超限）？
  · 平台自己过载？

日志里没有任何独立信源能区分 —— 这个探针就是补那一环：它用**自己的连接池**、
每隔 `interval` 秒打一次 `/api/me`，把结果与 rtt 打进 `[net-health]`。
下次冻结时一对比就知道：
  · 探针也超时 → 链路/平台整体不可达；
  · 探针正常 → 只有 game 侧请求出问题（并发连接数、token 级限流、或本桌 task 卡死）。
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

log = logging.getLogger("hzbot.http")


class LivenessProbe:
    """周期性探 `/api/me`，把「平台通不通」和「game 请求通不通」分开记录。

    刻意不复用 `Client`：复用就失去了"独立信源"的意义（共享连接池、共享并发闸、
    共享令牌桶 —— 任何一个出问题，探针都会跟着一起瞎）。
    """

    def __init__(self, server: str, token: str, *, interval: float = 3.0,
                 timeout: float = 5.0):
        self._server = server.rstrip("/")
        self._token = token
        self._interval = interval
        self._timeout = timeout
        self.fails = 0            # 连续失败数（供外部读取）
        self.last_rtt: float | None = None
        self._task: asyncio.Task | None = None

    async def _loop(self) -> None:
        headers = {"Authorization": f"Bearer {self._token}"}
        # 独立 timeout：这里**必须**有限，否则探针自己也会卡死、失去探针的意义。
        to = httpx.Timeout(self._timeout, connect=self._timeout)
        async with httpx.AsyncClient(base_url=self._server, verify=False, timeout=to,
                                     headers=headers) as cli:
            while True:
                t0 = time.monotonic()
                try:
                    r = await cli.get("/api/me")
                    self.last_rtt = time.monotonic() - t0
                    if self.fails:
                        log.warning("[net-health] 探针恢复：连续 %d 次失败后成功（rtt %.0fms）",
                                    self.fails, self.last_rtt * 1000.0)
                    self.fails = 0
                    if r.status_code >= 500:
                        self.fails += 1
                        log.error("[net-health] 探针 HTTP %d（平台侧 5xx）", r.status_code)
                except Exception as e:  # noqa: BLE001 探针只负责记录，不参与业务
                    self.fails += 1
                    # 只在首跳与每 20 次（≈1 分钟）打一条，避免 10 桌日志被刷屏
                    if self.fails == 1 or self.fails % 20 == 0:
                        log.error("[net-health] 探针 /api/me 失败 ×%d（%s）—— "
                                  "该阶段 game 请求若也超时，即为链路/平台整体不可达",
                                  self.fails, type(e).__name__)
                await asyncio.sleep(self._interval)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
