#!/usr/bin/env python3
"""把**某选手**对拍里**判胡/弃胡**与**杠/不杠**的分歧点导出成一份独立文档。

    python tools/align_report.py            # → logs/replay_reports/xuanwu-2346.hu-gang.md

驱动数据是 `tools/hu_fixture.py` 建的靶子（920 个决策点：652 判胡点 + 268 杠点），
用 `replay_compare.report()` 原样排版，所以块格式与全量对拍报告**逐字一致**。

> **口径（2026-10-05 起已统一）**：块头写的是 `墙余 X（活墙 X−20）` ——
> `墙余` = `WALL_AFTER_DEAL(83) − 摸牌数`，`活墙` = 墙余 − 牌底死牌 `TAIL(20)`。
> 本文档里提到的阈值（如「活墙 ≤ 35 才杠」）都是**引擎口径**，即括号里那个数。
>
> （此前块头只印一个数、还把它标成「活墙」（其实是墙余），本文件曾用一句
> 「还要再减 20」的警告绕过去；根已修，警告随之撤掉。）

用法：不改代码，只读靶子与当前策略。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys

AI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, AI)
sys.path.insert(0, os.path.join(AI, "tools"))

from replay_compare import _actual_act, _fmt_act, report, v3_decide   # noqa: E402

FIXTURE = os.path.join(AI, "logs", "_replay_cache", "_xuanwu_hu_fixture.json")
OUT = os.path.join(AI, "logs", "replay_reports", "xuanwu-2346.hu-gang.md")
NAME = "玄武-2346"
IDX = None


def pub_of(rec):
    from replay_compare import IDX as _IDX
    pub = [0] * 34
    for o in rec["others"]:
        for md in o["melds"]:
            for t in (md.get("tiles") or []):
                pub[_IDX[t]] += 1
        for t in o["pond"]:
            pub[_IDX[t]] += 1
    return pub


def _norm(a):
    """动作归一：胡 / 弃胡(=pass) / 杠。**弃张不计**（用户 2026-10-02 口径）。"""
    x = a if isinstance(a, str) else (a or {}).get("action")
    if x == "胡":
        return "胡"
    if x in ("pass", "弃胡"):
        return "弃胡"
    if x == "gang":
        return "杠"
    return x


def same_of(rec, a, pick):
    return _norm(a) == _norm(_actual_act(rec))


def block(rec, a, pick, base):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        report(rec, a, pick, pub_of(rec), False, False, base=base)
    return buf.getvalue().strip()


def main():
    from tools import replay_compare as rc
    recs = json.load(open(FIXTURE))
    P = rc.BASE_POLICIES[POLICY]()

    hu = [r for r in recs if r.get("win")]
    gang = [r for r in recs if r.get("gangs") and not r.get("win")]
    out = {k: [] for k in ("hu", "gang")}
    stat = {}
    for tag, rows in (("hu", hu), ("gang", gang)):
        n_bad = 0
        for rec in rows:
            try:
                a, pick = v3_decide(rec, P)
            except Exception as e:                                     # noqa: BLE001
                a, pick = f"异常:{e}", None
            if same_of(rec, a, pick):
                continue
            n_bad += 1
            out[tag].append(block(rec, a, pick, P.name))
        stat[tag] = (n_bad, len(rows))

    L = [f"# {NAME} 对拍：**判胡/弃胡** 与 **杠/不杠** 分歧明细", "",
         f"> 基准策略 **smart8**（v6 的副露/杠/判胡 + v8 的弃牌链；本轮只含判胡与杠，"
         f"**不含副露**）。", ">",
         "> **口径：只看动作**（胡/弃胡、杠/不杠）——**弃张差异不计**。", ">",
         f"> 靶子：`logs/_replay_cache/_xuanwu_hu_fixture.json`"
         f"（{len(hu)} 个判胡点 + {len(gang)} 个杠点，来自 22 房真服牌谱）。", ">",
         "> **口径（2026-10-05 起已统一）**：块头写 `墙余 X（活墙 X−20）` —— "
         "`墙余` = `83 − 摸牌数`，`活墙` = 墙余 − 牌底死牌 20。文中阈值均按**引擎口径**"
         "（= 括号里那个数）。", "",
         "## 0. 汇总", "",
         "| 类别 | 分歧 / 总数 |", "|---|---|",
         f"| 判胡 / 弃胡 | **{stat['hu'][0]} / {stat['hu'][1]}** |",
         f"| 杠 / 不杠 | **{stat['gang'][0]} / {stat['gang'][1]}** |", ""]

    for tag, title, desc in (
            ("hu", "1. 判胡 / 弃胡",
             "分界线：**摸牌前是否已在爆头態** + **能否一步进爆头听(k=0)**。"),
            ("gang", "2. 杠 / 不杠",
             "分界线：**有白且还留着爆头路径** → 不杠；活墙 ≤ 35（引擎口径）→ 兜底照常杠。")):
        L += [f"## {title}", "", desc, "", f"共 **{len(out[tag])}** 手分歧：", "", "```"]
        L += out[tag]
        L += ["```", ""]

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    open(OUT, "w", encoding="utf-8").write("\n".join(L))
    print(f"写出 {OUT}")
    print(f"  判胡/弃胡 {stat['hu'][0]}/{stat['hu'][1]}   杠/不杠 {stat['gang'][0]}/{stat['gang'][1]}")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="align_report")
    ap.add_argument("--name", default=NAME, help="目标选手名（默认 玄武-2346）")
    ap.add_argument("--policy", default="smart8", choices=["smart3", "smart5", "smart6", "smart8"])
    ap.add_argument("--fixture", default=FIXTURE)
    ap.add_argument("--out", default=OUT)
    a = ap.parse_args()
    NAME, POLICY, FIXTURE, OUT = a.name, a.policy, a.fixture, a.out
    main()
