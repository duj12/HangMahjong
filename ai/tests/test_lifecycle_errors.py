"""`hzbot.net.lifecycle` 的**错误分档**回归（2026-10-08 比赛当天）。

为什么值得一套专门的测试：`run_comp.sh` 把**非 0 退出当崩溃、8s 重启一次**，于是「哪种错该吞、
哪种该抛」直接决定开赛那几分钟 bot 是在线还是在刷 traceback。2026-10-08 15:43 服务端数次
`TOURNAMENT_GONE`，旧代码把它当致命错抛出去 ⇒ 8s 一崩、烧掉开赛三分钟（提交 `52dd9e5` 修）。

同一天服务端指南从 v12 跳到 **v35**，BREAKING 清单里**并列**写着另外两条同源的错
（`FEATURE_DISABLED` / `PORTAL_BINDING_REQUIRED`，都是「共用状态码、必须看 body 的 `code` 判型」）
—— 所以这三条判型必须一起锁住，不能只修当时踩到的那一条。

⚠️ 判型全都**看 body 的 code，不看状态码**：404 一个码两个意思，403 同理。
"""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from hzbot.net import lifecycle as lc
from hzbot.net.http import ApiError


def _err(status: int, code: str) -> ApiError:
    return ApiError(status, {"code": code, "message": "x"})


class TransientTest(unittest.TestCase):
    """瞬断 = 2s 重试，静默恢复（**不能抛**）。"""

    def test_tournament_gone_is_transient(self):
        """404 一个码两个意思，靠 code 分：GONE = 房暂时不可达 = 该重试。"""
        self.assertTrue(lc._transient_api_error(_err(404, "TOURNAMENT_GONE")))

    def test_tournament_not_found_is_fatal(self):
        """NOT_FOUND = 房不存在 = 该放弃（重试一万次也不会出现）。"""
        self.assertFalse(lc._transient_api_error(_err(404, "TOURNAMENT_NOT_FOUND")))

    def test_5xx_and_429_are_transient(self):
        for s in (500, 502, 503, 429):
            self.assertTrue(lc._transient_api_error(_err(s, "X")), s)

    def test_403_is_not_transient(self):
        """403 不是瞬断 —— 它要么是硬错（长退避），要么该照抛。别混进 2s 重试里空转。"""
        self.assertFalse(lc._transient_api_error(_err(403, "FEATURE_DISABLED")))


class HardErrorTest(unittest.TestCase):
    """v35 的两条 403：重试解决不了，但**更不能抛**（抛 = 8s 重启 = 十桌全断线）。"""

    def test_v35_hard_codes(self):
        self.assertTrue(lc._hard_api_error(_err(403, "FEATURE_DISABLED")))
        self.assertTrue(lc._hard_api_error(_err(403, "PORTAL_BINDING_REQUIRED")))

    def test_every_hard_code_has_an_actionable_hint(self):
        """硬错日志必须告诉人**下一步做什么** —— 否则「长退避」等于静默地白等。"""
        for code in ("FEATURE_DISABLED", "PORTAL_BINDING_REQUIRED"):
            self.assertTrue(lc.HARD_ERROR_HINT.get(code), code)

    def test_other_403_is_not_hard(self):
        self.assertFalse(lc._hard_api_error(_err(403, "SOMETHING_ELSE")))

    def test_404_gone_is_not_hard(self):
        """两条判型互斥：`TOURNAMENT_GONE` 走 2s 快重试，不该被长退避拖成 300s。"""
        self.assertFalse(lc._hard_api_error(_err(404, "TOURNAMENT_GONE")))


class RetryOrRaiseTest(unittest.TestCase):
    """三档分派：瞬断 2s / 硬错长退避 / 其它照抛。"""

    def setUp(self):
        self.bot = lc.TournamentBot(SimpleNamespace(role="杭麻AI"), None, None)
        self.slept: list[float] = []

    def _run(self, err: ApiError):
        async def fake_sleep(s):
            self.slept.append(s)

        with mock.patch.object(lc.asyncio, "sleep", fake_sleep):
            asyncio.run(self.bot._retry_or_raise(err, "赛事状态"))
        return self.slept

    def test_transient_sleeps_two_seconds_and_returns(self):
        self.assertEqual(self._run(_err(404, "TOURNAMENT_GONE")), [2.0])

    def test_hard_error_sleeps_long_and_returns(self):
        """硬错**不许抛**（抛了就是 8s 重启循环），也不许 2s 空转 —— 走长退避。"""
        self.assertEqual(self._run(_err(403, "PORTAL_BINDING_REQUIRED")), [lc.HARD_BACKOFF])
        self.assertGreater(lc.HARD_BACKOFF, 60)

    def test_unknown_error_raises(self):
        """真没法继续的事要让人看见 —— 既不休眠也不吞。"""
        with self.assertRaises(ApiError):
            self._run(_err(400, "BAD_REQUEST"))
        self.assertEqual(self.slept, [])


class GuideVersionTest(unittest.TestCase):
    """v35 的六条 BREAKING 已逐条核过；这个数的作用就是**逼我们读**。"""

    def test_known_version_covers_the_live_server(self):
        from hzbot.config import KNOWN_GUIDE_VERSION
        self.assertGreaterEqual(KNOWN_GUIDE_VERSION, 35)


if __name__ == "__main__":
    unittest.main()
