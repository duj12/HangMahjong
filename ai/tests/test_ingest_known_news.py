"""摄入端「已知有新闻却拉不到」的重试策略（2026-10-08 R8）。

**为什么值得一套专门的测试**：这段逻辑决定「notify 说了有新事件、我们却没拉到」之后要瞎多久，
而吃/碰窗只有 1s —— 瞎一个退避周期（0.2→1.0s）正好够丢掉一个窗口。

病灶数字（真服自由对战 1651s / 20 桌，`logs/free_prod_1008_verify2`）：
`短拉失败` 合计 **1047 次** = `RATE_LIMITED` 639（61%）+ `ReadTimeout` 408（39%），
`CONC_BUSY` **0 次**（⇒ 与并发槽无关）。

**本测试锁住的是一条纪律，不只是两个函数**：开关关着时，返回值必须与**今日那行表达式逐位相同**
（`min(max(short_back * 2, 0.2), 1.0)`）。否则跑臂量到的就不是「开关的效果」，
而是「顺手改的那点别的东西」——这正是本仓库反复踩过的坑。
"""
from __future__ import annotations

import unittest
from unittest import mock

from hzbot.net import game_loop as gl


def _plan(known: bool, back: float, *, on: bool):
    with mock.patch.object(gl, "_INGEST_KNOWN_NEWS", on):
        return gl._ingest_retry_plan(known, back)


def _timeout(known: bool, *, on: bool):
    with mock.patch.object(gl, "_INGEST_KNOWN_NEWS", on):
        return gl._ingest_poll_timeout(known)


class SwitchOffIsTodayTest(unittest.TestCase):
    """开关关着 = 今日行为，**逐位一致**（跑臂的对照组必须是没动过的代码）。"""

    def test_backoff_growth_matches_legacy_expression(self):
        """退避游标的递推必须**一模一样**，包括 0.2 的地板与 1.0 的天花板。

        逐位对照今日那行 `self._short_back = min(max(self._short_back * 2, 0.2), 1.0)`。
        """
        for known in (False, True):          # 关着开关时，这一位**不该有任何影响**
            back = 0.0
            for _ in range(8):
                sleep, back, is_miss = _plan(known, back, on=False)
                self.assertEqual(sleep, back)         # 睡的就是新游标
                self.assertFalse(is_miss)
            self.assertEqual(back, 1.0)               # 收敛到天花板

    def test_legacy_sequence_is_0_2_0_4_0_8_1_0_1_0(self):
        back, got = 0.0, []
        for _ in range(5):
            sleep, back, _ = _plan(False, back, on=False)
            got.append(round(sleep, 3))
        self.assertEqual(got, [0.2, 0.4, 0.8, 1.0, 1.0])

    def test_timeout_is_short_poll_default(self):
        """关着开关 ⇒ 恒走短拉缺省 1.5s（= `_poll_short` 的签名默认值，同一个来源）。"""
        self.assertEqual(_timeout(True, on=False), gl._SHORT_POLL_TIMEOUT)
        self.assertEqual(_timeout(False, on=False), gl._SHORT_POLL_TIMEOUT)

    def test_shipped_default_is_off(self):
        """出厂必须是关的（照 R5 纪律：先跑臂，赢了再改默认）。"""
        self.assertFalse(gl._INGEST_KNOWN_NEWS)


class SwitchOnTest(unittest.TestCase):
    """开着开关：**只有**「已知有新闻」这一档改变行为，兜底空拉那一档不动。"""

    def test_known_news_waits_longer_and_does_not_back_off(self):
        # 读超时放宽：内容一定在来，等到比放弃强。
        self.assertEqual(_timeout(True, on=True), gl._KNOWN_NEWS_TIMEOUT)
        self.assertGreater(gl._KNOWN_NEWS_TIMEOUT, gl._SHORT_POLL_TIMEOUT)
        # 退避**不增长**：连打几枪，游标原地不动（这才是"尽快再補一枪"）。
        back = 0.7
        for _ in range(5):
            sleep, back, is_miss = _plan(True, back, on=True)
            self.assertEqual(sleep, gl._KNOWN_NEWS_BACKOFF)
            self.assertEqual(back, 0.7)
            self.assertTrue(is_miss)
        # 而且固定退避要**短于**指数退避的地板，否则等于什么都没改。
        self.assertLess(gl._KNOWN_NEWS_BACKOFF, 0.2)

    def test_idle_tick_still_uses_legacy_path(self):
        """兜底空拉（cursor >= _wake_seq）：确实可能没事件，**照旧退避**。"""
        back = 0.0
        got = []
        for _ in range(3):
            sleep, back, is_miss = _plan(False, back, on=True)
            got.append(round(sleep, 3))
            self.assertFalse(is_miss)
        self.assertEqual(got, [0.2, 0.4, 0.8])
        self.assertEqual(_timeout(False, on=True), gl._SHORT_POLL_TIMEOUT)

    def test_known_news_episode_does_not_poison_the_idle_backoff(self):
        """一轮"已知有新闻"爆发**不该**把兜底空拉的退避游标推高或抹平。

        这是这两档必须分开的核心理由：若共用一个游标，一次 429 风暴会让之后每一次
        普通空拉也背上 1s 的退避（反过来也一样）。"""
        back = 0.4
        for _ in range(3):                       # 已知有新闻阶段
            _, back, _ = _plan(True, back, on=True)
        self.assertEqual(back, 0.4)              # 原地不动
        sleep, back, _ = _plan(False, back, on=True)   # 回到兜底空拉
        self.assertEqual(round(sleep, 3), 0.8)   # 从 0.4 继续按指数走，没被污染


class KnobTest(unittest.TestCase):
    """旋钮必须能调（跑臂要扫档），且默认值就是写进注释的那几个。"""

    def test_defaults(self):
        self.assertEqual(gl._KNOWN_NEWS_TIMEOUT, 2.5)
        self.assertEqual(gl._KNOWN_NEWS_BACKOFF, 0.05)
        self.assertEqual(gl._SHORT_POLL_TIMEOUT, 1.5)

    def test_short_poll_signature_uses_the_single_source(self):
        """`_poll_short` 的签名默认值必须指向 `_SHORT_POLL_TIMEOUT`（别在两处各写一个 1.5）。"""
        import inspect
        sig = inspect.signature(gl.GamePlayer._poll_short)
        self.assertIs(sig.parameters["timeout"].default, gl._SHORT_POLL_TIMEOUT)


class ProbeWindowTest(unittest.TestCase):
    """探针窗宽**按 key 定**，且收摊必须冲尾（2026-10-08 R8 基线臂踩的仪器盲区）。

    背景：`known_fetch` 只对「已知有新闻」的拉取取样，而实测它只占摄入拉取的 **20%**
    （基线臂 `[ingest]`：599 次拉取里 122 次）⇒ 每桌一整轮才 ~120 条。按旧的一律 200
    一窗，**一行都不会打**，跑臂的人会把「仪器没打印」读成「没有延迟」。
    """

    @staticmethod
    def _bare():
        """只装探针需要的字段，避开 GamePlayer 的重构造。"""
        p = object.__new__(gl.GamePlayer)
        p._probes = {}
        p.cfg = mock.Mock(role="token")
        p.gid = "g_test"
        return p

    def test_known_fetch_window_is_smaller_than_default(self):
        win = gl._PROBE_WINDOW["known_fetch"]
        self.assertLess(win, 200)          # 缺省窗
        self.assertGreater(win, 0)
        # 每桌 ~120 条 ⇒ 窗必须小到一轮内能打出来（至少一窗）。
        self.assertLessEqual(win, 120)

    def test_known_fetch_emits_within_one_round_worth_of_samples(self):
        p = self._bare()
        win = gl._PROBE_WINDOW["known_fetch"]
        with mock.patch.object(gl.log, "info") as lg:
            for i in range(win - 1):
                p._probe_add("known_fetch", float(i))
            self.assertEqual(lg.call_count, 0, "不满一窗不该打")
            p._probe_add("known_fetch", 1.0)
            self.assertEqual(lg.call_count, 1, "满一窗必须打")
            self.assertEqual(p._probes["known_fetch"], [], "打完要清空")

    def test_other_keys_keep_the_200_window(self):
        p = self._bare()
        with mock.patch.object(gl.log, "info") as lg:
            for i in range(199):
                p._probe_add("apply", float(i))
            self.assertEqual(lg.call_count, 0)
            p._probe_add("apply", 1.0)
            self.assertEqual(lg.call_count, 1)

    def test_flush_emits_the_partial_tail(self):
        """收摊冲尾：不满一窗的尾巴也要出一行，否则小样本指标永远静默。"""
        p = self._bare()
        with mock.patch.object(gl.log, "info") as lg:
            for i in range(3):
                p._probe_add("known_fetch", float(i))
            self.assertEqual(lg.call_count, 0)
            p._probe_flush()
            self.assertEqual(lg.call_count, 1, "尾巴必须被冲出来")
            self.assertEqual(p._probes["known_fetch"], [])

    def test_flush_is_silent_on_empty_buffers(self):
        """没有样本就**不该**打行 —— 零样本与"没在数"是两件事，别造假行。"""
        p = self._bare()
        with mock.patch.object(gl.log, "info") as lg:
            p._probe_flush()
            self.assertEqual(lg.call_count, 0)


class KnownMissCountingIsNotGatedTest(unittest.TestCase):
    """**计数不受开关控制** —— 否则基线臂会把「已知有新闻的失败」恒报成 0。

    这是首轮基线臂真实踩过的坑：`_ingest_retry_plan` 第三位在开关关着时恒 False
    （它描述"要不要改行为"），拿它计数 ⇒ 对照组最需要的那一列永远是 0。
    """

    def test_source_counts_on_fact_not_on_behavior_flag(self):
        import inspect
        src = inspect.getsource(gl.GamePlayer.run)
        self.assertIn("if _known:", src)
        self.assertNotIn("if _known_miss:", src)


if __name__ == "__main__":
    unittest.main()
