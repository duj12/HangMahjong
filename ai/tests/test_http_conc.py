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
    c._hang = asyncio.Semaphore(24)          # 挂起的长轮询专用额度（2026-10-08）
    c._probes = {}                           # 分段探针容器（http._probe 用）
    c._tok_lock = asyncio.Lock()
    c._tokens = 10 ** 6                      # 令牌桶给足，隔离出"并发闸"这一个变量
    c._tok_last = time.monotonic()
    # 分层桶（Phase 1.2）同样给足：这些用例量的是**并发闸/退避**，不是限流。
    c._hot_tokens = c._bg_tokens = 10 ** 6
    c._hot_last = c._bg_last = time.monotonic()
    c._n_hot_over = c._n_act_over = c._n_wall_gated = 0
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
    """分层令牌桶（2026-10-07 Phase 1.1 / 1.2，同日由 R1/R2/R2b/R3 四臂实测定稿）。

    这四件事分开测，因为它们在真服上**错得看不出来**：
    · 超发档拿不到令牌就**当场发**（不许改成严格排队）—— 严格排队实测 p99 1.8s、超窗 12%；
    · `bg` 有 `BG_RPS` 天花板且**不偷主桶额度** —— 全量快照/补拉不许抢增量的令牌；
    · 撞墙守卫要有刹车，否则"顶满"和"撞墙"之间没有中间态；
    · **负债默认关**（`STRICT_TOKENS=0`）：R2（开）p99 2622ms vs R2b（关）188ms，
      两臂**只差这一个开关**，超窗率 14.2% vs 5.1%。这条最反直觉，所以单列一条测试。
    """

    async def test_over_issue_tier_does_not_wait(self):
        """`hot` / `action` 是**超发档**：桶抽干后仍要**立刻**发出去（不许退化成严格排队）。

        ★ 这是四臂实测的结论：增量若严格排队，10 桌同拍唤醒时排在最后的必丢 1s 碰窗
        （`GET_bucket` p99 1651ms）。曾经改严过一次（29fbc7e），R3 复现了同样的 1.8s。
        """
        for prio in ("hot", "action"):
            c = _mk_client(conc=2)
            c._hot_tokens = 0.0
            c._hot_last = time.monotonic()
            with mock.patch.object(H, "TOTAL_RPS", 0.01), mock.patch.object(H, "HOT_WAIT", 0.05):
                await asyncio.wait_for(c._acquire(prio == "action", prio), timeout=1.0)
            n_over = c._n_act_over if prio == "action" else c._n_hot_over
            self.assertEqual(n_over, 1, f"`{prio}` 没走超发路径")

    async def test_normal_tier_still_queues(self):
        """`normal` 是严格档：桶抽干后必须**等**，不许超发（留给"丢了也没关系"的调用点）。"""
        c = _mk_client(conc=2)
        c._hot_tokens = 0.0
        c._hot_last = time.monotonic()
        with mock.patch.object(H, "TOTAL_RPS", 0.01), mock.patch.object(H, "HOT_WAIT", 0.05):
            task = asyncio.create_task(c._acquire(False, "normal"))
            try:
                await asyncio.sleep(0.3)
                self.assertFalse(task.done(), "`normal` 超发了 —— 严格档失效")
                self.assertEqual(c._n_hot_over, 0)
            finally:
                task.cancel()

    async def test_debt_defaults_off(self):
        """★ 负债**默认关**：超发不许把桶扣成负数。

        R2（负债开）与 R2b（负债关）只差这一个开关：p99 2622→188ms、超窗 14.2%→5.1%。
        机理：桶一旦负几千，撞墙守卫收回超发权时"等一下"就从 67ms 变成秒级排队。
        """
        self.assertFalse(H.STRICT_TOKENS, "负债默认必须是关 —— 它是实测出来的毒药")
        c = _mk_client(conc=2)
        c._hot_tokens = 0.0
        c._hot_last = time.monotonic()
        with mock.patch.object(H, "TOTAL_RPS", 0.01), mock.patch.object(H, "HOT_WAIT", 0.05):
            await c._acquire(True, "action")
        self.assertEqual(c._n_act_over, 1)
        self.assertGreaterEqual(c._hot_tokens, 0.0, "默认配置下不该留下负债（R2 的 p99 2622ms）")

    async def test_strict_on_records_debt(self):
        """`HZ_STRICT_TOKENS=1` 仍要好用（对拍臂）：超发 ⇒ 桶扣成负数。"""
        c = _mk_client(conc=2)
        c._hot_tokens = 0.0
        c._hot_last = time.monotonic()
        with mock.patch.object(H, "TOTAL_RPS", 0.01), mock.patch.object(H, "HOT_WAIT", 0.05), \
                mock.patch.object(H, "STRICT_TOKENS", True):
            await c._acquire(True, "action")
        self.assertEqual(c._n_act_over, 1)
        self.assertLessEqual(c._hot_tokens, 0.0, "开了记账却白送请求")

    async def test_get_defaults_to_over_issue_tier(self):
        """`get()` 的默认档必须是 `hot`（超发）—— 严格档实测让超窗率从 5.1% 涨到 12%。

        ⚠️ 必须调 `c.get()` 而不是 `c.request()`：`request()` 不带 `priority` 时落在
        `normal`（严格档），那是**另一条**路径 —— 用它测默认档会测出"超时"这种假失败。
        """
        c = _mk_client(conc=2)
        c._hot_tokens = 0.0
        c._hot_last = time.monotonic()
        with mock.patch.object(H, "TOTAL_RPS", 0.01), mock.patch.object(H, "HOT_WAIT", 0.05):
            await asyncio.wait_for(c.get("/api/games/g/state?seq=1", timeout=45), timeout=1.0)
        self.assertEqual(c._n_hot_over, 1, "`get()` 默认没走超发档")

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

    async def test_wall_guard_ignores_get_429s(self):
        """★ 守卫**只数动作 429**：GET 的 429 是主动超发的常态，不许拿它收走超发权。

        R4 实测：把 GET 429 也算进去 ⇒ 守卫全程开着（`wall_gated=971` vs `hot_over=135`）、
        `GET_bucket` p99 回到 1.2~2.3s；R2b（守卫未介入）是 188ms。判据错了就白修。
        """
        c = _mk_client(conc=2)
        c.max_429_retries = 0
        c._client = _Stub429(6)                 # 6 次全是 429（`_Stub429(n)` 只对前 n 次生效）
        await asyncio.gather(*[
            c.request("GET", "/api/games/g/state?seq=1", timeout=45) for _ in range(6)
        ], return_exceptions=True)
        self.assertEqual(c._n_429, 6, "这 6 次 GET 都该吃到 429")
        self.assertEqual(c._429_t, [], "GET 的 429 不许进墙守卫")
        self.assertFalse(c._wall_blocked(), "GET 429 触发了守卫 —— 判据又错了")

    async def test_wall_guard_can_count_get_429s(self):
        """`HZ_WALL_GUARD_GET=1` ⇒ GET 的 429 也进守卫（默认关，见 `WALL_GUARD_GET`）。

        2026-10-08 真服自由对战：一轮里 POST 429 = **0**，429 **100% 是 GET**
        （三次实测 1461/1461、5334/5334、7394/7394 全是 GET）⇒ 默认判据下守卫
        **全程 `wall_gated=0`、一次都没触发** —— 那个闸门在真服是**死的**。
        """
        c = _mk_client(conc=2)
        c.max_429_retries = 0
        c._client = _Stub429(6)
        with mock.patch.object(H, "WALL_GUARD_GET", True):
            await asyncio.gather(*[
                c.request("GET", "/api/games/g/state?seq=1", timeout=45) for _ in range(6)
            ], return_exceptions=True)
        self.assertEqual(c._n_429, 6, "这 6 次 GET 都该吃到 429")
        self.assertEqual(len(c._429_t), 6, "开了开关，GET 429 还是没进守卫")

    async def test_wall_guard_counts_action_429s(self):
        """动作 429 必须照数（那才是"服务端在挡我们的碰/吃/出牌"这个真信号）。"""
        c = _mk_client(conc=2)
        c.max_429_retries = 0
        c._client = _Stub429(1)
        with self.assertRaises(H.ApiError):
            await c.request("POST", "/api/games/g/action", body={}, urgent=True)
        self.assertEqual(len(c._429_t), 1, "动作 429 没进守卫 —— 真刹车没了")

    async def test_wall_guard_blocks_over_issue(self):
        """5s 内动作 429 超阈值 ⇒ 关掉超发（改成老实等令牌），冷却期后自动恢复。"""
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

    async def test_hot_over_switch_off_forces_strict_queue(self):
        """`HZ_HOT_OVER=0` ⇒ hot 严格排队；`action` **不受影响**（碰/吃窗等不起）。

        2026-10-08 真服自由对战：一轮里 `hot_over` 累计 **2996**（全部 GET 的 37.6%），
        被拒率 2.3%→**18.3%** —— 同一轮我们发的 GET **更少**（7966 vs 8355）、429 却 **8 倍**
        （1461 vs 194）。超发在真服是纯代价，所以必须可关、可测。
        """
        c = _mk_client(conc=2)
        c._hot_tokens = 0.0                      # 桶抽干 + 几乎不回填 ⇒ 超发档才走得出去
        c._hot_last = time.monotonic()
        with mock.patch.object(H, "TOTAL_RPS", 0.01), \
                mock.patch.object(H, "HOT_WAIT", 0.05), \
                mock.patch.object(H, "HOT_OVER", False):
            task = asyncio.create_task(c._acquire(False, "hot"))
            try:
                await asyncio.sleep(0.3)
                self.assertFalse(task.done(), "hot 关掉超发后还在超发（该老实等令牌）")
                self.assertEqual(c._n_hot_over, 0)
                self.assertEqual(c._n_wall_gated, 0, "被开关关掉的超发被记成了「撞墙拦截」")
            finally:
                task.cancel()
        # `action` **不受影响** —— 碰/吃窗只有 1s，等不起
        c2 = _mk_client(conc=2)
        c2._hot_tokens = 0.0
        c2._hot_last = time.monotonic()
        with mock.patch.object(H, "TOTAL_RPS", 0.01), \
                mock.patch.object(H, "HOT_WAIT", 0.05), \
                mock.patch.object(H, "HOT_OVER", False):
            await asyncio.wait_for(c2._acquire(True, "action"), timeout=1.0)
        self.assertEqual(c2._n_act_over, 1, "`action` 被连带关掉了超发 —— 会丢碰窗")

    async def test_hot_over_switch_off_in_single_bucket(self):
        """`HZ_PRIO_SPLIT=0` 时开关同样生效（不许只在分桶路径上有效）。"""
        c = _mk_client(conc=2)
        c._tokens = 0.0
        c._tok_last = time.monotonic()
        with mock.patch.object(H, "TOTAL_RPS", 0.01), \
                mock.patch.object(H, "HOT_WAIT", 0.05), \
                mock.patch.object(H, "HOT_OVER", False), \
                mock.patch.object(H, "PRIO_SPLIT_ON", False):
            task = asyncio.create_task(c._acquire(False, "hot"))
            try:
                await asyncio.sleep(0.3)
                self.assertFalse(task.done(), "单桶模式下 hot 还在超发")
                self.assertEqual(c._n_hot_over, 0)
            finally:
                task.cancel()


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


class RetryStormTest(unittest.IsolatedAsyncioTestCase):
    """R6（2026-10-08）：重试风暴治理的三个开关。

    依据（真服 R0，900s）：**物理发送 10324 vs 逻辑请求 7966 = +29.6%**，多出来的全是重试。
    而两条路在把重试**重新同步**：常数退避 0.1s（雷群）+ 重试也享有超发白送权。
    桶本身是错开器（`TOTAL_RPS=15` ⇒ 每 67ms 一个令牌），这两个开关只是**别再绕过它**。
    """

    @staticmethod
    def _drain(c):
        """把 hot 桶**当场**抽干。

        只置 `_hot_tokens=0` 是不够的：`_mk_client` 的 `_hot_last` 是构造时的时刻，
        回填算出来是天文数字 ⇒ `min(TOTAL_BURST, …) = 1` ⇒ 永远 "ok"，超发路径根本走不到。
        `HOT_WAIT` 归零同理：不归零时 0.15s 足够回填满 `TOTAL_BURST=1` 个令牌（15/s ⇒ 67ms/个），
        超发也走不到。两者一起做，超发路径才是**确定性**的。
        """
        c._hot_tokens = 0.0
        c._hot_last = time.monotonic()

    async def test_retry_does_not_overshoot_when_strict(self):
        """`HZ_RETRY_STRICT=1` ⇒ **首发可以超发，重试必须真等令牌**（不记负债的那条严格路）。

        判据用 `_n_hot_over`：桶抽干后首发白送 1 次；重试若也白送就是 2 次。"""
        c = _mk_client(conc=2)
        c.max_429_retries = 1
        c._client = _Stub429(1)          # 第一次 429，第二次 200
        self._drain(c)
        with mock.patch.object(H, "HOT_WAIT", 0.0), \
             mock.patch.object(H, "RETRY_STRICT", True):
            await c.request("GET", "/x", priority="hot", timeout=45)
        self.assertEqual(c._n_hot_over, 1,
                         "重试也走了超发白送 —— 那正是 22.8% 发送量的来源")

    async def test_retry_overshoots_when_switch_off(self):
        """默认（`HZ_RETRY_STRICT=0`）必须**逐字保留今日行为**：重试同样白送。

        ⚠️ 这里必须把 `ACT_429_BACKOFF` 也归零，否则测不出来 —— 0.1s 的常数退避在 15/s
        的桶下**恰好回填一个令牌**，于是重试"碰巧"总能拿到真令牌，白送路径被掩盖。
        真服上桶被 20+ 并发请求长期压空，掩不住 ⇒ 这几行测的正是"桶空时重试干什么"。
        这本身也说明了一件事：**0.1s 常数退避是个和桶速共振的数**，稳态下看不出问题。"""
        c = _mk_client(conc=2)
        c.max_429_retries = 1
        c._client = _Stub429(1)
        self._drain(c)
        with mock.patch.object(H, "HOT_WAIT", 0.0), \
             mock.patch.object(H, "ACT_429_BACKOFF", 0.0):
            await c.request("GET", "/x", priority="hot", timeout=45)
        self.assertEqual(c._n_hot_over, 2, "默认行为被改了 —— 开关必须能精确退回")

    async def test_jitter_backoff_is_longer_than_the_constant(self):
        """`HZ_RETRY_JITTER=1` ⇒ hot 的退避不再是同步器那个 0.1s 常数。"""
        c = _mk_client(conc=2)
        c.max_429_retries = 1
        c._client = _Stub429(1)
        t0 = time.monotonic()
        with mock.patch.object(H, "RETRY_JITTER", True):
            await c.request("GET", "/x", priority="hot", timeout=45)
        dt = time.monotonic() - t0
        self.assertGreaterEqual(dt, H.RETRY_BASE * 0.5 * 0.9,
                                f"抖动退避最短档应 ≈{H.RETRY_BASE * 0.5:.2f}s，实测 {dt:.2f}s")

    async def test_jitter_never_applies_to_action_posts(self):
        """动作 POST 的 0.1s **不许**被抖动改掉 —— "退 1s = 判死刑"只对它成立。"""
        c = _mk_client(conc=2)
        c.max_429_retries = 1
        c._client = _Stub429(1)
        t0 = time.monotonic()
        with mock.patch.object(H, "RETRY_JITTER", True):
            await c.request("POST", "/x", body={}, urgent=True)
        self.assertLess(time.monotonic() - t0, 0.2,
                        "动作 POST 的短退避被抖动吃掉了")

    async def test_zero_retries_override(self):
        """`max_429_retries=0`（平峰拉取用）⇒ 429 直接失败，**一次都不重发**。"""
        c = _mk_client(conc=2)
        c.max_429_retries = 2
        c._client = _Stub429(1)
        with self.assertRaises(H.ApiError):
            await c.request("GET", "/x", priority="hot", timeout=45, max_429_retries=0)
        self.assertEqual(c._n_429, 1)
        self.assertEqual(c._n_send, 1, "号称不重试却发了不止一次")

    async def test_send_counter_is_physical(self):
        """`send` 计**物理发送**（含重试）；`GET` 计**逻辑请求**。两者之比就是重试放大倍数。"""
        c = _mk_client(conc=2)
        c.max_429_retries = 2
        c._client = _Stub429(2)
        await c.request("GET", "/x", priority="hot", timeout=45)
        self.assertEqual(c._n_get, 1, "GET 应只在 request() 入口记一次")
        self.assertEqual(c._n_send, 3, "两次 429 + 一次成功 = 3 次物理发送")


class NetSplitTest(unittest.IsolatedAsyncioTestCase):
    """R7a：网络段分桶 —— 把「`_client.request` 里 4~6s 的尾巴」归到具体请求类型上。

    依据：`_poll_short`（read=**1.5s**）与 `_poll`（read=**45s**）打的是**同一个 URL**
    `/api/games/{gid}/state?seq=N`。于是「`GET_net` p99 秒级」有两种相反的解释：
    短拉自己慢（真问题）vs 长轮询在等（良性）。不分桶，就可能把局间等待读成摄入延迟。
    一个**成功**耗时 4.9s 的 GET 在短拉下不可能 ⇒ 那批只能是长轮询。
    """

    def test_state_short_vs_long_are_separated(self):
        self.assertEqual(H._net_label("GET", "https://h/api/games/g1/state?seq=7", 1.5),
                         "state.short")
        self.assertEqual(H._net_label("GET", "https://h/api/games/g1/state?seq=7", 45.0),
                         "state.long")
        self.assertEqual(H._net_label("GET", "https://h/api/games/g1/state?seq=7", None),
                         "state.long", "不带超时走 default(45s) ⇒ 是长轮询")

    def test_snapshot_is_its_own_bucket(self):
        """`seq=0` 全量快照与增量 `/state` 是**同一个 endpoint** —— 历史上 5132 次
        全量快照把 429 打爆，混在一起就分不清是谁在拖尾巴。"""
        self.assertEqual(H._net_label("GET", "https://h/api/games/g1/state?seq=0", 1.5), "snap")
        self.assertNotEqual(H._net_label("GET", "https://h/api/games/g1/state?seq=0", 1.5), "state.short")

    def test_other_paths(self):
        self.assertEqual(H._net_label("GET", "https://h/api/me", None), "me")
        self.assertEqual(H._net_label("POST", "https://h/api/games/g1/action", 45.0), "act")

    async def test_successful_request_records_split_key(self):
        c = _mk_client(conc=2)
        await c.get("/api/games/g1/state?seq=9", timeout=1.5)
        self.assertIn("GET_net[state.short]", c._probes)
        self.assertIn("GET_net", c._probes, "整体键必须保留 —— 旧体检行照旧读得到")

    async def test_failed_request_is_no_longer_invisible(self):
        """★ 旧探针的盲区：非 urgent 路径把 `_probe` 放在 `try/finally` **之后**，
        请求一抛异常就直接出去了 ⇒ **失败样本一个都进不了统计**，
        `GET_net max` 看着像"最慢的成功请求"，而更慢的 ConnectTimeout 全被丢掉。"""
        class Boom:
            base_url = _BaseURL()          # `request()` 先 join，再进 `_send`

            async def request(self, method, url, **kw):
                raise H.httpx.ReadTimeout("boom")

        c = _mk_client(conc=2)
        c._client = Boom()
        with self.assertRaises(Exception):
            await c.get("/api/games/g1/state?seq=9", timeout=1.5)
        errs = [k for k in c._probes if k.startswith("GET_neterr[")]
        self.assertTrue(errs, f"失败样本又丢了：{list(c._probes)}")
        self.assertIn("ReadTimeout", errs[0], "失败键要带异常类型，才分得清超时与连接错")
        self.assertNotIn("GET_net[state.short]", c._probes,
                         "失败样本不许混进成功行 —— 否则分位数被截断在成功的最大值上")


class HangSlotTest(unittest.IsolatedAsyncioTestCase):
    """挂起的长轮询**单独一条额度**（2026-10-08，门户 §2.1 的纯长轮询路线）。

    为什么需要它：`_conc`（默认 10）是"**在飞干活**"的并发闸，而 10 张桌各挂一条长轮询
    正好把它占满 ⇒ 快照 / cursor 补拉 / 任何别的 GET 全排到后面（R2/R3 那两轮长轮询臂的
    指标变差被记到"长轮询"头上，其实是并发槽被自己占满）。门户 §2.3 允许**每用户 32 条
    并发挂起**，且挂起期间不占 CPU、不发字节 ⇒ 给一条独立宽闸，并在桶上走**严格档**。
    """

    async def test_hang_does_not_wait_on_the_in_flight_gate(self):
        c = _mk_client(conc=1)
        await c._conc.acquire()               # 唯一的"在飞"槽位被占死
        try:
            t0 = time.monotonic()
            r = await c.request("GET", "/api/games/g/state?seq=1", timeout=45.0,
                                priority="hang")
            dt = time.monotonic() - t0
        finally:
            c._conc.release()
        self.assertEqual(r, {"ok": True})
        self.assertLess(dt, 0.30, f"长轮询被 `_conc` 挡住了 {dt:.2f}s —— 那正是要修的")

    async def test_hang_still_bounded_by_its_own_budget(self):
        """独立额度 ≠ 无限：`_hang` 自己也要能挡住超额挂起（防泄漏刷连接）。"""
        c = _mk_client(conc=4)
        c._hang = asyncio.Semaphore(1)
        await c._hang.acquire()
        task = asyncio.create_task(
            c.request("GET", "/api/games/g/state?seq=1", timeout=45.0, priority="hang"))
        await asyncio.sleep(0.2)
        self.assertFalse(task.done(), "`_hang` 用满时该等，不该绕过自己的闸")
        c._hang.release()
        await task

    async def test_hang_over_issues_by_default_but_can_be_made_strict(self):
        """★ 2026-10-09 R13 翻转的契约：**`hang` 默认有界超发**，`HZ_HANG_STRICT=1` 才严格等令牌。

        为什么翻：25 轮配对分析（同轮同环境）—— 碰"前 2s 有 429"失败 **16.4%**、无 429 **6.3%**；
        吃 **11.8%** vs **1.9%**。严格档让长轮询在桶里排到 `GET_bucket` p90 ≈ **800ms**、
        `poll_gap` p99max **1.7~4.8s** —— 那段时间**这桌没有 poll 在飞**，服务端想投递也投不了。
        超发的代价只是 429（被拒一字节不丢，退一个令牌间隔重挂）。
        """
        c = _mk_client(conc=4)
        with mock.patch.object(H, "TOTAL_RPS", 0.5), \
             mock.patch.object(H, "HOT_WAIT", 0.05):
            # ① 默认（HANG_STRICT=False）：桶空也只在 HOT_WAIT 内等，然后就发
            c._hot_tokens = 0.0
            c._hot_last = time.monotonic()
            t0 = time.monotonic()
            await c.request("GET", "/api/games/g/state?seq=1", timeout=45.0, priority="hang")
            self.assertLess(time.monotonic() - t0, 0.3,
                            "默认档长轮询必须**有界超发**（否则这桌会在桶里排队、期间没有 poll 在飞）")
            # ② HZ_HANG_STRICT=1：退回"老实等真令牌"（给对照臂留门）
            c._hot_tokens = 0.0
            c._hot_last = time.monotonic()
            with mock.patch.object(H, "HANG_STRICT", True):
                task = asyncio.create_task(
                    c.request("GET", "/api/games/g/state?seq=2", timeout=45.0, priority="hang"))
                await asyncio.sleep(0.3)
                self.assertFalse(task.done(), "严格档下桶空时必须等真令牌")
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
