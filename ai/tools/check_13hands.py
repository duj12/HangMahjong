#!/usr/bin/env python3
"""对 2026-10-01 用户逐手指出的那批真服局面（房 a_0188fa30ef04），
把 **smart6 / smart8 的选择**与**玄武-2346 的实际选择**并排输出。

只读（走 logs/_replay_cache）。用法：python tools/check_13hands.py [--policy smart6 --policy smart8]
"""
from __future__ import annotations
import argparse, json, os, re, sys
AI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, AI); sys.path.insert(0, os.path.join(AI, "tools"))
import replay_compare as rc
from hzbot.strategy.smart import SmartV6Policy, SmartV8Policy
from hzbot.engine.tiles import parse, ids2codes
from hzbot.strategy.claim import ClaimCtx

POL = {"smart6": SmartV6Policy, "smart8": SmartV8Policy}

def tiles_of(spec):
    out = []
    for m in re.finditer(r"(\d+)([wbt])", spec): out += [d + m.group(2) for d in m.group(1)]
    out += [c for c in spec if c in "东南西北中发白"]
    return out

# (标签, 房文件, 局, 手牌, 副露specs, 事件, 玄武实际)
CASES = [
 ("b0第2局·弃", "a_0188fa30ef04_0", 2, "24778w89b1112444t", [], "draw", "2t"),
 ("b0第8局·弃", "a_0188fa30ef04_0", 8, "4567778w334b4455t", [], "draw", "8w"),
 ("b1第4局·弃", "a_0188fa30ef04_1", 4, "56899w24b556t白", ["chi:234t"], "draw", "8w"),
 ("b2第6局·吃", "a_0188fa30ef04_2", 2, "99w45668b11789t白", [], "claim:7b", "chi:6b8b→1t"),
 ("b2第6局·弃(a)", "a_0188fa30ef04_2", 6, "11338w1b33455t北北白", [], "draw", "4t"),
 ("b2第6局·弃(b)", "a_0188fa30ef04_2", 6, "113368w1b3355t北北白", [], "draw", "8w"),
 ("b2第3局·碰", "a_0188fa30ef04_2", 3, "6679w45799b78t白白", [], "claim:6b", "peng:4b5b→9b"),
 ("b3第3局·弃", "a_0188fa30ef04_3", 3, "5w334b789t白", ["chi:123w","peng:888b"], "draw", "5w"),
 ("b3第8局·弃", "a_0188fa30ef04_3", 8, "123335w123477b12t", [], "draw", "1b"),
 ("b5第4局·吃", "a_0188fa30ef04_5", 4, "56789w335b3478t白", [], "claim:9w", "过"),
 ("b5第8局·杠", "a_0188fa30ef04_5", 8, "1w234789b8t", ["peng:中中中","peng:888t"], "draw", "弃1w"),
 ("b7第2局·弃", "a_0188fa30ef04_7", 2, "2378w25577b2299t白", [], "draw", "2b"),
 ("b8第6局·吃", "a_0188fa30ef04_8", 6, "2245w56789t白", ["chi:123w"], "claim:6w", "chi:4w5w"),
 ("b9第1局·碰", "a_0188fa30ef04_9", 1, "7w556889b12t白", ["chi:123b"], "claim:5b", "peng:5b5b→9b"),
]

def run(polname, f, rn, hand, mspecs, ev):
    d = json.load(open(f"{AI}/logs/_replay_cache/{f}.json"))
    names = [s.get("name") for s in d["seats"]]
    if "玄武-2346" not in names: return None
    seat = names.index("玄武-2346"); rmeta = {r["round_no"]: r for r in d.get("rounds", [])}
    byr = {}
    for b in d.get("blocks", []): byr.setdefault(b.get("round_no"), []).append(b)
    T = sorted(parse(tiles_of(hand))); rec = None
    for r in rc.replay_round(byr.get(rn, []), {**rmeta.get(rn, {}), "round_no": rn}, seat, d.get("room_id",""), d.get("game_id","")):
        key = "hand" if ev == "draw" else "pre"
        if sorted(parse(list(r[key]))) != T: continue
        if ev == "draw" and r["kind"] != "draw": continue
        if ev != "draw":
            if r["kind"] != "claim" or r.get("tile") != ev.split(":")[1]: continue
        rec = r; break
    if rec is None: return None
    pub = [0] * 34
    for o in rec["others"]:
        for md in o["melds"]:
            for t in (md.get("tiles") or []): pub[rc.IDX[t]] += 1
        for t in o["pond"]: pub[rc.IDX[t]] += 1
    melds = [{"kind": s.split(":")[0], "tiles": tiles_of(s.split(":")[1])} for s in mspecs]
    if polname == "actual":                       # ← 玄武本人的实际动作
        a = rc._actual_act(rec)
        if rec["kind"] == "draw" or (isinstance(a, dict) and a.get("action") == "gang"):
            act = a.get("action") if isinstance(a, dict) else a
            return f"{act}:{rec['actual_discard']}"
        if a in ("胡", "弃胡"): return str(a)
        if isinstance(a, dict):
            cons = "/".join(a.get("consumes") or [])
            return f"{a['action']}:{cons}→弃{rec['actual_discard']}"
        return str(a)
    p = POL[polname]()
    if ev == "draw":
        p._forced_discard = None
        act, pick = rc.v3_decide(rec, p)
        return f"{act.get('action') if isinstance(act,dict) else act}:{pick}"
    tile = ev.split(":")[1]
    ctx = ClaimCtx(conc=tuple(rec["pre"]), melds=tuple([dict(m) for m in melds]), tile=parse([tile])[0],
                   visible=tuple(pub), wall_remaining=rec["wall"], tail=20, catch_play=rec.get("catch"),
                   up_player=(rec.get("discarder",-1)+1)%4==rec["seat"], chi_count=rec["chi_count"])
    a = p.decide_claim(ctx)
    if a is None: return "过"
    cons = "/".join(a.get("consumes") or [])
    return f"{a['action']}:{cons}→弃{p._forced_discard}"

if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--policy", action="append", default=[])
    args = ap.parse_args()
    pols = ["actual"] + (args.policy or ["smart6", "smart8"])
    print(f"{'局面':<16}{'玄武实际':<20}" + "".join(f"{p:<22}" for p in pols))
    print("-" * (36 + 22 * len(pols)))
    for lab, f, rn, hand, ms, ev, _ in CASES:
        got = {pn: (run(pn, f, rn, hand, ms, ev) or "?") for pn in pols}
        act = got.get("actual", "?")
        act_kind = act.split(":")[0]
        act_dis = act.split("→")[-1].replace("弃", "") if "→" in act else act.split(":")[-1]
        row = f"{lab:<16}{act:<22}"
        for pn in pols[1:]:
            g = got[pn]
            gk = g.split(":")[0]
            gd = g.split("→")[-1].replace("弃", "") if "→" in g else g.split(":")[-1]
            ok = "✓" if (gk == act_kind and gd == act_dis) else ("△" if gk == act_kind else "✗")
            row += f"{g:<22}{ok} "
        print(row)
