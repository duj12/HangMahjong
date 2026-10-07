"""摄入延迟探针单测（2026-10-07，Phase 0）。

三件必须有测试兜住的事，因为它们在真服上**错得看不出来**（数字看着合理、其实全是垃圾）：

1. **时钟偏移**：本机墙钟慢 ~3s（`docs/PROGRESS.md`），而事件 `ts` 是整秒。没有偏移估计，
   `now − ts` 就是废的。测试用"构造一个已知偏移的假服务端"来验证估计器能把它找回来。
2. **`ts` 量化**：+0.5s 去偏后，单条延迟的误差必须落在 ±500ms 内（这是口径的**能力边界**，
   不是 bug）；同时验证没有 `ts` 的事件**只计数不伪造**。
3. **窗口效率**：`over=K/n` 必须真的按预算判超，且收桌零样本时必须**显式告警**
   （"零样本不许报 ✅" —— 体检脚本同一条纪律）。
"""
from __future__ import annotations

import logging
import unittest
from email.utils import formatdate

from hzbot.net.latency import PROBE_N, ArrivalProbe, ClockEstimator


class _Capture(logging.Handler):
    """把探针的日志行收进列表，供断言（探针输出即它的对外契约）。"""

    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def _capture(logger_name: str = "hzbot.http") -> _Capture:
    h = _Capture()
    lg = logging.getLogger(logger_name)
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    return h


def _clock(skew_ms: float = 0.0) -> ClockEstimator:
    """构造一个已喂过一条响应的时钟估计器（偏差已知）。"""
    import time
    c = ClockEstimator()
    m = time.monotonic()
    c.note_response(m, m + 0.01,
                    formatdate(c.local_epoch_ms(m) / 1000.0 + skew_ms / 1000.0, usegmt=True))
    return c


class ClockEstimatorTest(unittest.TestCase):
    def _feed(self, clock: ClockEstimator, skew_ms: float, n: int = 64):
        """喂 n 条响应：假服务端墙钟 = 本机墙钟 + skew（skew 全程**恒定**）。

        ★ 相位必须来自**采样时刻**（本地单调钟扫过一整秒），**不能**只往服务端时间上加相位 ——
        后者等于每个样本换了一个真值偏移，中位数就成了"相位的中位数"而不是偏移。
        （踩过：那样写出来的测试会报 +839ms 的假失败，而估计器本身是准的。）
        真实请求本来就散在任意亚秒时刻上，所以"本地扫一整秒"正是生产里的样子。
        """
        import time
        base = time.monotonic()
        for i in range(n):
            m = base + (i / n)                       # 扫过一整秒 ⇒ 整秒截断的相位铺满
            srv = (clock.local_epoch_ms(m) + skew_ms) / 1000.0
            clock.note_response(m, m + 0.05, formatdate(srv, usegmt=True))

    def test_recovers_known_offset(self):
        """真值 +7350ms 必须被找回，且受整秒量化限制，误差应在 ±500ms 内。"""
        for skew in (7350.0, -2100.0, 0.0, 500.0):
            c = ClockEstimator()
            self._feed(c, skew)
            self.assertTrue(c.trusted)
            self.assertLess(abs(c.offset_ms - skew), 500.0,
                            f"偏移估计 {c.offset_ms:.0f}ms 偏离真值 {skew:.0f}ms 过多")

    def test_no_samples_is_zero_not_garbage(self):
        """一条响应都没有时：偏移=0、不 trusted，绝不编造。"""
        c = ClockEstimator()
        self.assertEqual(c.offset_ms, 0.0)
        self.assertFalse(c.trusted)

    def test_bad_date_header_ignored(self):
        """畸形 Date 头静默跳过，不能污染已攒的样本。"""
        import time
        c = ClockEstimator()
        m = time.monotonic()
        c.note_response(m, m + 0.01, "not a date")
        c.note_response(m, m + 0.01, "")
        c.note_response(m, m + 0.01, None)
        self.assertEqual(c.offset_ms, 0.0)

    def test_server_epoch_uses_offset(self):
        import time
        c = ClockEstimator()
        self._feed(c, 5000.0)
        m = time.monotonic()
        self.assertAlmostEqual(c.server_epoch_ms(m) - c.local_epoch_ms(m),
                               c.offset_ms, places=6)

    def test_check_warns_when_offset_too_small(self):
        """ts 侧上界比 Date 侧大 >500ms ⇒ 偏移估小了，必须告警（不许静默）。"""
        import time
        c = ClockEstimator()
        self._feed(c, 0.0)
        # 伪造一个"比本地钟晚 3s 才发生"的事件：ts 侧上界会远超 Date 侧估计
        m = time.monotonic()
        c.note_event_ts(c.local_epoch_ms(m) / 1000.0 + 3.0, m)
        h = _capture()
        c.check()
        self.assertTrue(any("时钟偏移可疑" in ln for ln in h.lines), h.lines)

    def test_check_silent_when_consistent(self):
        """自洽时不告警（别把正常说成可疑，否则告警会被忽略）。"""
        h = _capture()
        c = ClockEstimator()
        self._feed(c, 0.0)
        c.check()
        self.assertFalse(any("时钟偏移可疑" in ln for ln in h.lines), h.lines)


class ArrivalProbeTest(unittest.TestCase):
    def _clock(self, skew_ms: float = 0.0) -> ClockEstimator:
        return _clock(skew_ms)

    def _probe(self, **budgets) -> ArrivalProbe:
        p = ArrivalProbe("t", "g", self._clock())
        p.set_budgets(budgets)
        return p

    def test_lag_within_quantisation_bound(self):
        """真值 800ms：`ts` 整秒 ⇒ 结果必须落在 800±500ms。"""
        import time
        p = self._probe(peng=1000.0)
        c = p._clock
        ev_ts = int(c.local_epoch_ms(time.monotonic()) / 1000.0)
        p.note_event({"type": "tile_discarded", "ts": ev_ts},
                     time.monotonic() + 0.8, has_window=True)
        (etype, win), buf = next(iter(p._lag.items()))
        self.assertEqual((etype, win), ("tile_discarded", True))
        self.assertLess(abs(buf[0] - 800.0), 500.0, f"lag={buf[0]:.0f}ms")

    def test_has_window_splits_buckets(self):
        """开窗事件与普通事件必须分桶 —— 混在一起会把窗口问题稀释掉。"""
        import time
        p = self._probe()
        ts = int(p._clock.local_epoch_ms(time.monotonic()) / 1000.0)
        for hw in (True, False, True):
            p.note_event({"type": "tile_discarded", "ts": ts}, time.monotonic(),
                         has_window=hw)
        self.assertEqual(sum(len(v) for v in p._lag.values()), 3)
        self.assertEqual(len(p._lag), 2)

    def test_missing_ts_counted_not_faked(self):
        """没有 ts 的事件：只计数 + 一条一次性告警，**不得**产出延迟数字。"""
        h = _capture("hzbot.http")
        p = self._probe()
        p.note_event({"type": "tile_drawn"}, 123.0, has_window=True)   # 无 ts
        p.note_event({"type": "tile_drawn", "ts": None}, 123.0, has_window=True)
        self.assertEqual(p._no_ts, 2)
        self.assertEqual(p._lag, {})
        self.assertEqual([ln for ln in h.lines if "无 ts 字段" in ln].__len__(), 1,
                         "告警只应打一次（限频）")

    def test_over_budget_counts(self):
        """预算 1000ms：400ms 不超、1400ms 超 ⇒ over=1/2。"""
        import time
        p = self._probe(peng=1000.0)
        c = p._clock
        ts = int(c.local_epoch_ms(time.monotonic()) / 1000.0)
        p.note_post("peng", ts, time.monotonic() + 0.4)
        p.note_post("peng", ts, time.monotonic() + 1.4)
        d = p._win["peng"]
        self.assertEqual(d["n"], 2)
        self.assertEqual(d["over"], 1)

    def test_emit_percentiles_at_probe_n(self):
        """攒够 PROBE_N 条就打一行分位（探针的可见性契约）。"""
        import time
        from hzbot.net.latency import PROBE_N
        h = _capture("hzbot.http")
        p = self._probe(peng=1000.0)
        ts = int(p._clock.local_epoch_ms(time.monotonic()) / 1000.0)
        for _ in range(PROBE_N):
            p.note_event({"type": "tile_drawn", "ts": ts}, time.monotonic(),
                         has_window=True)
        self.assertTrue(any("[latency]" in ln and "p99=" in ln for ln in h.lines), h.lines)

    def test_note_post_without_ts_is_noop(self):
        """触发事件没带 ts ⇒ 跳过，不编造（也不该崩）。"""
        p = self._probe(peng=1000.0)
        p.note_post("peng", None, 123.0)
        self.assertEqual(p._win, {})

    def test_summary_zero_samples_warns(self):
        """★ 零样本必须显式告警 —— 沿用体检脚本「零样本不许报 ✅」的纪律。"""
        h = _capture("hzbot.http")
        p = self._probe(peng=1000.0)
        p.summary()
        self.assertTrue(any("⚠ 0 条样本" in ln for ln in h.lines), h.lines)

    def test_summary_flushes_leftovers(self):
        h = _capture("hzbot.http")
        p = self._probe(peng=1000.0, discard=3000.0)
        p.note_post("peng", 100.0, 101.0)
        p.summary()
        self.assertTrue(any("[window-eff]" in ln and "收桌" in ln for ln in h.lines), h.lines)
        self.assertFalse(any("⚠ 0 条样本" in ln for ln in h.lines),
                         "有样本时不该再喊零样本")

    def test_disabled_probe_records_nothing(self):
        """`HZ_LATENCY_PROBE=0` 时探针完全静默（零行为改动的回退口）。"""
        p = ArrivalProbe("t", "g", self._clock(), enabled=False)
        p.set_budgets({"peng": 1000.0})
        p.note_event({"type": "tile_drawn", "ts": 1}, 1.0, has_window=True)
        p.note_post("peng", 1, 1.0)
        p.summary()
        self.assertEqual(p._lag, {})
        self.assertEqual(p._win, {})


if __name__ == "__main__":
    unittest.main()
