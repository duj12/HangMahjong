#!/usr/bin/env python
"""跑批日志体检：把「整夜复盘」从手工 grep 变成一条命令。

用法::

    python tools/audit_run.py ai/logs/free_overnight_0914_0100/run.log
    python tools/audit_run.py <run.log> --out RESULT.md

为什么需要它
------------
2026-09-14 那次两夜复盘，所有指标（断响应段、单桌沉默、代打/局、被判死的桌、
notify 重连数……）都是临时 grep 出来的：口径每次不同、数字对不齐、且**没法复现**。
这个脚本把口径固定下来，每轮跑完直接出一份 RESULT.md，异常项一眼可见。

判据（都来自实测分布，不是拍脑袋）
----------------------------------
* **服务端断响应**：`HTTP Request:` 行是 httpx **收到响应**才打的 → 连续 >60s 没有它
  = 我们的请求一个都没回来。0914 夜場出现两段共 750s，那期间服务端照常发牌
  （终局响应 seq 比我们 cursor 高 744），我方座位全程由服务端代打。
  ⚠️ **必须排除「轮间空档」**（2026-10-07 修）：自由对战一轮打完是
  `会话结束` → 脚本匹配/入席 → `自由对战入席`，中间**本来就没有请求**，被算成"服务端不响应"
  纯属自伤（实测 4 段 307s **全部**落在这种空档里；2026-10-03 那次 28 段 2161s 同因）。
  现在的口径：**被 `会话结束`→`自由对战入席` 完整包住的那段单独列出、不计入断响应**；
  只有真正在正常打牌途中出现的静默才算断线。要分辨"链路/平台整体不可达" vs
  "只有 game 请求被掐"，看 `[net-health] 探针` 行。
* **单桌沉默**：`提交 {...}` 是我方动作。相邻两次间隔的 p99 ≈ 19s、中位 ≈ 9s，
  所以 >60s 只可能是"这张桌没在按策略打"，不是正常局间等待。
* **决策态手长**：`_decide` 入口恒为 `14-3M`（27328 条实测无一例外）。偏离 =
  手/副露记账漂移，正是 `ValueError: conc 张数须为 13-3M` 的前兆。
* **副露超窗率**（2026-10-07 新增，Phase 0）：源 = `[claim-probe]`。真服 17 轮基线
  **1997 次尝试 / 273 次失败 = 13.7%**（碰 18.7% 明显比吃 9.0% 差）。
  ⚠️ **`[claim-probe]` 是唯一样本源**：同一手失败还会另打一行 `{…} 被服务端拒绝`
  / `吃被服务端拒绝`，那是同一次事件的措辞行，**再计一遍就把超窗率算成两倍**。
  ⚠️ **不许**把服务端的 `timeout{kind:response,window:peng}` 当漏吃碰指标 ——
  那是"窗口走满、无人响应"的正常收尾，不是我们漏了。
* **摄入延迟 / 窗口效率**（2026-10-07 新增）：源 = `[latency]` / `[window-eff]`。
  前者量"事件在服务端发生 → 我们处理到它"（`ts` 整秒 ⇒ ±500ms 量化，**别做亚秒判决**），
  后者量"触发事件 → 我方 POST 发出"对比窗长。两者都**只有一批 200 条才打一行**，
  故报告里的分位是"各批的中位数 / 最大批"，不是池化分位（日志里没有原始样本）。
"""
from __future__ import annotations

import argparse
import collections
import re
import statistics
import sys
from pathlib import Path

TS = re.compile(r"^(\d\d):(\d\d):(\d\d)\s")
# 对局 id 前缀**两种都要认**：`a_` = 自由对战/正赛，`t_` = **测试房**（`t_<12hex>_rN_bN_tN`）。
# ⚠️ 只认 `a_` 会让整张 `games` 表在测试房跑批上**空掉**，于是「单桌沉默 ✅」「被放弃的桌 ✅」
#    变成**空跑的假干净**（与 `6cb3882` 修的手长正则同一个坑：不报错的失效最危险）。
#
# ⚠️⚠️ 轮次段 `_r<N>` 必须**可选**（2026-10-08 修，第二个同类坑）：
#    **比赛场**的对局 id 是 `t_e3c195576228_b12_t0`（赛事 id + `_b<批>_t<桌>`）—— **没有 `_r` 段**。
#    写死 `_r(\d+)` 的后果与上面那次一模一样且更疼：脏掉的是**唯一一场真比赛**，
#    `房数/桌数 0/0`、`单桌沉默 0 处`、`被放弃的桌 0`、`疑似服务端代打 0` 全是空跑。
#    （实测：同一份 2026-10-08 比赛日志，改前房数/桌数 = `0/0`；改后 = `1/10`。）
GID = re.compile(r"\b([at]_[0-9a-f]{12})(?:_r(\d+))?_b(\d+)_t(\d+)\b")
# 无分组版本，供「锚在 id 上的其它正则」复用（如 `/notify` 计数）—— 两处必须同步，
# 故由同一个字符串长出来，并有一条单测盯着它们不许漂移。
GID_BODY = r"[at]_[0-9a-f]{12}(?:_r\d+)?_b\d+_t\d+"

# ---- R7c（2026-10-08）：429 归因到「谁在打墙」 ----
# 429 行形如：`429 RATE_LIMITED on GET /api/games/<gid>/state?seq=35 (hot attempt 1/3); 快退避 0.10s`
# —— **方法、路径、优先级三样都在行里**，所以不用碰被测代码就能拆账。
# 为什么非拆不可：`429 总数` 只是个吓人的大数，砍不动；拆出来才知道该砍谁。
# 比赛场实测（52 分钟，6964 个）：增量 `/state` **6945**、全量快照 **19**、guide **2**、POST 0
# ⇒ 需求侧就是「10 桌 × 事件率 ≈ 13.4/s 硬挤 16/s 墙」，与全量快照无关。
#
# ★ 2026-10-09 修一处**漏计**：原来只有一条正则
#   `429 RATE_LIMITED on (\w+) (\S+) \((?:(\w+) )?attempt`，它要求行里带 `attempt`。
#   而长轮询档的 429 行是 `… (hang：不重试，退 62ms 再挂)`（**没有 attempt 字样**）
#   ⇒ **挂起长轮询的 429 一个都没被数进去**：R11b 那份报告写「429 总数 9」，
#   而同一条日志的 `[req]` 权威计数是 **688**（差 76 倍）。这个数正是本目标的判据之一，
#   所以拆成两条：**计数用宽正则**、**归因（方法/优先级/路径）用带括号的窄正则**。
R429 = re.compile(r"429 RATE_LIMITED on (\w+) (\S+)")
R429_ATTR = re.compile(r"429 RATE_LIMITED on (\w+) (\S+) \(([^)]*)\)")


def _path_class(p: str) -> str:
    """把 URL 归到路径类别（与 `net/http.py::_net_label` 同口径，便于两边对着看）。"""
    p = p.split("?", 1)[0]
    for suf, name in (("/state", "state"), ("/action", "action"), ("/notify", "notify"),
                      ("/api/me", "me"), ("/match", "match")):
        if p.endswith(suf):
            return name
    if "/tournaments" in p:
        return "tourneys"
    if "/guide/" in p:
        return "guide"
    return "other"
# ⚠️ 角色名**不能写死**：原先是 `\[diag\] bot1 (\S+) 决策=`，两处都会静默失效 ——
#    ① 真服跑批的角色是 `token`（令牌文件里那个名字），不是 `bot1`；
#    ② `[diag]` 行 2026-10-02 起多了 `seq=` 字段（对账用）。
#    后果：这条**最关键的**健康指标（决策态手长漂移 = `conc 张数须为 13-3M` 的前兆）
#    一直在报"✅ 0 条无漂移"，其实是**一条样本都没匹配上**（2026-10-07 发现）。
DIAG = re.compile(r"^(\d\d:\d\d:\d\d) INFO  \[diag\] \S+ (\S+) (?:\S+ )?决策=\{.*?\} 手=(\S+) 副露=(\S+)")
TILE = re.compile(r"\d[wbt]|[东南西北中发白]")

SILENT_SECS = 60      # 单桌沉默阈值
RESP_GAP_SECS = 60    # 断响应阈值

# ---- Phase 0（2026-10-07）新增：把"副露超窗"从一个说法变成可复现的数字 ----
# ⚠️ **`[claim-probe]` 是副露成败的唯一样本源**。同一手失败还会另打一行
#    `{...} 被服务端拒绝（跳过重同步）` / `吃被服务端拒绝（跳过重同步）` ——
#    那是**同一次事件**的措辞行，**再计一遍就是重复计数**（会把超窗率算成两倍）。
CLAIM = re.compile(
    r"\[claim-probe\]\s+(\S+)\s+(\S+)\s+(\w+)\s+tile=(\S+)\s+"
    r"决策=(\d+)ms 提交=(\d+)ms 全程=(\d+)ms ok=(\w+)"
    # ★ 2026-10-07 深夜新增（后向兼容：旧日志没有这两段，组 9/10 为 None）：
    #   `来源` = 这一枪的触发路径（兜底/权威/通知），`窗沿` = 按我方锚推算的"距服务端
    #   那张弃牌已流逝秒数"。用途：判"兜底按噪声估计抢跑"还是"权威也晚了"。
    r"(?:\s+来源=(\S+)\s+窗沿=(-?[\d.]+)s)?"
    # ★ 2026-10-08 R18~R20 新增：`试次` = 本枪之前已失败过几次（0=首发）。
    #   有了它才能把"**枪数**"与"**丢掉的窗口数**"分开 —— 同一个吃窗机会可能打好几枪
    #   （`HZ_CHI_RETRY`，默认 2），只有**最后一枪**的成败才是"这一手到底丢没丢"。
    #   旧口径拿失败**枪数**当超窗率，会把补枪救回来的那些也算成损失（R20 实测 10 枪
    #   首发失败、10 枪补枪全成 ⇒ 枪口径 8.3%、窗口口径 **0%**，差 8 个百分点）。
    r"(?:\s+试次=(\d+))?")
# `[latency] <role> <gid> <事件类型> win=<0|1> n=… p50=… p90=… p99=… max=… (ms)`
LAT = re.compile(
    r"\[latency\]\s+(\S+)\s+(\S+)\s+(\S+)\s+win=(\d)\s+n=(\d+)\s+"
    r"p50=(-?\d+) p90=(-?\d+) p99=(-?\d+) max=(-?\d+)")
# `[window-eff] <role> <gid> <动作> n=… … over=<K>/<N> budget=<b>ms`
WINDOW = re.compile(
    r"\[window-eff\]\s+(\S+)\s+(\S+)\s+(\w+)\s+n=(\d+)\s+"
    r"p50=(-?\d+) p90=(-?\d+) p99=(-?\d+) max=(-?\d+)\s+"
    r"over=(\d+)/(\d+)\s+budget=(\S+)ms")
RPS1S = re.compile(r"\[req\] rps1s=(\d+)")
# R6：物理发送（含重试）vs 逻辑请求。`GET`/`POST` 是**逻辑**计数（`_tick_request` 在重试循环
# **外**，见 http.py:503），`send` 是**物理**发送（重试循环**内**，http.py:509）⇒
# `send/(GET+POST)` 就是重试放大倍数。**必须取「每轮最后一行」**：两者都是进程内累计值，
# 而 run.log 把多轮拼在一起 —— 拿全局最后一行会把上一轮的账算进来。
REQ_SEND = re.compile(r"\[req\].*?GET=(\d+).*?POST=(\d+).*?\bsend=(\d+)")
BUCKET = re.compile(
    r"\[http-probe\]\s*(?:\[final\]\s+)?GET_bucket n=(\d+) p50=(-?\d+) p90=(-?\d+) p99=(-?\d+)")
# R7a：网络段**分桶**行 `GET_net[state.short] n=300 p50=…` 与失败行
# `GET_neterr[state.short/ReadTimeout] n=33 …`。分桶的意义见 `http.py::_net_label`，
# 一句话：`/state` 的短拉(1.5s)与长轮询(45s)同 URL，混在一起会把良性的局间等待
# 读成"我们的摄入延迟"。
NETSPLIT = re.compile(
    r"\[http-probe\]\s*(?:\[final\]\s+)?(GET|POST)_net(?:err)?\[([^\]]+)\]\s+"
    r"n=(\d+) p50=(-?\d+) p90=(-?\d+) p99=(-?\d+) max=(-?\d+)")
# `[claim-budget-dry]` / `[claim-skip]` 都打 `… 本次 +K（累计 M）…` —— **只取增量 K**。
# ⚠️ 绝不能去解析「累计 M」：那是**每桌各自**的计数器，跨桌相加会翻好几倍（测试锁住这点）。
DELTA = re.compile(r"\[claim-(?:budget-dry|skip)\].*?本次 \+(\d+)")
# ★ R8：摄入端的失败量。**这是低方差仪器**（不像超窗率那样单轮 ±7 点），跑臂该拿它当判据之一。
#   `×N（分类 {…}）` 是**每桌各自**的累计数（限频日志，每 30s 一条）⇒ 每桌只取**最后一次**再相加，
#   与 `DELTA` 同一个坑：跨桌把累计值相加会翻好几倍。
POLL_MISS = re.compile(r"短拉失败 ×(\d+)（分类 \{([^}]*)\}）")
# 收官行（每桌一条）：`合计 N，其中**已知有新闻** M` —— 这一档才是病灶（见 game_loop 的 R8 段）。
KNOWN_MISS = re.compile(r"短拉失败收官：合计 (\d+)，其中\*\*已知有新闻\*\* (\d+)")


def _med(xs) -> float:
    return statistics.median(xs) if xs else 0.0


def _pcts(xs) -> str:
    """一排整数分位数（p50/p90）——给报告表格用，不是池化分位（口径见表头）。"""
    if not xs:
        return "—"
    return "%.0f / %.0f" % (statistics.median(xs), max(xs))


class WindowMetrics:
    """副露成败 / 摄入延迟 / 窗口效率 / 代打细分 的收集与渲染（Phase 0）。

    **分位数的口径**：日志里的每一行是**一批 200 条样本**的分位数（`PROBE_N`），
    不是单条样本。所以这里不做"池化分位"（那需要原始样本，日志里没有），
    只报**各批分位的中位数与最大批**，并在表头写死这个口径 ——
    否则读者会把"最大批的 p90"误当成"整轮的 p90"。
    """

    def __init__(self):
        self.claim: dict = collections.defaultdict(
            lambda: {"ok": 0, "bad": 0, "dec": [], "post": [], "all": []})
        self.lat: dict = collections.defaultdict(list)     # (etype, win) → [批分位…]
        self.win: dict = collections.defaultdict(
            lambda: {"n": 0, "over": 0, "p50": [], "p90": [], "mx": [], "budget": None})
        self.fallback = 0          # 兜底自出（抢在服务端摸切之前自己打出）
        self.disc_over: list = []  # 弃牌提交距摸牌 ms（>1s 才打日志，所以这些都是超窗的）
        self.inconsistent = 0      # ⚠副露决策前手牌不自洽（宁可不碰也不崩桌）
        self.loop_warn = 0         # 摄入闭环 >1.2s（**本批处理**慢，见 R8 归因修正）
        self.poll_miss: dict = {}  # gid → (累计失败数, 分类 dict)，每桌只留最后一次
        self.known_miss = 0        # 短拉失败里「已知有新闻却拉不到」的合计（R8：这一档是病灶）
        self.n429 = collections.Counter()      # GET / POST
        self.n429_by = collections.Counter()   # (方法, 优先级, 路径类别) → 次数（R7c 归因）
        self.rps1s = collections.Counter()     # 每秒请求数分布（撞 16/s 墙的证据）
        self.round_req = []                    # 每轮 (逻辑GET, 逻辑POST, 物理send)
        self._last_req = None
        self.netsplit = {}                     # (method, 是否err, label) -> [(n,p50,p90,p99,max), …]
        self.bucket: list = []     # 每次 GET_bucket 分位行的 (n, p50, p90, p99)
        self.daida_total = 0
        self.daida_open = 0        # ★ 开局那行**必定**与"疑似服务端代打"同时打 ⇒ 中局 = 总 − 开局
        self.budget_skip = 0       # Phase 2：策略本就不要
        self.budget_abandon = 0    # Phase 2：预算不足主动放弃（未提交）
        self.budget_dry = 0        # Phase 2.2：干跑（`HZ_CLAIM_BUDGET=0`）下"注定超窗"的提交数
        # ★ 2026-10-07 深夜：吃窗这一枪的**触发来源** → [成功, 失败, [窗沿估计秒…]]
        self.chi_src: dict = collections.defaultdict(lambda: [0, 0, []])
        # ★ 2026-10-08：按**日志出现顺序**记每枪的 (身份键, ok, 试次)，用来算"净丢窗口"。
        #   同一个窗口的多枪在日志里是**连续的同键行** ⇒ 分组即窗口。
        self.claim_seq: list = []
        self.claim_lost: dict = collections.defaultdict(
            lambda: {"win": 0, "ff": 0, "resc": 0, "lost": 0})

    def feed(self, line: str) -> None:
        cm = CLAIM.search(line)
        if cm:
            d = self.claim[cm.group(3)]
            if cm.group(8) == "True":
                d["ok"] += 1
            else:
                d["bad"] += 1
            d["dec"].append(int(cm.group(5)))
            d["post"].append(int(cm.group(6)))
            d["all"].append(int(cm.group(7)))
            if cm.group(3) == "chi" and cm.group(9):
                s = self.chi_src[cm.group(9)]
                s[0 if cm.group(8) == "True" else 1] += 1
                try:
                    s[2].append(float(cm.group(10)))
                except (TypeError, ValueError):
                    pass
            # 净丢窗口用的序列（见 `claim_seq` 的说明）。键 = 角色+gid+动作+牌。
            self.claim_seq.append(((cm.group(1), cm.group(2), cm.group(3), cm.group(4)),
                                   cm.group(8) == "True",
                                   int(cm.group(11) or 0)))
        lm = LAT.search(line)
        if lm:
            # 组序：1 角色 2 gid 3 类型 4 win 5 n 6 p50 7 p90 8 p99 9 max
            self.lat[(lm.group(3), int(lm.group(4)))].append(
                tuple(int(lm.group(i)) for i in (5, 6, 7, 9)))
        wm = WINDOW.search(line)
        if wm:
            d = self.win[wm.group(3)]
            d["n"] += int(wm.group(4))
            # 组序：… 9 = over 的**分子**，10 = 分母(=n)，11 = budget。
            # ⚠️ 别把 10 当分子 —— 那会把超预算数写成样本数，超预算率恒等于 100%（测试抓过）。
            d["over"] += int(wm.group(9))
            d["p50"].append(int(wm.group(5)))
            d["p90"].append(int(wm.group(6)))
            d["mx"].append(int(wm.group(8)))
            d["budget"] = wm.group(11)
        if "兜底自出" in line:
            self.fallback += 1
        dm = re.search(r"弃牌提交距摸牌 (\d+)ms", line)
        if dm:
            self.disc_over.append(int(dm.group(1)))
        if "⚠副露决策前手牌不自洽" in line:
            self.inconsistent += 1
        if "摄入闭环" in line and "(>1.2s)" in line:
            self.loop_warn += 1
        pm = POLL_MISS.search(line)
        if pm:
            gid = GID.search(line)
            self.poll_miss[gid.group(1) if gid else "?"] = (
                int(pm.group(1)), dict(re.findall(r"'(\w+)': (\d+)", pm.group(2))))
        km = KNOWN_MISS.search(line)
        if km:
            self.known_miss += int(km.group(2))
        r4 = R429.search(line)
        if r4:
            self.n429[r4.group(1)] += 1
            # R7c（2026-10-08）：429 行自带 **路径 + 优先级** ⇒ 不必改被测代码就知道
            # **是谁在打墙**。比赛场实测 6964 个 429 里 **6945 是增量 `/state` 短拉**，
            # 全量快照只占 19 —— 与「全量快照把 429 打爆」的旧说法相反。
            # ⚠️ 归因另用窄正则：括号里的内容随档位不同（`hot attempt 1/3` / `hang：…`），
            #    拿不到就记 `-`，**绝不让计数依赖它**（本轮正是被这一点漏掉 76 倍）。
            a4 = R429_ATTR.search(line)
            _paren = a4.group(3) if a4 else ""
            if _paren.startswith("hang"):
                _prio = "hang"
            else:
                _m = re.match(r"(\w+) attempt", _paren)
                _prio = _m.group(1) if _m else "-"
            cls = _path_class(r4.group(2))
            if cls == "state":
                cls = "state[seq=0 全量快照]" if "seq=0" in r4.group(2) else "state[增量短拉]"
            self.n429_by[(r4.group(1), _prio, cls)] += 1
        rp = RPS1S.search(line)
        if rp:
            self.rps1s[int(rp.group(1))] += 1
        rs = REQ_SEND.search(line)
        if rs:
            # 只**暂存**，等轮边界才收 —— 见 REQ_SEND 的注释（累计值不能跨轮）。
            self._last_req = tuple(int(rs.group(i)) for i in (1, 2, 3))
        if "轮结束" in line and self._last_req:
            self.round_req.append(self._last_req)
            self._last_req = None
        bk = BUCKET.search(line)
        if bk:
            self.bucket.append(tuple(int(bk.group(i)) for i in (1, 2, 3, 4)))
        ns = NETSPLIT.search(line)
        if ns:
            # 键 = (方法, 是否失败, 基础标签)。失败行 `state.short/ReadTimeout` 归到 `state.short`
            # 同一标签下 —— 我们要的是"哪种请求慢"，异常类型只用来分计数不用来分桶。
            lab = ns.group(2)
            key = (ns.group(1), "/" in lab, lab.split("/")[0])
            self.netsplit.setdefault(key, []).append(
                tuple(int(ns.group(i)) for i in (3, 4, 5, 6, 7)))
        if "疑似服务端代打" in line:
            self.daida_total += 1
        if "【开局第一手被代打】" in line:
            self.daida_open += 1
        if "[claim-budget]" in line:
            self.budget_abandon += 1
        dm2 = DELTA.search(line)
        if dm2:
            k = int(dm2.group(1))
            if "[claim-budget-dry]" in line:
                self.budget_dry += k
            else:
                self.budget_skip += k

    # ---------- 渲染 ----------
    def _head(self, L, title: str) -> None:
        L.append("## %s\n" % title)

    def render(self, L) -> None:
        self._render_claim(L)
        self._render_window(L)
        self._render_latency(L)
        self._render_counters(L)

    def _render_claim(self, L) -> None:
        self._head(L, "副露成败（碰/杠/吃；源 = `[claim-probe]`，失败行的「被服务端拒绝」措辞行**不重复计**）")
        if not self.claim:
            L.append("⚠️ **0 条样本** —— 一条 `[claim-probe]` 都没匹配上。"
                     "先确认这一轮策略是不是 `claims=False`（不打副露），"
                     "再查行格式与 `CLAIM` 正则。**不要**当成「没有超窗」。\n")
            return
        L.append("| 动作 | 尝试 | 成功 | 失败 | **超窗率** | 决策 p50/p90 (ms) | 提交 p50/p90 (ms) | 全程 p50/p90 (ms) |")
        L.append("|---|---|---|---|---|---|---|---|")
        tot = {"ok": 0, "bad": 0}
        for act, d in sorted(self.claim.items(),
                             key=lambda kv: -(kv[1]["ok"] + kv[1]["bad"])):
            n = d["ok"] + d["bad"]
            tot["ok"] += d["ok"]
            tot["bad"] += d["bad"]
            L.append("| %s | %d | %d | %d | **%.1f%%** | %s | %s | %s |" % (
                act, n, d["ok"], d["bad"], 100.0 * d["bad"] / n if n else 0.0,
                _pcts(d["dec"]), _pcts(d["post"]), _pcts(d["all"])))
        nt = tot["ok"] + tot["bad"]
        if nt:
            L.append("| **合计** | **%d** | **%d** | **%d** | **%.1f%%** | | | |" % (
                nt, tot["ok"], tot["bad"], 100.0 * tot["bad"] / nt))
        L.append("\n> 口径：`决策` 与 `提交` 都是单条样本的**原始毫秒**（不是批分位）；"
                 "表头 p50/p90 列写的是**中位数 / 最大样本**（`中位 / 最大`）。"
                 "超窗率 = 失败 ÷ 尝试。基线（2026-10-07 真服 17 轮）= **13.7%**。\n")
        if self.chi_src:
            L.append("**吃窗这一枪是谁开的**（`来源`；`窗沿` = 按我方锚推算的"
                     "「距服务端那张弃牌已流逝秒数」，服务端吃窗区间恒为 `[碰窗, 碰窗+吃窗]`）：\n")
            L.append("| 来源 | 尝试 | 成功 | 失败 | **失败率** | 窗沿中位 (s) |")
            L.append("|---|---|---|---|---|---|")
            for src, (ok, bad, els) in sorted(self.chi_src.items(),
                                              key=lambda kv: -(kv[1][0] + kv[1][1])):
                n = ok + bad
                L.append("| %s | %d | %d | %d | **%.1f%%** | %s |" % (
                    src, n, ok, bad, 100.0 * bad / n if n else 0.0,
                    ("%.2f" % sorted(els)[len(els) // 2]) if els else "—"))
            L.append("\n> 2026-10-08 R22 定案：失败**全部集中在 `兜底`**（`_arm_chi_timer` 那条最后兜底的"
                     "定时器），且**全部**是「开火早于服务端吃窗开启」—— R20 十次失败的行都是 "
                     "`来源=兜底`、`窗沿=1.02~1.12s`、`提交` 仅 17~114ms，服务端回 "
                     "`chi only in chi window`。**机制是兜底抢跑**：它按我方锚 + `peng` 开火，"
                     "而「吃窗真的开了」那条权威事件还要经过一个摄入延迟才到，于是兜底先于权威"
                     "信号开火、把窗口浪费掉。修法 = 把兜底推后（`_CHI_TARGET_OFFSET` 默认 `+0.30`），"
                     "让 `权威`/`通知` 那条主力路去拿窗口：实测兜底枪数 25→4、失败 10→0、"
                     "补枪 10→0、吃窗净丢 0/128。详见 `game_loop.py` 的 `_CHI_TARGET_OFFSET`。\n"
                     ">\n> ⚠️ 不要把 `窗沿` 读成「距服务端弃牌已流逝秒数」—— 它是从**我方锚**量起的，"
                     "锚的误差在差值里被约掉了（四臂的 `窗沿` p50 都是 1.08~1.12），"
                     "**判不了早/晚**。要判早/晚请看服务端措辞：`only next seat can chi` = 太早"
                     "（还在碰窗），`chi only in chi window` = 吃窗未开或已关。\n")
        self._render_claim_net(L)

    def _render_claim_net(self, L) -> None:
        """**净丢窗口**：同一个窗口打多枪时，只看**最后一枪**的成败。

        为什么必须另立口径：`_CHI_RETRY_MAX` 让同一次吃窗机会可以打 2~3 枪，
        而**枪数口径**会把补枪救回来的那些也计成损失。R20 实测：枪口径 8.3%、
        窗口口径 **0%** —— 同一个日志，两个数差 8 个百分点。差异全部来自补枪。
        """
        if not self.claim_seq:
            return
        agg: dict = collections.defaultdict(lambda: {"win": 0, "ff": 0, "resc": 0, "lost": 0})
        run: list = []

        def _close():
            if not run:
                return
            a = run[0][0][2]
            s = agg[a]
            s["win"] += 1
            if not run[0][1]:
                s["ff"] += 1
                s["resc" if run[-1][1] else "lost"] += 1

        for key, ok, _tries in self.claim_seq:
            if run and run[-1][0] != key:
                _close()
                run = []
            run.append((key, ok))
        _close()
        L.append("**净丢窗口**（同一窗口多次尝试只算一次结局 = 最后一枪；"
                 "「补枪」= 首发失败但补枪救回）：\n")
        L.append("| 动作 | 窗口数 | 首发失败 | 补枪救回 | **净丢** | **净丢率** |")
        L.append("|---|---|---|---|---|---|")
        W = FF = RS = LO = 0
        for act, s in sorted(agg.items(), key=lambda kv: -kv[1]["win"]):
            W += s["win"]; FF += s["ff"]; RS += s["resc"]; LO += s["lost"]
            L.append("| %s | %d | %d | %d | **%d** | **%.1f%%** |" % (
                act, s["win"], s["ff"], s["resc"], s["lost"],
                100.0 * s["lost"] / s["win"] if s["win"] else 0.0))
        L.append("| **合计** | **%d** | **%d** | **%d** | **%d** | **%.1f%%** |" % (
            W, FF, RS, LO, 100.0 * LO / W if W else 0.0))
        L.append("\n> 历史基线（同房 M=10，各约 6.5 分钟，**合并同类臂才有意义**）：\n"
                 "> · R18（补枪关）= 净丢 **13/229 = 5.7%**（吃 5/118、碰 8/110）\n"
                 "> · R20+R21（补枪开）= 净丢 **11/438 = 2.5%**（吃 5/225、碰 6/209）→ vs R18 p≈0.048\n"
                 "> · **R22+R23（= 当前默认，补枪开）= 净丢 9/453 = 2.0%**（吃 4/245、碰 5/201）→ vs R18 p≈0.019\n"
                 "> · 但 **R20+R21 vs R22+R23 的净丢差 p≈0.66（不显著）** —— 开火点 1.08→1.38\n"
                 ">   在净丢上不显著（它买的是「消掉兜底抢跑」）；而 `R18→R20/R21` 那一步\n"
                 ">   **补枪与开火点是同时动的**，3.2 个百分点不能全记在补枪头上。\n"
                 "> · 单轮 0/N **不可信**（R20 报吃窗 0/111→R21 复现 4.4%；R22 报 0/128→R23 复现 3.4%）。\n"
                 "旧日志没有 `试次` 字段时退化为「每枪算一个窗口」——与枪数口径相同，不会误报。\n")

    def _render_window(self, L) -> None:
        self._head(L, "窗口效率（触发事件 → 我方 POST 发出，对比窗长）")
        if not self.win:
            L.append("⚠️ **0 条样本** —— 没有 `[window-eff]` 行（要么探针没开，"
                     "要么这一轮一次窗口动作都没发生）。**不要**当成「窗口很健康」。\n")
            return
        L.append("| 动作 | 样本 | 预算 (ms) | 超预算 | **超预算率** | 延迟 p50 中位/最大 | p90 中位/最大 | max 最大 |")
        L.append("|---|---|---|---|---|---|---|---|")
        for kind, d in sorted(self.win.items(), key=lambda kv: -kv[1]["n"]):
            L.append("| %s | %d | %s | %d | **%.1f%%** | %s | %s | %d |" % (
                kind, d["n"], d["budget"], d["over"],
                100.0 * d["over"] / d["n"] if d["n"] else 0.0,
                _pcts(d["p50"]), _pcts(d["p90"]), max(d["mx"]) if d["mx"] else 0))
        L.append("\n> 口径：每行是一批样本的分位（每 %d 条一批），本表报**各批的中位数 / 最大批**。"
                 "`超预算` 在**提交前**由我方时钟判定（注定来不及），"
                 "与上表「被服务端拒」是两回事：前者靠降延迟解决，后者才是修窗口。\n"
                 % 200)

    def _render_latency(self, L) -> None:
        self._head(L, "摄入延迟（事件在服务端发生 → 我们处理到它）")
        if not self.lat:
            L.append("⚠️ **0 条样本** —— 没有 `[latency]` 行。先查 `HZ_LATENCY_PROBE` 是否为 0，"
                     "再查事件是否**没有 `ts` 字段**（那种情况探针会另打一条「无 ts 字段」告警）。"
                     "**不要**当成「摄入很快」。\n")
            return
        L.append("| 事件类型 | 开窗 | 批数 | 样本 | p50 中位 (ms) | p90 中位 (ms) | p90 最大批 (ms) | max 最大批 (ms) |")
        L.append("|---|---|---|---|---|---|---|---|")
        for (etype, win), rows in sorted(self.lat.items(), key=lambda kv: -sum(r[0] for r in kv[1])):
            L.append("| %s | %s | %d | %d | %.0f | %.0f | %d | %d |" % (
                etype, "是" if win else "否", len(rows), sum(r[0] for r in rows),
                _med([r[1] for r in rows]), _med([r[2] for r in rows]),
                max(r[2] for r in rows), max(r[3] for r in rows)))
        L.append("\n> 口径：`ts` 是**整秒**，故单条延迟有 **±500ms** 量化误差（已按 +0.5s 去偏）——"
                 "**别拿它做亚秒判决**，判「慢了几秒」够用。"
                 "「开窗=是」的两类（自家摸牌 / 他家弃牌）才是吃窗口的元凶，其余事件只是背景噪声。\n")

    def _render_counters(self, L) -> None:
        # 没有 `轮结束` 标记（跑批中途取体检）⇒ 把最后一行**收下**，别让指标静默消失。
        if self._last_req:
            self.round_req.append(self._last_req)
            self._last_req = None
        self._head(L, "窗口与摄入：结果计数")
        L.append("| 指标 | 值 | 含义 |")
        L.append("|---|---|---|")
        L.append("| 疑似服务端代打（总） | %d | 我方未提交、牌却被服务端打出 |" % self.daida_total)
        L.append("| ├ 开局第一手 | %d | ★ 该行**必定**与上一行同时出现，不是独立事件 |" % self.daida_open)
        L.append("| └ **中局** | **%d** | = 总数 − 开局（真正的超时摸切） |"
                 % max(self.daida_total - self.daida_open, 0))
        L.append("| 兜底自出 | %d | 窗将尽时抢在服务端摸切前自己打出（**救回来的**） |" % self.fallback)
        if self.disc_over:
            L.append("| 弃牌提交距摸牌 >1s | %d 次，中位 %dms，最长 %dms | 出牌窗（3s）被吃掉的直接证据 |"
                     % (len(self.disc_over), _med(self.disc_over), max(self.disc_over)))
        L.append("| 摄入闭环 >1.2s | %d | **本批处理**（事件+决策+POST）慢；尾部是 POST 的"
                 "服务端响应尾巴（R8 修正：旧标注「长轮询重武装偏晚」是错的，"
                 "这个数按源码装不下任何拉取） |" % self.loop_warn)
        if self.poll_miss:
            _tot = sum(n for n, _ in self.poll_miss.values())
            _by = collections.Counter()
            for _, d in self.poll_miss.values():
                for k, v in d.items():
                    _by[k] += int(v)
            _split = " / ".join("%s %d" % (k, v) for k, v in _by.most_common())
            L.append("| 短拉失败（摄入端，%d 桌） | **%d**（%s） | 拉不到 ≠ 没事件；"
                     "**其中「已知有新闻」%d** 才是真病灶（R8） |"
                     % (len(self.poll_miss), _tot, _split, self.known_miss))
        if self.inconsistent:
            L.append("| ⚠副露决策前手牌不自洽 | %d | 防崩桌硬闸生效（宁可不碰） |" % self.inconsistent)
        if self.budget_abandon or self.budget_skip:
            L.append("| 预算不足放弃 / 策略不要 | %d / %d | Phase 2 三结局分计（与 `[claim-probe]` 已尝试互斥） |"
                     % (self.budget_abandon, self.budget_skip))
        if self.budget_dry:
            L.append("| 「注定超窗」的提交（干跑） | %d | 闸门装=1 时会被拦下的量；"
                     "**现在没拦**（默认干跑），所以它仍在 `[claim-probe]` 分母里 |" % self.budget_dry)
        L.append("")
        if self.n429 or self.rps1s:
            L.append("### 限流（撞服务端 16/s 墙的证据）\n")
            L.append("| 指标 | 值 |")
            L.append("|---|---|")
            L.append("| 429 总数 | %d（GET %d / POST %d） |"
                     % (sum(self.n429.values()), self.n429.get("GET", 0), self.n429.get("POST", 0)))
            if self.n429_by:
                L.append("")
                L.append("**429 归因（谁在打墙）** —— 只有拆到「路径类别 × 优先级」才知道该砍谁：\n")
                L.append("| 方法 | 优先级 | 路径类别 | 429 次数 | 占比 |")
                L.append("|---|---|---|---|---|")
                tot429 = sum(self.n429_by.values()) or 1
                for (m, prio, cls), n in self.n429_by.most_common():
                    L.append("| %s | `%s` | `%s` | %d | %.1f%% |" % (m, prio, cls, n, 100.0 * n / tot429))
                L.append("")
                L.append("> 读法：**需求侧的真凶就在这张表的榜首**。若榜首是 `state[增量短拉]`，"
                         "那问题不是某一类请求写错了，而是「每事件一次短拉」这个结构本身"
                         "（`/notify` 只推 `{seq}` ⇒ 每个事件都要第二跳）。")
                L.append("")
            if self.round_req:
                for i, (g, p, s) in enumerate(self.round_req, 1):
                    ratio = s / float(g + p) if (g + p) else 0.0
                    L.append("| **重试放大倍数（第 %d 轮）** | **%.3f**"
                             "（物理发送 %d / 逻辑请求 %d = GET %d + POST %d） |"
                             % (i, ratio, s, g + p, g, p))
                L.append("")
                L.append("> 口径：`send` 计**物理发送**（含重试），`GET`/`POST` 只计**逻辑请求**"
                         "（`_tick_request` 在重试循环**外**）⇒ 比值就是重试放大倍数。"
                         "真服 R0 基线 **10324/8784 = 1.18**（多出来的 22.8% 发送全是重试）；"
                         "R6 的判据是把它压到 **<1.05**。\n")
            if self.rps1s:
                over = sum(c for r, c in self.rps1s.items() if r > 15)
                L.append("| `rps1s` 采样 | %s |" % ", ".join(
                    "%d×%d" % (r, c) for r, c in sorted(self.rps1s.items())))
                L.append("| **`rps1s` >15 的采样占比** | **%d / %d (%.1f%%)** |"
                         % (over, sum(self.rps1s.values()),
                            100.0 * over / sum(self.rps1s.values())))
            if self.bucket:
                p99s = [b[3] for b in self.bucket]
                L.append("| `GET_bucket` p99（我方**自己**的令牌桶排队） | 中位 %.0fms，最大 **%dms**（%d 批） |"
                         % (_med(p99s), max(p99s), len(self.bucket)))
                L.append("")
                L.append("> **首要根因就在这里**：碰/吃窗只有 1s，而桶排队 p99 可以到秒级 —— "
                         "事件送到手上时窗早就关了。修复判据：p99 **<150ms**。\n")
            else:
                L.append("")
        self._render_netsplit(L)

    def _render_netsplit(self, L) -> None:
        """网络段**分桶**（R7a）：把 `_client.request` 里那 4~6s 的尾巴归到具体请求类型上。

        没有这块，`GET_net p99 秒级` 这句话是**读不出来的** —— `/state` 的短拉（read=1.5s）
        与长轮询（read=45s）同 URL，而一个**成功**耗时 4.9s 的 GET 只可能是后者。
        """
        if not self.netsplit:
            return
        self._head(L, "网络段分桶（尾巴到底在哪类请求上）")
        L.append("| 请求 | 批数 | 样本 | p50 中位 | p90 中位 | p99 中位/最大批 | max 最大批 |")
        L.append("|---|---|---|---|---|---|---|")
        # 成功的先列（按 p99 中位降序，尾巴最大的在前），失败行固定垫底。
        for (meth, is_err, lab), rows in sorted(
                self.netsplit.items(), key=lambda kv: (kv[0][1], -_med([r[3] for r in kv[1]]))):
            p99s = [r[3] for r in rows]
            L.append("| `%s_net%s[%s]` | %d | %d | %.0f | %.0f | **%.0f / %d** | %d |"
                     % (meth, "err" if is_err else "", lab, len(rows),
                        sum(r[0] for r in rows),
                        _med([r[1] for r in rows]), _med([r[2] for r in rows]),
                        _med(p99s), max(p99s), max(r[4] for r in rows)))
        L.append("")
        L.append("> 读法：**只有 `state.short`（短拉，read=1.5s）那一行才是摄入的真延迟**；"
                 "`state.long`（长轮询，局间等发牌）本来就该是几十秒级，"
                 "把它算进「我们的摄入慢」是这份体检最容易踩的坑。"
                 "`*_neterr` 行是**失败**样本（旧探针把这些全丢了），"
                 "它们不进上面的成功行，只在这里计数。\n")

def sec(m) -> int:
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def hm(s: int) -> str:
    return "%02d:%02d:%02d" % (s // 3600, (s % 3600) // 60, s % 60)


def n_tiles(s: str) -> int:
    return len(TILE.findall(s))


def _iter_lines(path: Path):
    """逐行读且**保证关文件**（直接 `for line in path.open(...)` 会漏 fd，跑测报 ResourceWarning）。
    日志动辄上百 MB，所以仍然流式读，不 `read_text` 整份进内存。"""
    with path.open(encoding="utf-8", errors="replace") as fh:
        yield from fh


def audit(path: Path) -> str:
    games: dict = collections.OrderedDict()
    rooms_seen: dict = {}
    last_resp: int | None = None
    resp_gaps: list = []
    round_gap_spans: list = []      # (起, 止) —— 会话结束 → 下一轮入席
    pending_end: int | None = None
    diag_total = 0
    diag_bad = collections.Counter()
    daida_rooms = collections.Counter()
    notify = collections.Counter()
    crashes = 0
    commits = 0
    wm = WindowMetrics()

    for line in _iter_lines(path):
        m = TS.match(line)
        if not m:
            continue
        t = sec(m)
        wm.feed(line)
        if "HTTP Request:" in line:
            if last_resp is not None and t - last_resp > RESP_GAP_SECS:
                resp_gaps.append((last_resp, t, t - last_resp))
            last_resp = t
        # 轮间空档：会话结束 → 下一轮入席。这段没有请求是**预期**的，不能当断响应。
        if "会话结束" in line:
            pending_end = t
        elif "自由对战入席" in line and pending_end is not None:
            round_gap_spans.append((pending_end, t))
            pending_end = None
        nid = re.search(rf"({GID_BODY})/notify", line)
        if nid:
            notify[nid.group(1)] += 1
        if "单桌异常退出" in line:
            crashes += 1
        if " 提交 {" in line:
            commits += 1
        g = GID.search(line)
        if g:
            d = games.setdefault(g.group(0), {
                "room": g.group(1), "b": g.group(3),
                "start": None, "end": None, "subs": [], "daida": 0, "abandoned": False,
            })
            rooms_seen[g.group(1)] = True
            if "进入比赛" in line:
                d["start"] = t
            elif " 提交 {" in line:
                d["subs"].append(t)
            elif "疑似服务端代打" in line:
                d["daida"] += 1
                daida_rooms[g.group(1)] += 1
            elif "终局 seat=" in line:
                d["end"] = t
            elif "放弃本桌" in line:
                d["abandoned"] = True
        dm = DIAG.match(line)
        if dm:
            diag_total += 1
            hand, melds = dm.group(3), dm.group(4)
            n_meld = 0 if melds == "-" else melds.count(";") + 1
            if n_tiles(hand) != 14 - 3 * n_meld:
                diag_bad[(n_meld, n_tiles(hand))] += 1

    # ---- 断响应：把「轮间空档」摘出去 ----
    # 只有**完整落在** `会话结束 → 入席` 那段里的静默才算预期。两端各留一点容差：
    # 起端 5s 是给「最后一次轮询比 `会话结束` 早几秒」的日志顺序；止端 2s 是给
    # 「先发 match、同秒才打出入席行」。**超出容差 = 新一轮也没起来/也断着 → 照报**。
    def _in_round_gap(a: int, b: int) -> bool:
        return any(a >= s - 5 and b <= e + 2 for s, e in round_gap_spans)

    round_silent = [g for g in resp_gaps if _in_round_gap(g[0], g[1])]
    resp_gaps = [g for g in resp_gaps if not _in_round_gap(g[0], g[1])]

    # ---- 单桌沉默 ----
    silent = []
    for gid, d in games.items():
        pts = sorted(set(d["subs"] + ([d["end"]] if d["end"] else [])))
        for a, b in zip(pts, pts[1:]):
            if b - a > SILENT_SECS:
                silent.append((a, b, b - a, gid, d["daida"]))
    silent.sort()
    by_room = collections.defaultdict(list)
    for a, b, gap, gid, dd in silent:
        by_room[gid[:14]].append((gid, a, b, gap, dd))

    abandoned = [g for g, d in games.items() if d["abandoned"]]
    ab_rooms = collections.Counter(g[:14] for g in abandoned)
    total_daida = sum(d["daida"] for d in games.values())

    # ---- 出报告 ----
    L = []
    L.append("# 跑批体检：%s\n" % path)
    L.append("| 指标 | 值 |")
    L.append("|---|---|")
    L.append("| 房数 / 桌数 | %d / %d |" % (len(rooms_seen), len(games)))
    L.append("| 我方动作提交 | %d |" % commits)
    L.append("| **服务端断响应段（>%ds，已排除轮间空档）** | **%d 段，共 %ds** |"
             % (RESP_GAP_SECS, len(resp_gaps), sum(g[2] for g in resp_gaps)))
    if round_silent:
        L.append("| 轮间空档（会话结束→入席，预期静默，不计） | %d 段，共 %ds |"
                 % (len(round_silent), sum(g[2] for g in round_silent)))
    L.append("| 单桌沉默 >%ds | %d 处，涉及 %d 个房 |"
             % (SILENT_SECS, len(silent), len(by_room)))
    L.append("| 被放弃的桌 | %d |" % len(abandoned))
    L.append("| 疑似服务端代打 | %d |" % total_daida)
    L.append("| 单桌断言异常退出 | %d |" % crashes)
    L.append("")

    if resp_gaps:
        L.append("## 服务端断响应（请求发出去、一个响应都没回来）\n")
        L.append("| 起 | 止 | 时长 |")
        L.append("|---|---|---|")
        for a, b, gap in resp_gaps:
            L.append("| %s | %s | %ds |" % (hm(a), hm(b), gap))
        L.append("\n> 这段期间服务端通常**仍在正常发牌打牌**，只是我们收不到 —— "
                 "我方座位全程由服务端代打。分辨「链路/平台整体不可达」还是"
                 "「只有 game 请求被掐」看 `[net-health] 探针` 行。\n")
    else:
        L.append("✅ **0 段** —— 正常打牌途中没有出现过「请求发出去一个响应都不回」的静默。\n")

    if round_silent:
        L.append("### 轮间空档（已排除，不计入断响应）\n")
        L.append("| 起 | 止 | 时长 |")
        L.append("|---|---|---|")
        for a, b, gap in round_silent:
            L.append("| %s | %s | %ds |" % (hm(a), hm(b), gap))
        L.append("\n> 口径：`会话结束` → 下一轮 `自由对战入席` 之间脚本在匹配/入席，"
                 "这段时间本来就没有请求。**若某段明显长于其余几段**（入席卡住/新一轮起不来），"
                 "那才是真问题。\n")

    if by_room:
        L.append("## 单桌沉默（该桌没在按策略打）\n")
        L.append("| 房 | 桌数 | 最长 | 明细 |")
        L.append("|---|---|---|---|")
        for room, items in sorted(by_room.items(), key=lambda kv: -max(i[3] for i in kv[1])):
            L.append("| %s | %d | %ds | %s |" % (
                room, len(items), max(i[3] for i in items),
                "; ".join("%s %s→%s(%ds)" % (i[0][-6:], hm(i[1]), hm(i[2]), i[3])
                          for i in items[:6])))
        L.append("\n> 口径：只统计「沉默段之后又有动作/终局」的桌。**被放弃的桌不计入本表**"
                 "（它们没有终局行），见下一节 —— 所以这里的桌数可能小于实际受影响桌数。\n")

    if abandoned:
        L.append("## 被放弃的桌（我方离场，剩余手数全由服务端代打）\n")
        for room, c in ab_rooms.most_common():
            L.append("- `%s`：%d 桌（该房实际 = 本表 + 上表去重）" % (room, c))
        L.append("")

    L.append("## 决策态手牌账（应为 14-3M，偏离即记账漂移）\n")
    if not diag_total:
        # ★ 2026-10-07：**零样本不许报 ✅** —— 那正是正则失效时的假干净
        #   （`bot1`/`seq=` 那次的教训）。宁可显式喊"没匹配上"。
        L.append("⚠️ **0 条样本** —— `[diag]` 行没匹配上。先查日志里到底有没有 `[diag]`，"
                 "再查行格式与 `DIAG` 正则是否还对得上（**不要**当成「无漂移」）。\n")
    elif diag_bad:
        L.append("| 副露 M | 手长 | 偏离 | 次数 |")
        L.append("|---|---|---|---|")
        for (m, n), c in sorted(diag_bad.items()):
            L.append("| %d | %d | %+d | %d |" % (m, n, n - (14 - 3 * m), c))
        L.append("\n⚠ 有偏离：手/副露记账在某条路径上对不上，是 "
                 "`ValueError: conc 张数须为 13-3M` 的前兆。"
                 "查 `副露记账对不上` / `手牌账对不上` 两条 ERROR 的现场。\n")
    else:
        L.append("✅ %d 条决策态手长**全部**等于 14-3M —— 无记账漂移。\n" % diag_total)

    # ---- Phase 0：副露成败 / 摄入延迟 / 窗口效率 / 代打细分 ----
    wm.render(L)

    if notify:
        top = notify.most_common(5)
        normal = len(games) and statistics.median(notify.values())
        L.append("## notify 重连数（每桌；正常应个位数）\n")
        L.append("中位数 %.0f；最高的几桌：%s\n"
                 % (normal or 0, ", ".join("`%s`=%d" % (g[-11:], c) for g, c in top)))
        if top and top[0][1] > 10 * max(normal, 1):
            L.append("⚠ 有桌远超中位数 —— 查是否有泄漏的 notify 任务"
                     "（`run()` 的 finally 应已堵住，若仍出现看 `notify 反复短命` 告警）。\n")

    if daida_rooms:
        L.append("## 代打集中在哪些房\n")
        for room, c in daida_rooms.most_common(10):
            L.append("- `%s`：%d 次" % (room, c))
        L.append("")

    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="跑批日志体检（断响应/沉默桌/代打/记账漂移）")
    ap.add_argument("log", type=Path, help="run.log 路径")
    ap.add_argument("--out", type=Path, default=None,
                    help="输出 Markdown（缺省=打到 stdout）")
    args = ap.parse_args(argv)
    if not args.log.is_file():
        print("找不到日志：%s" % args.log, file=sys.stderr)
        return 2
    report = audit(args.log)
    if args.out:
        args.out.write_text(report, encoding="utf-8")
        print("已写出 %s" % args.out)
    else:
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
