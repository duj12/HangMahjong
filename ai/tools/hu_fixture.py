#!/usr/bin/env python3
"""判胡/弃胡 **固定靶子**：给**任意选手**建一次，之后秒级迭代（默认玄武-2346）。

    python tools/hu_fixture.py --build                 # 扫牌谱缓存，落 fixture（约 10 分钟）
    python tools/hu_fixture.py --eval                  # 在当前代码上跑，报分歧
    python tools/hu_fixture.py --name 腾蛇-0638 --build  # 换选手（fixture 文件名随选手走）

靶子 = 玄武的**每一个判胡点**（`win=True`），含 `decide_hu` 所需的全部输入
（conc14 / melds / pub / 活墙 / 庄闲 / 抓打圈 / pending_baotou / drawn_white / opp_melds）
以及他的实际动作。这样就不用每次重跑 15 分钟的全量对拍。
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time

AI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, AI)
sys.path.insert(0, os.path.join(AI, "tools"))

from hzbot.engine.tiles import BAI, ids2codes, parse, sort_codes   # noqa: E402
from hzbot.engine.eval_hand import win_any_draw                    # noqa: E402
from hzbot.strategy.base import HuCtx                              # noqa: E402
from replay_compare import (IDX, _actual_act, _fmt_act, replay_round,  # noqa: E402
                            v3_decide)

CACHE = os.path.join(AI, "logs", "_replay_cache")
def _fixture_path(name: str) -> str:
    """靶子文件按选手命名 —— `_hu_fixture_<选手>.json`。

    ⚠️ 旧的 `_xuanwu_hu_fixture.json` 仍会被默认名（玄武-2346）优先复用，
    避免作废已建好的靶子（见 `_ensure_fixture`）。
    """
    safe = "".join(c for c in name if c.isalnum() or c in "-_")
    return os.path.join(AI, "logs", "_replay_cache", f"_hu_fixture_{safe}.json")


LEGACY_FIXTURE = os.path.join(AI, "logs", "_replay_cache", "_xuanwu_hu_fixture.json")
FIXTURE = LEGACY_FIXTURE
NAME = "玄武-2346"
ROOMS_FILE = "/tmp/rooms.txt"


def rooms():
    if os.path.exists(ROOMS_FILE):
        return [r for r in open(ROOMS_FILE).read().strip().split(",") if r]
    return [f[:-len(".games.json")] for f in os.listdir(CACHE)
            if f.endswith(".games.json")]


def build(budget=1200.0):
    t0, out = time.time(), []
    for room in rooms():
        if time.time() - t0 > budget:
            break
        for fn in sorted(os.listdir(CACHE)):
            if not fn.startswith(room + "_") or not fn.endswith(".json"):
                continue
            try:
                d = json.load(open(os.path.join(CACHE, fn)))
            except Exception:                                  # noqa: BLE001
                continue
            if not isinstance(d, dict) or not d.get("blocks"):
                continue
            names = [s.get("name") or s.get("user_id") for s in (d.get("seats") or [])]
            if NAME not in names:
                continue
            seat = names.index(NAME)
            byround = collections.defaultdict(list)
            for b in d["blocks"]:
                byround[b.get("round_no")].append(b)
            rmeta = {r.get("round_no"): r for r in (d.get("rounds") or [])}
            for rn, blocks in sorted(byround.items(), key=lambda kv: (kv[0] is None, kv[0])):
                if len(blocks[0].get("start_hands") or []) < 4:
                    continue
                try:
                    recs = replay_round(blocks, {**rmeta.get(rn, {}), "round_no": rn},
                                        seat, d.get("room_id", room), d.get("game_id", fn))
                except Exception:                              # noqa: BLE001
                    continue
                for rec in recs:
                    if rec.get("kind") != "draw" or rec.get("bad"):
                        continue
                    if not (rec.get("win") or rec.get("gangs")):
                        continue          # 只留『判胡点』与『有杠候选』的决策点
                    hand = parse(list(rec["hand"]))
                    drawn = rec.get("drawn")
                    before = list(hand)
                    if drawn and drawn in before:
                        before.remove(drawn)
                    pub = [0] * 34
                    for o in rec["others"]:
                        for md in o["melds"]:
                            for t in (md.get("tiles") or []):
                                pub[IDX[t]] += 1
                        for t in o["pond"]:
                            pub[IDX[t]] += 1
                    rec = dict(rec)
                    rec["snap"] = None          # 大，且 v3_decide 不用
                    rec["dealer"] = rmeta.get(rn, {}).get("dealer", -1)
                    rec["name"] = NAME
                    out.append(rec)             # 整条 rec 存下来 → eval 与全量对拍**逐字同构**
    json.dump(out, open(FIXTURE, "w"), ensure_ascii=False)
    print(f"靶子 {len(out)} 手 → {FIXTURE}（{time.time()-t0:.0f}s）")


def _norm(a):
    """动作归一：胡 / 弃胡(=pass) / 杠 / 其他。**弃张不计**。"""
    x = a if isinstance(a, str) else (a or {}).get("action")
    if x == "胡":
        return "胡"
    if x in ("pass", "弃胡"):
        return "弃胡"
    if x == "gang":
        return "杠"
    return x


def eval_all(policies, kinds=("hu", "gang")):
    allrecs = json.load(open(FIXTURE))
    for kind in kinds:
        recs = ([r for r in allrecs if r.get("win")] if kind == "hu"
                else [r for r in allrecs if r.get("gangs") and not r.get("win")])
        print(f"\n########## {kind}：靶子 {len(recs)} 手 ##########")
        _one(policies, recs)


def _one(policies, recs):
    for tag, p in policies:
        bad = []
        for rec in recs:
            try:
                a, pick = v3_decide(rec, p)
            except Exception as e:                              # noqa: BLE001
                bad.append((rec, f"异常:{e}", None)); continue
            try:
                bl, al = _fmt_act(a, rec), _fmt_act(_actual_act(rec), rec)
            except Exception as e:                              # noqa: BLE001
                bad.append((rec, f"格式异常:{e}", None)); continue
            if _norm(a) == _norm(_actual_act(rec)):   # **只看动作**（用户 2026-10-02：
                continue                               #  弃张差异不计）
            bad.append((rec, a, pick))
        print(f"[{tag}] 分歧 {len(bad)}/{len(recs)}")
        for rec, a, pick in bad[:8]:
            h = "".join(sort_codes(list(rec["hand"])))
            aa = _actual_act(rec)
            print(f"   活墙{rec['wall']-20:<4} {'庄' if rec.get('_dealer')==rec['seat'] else '闲'} "
                  f"{h:<24} 玄武[{_fmt_act(aa, rec) if not isinstance(aa,str) else aa}"
                  f" {rec.get('actual_discard') or ''}] "
                  f"我们[{_fmt_act(a, rec) if not isinstance(a,str) else a} {pick or ''}]")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--eval", action="store_true")
    ap.add_argument("--name", default=NAME, help="目标选手名（默认 玄武-2346）")
    a = ap.parse_args()
    NAME = a.name
    FIXTURE = _fixture_path(NAME)
    if not os.path.exists(FIXTURE) and os.path.exists(LEGACY_FIXTURE) \
            and NAME == "玄武-2346":
        FIXTURE = LEGACY_FIXTURE          # 旧靶子直接复用，不作废
    globals()["NAME"] = NAME
    globals()["FIXTURE"] = FIXTURE
    if a.build or not os.path.exists(FIXTURE):
        build()
    if a.eval or not a.build:
        from hzbot.strategy.smart import SmartV6Policy, SmartV8Policy
        eval_all([("v6", SmartV6Policy()), ("v8", SmartV8Policy())])
