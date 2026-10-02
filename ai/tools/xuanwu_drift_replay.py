#!/usr/bin/env python3
"""导出玄武-2346「摸前已爆头 + 手里白≥2 + 弃胡」那些小局的**完整牌谱**。

    python tools/xuanwu_drift_replay.py --out logs/replay_reports/xuanwu-drift.md

数据源＝`tools/xuanwu_hu_fixture.py` 建的靶子（含完整 rec，含四家盘面），
所以排版直接用 `replay_compare.report()`，与对拍报告逐字一致。

每局给出：
- 局头：房 / game_id / 第N局 / **该局结果**（谁胡 / 流局 / 倍数 / 我方得分）
- 玄武在该局的**每一个决策点**（含他自己的动作与牌效）
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import io
import json
import os
import sys

AI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, AI)
sys.path.insert(0, os.path.join(AI, "tools"))

from hzbot.engine.eval_hand import win_any_draw                     # noqa: E402
from hzbot.engine.tiles import BAI, counts, parse                   # noqa: E402
from replay_compare import (IDX, _actual_act, _fmt_act, report,     # noqa: E402
                            v3_decide)
from hzbot.strategy.smart import SmartV8Policy                      # noqa: E402

FX = os.path.join(AI, "logs", "_replay_cache", "_xuanwu_hu_fixture.json")
CACHE = os.path.join(AI, "logs", "_replay_cache")
NAME = "玄武-2346"


def pub_of(rec):
    pub = [0] * 34
    for o in rec["others"]:
        for md in o["melds"]:
            for t in (md.get("tiles") or []):
                pub[IDX[t]] += 1
        for t in o["pond"]:
            pub[IDX[t]] += 1
    return pub


def pb(r):
    h = parse(list(r["hand"]))
    b = list(h)
    if r.get("drawn"):
        di = parse([r["drawn"]])[0]
        if di in b:
            b.remove(di)
    return bool(b) and win_any_draw(b, r["melds"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    recs = json.load(open(FX))

    hits = collections.defaultdict(list)
    for r in recs:
        if not r.get("win") or not pb(r):
            continue
        if counts(parse(list(r["hand"])))[BAI] < 2:
            continue
        aa = _actual_act(r)
        act = aa if isinstance(aa, str) else (aa or {}).get("action")
        if act != "弃胡":
            continue
        hits[(r.get("game"), r.get("round"))].append(r)

    # 查结果：从房缓存里读 rounds 元数据
    meta = {}
    for (gid, rn) in hits:
        room = (gid or "").split("_r")[0]
        batch = (gid or "").split("_b")[-1].split("_")[0] if "_b" in (gid or "") else "0"
        p = os.path.join(CACHE, f"{room}_{batch}.json")
        if not os.path.exists(p):
            continue
        d = json.load(open(p))
        names = [s.get("name") or s.get("user_id") for s in (d.get("seats") or [])]
        seat = names.index(NAME) if NAME in names else -1
        for r in d.get("rounds") or []:
            if r.get("round_no") == rn:
                meta[(gid, rn)] = dict(r, seat=seat)

    P = SmartV8Policy()
    L = ["# 玄武-2346：「摸前已爆头 + 手里白≥2 + 弃胡」的小局全牌谱", "",
         f"> 共 **{len(hits)} 个小局**。数据源 `_xuanwu_hu_fixture.json`；"
         f"排版复用 `replay_compare.report()`。", ">",
         "> 读法：**弃「白」= 财飘**（切白 ×2）；**弃非白 = 摸切等改良**（保持爆头态等暗杠）。", ""]
    for (gid, rn) in sorted(hits, key=lambda k: -len(hits[k])):
        v = hits[(gid, rn)]
        m = meta.get((gid, rn), {})
        w, draw, sc, seat = m.get("winner"), m.get("is_draw"), m.get("scores"), m.get("seat")
        if draw:
            rtxt = "**流局**"
        elif w is not None and seat is not None:
            rtxt = f"**{'玄武' if w == seat else f'座{w}'} 胡**（倍率 {m.get('multiplier')}）"
        else:
            rtxt = "（结果未知）"
        mine = sc[seat] if (sc and seat is not None and seat < len(sc)) else "?"
        whites = [counts(parse(list(x["hand"])))[BAI] for x in v]
        walls = [x["wall"] - 20 for x in v]
        disc = [x.get("actual_discard") for x in v]
        cai = sum(1 for d in disc if d == "白")
        L += [f"## {gid} · 第{rn}局 —— {rtxt} · 我方得分 {mine}", "",
              f"- 该局玄武弃胡 **{len(v)}** 次：手里白 {whites}，活墙 {walls}",
              f"- 弃张：{disc}　→ **其中切白（财飘）{cai} 次**", ""]
        for rec in v:
            act, pick = v3_decide(rec, P)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                report(rec, act, pick, pub_of(rec), False, False, base=P.name)
            L += ["```", buf.getvalue().strip(), "```", ""]
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    open(a.out, "w", encoding="utf-8").write("\n".join(L))
    print(f"写出 {a.out}（{len(hits)} 个小局）")


main()
