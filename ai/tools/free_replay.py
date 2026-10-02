#!/usr/bin/env python3
"""把一场自由对战（真服）里**我们自己的**决策点按类导出成牌谱文档。

    python tools/free_replay.py --room a_b07234310ba5 --out logs/replay_reports/free_x.md

三类（用户 2026-10-02 要的）：
1. **弃胡点**   —— `win=True`（摸后可胡；我们胡 or 弃胡）
2. **杠牌点**   —— `gangs` 非空（自家回合有杠候选）
3. **副露后切牌点** —— 副露窗口（吃/碰/过）+ **副露成功后该切哪张**

排版直接复用 `replay_compare.report()`，与对拍报告逐字一致。
取数走平台的 `/api/test-rooms/{room}/games`（免认证、覆盖自由房），带磁盘缓存。
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import io
import json
import os
import ssl
import sys
import time
import urllib.request

AI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, AI)
sys.path.insert(0, os.path.join(AI, "tools"))

from hzbot.engine.tiles import parse, suit_of                      # noqa: E402
from replay_compare import (IDX, _actual_act, _fmt_act, report,  # noqa: E402
                            replay_round, v3_decide)

SERVER = os.environ.get("HZ_SERVER", "https://10.240.169.190:18080")
CACHE = os.path.join(AI, "logs", "_replay_cache")


def _get(path, timeout=30, tries=6):
    """带退避重试（平台对免认证接口限流，实测会连续 429 好几分钟）。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(SERVER + path)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            last = e
            if e.code != 429:
                raise
            time.sleep(10 * (i + 1))
        except Exception as e:                                     # noqa: BLE001
            last = e
            time.sleep(5 * (i + 1))
    raise last


def games_of(room):
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, f"{room}.games.json")
    if os.path.exists(p):
        g = json.load(open(p))
    else:
        g = _get(f"/api/test-rooms/{room}/games").get("games") or []
        json.dump(g, open(p, "w"), ensure_ascii=False)
    return g


def load_game(room, batch):
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, f"{room}_{batch}.json")
    if os.path.exists(p):
        return json.load(open(p))
    d = _get(f"/api/test-rooms/{room}/games/{batch}/events")
    json.dump(d, open(p, "w"), ensure_ascii=False)
    return d


def pub_of(rec):
    pub = [0] * 34
    for o in rec["others"]:
        for md in o["melds"]:
            for t in (md.get("tiles") or []):
                pub[IDX[t]] += 1
        for t in o["pond"]:
            pub[IDX[t]] += 1
    return pub


def same_of(rec, act, pick):
    """与真服实际比：动作 + 弃张都一致才算「一致」。

    ⚠️ 早先这里写死 `same=True` 传给 `report()` —— 于是每块都印「一致」，
    **自检是假的**（2026-10-02 踩过：真数其实是 2695 手里 68 手不一致）。
    """
    bl, al = _fmt_act(act, rec), _fmt_act(_actual_act(rec), rec)
    return bl == al and (act == "胡" or pick == rec.get("actual_discard"))


def block(rec, act, pick, base):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        report(rec, act, pick, pub_of(rec), False, same_of(rec, act, pick), base=base)
    return buf.getvalue().strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--room", required=True)
    ap.add_argument("--name", default="")
    ap.add_argument("--uid", default="", help="用户 id（优先于 --name 匹配座位）")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    from hzbot.strategy.smart import SmartV8Policy
    P = SmartV8Policy()
    recs = []
    for g in games_of(a.room):
        d = load_game(a.room, g["batch"])
        names = [s.get("name") or s.get("user_id") for s in (d.get("seats") or [])]
        uids = [s.get("user_id") for s in (d.get("seats") or [])]
        if a.uid and a.uid in uids:
            seat = uids.index(a.uid)
        elif a.name and a.name in names:
            seat = names.index(a.name)
        else:
            continue
        byround = collections.defaultdict(list)
        for b in d["blocks"]:
            byround[b.get("round_no")].append(b)
        rmeta = {r.get("round_no"): r for r in (d.get("rounds") or [])}
        for rn, blocks in sorted(byround.items(), key=lambda kv: (kv[0] is None, kv[0])):
            if len(blocks[0].get("start_hands") or []) < 4:
                continue
            rd = rmeta.get(rn, {})
            for rec in replay_round(blocks, {**rd, "round_no": rn}, seat,
                                    a.room, d.get("game_id")):
                rec["room"] = a.room
                rec["game"] = d.get("game_id")
                rec["round"] = rn
                rec["dealer"] = rd.get("dealer", -1)
                rec["name"] = names[seat]
                recs.append(rec)

    hu = [r for r in recs if r.get("win")]
    gang = [r for r in recs if r.get("gangs") and not r.get("win")]
    def _actionable(r):
        """**我操作的窗口** —— 手里真的有得动（能碰 n>=2 / 能吃·只上家·≤2 摊）。
        服务器会给每个座位开窗口，但 1536/2052 都是「问了、手里没得动」，不算决策点。"""
        if r.get("kind") == "claim":
            return True
        ids = parse(list(r["pre"]))
        t = parse([r["tile"]])[0]
        up = (r.get("discarder", -1) + 1) % 4 == r["seat"]
        return ids.count(t) >= 2 or (
            up and r.get("chi_count", 0) < 2 and suit_of(t) is not None)

    claim = [r for r in recs
             if r.get("kind") in ("claim", "pass") and _actionable(r)]
    stats = collections.Counter()
    for r in recs:
        if r.get("bad"):
            stats["回放漂移"] += 1
    sec = {"hu": [], "gang": [], "claim": []}
    n_bad = 0
    for tag, rows in (("hu", hu), ("gang", gang), ("claim", claim)):
        for rec in rows:
            try:
                act, pick = v3_decide(rec, P)
            except Exception as e:                                     # noqa: BLE001
                act, pick = f"异常:{e}", None
            if not same_of(rec, act, pick):
                n_bad += 1
            sec[tag].append(block(rec, act, pick, P.name))

    L = [f"# 自由对战牌谱（{a.room}）—— 我方「{a.name or a.uid}」的决策点", "",
         f"> 基准策略 **{P.name}**；共 {len(games_of(a.room))} 场 / "
         f"{len({r['game'] for r in recs})} 局可用 / {len(recs)} 个决策点。", ">",
         f"> 回放自检：张数漂移 {stats.get('回放漂移', 0)} 手；"
         f"**与真服实际不一致 {n_bad} 手**（都是重放我们自己的 bot，非 0 就说明"
         f"真服路径与离线口径有分叉）。", ""]
    for tag, title, note in (
            ("hu", "1. 弃胡点（摸后可胡）",
             "我们**胡**还是**弃胡**；弃胡时还给出该切哪张。"),
            ("gang", "2. 杠牌点（自家回合有杠候选）",
             "我们**杠**还是**不杠**；不杠时给出该切哪张。"),
            ("claim", "3. 副露窗口（我操作的：可碰/可吃）",
             "**副露成功后该切哪张**（不含「没要」的窗口）。")):
        L += [f"## {title}", "", note, "", f"共 **{len(sec[tag])}** 手：", "", "```"]
        L += sec[tag]
        L += ["```", ""]
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    open(a.out, "w", encoding="utf-8").write("\n".join(L))
    print(f"写出 {a.out}")
    print(f"  弃胡点 {len(hu)}   杠牌点 {len(gang)}   副露窗口 {len(claim)}   "
          f"（决策点合计 {len(recs)}）")


main()
