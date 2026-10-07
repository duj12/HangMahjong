"""`tools/audit_run.py` 的「服务端断响应」口径回归（2026-10-07）。

为什么要有它：这个指标连续两次报假警报 —— 2026-10-03 那次 28 段/2161s、
2026-10-07 那次 4 段/307s，**全部落在轮间空档**（一轮打完 → 脚本匹配 → 下一轮入席，
这段时间本来就没有请求）。而它恰好是最容易吓人的一项（"我方座位全程由服务端代打"），
所以口径必须锁住：

  * 被 `会话结束 → 自由对战入席` 完整包住的静默 = **预期**，只单列、不计断响应；
  * 正常打牌途中的静默 = **真断线**，照报；
  * 静默一直延续到入席之后（新一轮也没起来）= **真问题**，照报。

对照真实日志（改完后跑的）：0913日場仍 22 段/4321s、0914夜場仍 2 段/750s
（两次真实的断线一分不少），而 1006/1005 两晚的 22/19 段轮间空档全部摘掉 → 0 段。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.audit_run import audit


def _http(t: str) -> str:
    return '%s INFO  HTTP Request: GET https://h/api/me "HTTP/1.1 200 OK"\n' % t


def _ev(t: str, msg: str) -> str:
    return "%s INFO  [token] %s\n" % (t, msg)


def _run(lines: list[str]) -> str:
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "run.log"
        p.write_text("".join(lines), encoding="utf-8")
        return audit(p)


class RoundGapExcludedTest(unittest.TestCase):
    """轮间空档不算断响应，正常途中的静默照报。"""

    def test_round_gap_excluded_but_midplay_gap_reported(self):
        rep = _run([
            _http("11:00:00"),
            _ev("11:00:00", "会话结束 status=finished，已打 10 场"),
            _http("11:05:00"),                                  # 300s 空档 = 轮间
            _ev("11:05:00", "自由对战入席 room=a_deadbeef0000"),
            _http("11:10:00"),                                  # 又 300s，但途中无边界
        ])
        self.assertIn("**服务端断响应段（>60s，已排除轮间空档）** | **1 段，共 300s**", rep)
        self.assertIn("11:05:00 | 11:10:00 | 300s", rep)
        self.assertIn("### 轮间空档（已排除，不计入断响应）", rep)
        self.assertIn("11:00:00 | 11:05:00 | 300s", rep)

    def test_gap_extending_past_entry_is_real(self):
        # 入席行在 11:05，但下一个响应 11:12 才回来 ⇒ 收尾超出了入席 ⇒ 不算预期
        rep = _run([
            _http("11:00:00"),
            _ev("11:00:00", "会话结束 status=finished"),
            _ev("11:05:00", "自由对战入席 room=a_deadbeef0000"),
            _http("11:12:00"),
        ])
        self.assertIn("**服务端断响应段（>60s，已排除轮间空档）** | **1 段，共 720s**", rep)
        self.assertIn("11:00:00 | 11:12:00 | 720s", rep)
        self.assertNotIn("### 轮间空档", rep)

    def test_session_end_without_entry_is_not_excused(self):
        # 只有 `会话结束` 没有后续入席（没配成对）→ 不构成空档，静默照报
        rep = _run([
            _http("11:00:00"),
            _ev("11:00:00", "会话结束 status=finished"),
            _http("11:05:00"),
        ])
        self.assertIn("**服务端断响应段（>60s，已排除轮间空档）** | **1 段，共 300s**", rep)

    def test_all_clean_reports_explicit_zero(self):
        rep = _run([
            _http("11:00:00"),
            _ev("11:00:00", "会话结束 status=finished"),
            _http("11:05:00"),
            _ev("11:05:00", "自由对战入席 room=a_deadbeef0000"),
            _http("11:05:30"),
        ])
        self.assertIn("**服务端断响应段（>60s，已排除轮间空档）** | **0 段，共 0s**", rep)
        self.assertIn("✅ **0 段**", rep)


if __name__ == "__main__":
    unittest.main()
