"""异步 HTTP(S) JSON 客户端：Bearer 认证 + 自签证书 + 429 退避。

服务端为 caddy 自签证书，需 verify=False；429 按 2s 退避重试（上限数次），
其余非 2xx 抛 ApiError（body 里通常是 {"error": CODE, "message": 中文}）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import time

import httpx

from hzbot.net.latency import ClockEstimator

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
# 动作 POST 自身的超时（秒）。出牌窗 DiscardTimeoutSec=3s，超过这个再返回也已经丢窗，
# 但不设超时的后果**严重得多**：半开连接上它既不返回也不抛错 → `_submit` 的
# `except ApiError` 永不触发 → 该桌整局静默、无异常无日志、只有 heartbeat 才救得回。
ACT_TIMEOUT = float(os.environ.get("HZ_ACT_TIMEOUT", "5.0"))
# httpx 连接池上限。**必须显式配置**：默认值 100 在"泄漏的 SSE 流 + 池等待无超时"
# 组合下会让**所有**请求永久阻塞（httpx 的 `Timeout(None)` 连 pool 获取超时一起关掉）。
MAX_CONN = int(os.environ.get("HZ_MAX_CONN", "32"))
# 同时挂着的 SSE（/notify）流上限。正常 = 桌数 M（一轮会话 1 个 token 带 M 张桌）。
# 留足余量（桌数 M=10 + 换局/重建期的重叠），但**不能不管**：泄漏的任务会一直开新流，
# 实测单桌打出 12208 条 /notify。取 16：既有余量，又能在真泄漏时把风暴挡住。
MAX_SSE = int(os.environ.get("HZ_MAX_SSE", "16"))
# SSE 流的**空闲**读超时（秒）：两次数据之间的上限，不是整条流的寿命。
# 取值必须**宽**——/notify 的推帧清单不含"发牌"，局间/局末空闲几分钟是正常的，
# 取小了会把健康流反复掐断（`ccc393e` 用 60s，实测重连数 5.6×，随即被回退）。
# 这里只负责最终发现 TCP 半开；活跃性由 `_notify_loop` 的退避负责。
SSE_IDLE = float(os.environ.get("HZ_SSE_IDLE", "300"))
# 取 SSE 流槽位的等待上限（秒）；拿不到就报错让 `_notify_loop` 退避重试。
SSE_SLOT_WAIT = float(os.environ.get("HZ_SSE_SLOT_WAIT", "5.0"))
# 非 urgent 请求等并发槽位的上限（秒）。超时抛 ApiError(0) 交给上层退避——
# 宁可少打一次，也不能让 MAX_CONC 个卡住的请求把整桌主循环永久堵死。
CONC_WAIT = float(os.environ.get("HZ_CONC_WAIT", "5.0"))
# ---- 链路级共享退避 ----
# 任一请求吃到"连接层错误"就**全体让路**：10 桌各退各的会合成持续压力，把恢复拖长
# （实测 0914 夜場冻结期 10 桌 × 每 2.5s 重试 ≈ 4 次/秒的无效请求，持续 6 分钟）。
LINK_BACKOFF_BASE = float(os.environ.get("HZ_LINK_BACKOFF_BASE", "1.0"))
# 上限取 5s（不是 15s）：这个闸只拦非 urgent 的轮询，而轮询正是"摄入闭环"的输入端 ——
# 压太久等于让整桌看不见事件（越压越晚、越晚越超窗）。
LINK_BACKOFF_CAP = float(os.environ.get("HZ_LINK_BACKOFF_CAP", "5.0"))
# **默认关**（2026-09-14 实测后改）：闸的收益是"真断链时别各退各的"（**未证实**），
# 代价是"摄入被压晚"（**已实测**：房 a_f7da20bbc114 那轮闸启用 27 次，代打率 1.9/局,
# 是基线 0.21 的 25 倍）。既然轮询变晚**直接**造成超时摸切，而"重试风暴拖长恢复"只是推测，
# 默认就该关。**链路不可达/恢复的计数与日志全部保留**（那是诊断价值所在，零延迟代价）——
# 想开闸压重试风暴用 `HZ_LINK_GATE=1`。
LINK_GATE_ON = os.environ.get("HZ_LINK_GATE", "0") != "0"
# **连续**失败到这个数才启动全会话退避。门限不能是 1：实测 2026-09-14 12:12 那轮，
# 孤立的一次 ConnectTimeout 每 ~20s 就出现一次（平台/代理侧抖动），若第一次就全体让路
# 1 秒，等于把"某一桌抖一下"放大成"10 桌每 20s 集体停 1 秒"——反而制造了更多晚提交。
# 真正的断链是"多桌在同一秒一起失败"（实测 12:12:25 一次 7 桌），那时才该全体让路。
LINK_MIN_FAILS = int(os.environ.get("HZ_LINK_MIN_FAILS", "3"))
# 算作"链路不可达"的异常。**不含裸 ReadTimeout**：短轮询本来就是靠读超时表示
# "这段时间没事件"，把它当断链会让正常空闲被判成故障。
_LINK_ERRORS = frozenset({"ConnectError", "ConnectTimeout", "PoolTimeout",
                          "RemoteProtocolError", "WriteError", "WriteTimeout"})
# 读超时算不算断链，看这次请求本来的超时值：长轮询（≥10s）读到超时=长时间无事件=异常。
_LINK_READ_TIMEOUT_MIN = float(os.environ.get("HZ_LINK_READ_TIMEOUT_MIN", "10.0"))


class ApiError(Exception):
    def __init__(self, status: int, body):
        self.status = status
        self.body = body
        self.code = ""
        if isinstance(body, dict):
            self.code = body.get("error") or body.get("code") or ""
        super().__init__(f"HTTP {status} {self.code} {body}")


class Client:
    # 类级兜底：单测常用 `Client.__new__` 绕过 `__init__`（避免真建 httpx/令牌桶），
    # 这里保证 `default_timeout` 一定存在。实例化时会被 `__init__` 覆盖。
    default_timeout: "httpx.Timeout" = httpx.Timeout(45.0, connect=10.0)
    # 类级兜底，同 `default_timeout`：单测用 `Client.__new__` 绕过 `__init__` 时也得有它。
    # 类级那个是**共享**的（会攒各测试的样本），只用于兜底，实例化时必被覆盖。
    clock: "ClockEstimator" = ClockEstimator()
    _link_until: float = 0.0
    _link_fails: int = 0
    _link_kinds: dict = {}
    _sse_live: int = 0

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
        # ★ `timeout=None` 的语义是"**没有任何超时**"（httpx 连 connect/pool 一起关掉），
        #   不是"用默认值"。旧代码 `get()/post()` 的默认参数就是 `None`，于是**所有**
        #   没显式传超时的调用（含出牌/吃/碰/杠的动作 POST、/notify 流）都在裸奔。
        #   这里把它显式化成"用客户端默认超时"——一处修好所有调用点。
        self.default_timeout = httpx.Timeout(timeout, connect=10.0)
        self._client = httpx.AsyncClient(
            base_url=self.server,
            verify=False,  # 自签证书
            timeout=self.default_timeout,
            limits=httpx.Limits(max_connections=MAX_CONN,
                                max_keepalive_connections=min(MAX_CONN, 16)),
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        )
        self._probes: dict[str, list[float]] = {}
        # 服务器时钟偏移估计（摄入延迟探针用；**零额外请求**——白嫖每条响应自带的 Date 头）。
        # 事件 `ts` 是整秒、本机钟慢 ~3s，没有它就没有任何"端到端延迟"可言（见 net/latency.py）。
        self.clock = ClockEstimator()
        self._tok_lock = asyncio.Lock()
        self._conc = asyncio.Semaphore(MAX_CONC)   # 并发在飞上限（服务端 >~8 即 429）
        self._sse_slots = asyncio.Semaphore(MAX_SSE)   # SSE 流槽位（治泄漏任务刷连接）
        self._sse_live = 0                             # 当前活着的 SSE 流数（探针/告警用）
        # 链路级共享退避（见 `_note_link_fail`）
        self._link_until = 0.0
        self._link_fails = 0
        self._link_kinds: dict[str, int] = {}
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

    def _note_link_fail(self, kind: str, path: str) -> None:
        """连接层失败 → 连续够多次才启动会话级共享退避（全体让路）。

        门限见 `LINK_MIN_FAILS`：孤立单次失败只记数、不拦请求（各桌自己那 0.2~1s 退避
        已经够了）；多桌同时失败才是真断链，这时让全体一起等，别合成 4 次/秒的重试压力。
        """
        self._link_fails += 1
        self._link_kinds[kind] = self._link_kinds.get(kind, 0) + 1
        if self._link_fails < LINK_MIN_FAILS:
            return
        delay = min(LINK_BACKOFF_BASE * (2 ** (self._link_fails - LINK_MIN_FAILS)), LINK_BACKOFF_CAP)
        if LINK_GATE_ON:
            self._link_until = max(self._link_until, time.monotonic() + delay)
        if self._link_fails == LINK_MIN_FAILS or self._link_fails % 10 == 0:
            log.error("[net-health] 链路不可达（%s on %s，连续 %d 次）%s",
                      kind, path, self._link_fails,
                      f"→ 全会话退避 {delay:.1f}s" if LINK_GATE_ON else "（仅记录，未压请求）")

    def _note_link_ok(self) -> None:
        if self._link_fails:
            log.warning("[net-health] 链路恢复（此前连续 %d 次连接层失败：累计 %s）",
                        self._link_fails, dict(self._link_kinds))
        self._link_fails = 0
        self._link_kinds = {}
        self._link_until = 0.0

    async def _link_gate(self, urgent: bool) -> None:
        """共享退避闸：把"10 桌各自狂重试"变成"全体一起等"。加抖动避免同刻齐醒。

        **urgent（出牌/吃/碰/杠）一律不拦**（2026-09-14 实测教训）。
        这些请求的窗口只有 DiscardTimeoutSec=3s，而退避是按 2^(连续失败次数) 涨的：
        连续 5 次 ConnectTimeout 就退避 4 秒 —— 正好把整个出牌窗盖住。实测房
        `a_f7da20bbc114_r1_b1_t0` 第 3 局第一手：13:29:39 决策出 1t，POST 被这个闸
        压到 13:29:43 才发出 → 409 → 服务端代打，把刚摸到的**白（财神）**打了出去。
        链路真断时急发一次也无害（立刻失败、交给上层重试）；链路没断时压它才是纯亏。
        `_send` 里 urgent 路径"绝不为并发槽排队"是同一个道理。

        **默认不开**（见 `LINK_GATE_ON`）：只在显式 `HZ_LINK_GATE=1` 时压轮询。
        """
        if urgent or not LINK_GATE_ON:
            return
        now = time.monotonic()
        if now < self._link_until:
            wait = self._link_until - now + random.uniform(0.0, 0.3)
            self._probe("link_wait", wait * 1000.0)
            await asyncio.sleep(wait)

    async def close(self):
        await self._client.aclose()

    async def request(self, method: str, path: str, *, body=None, timeout: float | None = None,
                      urgent: bool = False):
        url = self._client.base_url.join(path)
        await self._link_gate(urgent)
        # 全请求(GET+POST)走共享令牌桶；urgent(POST 动作)最多等 0.10s 即放行。
        _t0 = time.monotonic()
        await self._acquire(urgent)
        self._probe(f"{method}_bucket", (time.monotonic() - _t0) * 1000.0)
        for attempt in range(self.max_429_retries + 1):
            self._tick_request(method, path)
            try:
                r = await self._send(method, url, body, timeout, urgent)
            except httpx.HTTPError as e:
                kind = type(e).__name__
                # 判"链路不可达"：连接类错误一律算；读超时只在"这次本来等很久"时算
                # （短轮询靠读超时表示"这段时间没事件"，那是正常空闲，不是断链）。
                if kind in _LINK_ERRORS or (kind == "ReadTimeout"
                                            and (timeout is None
                                                 or timeout >= _LINK_READ_TIMEOUT_MIN)):
                    self._note_link_fail(kind, path)
                raise ApiError(0, {"error": "NETWORK", "kind": kind,
                                   "message": str(e)}) from e
            self._note_link_ok()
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

        **非 urgent 等待也必须有上限**（2026-09-14 修）：旧版是裸 `async with self._conc`。
        只要有 MAX_CONC 个请求卡在网络上（半开连接、池等待），**其余所有请求永久排队**，
        主循环再也转不动（实测 0914 夜場冻结期那两桌触发 `心跳僵死 60s/74s`）。
        现在超时即抛 `ApiError(0)`，让上层退避重试 —— 宁可少打一次，不可全局僵死。
        """
        # ★ 2026-10-05：`timeout` 传 **float** 时，语义是「**读**超时」（调用方只想说
        #   "这段时间没事件就算了"），但 httpx 收到 float 会包成 `Timeout(t)` ——
        #   **connect/read/write/pool 四个一起变 t**。于是短拉的 pool 超时被压到
        #   1.5s（`_poll_short` 默认）甚至 0.6s（`_CURSOR_BACKFILL_SECS`），
        #   而客户端默认 pool 是 45s ⇒ **池子一忙，短拉立刻 PoolTimeout**；
        #   `_poll_short` 又把它当"没有新事件"静默吞掉 ⇒ 该桌什么都收不到 ⇒ **服务端摸切**。
        #   真服 2026-10-05 16:58 房 `a_fe5b96a46092`：一分钟内 10 桌集体失联、
        #   提交 62/min → 1/min、代打 27/min，PoolTimeout 累计 100。
        #   ⚠️ **urgent（动作 POST）不采用这套** —— 出牌窗只有 3s，给它 45s 的 pool 等待
        #   毫无意义（等到也丢窗），保持原样（float 全套）。
        if timeout is None:
            to = self.default_timeout
        elif urgent or isinstance(timeout, httpx.Timeout):
            to = timeout
        else:
            to = httpx.Timeout(timeout,
                               connect=self.default_timeout.connect,
                               write=self.default_timeout.write,
                               pool=self.default_timeout.pool)
        if not urgent:
            t0 = time.monotonic()
            try:
                await asyncio.wait_for(self._conc.acquire(), timeout=CONC_WAIT)
            except asyncio.TimeoutError as e:
                self._probe(f"{method}_conc", (time.monotonic() - t0) * 1000.0)
                raise ApiError(0, {"error": "CONC_BUSY",
                                   "message": f"并发槽 {MAX_CONC} 全满，等满 "
                                              f"{CONC_WAIT:.1f}s 仍无位"}) from e
            self._probe(f"{method}_conc", (time.monotonic() - t0) * 1000.0)
            t1 = time.monotonic()
            try:
                r = await self._client.request(
                    method, str(url), json=body if body is not None else None, timeout=to
                )
            finally:
                self._conc.release()
            self._probe(f"{method}_net", (time.monotonic() - t1) * 1000.0)
            # 白嫖 Date 头估服务器时钟偏移（`_probe` 只看网络往返，这里补"时钟"那一维）
            self.clock.note_response(t1, time.monotonic(), r.headers.get("date"))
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
            r = await self._client.request(
                method, str(url), json=body if body is not None else None, timeout=to
            )
            self.clock.note_response(t1, time.monotonic(), r.headers.get("date"))
            return r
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

        **超时必须显式给全**：旧版 `stream(..., timeout=None)` 的语义是"没有任何超时"
        （httpx 把 connect/read/pool 一起关掉），TCP 半开时 `aiter_lines()` 永久阻塞 ——
        不抛错、不返回、不触发重连。实测 2026-09-13 通宵轮第 37 轮就是这样静默卡死到天亮。
        这里给 `read=SSE_IDLE`（**宽**值，只管最终发现半开），connect/pool 都有限 ——
        活跃性由 `_notify_loop` 的退避负责，不靠读超时。
        （反例：`ccc393e` 曾用 60s 读超时，把空闲但健康的流反复掐断、重连数 5.6×，
          已被 `4137504` 回退。读超时的值只能往宽了取。）

        **另设连接槽位上限**：`/notify` 不吃 state 的 16/s 额度（门户 §2.3），所以它既不受
        令牌桶约束、也不占 `_conc` —— 一个泄漏的循环能无限刷连接（实测 12208 条）。
        拿不到槽位就抛错，让 `_notify_loop` 退避重试。
        """
        t_slot = time.monotonic()
        try:
            await asyncio.wait_for(self._sse_slots.acquire(), timeout=SSE_SLOT_WAIT)
        except asyncio.TimeoutError as e:
            raise ApiError(0, {"error": "SSE_SLOT_BUSY",
                               "message": f"SSE 流已达上限 {MAX_SSE}（疑似有泄漏的订阅）"}) from e
        self._probe("sse_slot", (time.monotonic() - t_slot) * 1000.0)
        self._sse_live += 1
        if self._sse_live > 0 and self._sse_live == MAX_SSE:
            log.warning("SSE 流已达上限 %d（正常应≈桌数）—— 查是否有泄漏的 notify 任务",
                        MAX_SSE)
        url = self._client.base_url.join(path)
        to = httpx.Timeout(connect=10.0, read=SSE_IDLE, write=10.0, pool=10.0)
        try:
            async with self._client.stream("GET", str(url), timeout=to) as resp:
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
        finally:
            self._sse_live -= 1
            self._sse_slots.release()
