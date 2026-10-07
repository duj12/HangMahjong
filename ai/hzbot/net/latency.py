"""摄入延迟与窗口效率探针 + 服务器时钟偏移估计。

为什么需要它
------------
2026-10-07 复盘真服跑批（`logs/free_prod_1007_1323`，17 轮 / 259 分钟）确诊：
**13.7% 的碰/吃提交被 409 拒绝**（`claim-probe ok=False 273/1997`），出牌反复被服务端代打摸切。
但归因当时是**拼凑**出来的：`[http-probe] GET_bucket` 只说"我方令牌桶排队"
（p90 378–1363ms / p99 836–3702ms / max 4044ms），却**没有一条日志**能把
"事件在服务端发生"到"我们把它处理完"的**端到端**延迟量出来。缺了它，改完只能看
超窗率有没有降，**看不出降在哪一段**，也没法判断某次改动是不是"看着变好、其实换了瓶颈"。

这个模块补的正是那一环：

  · `ClockEstimator` —— 事件自带 `ts`，但它是**整秒**（`{"seq":1,...,"ts":1788880009}`），
    且本机墙钟**慢约 3 秒**（`docs/PROGRESS.md` 记载）⇒ 直接 `now - ts` 是废的，必须先估偏移。
    偏移用**任意响应的 HTTP `Date` 头**估（不额外发请求）：`Date` 是服务端墙钟（整秒），
    配合 RTT 中点即可解出偏移；取中位数抗抖动。
  · `ArrivalProbe` —— 按事件类型分桶统计**到达延迟**（= notify 只推水位 ⇒ 必须第二跳拉
    `/state` 这条链的真实代价），并统计**窗口效率**（从事件发生到我们 POST 出去花了多久，
    对比碰/吃 1s、出牌 3s 的窗）。

量化口径的诚实说明
------------------
`ts` 只有整秒精度 ⇒ 单条延迟有 **±0.5s 量化偏差**（实现里按 `ts + 0.5` 去偏，
把偏差变成零均值）。**别拿它做亚秒级判决** —— 判"是不是慢了 2~3 秒"够用，
判"是 120ms 还是 180ms"不行；后者要看 `ArrivalProbe` 里那些纯 `time.monotonic()` 的段。
"""
from __future__ import annotations

import collections
import logging
import statistics
import time
from email.utils import parsedate_to_datetime

log = logging.getLogger("hzbot.http")

# 每个桶攒够这么多样本打一条分位行（对齐 `game_loop._probe_add` 的 200）。
PROBE_N = 200
# 事件 `ts` 的量化步长（整秒）；去偏用半步。
_TS_QUANTUM_MS = 1000.0
_TS_HALF_MS = _TS_QUANTUM_MS / 2.0


def _fmt_pcts(xs: list[float]) -> str:
    """p50/p90/p99/max —— 与 `game_loop._probe_add` 同一套口径。"""
    s = sorted(xs)

    def q(p: float) -> float:
        return s[min(int(len(s) * p), len(s) - 1)]

    return "n=%d p50=%.0f p90=%.0f p99=%.0f max=%.0f" % (len(s), q(.5), q(.9), q(.99), s[-1])


class ClockEstimator:
    """估计「服务端 epoch − 本机 epoch」的偏移（毫秒，正数=服务端走得快）。

    本机墙钟慢 ⇒ 偏移为正 ⇒ `server_epoch = local_epoch + offset`。

    **不要**直接用 `time.time() - ts`：一是本机钟不准，二是跑批中途可能被 NTP 拨动。
    这里把本地 epoch 锚在 `(wall0, mono0)` 上（单调钟推算），既免疫拨钟，
    又只需一个有抖动的偏移量。

    数据来源只有 HTTP `Date` 头（整秒精度）。`Date` 是**响应生成时刻**的服务端墙钟，
    近似等于请求中点 ⇒ `offset_i = date + 0.5s − local_epoch(中点)`。
    """

    def __init__(self, samples: int = 64):
        self._wall0 = time.time()
        self._mono0 = time.monotonic()
        self._offs: collections.deque[float] = collections.deque(maxlen=samples)
        # ts 侧交叉校验：`ts + 半秒 − local_epoch(收到)` ≈ `−(真实到达延迟)` ≤ offset。
        # 取 max ⇒ 最接近 offset 的那个样本（某个事件几乎零延迟到达时最准）。
        self._max_ts_off: float | None = None
        self._warned = False

    # ---- 本地 epoch（单调推，不读墙钟）----
    def local_epoch_ms(self, mono: float) -> float:
        return (self._wall0 + (mono - self._mono0)) * 1000.0

    def note_response(self, t_send_mono: float, t_recv_mono: float,
                      date_header: str | None) -> None:
        """每条 HTTP 响应都喂一次（零额外请求）。解析失败静默跳过。

        ⚠️ 两个时刻必须都是 **`time.monotonic()`** 读数（不是 `time.time()`）——
        本类刻意只认单调钟，混进来一个墙钟读数会算出一个"看着像真的"的荒唐偏移。
        """
        if not date_header:
            return
        try:
            dt = parsedate_to_datetime(date_header)
            date_ms = dt.timestamp() * 1000.0
        except Exception:  # noqa: BLE001 头格式异常不值得让业务受影响
            return
        mid = (t_send_mono + t_recv_mono) / 2.0
        # `Date` 整秒截断 ⇒ +半秒去偏
        self._offs.append(date_ms + _TS_HALF_MS - self.local_epoch_ms(mid))

    def note_event_ts(self, ts: float, recv_mono: float) -> None:
        """事件 `ts`（秒）与本地收到时刻的交叉校验，见 `_max_ts_off` 注释。"""
        off = ts * 1000.0 + _TS_HALF_MS - self.local_epoch_ms(recv_mono)
        if self._max_ts_off is None or off > self._max_ts_off:
            self._max_ts_off = off

    @property
    def trusted(self) -> bool:
        return len(self._offs) >= 3

    @property
    def offset_ms(self) -> float:
        """中位数偏移。样本不足返回 0（= 当本机钟准，退化为旧口径）。"""
        if not self._offs:
            return 0.0
        return statistics.median(self._offs)

    def server_epoch_ms(self, mono: float) -> float:
        return self.local_epoch_ms(mono) + self.offset_ms

    def check(self) -> None:
        """偏移自洽性检查：`max(ts 侧) − offset` 恒应 ≤ ~0.5s。

        `ts 侧估计 ≈ offset − 真实延迟`，而真实延迟 ≥ 0 ⇒ 它**不可能**比 offset 大太多。
        若大了，说明 offset 估小了（本机钟比我们以为的更快）⇒ 报出来，
        别让一个坏估计**静默**产出看着合理的垃圾数字。
        """
        if self._warned or self._max_ts_off is None or not self.trusted:
            return
        gap = self._max_ts_off - self.offset_ms
        if gap > 500.0:
            self._warned = True
            log.warning("[latency] ⚠ 时钟偏移可疑：Date 侧 %.0fms，ts 侧上界 %.0fms"
                        "（差 %.0fms > 500ms）—— 摄入延迟数字可能系统性偏小",
                        self.offset_ms, self._max_ts_off, gap)


class ArrivalProbe:
    """单桌的摄入延迟 + 窗口效率统计。

    两个指标各回答一个独立问题：

    · **到达延迟**：事件在服务端发生 → 我们处理到它，隔了多久？
      这是"notify 只推 `{"seq":N}` 水位、内容必须第二跳拉 `/state`"这条链的**总代价**，
      也是碰/吃 1s 窗被吃掉的直接原因。
    · **窗口效率**：从触发事件（自家摸牌 / 他家弃牌）到我们 **POST 发出**隔了多久，
      对比该动作的窗长（碰/杠 1s、吃 2s、出牌 3s）⇒ 直接看出"有多少次注定超窗"。

    `over`（超预算次数）与 `[claim-probe] ok=False` 的区别：前者**在提交前**就知道注定来不及，
    后者是**提交后**被服务端拒。两者都该降，但降法不同（前者靠降延迟，后者才是修窗口）。
    """

    def __init__(self, role: str, gid: str, clock: ClockEstimator,
                 *, enabled: bool = True):
        self._role = role
        self._gid = gid
        self._clock = clock
        self._enabled = enabled
        # 到达延迟：key = (事件类型, 是否开着窗) —— 开窗的那批最吃延迟，必须单列
        self._lag: dict[tuple, list[float]] = {}
        self._no_ts = 0
        self._warned_no_ts = False
        # 窗口效率：kind -> {"buf": [...], "n": int, "over": int, "budget": float|None}
        self._win: dict[str, dict] = {}
        self._budgets: dict[str, float] = {}
        self._epochs = 0

    # ---- 配置 ----
    def set_budgets(self, budgets: dict[str, float]) -> None:
        """各动作的窗长（毫秒），来自房间 config（`PengTimeoutSec` 等）。"""
        self._budgets = dict(budgets)

    # ---- 摄入 ----
    def note_event(self, ev: dict, recv_mono: float, *, has_window: bool) -> float | None:
        """记一条事件的到达延迟，返回**算出的延迟（毫秒）**。

        返回值是给调用方复用的（Phase 2.3 用它标定出牌兜底）：同一套"服务器 ts + 时钟偏移"
        的数学**只在这里实现一次**，调用方别自己再算一遍 —— 两边算法一旦漂移，
        探针报的数字和兜底用的数字就对不上，而那种不一致**看不出来**。

        没有 `ts` 时返回 `None`（**绝不伪造**：只计数 + 一条一次性告警）。
        """
        if not self._enabled:
            return None
        ts = ev.get("ts")
        if not isinstance(ts, (int, float)):
            # **绝不伪造**：没有 ts 就只计数，并明确喊出来，免得"零样本"被当成"零问题"
            self._no_ts += 1
            if not self._warned_no_ts:
                self._warned_no_ts = True
                log.warning("[latency] %s %s ⚠ 事件无 ts 字段，摄入延迟不可测"
                            "（只计数，不产出延迟数字）", self._role, self._gid)
            return None
        self._clock.note_event_ts(ts, recv_mono)
        lag = self._clock.server_epoch_ms(recv_mono) - (float(ts) * 1000.0 + _TS_HALF_MS)
        key = (str(ev.get("type") or "?"), bool(has_window))
        buf = self._lag.setdefault(key, [])
        buf.append(lag)
        if len(buf) >= PROBE_N:
            etype, win = key
            log.info("[latency] %s %s %s win=%d %s (ms)",
                     self._role, self._gid, etype, int(win), _fmt_pcts(buf))
            buf.clear()
            self._epochs += 1
        return lag

    # ---- 提交 ----
    def note_post(self, kind: str, trigger_ts, send_mono: float) -> None:
        """`trigger_ts` = 触发这一手的那个事件的服务器 ts（秒）。

        碰/杠/吃 → 开窗的那张**他家弃牌**；出牌 → **自家摸牌**。
        `trigger_ts` 为空（触发事件没带 ts）就直接跳过，不编造。
        """
        if not self._enabled or not isinstance(trigger_ts, (int, float)):
            return
        lat = self._clock.server_epoch_ms(send_mono) - (float(trigger_ts) * 1000.0 + _TS_HALF_MS)
        d = self._win.setdefault(kind, {"buf": [], "n": 0, "over": 0})
        budget = self._budgets.get(kind)
        d["n"] += 1
        d["buf"].append(lat)
        if budget and lat > budget:
            d["over"] += 1
        if len(d["buf"]) >= PROBE_N:
            log.info("[window-eff] %s %s %s %s over=%d/%d budget=%sms",
                     self._role, self._gid, kind, _fmt_pcts(d["buf"]),
                     d["over"], d["n"],
                     "%.0f" % budget if budget else "?")
            d["buf"].clear()

    # ---- 收工 ----
    def summary(self) -> None:
        """收桌时把剩余样本抖出来，并**显式**报告零样本（沿用体检脚本的零样本纪律）。"""
        if not self._enabled:
            return
        emitted = False
        for (etype, win), buf in self._lag.items():
            if buf:
                log.info("[latency] %s %s %s win=%d %s (ms) [收桌]",
                         self._role, self._gid, etype, int(win), _fmt_pcts(buf))
                emitted = True
        for kind, d in self._win.items():
            if d["buf"]:
                budget = self._budgets.get(kind)
                log.info("[window-eff] %s %s %s %s over=%d/%d budget=%sms [收桌]",
                         self._role, self._gid, kind, _fmt_pcts(d["buf"]),
                         d["over"], d["n"], "%.0f" % budget if budget else "?")
                emitted = True
        if not emitted and self._no_ts == 0:
            log.warning("[latency] %s %s ⚠ 0 条样本 —— 探针一条都没记上"
                        "（不是「没问题」，先查探针有没有被调用）", self._role, self._gid)
        if self._no_ts:
            log.warning("[latency] %s %s 无 ts 事件 %d 条（未计入延迟统计）",
                        self._role, self._gid, self._no_ts)
