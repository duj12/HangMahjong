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
"""
from __future__ import annotations

import argparse
import collections
import re
import statistics
import sys
from pathlib import Path

TS = re.compile(r"^(\d\d):(\d\d):(\d\d)\s")
GID = re.compile(r"\b(a_[0-9a-f]{12})_r(\d+)_b(\d+)_t(\d+)\b")
# ⚠️ 角色名**不能写死**：原先是 `\[diag\] bot1 (\S+) 决策=`，两处都会静默失效 ——
#    ① 真服跑批的角色是 `token`（令牌文件里那个名字），不是 `bot1`；
#    ② `[diag]` 行 2026-10-02 起多了 `seq=` 字段（对账用）。
#    后果：这条**最关键的**健康指标（决策态手长漂移 = `conc 张数须为 13-3M` 的前兆）
#    一直在报"✅ 0 条无漂移"，其实是**一条样本都没匹配上**（2026-10-07 发现）。
DIAG = re.compile(r"^(\d\d:\d\d:\d\d) INFO  \[diag\] \S+ (\S+) (?:\S+ )?决策=\{.*?\} 手=(\S+) 副露=(\S+)")
TILE = re.compile(r"\d[wbt]|[东南西北中发白]")

SILENT_SECS = 60      # 单桌沉默阈值
RESP_GAP_SECS = 60    # 断响应阈值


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

    for line in _iter_lines(path):
        m = TS.match(line)
        if not m:
            continue
        t = sec(m)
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
        nid = re.search(r"(a_[0-9a-f]{12}_r\d+_b\d+_t\d+)/notify", line)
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
