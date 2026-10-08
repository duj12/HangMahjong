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

import re
import tempfile
import unittest
from pathlib import Path

from tools.audit_run import GID, GID_BODY, audit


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


class TestRoomIdTest(unittest.TestCase):
    """测试房的 `t_` 前缀对局 id 必须和对战房的 `a_` 一样被识别。

    ★ 为什么值得一条测试：`GID` 原先写死 `a_[0-9a-f]{12}`，在**测试房**（`t_<12hex>_rN_bN_tN`）
      跑批上一条都匹配不上 ⇒ 整张 `games` 表空掉 ⇒ 「单桌沉默 ✅」「被放弃的桌 ✅」
      变成**空跑的假干净**，而且表头「疑似服务端代打 0」与明细表「24」**自相矛盾**。
      这类"不报错的失效"正是 `6cb3882`（手长正则空跑）同一个坑。
    """

    def test_t_prefix_counted_as_room_and_table(self):
        rep = _run([
            _http("11:00:00"),
            _ev("11:00:00", "t_c73ab0930fd1_r1_b0_t0 进入比赛"),
            _ev("11:00:01", "t_c73ab0930fd1_r1_b1_t0 进入比赛"),
            _ev("11:00:02", "t_c73ab0930fd1_r1_b0_t0 疑似服务端代打"),
            _ev("11:10:00", "t_c73ab0930fd1_r1_b0_t0 终局 seat=1"),
            _ev("11:10:00", "t_c73ab0930fd1_r1_b1_t0 终局 seat=2"),
        ])
        self.assertIn("| 房数 / 桌数 | 1 / 2 |", rep)
        self.assertIn("| 疑似服务端代打 | 1 |", rep)

    def test_a_prefix_still_works(self):
        """`a_` 前缀不能因为这次放宽而回归（自由对战/正赛仍在用）。"""
        rep = _run([
            _http("11:00:00"),
            _ev("11:00:00", "a_deadbeef0000_r1_b0_t0 进入比赛"),
            _ev("11:10:00", "a_deadbeef0000_r1_b0_t0 终局 seat=1"),
        ])
        self.assertIn("| 房数 / 桌数 | 1 / 1 |", rep)

    def test_competition_id_without_round_segment(self):
        """**比赛场**的对局 id 没有 `_r<N>` 段：`t_<赛事id>_b<N>_t<N>`（2026-10-08）。

        ★ 为什么值得一条测试：比赛当天实测，`GID` 写死 `_r(\\d+)_b(\\d+)_t(\\d+)` ⇒
          比赛场**一条都匹配不上** ⇒ `房数/桌数 0/0`、`单桌沉默 0 处`、`被放弃的桌 0`
          —— **唯一一场真比赛的体检整个是空跑的**。`t_` 前缀那次的翻版，同一个「不报错的失效」。
        """
        rep = _run([
            _http("11:00:00"),
            _ev("11:00:00", "t_e3c195576228_b0_t9 进入比赛"),
            _ev("11:00:01", "t_e3c195576228_b12_t0 进入比赛"),
            _ev("11:00:02", "t_e3c195576228_b0_t9 疑似服务端代打"),
            _ev("11:10:00", "t_e3c195576228_b0_t9 终局 seat=1"),
            _ev("11:10:00", "t_e3c195576228_b12_t0 终局 seat=2"),
        ])
        self.assertIn("| 房数 / 桌数 | 1 / 2 |", rep)
        self.assertIn("| 疑似服务端代打 | 1 |", rep)

    def test_two_id_patterns_cannot_drift(self):
        """`GID` 与 `GID_BODY` 是同一件事的两种写法 —— 改一个忘一个就又会静默失效。"""
        for gid in ("a_deadbeef0000_r1_b0_t0", "t_c73ab0930fd1_r2_b11_t3",
                    "t_e3c195576228_b0_t9", "t_e3c195576228_b12_t0"):
            self.assertTrue(GID.search(gid), "GID 不认 %s" % gid)
            self.assertTrue(re.search(r"(%s)/notify" % GID_BODY, gid + "/notify"),
                            "GID_BODY 不认 %s" % gid)


def _claim(t, gid, act, ok, dec=10, post=100, total=110):
    return ("%s INFO  [claim-probe] token %s %s tile=9t 决策=%dms 提交=%dms 全程=%dms ok=%s\n"
            % (t, gid, act, dec, post, total, ok))


class ClaimWindowMetricsTest(unittest.TestCase):
    """副露成败 / 摄入延迟 / 窗口效率 / 代打细分（2026-10-07 Phase 0 新增）。

    这一节的每个计数都必须是**单源**的 —— 同一手失败在日志里会打两行
    （`[claim-probe] … ok=False` 与 `{…} 被服务端拒绝`），计两遍就把超窗率算成两倍。
    """

    def test_claim_success_and_failure_split_by_action(self):
        rep = _run([
            _claim("11:00:00", "a_deadbeef0000_r1_b1_t0", "peng", "True", 70, 20, 104),
            _claim("11:00:01", "a_deadbeef0000_r1_b1_t0", "peng", "False", 90, 300, 390),
            _claim("11:00:02", "a_deadbeef0000_r1_b1_t0", "chi", "True", 0, 105, 105),
        ])
        self.assertIn("| peng | 2 | 1 | 1 | **50.0%** |", rep)
        self.assertIn("| chi | 1 | 1 | 0 | **0.0%** |", rep)
        self.assertIn("| **合计** | **3** | **2** | **1** | **33.3%** |", rep)

    def test_rejection_wording_line_is_not_double_counted(self):
        """`被服务端拒绝` 是同一手失败的措辞行，**再计一遍 = 超窗率翻倍**。"""
        rep = _run([
            _claim("11:00:00", "a_deadbeef0000_r1_b1_t0", "peng", "False"),
            "11:00:00 INFO  [token] a_deadbeef0000_r1_b1_t0 "
            "{'action': 'peng', 'tile': '9t'} 被服务端拒绝（跳过重同步）\n",
        ])
        self.assertIn("| **合计** | **1** | **0** | **1** | **100.0%** |", rep)

    def test_zero_claim_samples_warns_not_ok(self):
        """零样本必须打 ⚠ —— 那正是正则失效时的假干净（`bot1`/`seq=` 那次的教训）。"""
        rep = _run([_http("11:00:00")])
        self.assertIn("⚠️ **0 条样本**", rep)
        self.assertNotIn("✅", rep.split("## 副露成败")[1].split("##")[0])

    def test_daida_total_vs_opening_split(self):
        """★ `【开局第一手被代打】` 与 `疑似服务端代打` 是**同一次**的两行 ⇒ 中局 = 总 − 开局。"""
        rep = _run([
            _ev("11:00:00", "⚠【开局第一手被代打】庄家=False 本局已过 6600ms"),
            _ev("11:00:00", "疑似服务端代打：我方未提交却被打出 4t (r1; 距摸牌 3012ms)"),
            _ev("11:01:00", "疑似服务端代打：我方未提交却被打出 9w (r4; 距摸牌 0ms)"),
        ])
        self.assertIn("| 疑似服务端代打（总） | 2 |", rep)
        self.assertIn("| ├ 开局第一手 | 1 |", rep)
        self.assertIn("| └ **中局** | **1** |", rep)

    def test_window_eff_over_budget_rate(self):
        rep = _run([
            "11:00:00 INFO  [window-eff] token a_deadbeef0000_r1_b1_t0 peng "
            "n=200 p50=300 p90=900 p99=1500 max=1900 over=40/200 budget=1000ms\n",
            "11:01:00 INFO  [window-eff] token a_deadbeef0000_r1_b1_t0 peng "
            "n=100 p50=200 p90=800 p99=1100 max=1300 over=10/100 budget=1000ms\n",
        ])
        # 样本与超预算都要**按整数累加**（不是对分位数取平均）
        self.assertIn("| peng | 300 | 1000 | 50 | **16.7%** |", rep)

    def test_latency_buckets_split_by_window(self):
        rep = _run([
            "11:00:00 INFO  [latency] token a_deadbeef0000_r1_b1_t0 tile_discarded "
            "win=1 n=200 p50=400 p90=1200 p99=2000 max=2500 (ms)\n",
            "11:01:00 INFO  [latency] token a_deadbeef0000_r1_b1_t0 gang "
            "win=0 n=200 p50=50 p90=80 p99=120 max=200 (ms)\n",
        ])
        self.assertIn("tile_discarded | 是 | 1 | 200 | 400 | 1200 | 1200 | 2500", rep)
        self.assertIn("gang | 否 | 1 | 200 | 50 | 80 | 80 | 200", rep)

    def test_latency_zero_samples_warns(self):
        rep = _run([_http("11:00:00")])
        self.assertIn("没有 `[latency]` 行", rep)

    def test_report_line_is_not_a_sample(self):
        """`[latency] … ⚠ 事件无 ts 字段` / `无 ts 事件 N 条` 这类告警**不是**样本。"""
        rep = _run([
            "11:00:00 WARNING [latency] token a_deadbeef0000_r1_b1_t0 "
            "⚠ 事件无 ts 字段，摄入延迟不可测（只计数，不产出延迟数字）\n",
            "11:00:01 WARNING [latency] token a_deadbeef0000_r1_b1_t0 无 ts 事件 7 条（未计入延迟统计）\n",
        ])
        self.assertIn("⚠️ **0 条样本**", rep.split("## 摄入延迟")[1])

    def test_rate_limit_and_rps_profile(self):
        rep = _run([
            "11:00:00 WARNING 429 RATE_LIMITED on GET /api/games/a_deadbeef0000_r1_b1_t0/state?seq=35"
            " (attempt 1); backoff 1.0s\n",
            "11:00:00 WARNING 429 RATE_LIMITED on POST /api/games/a_deadbeef0000_r1_b1_t0/action"
            " (动作 attempt 1/3); 快退避 0.10s\n",
            "11:00:05 INFO  [req] rps1s=15 rps5s=13.0 GET=60 seq0=0 POST=6 429=0\n",
            "11:00:10 INFO  [req] rps1s=20 rps5s=13.0 GET=60 seq0=0 POST=6 429=0\n",
            "11:00:15 INFO  [http-probe] GET_bucket n=300 p50=120 p90=900 p99=2400 max=4044\n",
        ])
        self.assertIn("| 429 总数 | 2（GET 1 / POST 1） |", rep)
        self.assertIn("**`rps1s` >15 的采样占比** | **1 / 2 (50.0%)**", rep)
        self.assertIn("最大 **2400ms**", rep)

    def test_fallback_and_discard_overrun_counted(self):
        rep = _run([
            _ev("11:00:00", "⚠出牌窗将尽仍未提交 → 兜底自出 发｜手=7w 3w"),
            _ev("11:00:01", "弃牌提交距摸牌 1165ms(>1s)——归因[决策 26ms + POST 1138ms; 摄入闭环 0ms]"),
            _ev("11:00:02", "弃牌提交距摸牌 5220ms(>1s)——归因[决策 49ms + POST 243ms; 摄入闭环 0ms]"),
        ])
        self.assertIn("| 兜底自出 | 1 |", rep)
        self.assertIn("| 弃牌提交距摸牌 >1s | 2 次，中位 3192ms，最长 5220ms |", rep)

    def test_inconsistent_hand_gate_counted(self):
        rep = _run([
            _ev("11:00:00", "⚠副露决策前手牌不自洽：暗 12 + 副露 0×3 = 12（应 13）→ 不打这一手，排重同步"),
        ])
        self.assertIn("| ⚠副露决策前手牌不自洽 | 1 |", rep)

    def test_claim_budget_dry_sums_deltas_not_cumulative(self):
        """干跑行是**每桌各自**的累计值 ⇒ 必须取增量 K 相加，不能累加「累计 M」。

        两桌各 3 次、各 5 次 ⇒ 真值 8。若误累加「累计」列会得 3+3+5+5=16（**翻倍**），
        且桌数越多错得越离谱 —— 这类"看着合理的错数字"正是本期最要防的。
        """
        rep = _run([
            _ev("11:00:00", "[claim-budget-dry] 青龙 a_deadbeef0000_r1_b0_t0 "
                            "本次 +3（累计 3）次「注定超窗」（本条：窗剩 10ms < 需 130ms）；"
                            "HZ_CLAIM_BUDGET=1 可真拦"),
            _ev("11:01:00", "[claim-budget-dry] 青龙 a_deadbeef0000_r1_b0_t0 "
                            "本次 +3（累计 6）次「注定超窗」；HZ_CLAIM_BUDGET=1 可真拦"),
            _ev("11:01:00", "[claim-budget-dry] 白虎 a_deadbeef0000_r1_b1_t0 "
                            "本次 +5（累计 5）次「注定超窗」；HZ_CLAIM_BUDGET=1 可真拦"),
        ])
        self.assertIn("| 「注定超窗」的提交（干跑） | 11 |", rep)
        self.assertNotIn("| 「注定超窗」的提交（干跑） | 16 |", rep)
        self.assertNotIn("| 「注定超窗」的提交（干跑） | 6 |", rep)

    def test_budget_abandon_counter_is_not_the_dry_counter(self):
        """`[claim-budget]`（真拦下）与 `[claim-budget-dry]`（只计数）是**两回事**，别互相混。"""
        rep = _run([
            _ev("11:00:00", "[claim-budget] 青龙 a_deadbeef0000_r1_b0_t0 peng 放弃提交："
                            "窗剩 10ms < 需要 130ms（POST p50 80ms）"),
            _ev("11:00:01", "[claim-budget-dry] 青龙 a_deadbeef0000_r1_b0_t0 "
                            "本次 +2（累计 2）次「注定超窗」；HZ_CLAIM_BUDGET=1 可真拦"),
        ])
        self.assertIn("| 预算不足放弃 / 策略不要 | 1 / 0 |", rep)
        self.assertIn("| 「注定超窗」的提交（干跑） | 2 |", rep)

    def test_claim_skip_sums_deltas(self):
        """`[claim-skip]`（策略不要）走的是同一套增量口径，也必须**相加而不是数行数**。"""
        rep = _run([
            _ev("11:00:00", "[claim-skip] 青龙 a_deadbeef0000_r1_b0_t0 "
                            "本次 +4（累计 4）次「本可副露但策略不要」（把策略判断与规则不允许分开）"),
            _ev("11:01:00", "[claim-skip] 青龙 a_deadbeef0000_r1_b0_t0 "
                            "本次 +4（累计 8）次「本可副露但策略不要」"),
        ])
        self.assertIn("| 预算不足放弃 / 策略不要 | 0 / 8 |", rep)
        self.assertNotIn("| 预算不足放弃 / 策略不要 | 0 / 2 |", rep)   # 数行数 ⇒ 2，是错的
        self.assertNotIn("| 预算不足放弃 / 策略不要 | 0 / 12 |", rep)  # 累加「累计」⇒ 12，也是错的


if __name__ == "__main__":
    unittest.main()


class RetryAmplificationTest(unittest.TestCase):
    """R6：**物理发送 / 逻辑请求** = 重试放大倍数，必须**按轮**取。

    `GET`/`POST`/`send` 都是进程内累计值，而 run.log 把多轮拼在一起 —— 拿全局最后一行
    会把上一轮的账算进来，比值被稀释。所以取的是每个 `第 N 轮结束` **之前**那一行。
    """

    @staticmethod
    def _req(t, g, p, s):
        return ("%s INFO  [req] rps1s=5 rps5s=4.0 GET=%d seq0=0 POST=%d 429=0 "
                "hot_over=0 act_over=0 wall_gated=0 send=%d burst=1/4\n" % (t, g, p, s))

    def test_ratio_is_taken_per_round_not_globally(self):
        rep = _run([
            self._req("10:00:10", 100, 20, 150),                    # 轮 1 中途：累计值
            "10:01:00 第 1 轮结束 exit=0 耗时=900s 本轮净分=0\n",
            self._req("10:02:10", 40, 8, 42),                       # 轮 2 中途（计数已重置）
            "10:03:00 第 2 轮结束 exit=0 耗时=900s 本轮净分=0\n",
        ])
        # 轮 1：150/120 = 1.250（重试风暴）；轮 2：42/48 = 0.875（已收敛）
        self.assertIn("**重试放大倍数（第 1 轮）** | **1.250**", rep)
        self.assertIn("**重试放大倍数（第 2 轮）** | **0.875**", rep)

    def test_midrun_snapshot_does_not_lose_the_metric(self):
        """跑批中途取体检（还没有 `轮结束` 标记）时，最后一行必须被收下，别静默消失。"""
        rep = _run([self._req("10:00:10", 50, 10, 90)])
        self.assertIn("**重试放大倍数（第 1 轮）** | **1.500**", rep)


class NetSplitReportTest(unittest.TestCase):
    """R7a：分桶表必须把**短拉**与**长轮询**分开报，否则秒级尾巴不可解读。"""

    LINES = [
        "10:00:10 INFO  [http-probe] GET_net[state.short] n=300 p50=120 p90=900 p99=1600 max=4900\n",
        "10:00:12 INFO  [http-probe] GET_net[state.long] n=18 p50=8000 p90=12000 p99=30000 max=45000\n",
        "10:00:14 INFO  [http-probe] GET_neterr[state.short/ReadTimeout] n=33 p50=1500 p90=1500 p99=1500 max=1500\n",
    ]

    def test_split_rows_are_rendered_separately(self):
        rep = _run(self.LINES)
        self.assertIn("## 网络段分桶", rep)
        self.assertIn("`GET_net[state.short]`", rep)
        self.assertIn("`GET_net[state.long]`", rep)
        # 失败行去掉异常类型归到同一标签下的**独立行**，不许并进成功行
        self.assertIn("`GET_neterr[state.short]`", rep)

    def test_absent_split_lines_say_nothing(self):
        """旧日志没有分桶行 ⇒ **整段不出现**（零样本不许报 ✅，也不许凭空造表）。"""
        self.assertNotIn("网络段分桶", _run(["10:00:10 INFO  HTTP Request: GET https://h/x \"HTTP/1.1 200 OK\"\n"]))


class Rate429AttributionTest(unittest.TestCase):
    """R7c：429 必须拆到「路径类别 × 优先级」。

    为什么：`429 总数` 只是个砍不动的大数。比赛场实测 6964 个里 **6945 是增量 `/state` 短拉**、
    全量快照只有 19 —— 拆开才知道需求侧的真凶是「每事件一次短拉」这个结构，而不是某类请求写错了。
    """

    def test_429_split_by_path_and_priority(self):
        rep = _run([
            "11:00:00 WARNING 429 RATE_LIMITED on GET /api/games/a_deadbeef0000_r1_b1_t0/state?seq=35"
            " (hot attempt 1/3); 快退避 0.10s\n",
            "11:00:01 WARNING 429 RATE_LIMITED on GET /api/games/a_deadbeef0000_r1_b1_t0/state?seq=0"
            " (bg attempt 1); backoff 0.60s\n",
            "11:00:02 WARNING 429 RATE_LIMITED on GET /portal/api/guide/version"
            " (attempt 1); backoff 1.0s\n",
        ])
        self.assertIn("**429 归因（谁在打墙）**", rep)
        self.assertIn("| GET | `hot` | `state[增量短拉]` | 1 | 33.3% |", rep)
        self.assertIn("| GET | `bg` | `state[seq=0 全量快照]` | 1 | 33.3% |", rep)
        self.assertIn("| GET | `-` | `guide` | 1 | 33.3% |", rep)

    def test_429_without_priority_is_not_dropped(self):
        """旧格式 `(attempt 1)` 没有优先级 —— 归到 `-`，**不能整行丢掉**（丢总数就变小）。"""
        rep = _run([
            "11:00:00 WARNING 429 RATE_LIMITED on GET /api/games/a_deadbeef0000_r1_b1_t0/state?seq=35"
            " (attempt 1); backoff 1.0s\n",
        ])
        self.assertIn("| 429 总数 | 1（GET 1 / POST 0） |", rep)
        self.assertIn("| GET | `-` | `state[增量短拉]` | 1 | 100.0% |", rep)

    def test_hang_429_is_counted(self):
        """★ 2026-10-09 修的一条**漏计**：长轮询档的 429 行括号里是 `hang：…`，
        **没有 `attempt` 字样** ⇒ 旧正则（要求 `attempt`）把它们**全部漏掉**：
        R11b 那份报告写「429 总数 9」，而同一条日志的 `[req]` 权威计数是 **688**（差 76 倍）。
        这个数正是本目标的判据之一（429/s），**漏计会让判据变好看**，必须钉死。
        """
        rep = _run([
            "11:00:00 WARNING 429 RATE_LIMITED on GET "
            "/api/games/a_deadbeef0000_r1_b1_t0/state?seq=35 (hang：不重试、不睡，交给桶节奏)\n",
            "11:00:01 WARNING 429 RATE_LIMITED on GET "
            "/api/games/a_deadbeef0000_r1_b1_t0/state?seq=36 (hang：不重试，退 62ms 再挂)\n",
        ])
        self.assertIn("| 429 总数 | 2（GET 2 / POST 0） |", rep)
        self.assertIn("| GET | `hang` | `state[增量短拉]` | 2 | 100.0% |", rep)
