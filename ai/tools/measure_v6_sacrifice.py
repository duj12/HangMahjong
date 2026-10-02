#!/usr/bin/env python3
"""量：当前 v6 在**真服牌谱**上，同向听桶内相对「最优」，最多损多少进张 / 听张。

只读。口径：
- 数据源 = `logs/_replay_cache/*.json`（真服赛后事件流缓存，免网）。
- 只取 `kind=="draw"`（摸牌后弃牌）且 张数自检过 且 非抓打圈 且 非判胡点 的决策。
- 「最优」= **同向听桶内**（v6 的 shanten 是硬约束，永不牺牲）该维度的最大值：
    非听牌 → `_eff_total(after)`（存量加权有效进张）
    听牌   → `_wait_quality(after)`（听口存量）
- 损 = max − 实际 v6 所选。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time
from collections import Counter, defaultdict

AI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, AI)
sys.path.insert(0, os.path.join(AI, "tools"))

from hzbot.engine.tiles import BAI, counts, parse                # noqa: E402
from hzbot.engine.eval_hand import shanten                      # noqa: E402
from hzbot.strategy.smart import (SmartV6Policy, _eff_total, _is_isolated,  # noqa: E402
                                  _pick_discard_v6, _v6_shape_key, _wait_quality)
from replay_compare import IDX, replay_round                    # noqa: E402

CACHE = os.path.join(AI, "logs", "_replay_cache")
V6 = SmartV6Policy()


def iter_recs(time_budget: float, decision_cap: int):
    n = 0
    t0 = time.time()
    seen = set()
    for p in sorted(glob.glob(os.path.join(CACHE, "*.json"))):
        base = os.path.basename(p)
        if base.endswith(".games.json") or base in seen:
            continue
        seen.add(base)
        if time.time() - t0 > time_budget or n >= decision_cap:
            return
        try:
            d = json.load(open(p))
        except Exception:
            continue
        if not isinstance(d, dict) or not d.get("blocks"):
            continue
        room = d.get("room_id") or base.rsplit("_", 1)[0]
        gid = d.get("game_id") or base[:-5]
        byround = defaultdict(list)
        for b in d["blocks"]:
            byround[b.get("round_no")].append(b)
        rmeta = {r.get("round_no"): r for r in (d.get("rounds") or [])}
        for rn, blocks in sorted(byround.items(), key=lambda kv: (kv[0] is None, kv[0])):
            if len(blocks[0].get("start_hands") or []) < 4:
                continue
            for seat in range(4):
                try:
                    recs = replay_round(blocks, {**rmeta.get(rn, {}), "round_no": rn},
                                        seat, room, gid)
                except Exception:
                    continue
                for rec in recs:
                    if rec.get("kind") != "draw" or rec.get("bad"):
                        continue
                    if rec.get("catch") or rec.get("win"):
                        continue                      # 抓打圈=无选择；判胡点走 decide_hu
                    n += 1
                    yield rec, n
                    if n >= decision_cap or time.time() - t0 > time_budget:
                        return


def pub_of(rec):
    pub = [0] * 34
    for o in rec["others"]:
        for md in o["melds"]:
            for t in (md.get("tiles") or []):
                pub[IDX[t]] += 1
        for t in o["pond"]:
            pub[IDX[t]] += 1
    return pub


def measure(rec):
    hand = parse(list(rec["hand"]))
    melds = rec["melds"]
    pub = pub_of(rec)
    m = len(melds)
    if len(hand) != 14 - 3 * m:
        return None
    cands = [t for t in sorted(set(hand)) if t != BAI]
    if not cands:
        return None
    best, keep = 1 << 30, []
    for t in cands:
        after = list(hand)
        after.remove(t)
        if len(after) != 13 - 3 * m:
            continue
        s = shanten(after, melds).best
        if s < best:
            best, keep = s, [(t, after)]
        elif s == best:
            keep.append((t, after))
    if not keep:
        return None
    chosen = _pick_discard_v6(list(hand), melds, pub, v6=V6)
    if chosen is None:
        return None
    tenpai = (best == 0)
    fn = _wait_quality if tenpai else _eff_total
    vals = {t: fn(after, melds, pub) for t, after in keep}
    vmax = max(vals.values())
    if chosen not in vals:
        return {"odd": True, "tenpai": tenpai, "shanten": best,
                "hand": rec["hand"], "chosen_not_in_bucket": True}
    # 归因：损掉的进张是被 rank_key 的**否决**吃掉的，还是被主键（对子/拆形/关联张）吃掉的
    cause = ""
    if vals[chosen] < vmax:
        best_ts = [t for t, v in vals.items() if v == vmax]
        if tenpai:
            from hzbot.strategy.ev import baotou_tier as _bt_fn
            bt = {t: _bt_fn(a, melds, pub) for t, a in keep}
            # 听牌键是 (-tier, 摸张, ...)：tier **越小越好**（0=已是爆头）
            top = max((-v[0], v[1]) for v in bt.values())
            tier_group = {t for t, v in bt.items() if (-v[0], v[1]) == top}
            cause = ("爆头tier排前" if not (set(best_ts) & tier_group)
                     else "听口罚项(破刻/拆对/拆关联)")
        else:
            enb = V6.ext_needs_blocks
            any_iso = any(_is_isolated(t, hand) for t in sorted(set(hand)) if t != BAI)

            def _rk(t, after):
                f, e, nf = _v6_shape_key(t, hand, after, True, enb, melds)
                return (f, e, nf if any_iso else 0)

            top_rank = max(_rk(t, a) for t, a in keep)
            group = {t for t, a in keep if _rk(t, a) == top_rank}
            cause = ("rank_key否决" if not (set(best_ts) & group)
                     else "主键(对子/拆形/关联张)")
    return {"odd": False, "tenpai": tenpai, "shanten": best,
            "loss": vmax - vals[chosen], "vmax": vmax, "vch": vals[chosen],
            "white": counts(hand)[BAI], "n_cand": len(keep), "cause": cause,
            "hand": "".join(rec["hand"]), "melds": [md.get("kind") for md in melds],
            "chosen": chosen, "best_t": [t for t, v in vals.items() if v == vmax]}


def pct(xs, q):
    if not xs:
        return 0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def summarize(rows, title):
    losses = [r["loss"] for r in rows]
    nz = [x for x in losses if x > 0]
    print(f"\n=== {title}：{len(rows)} 个决策点 ===")
    if not rows:
        return
    print(f"  损 > 0 的比例：{len(nz)}/{len(rows)} = {100.0*len(nz)/len(rows):.1f}%")
    print(f"  损（张）：mean {sum(losses)/len(losses):.2f} | p50 {pct(losses,.5)} | "
          f"p90 {pct(losses,.9)} | p95 {pct(losses,.95)} | p99 {pct(losses,.99)} | "
          f"**max {max(losses)}**")
    for k in (1, 2, 3, 4, 6, 9):
        c = sum(1 for x in losses if x >= k)
        print(f"    损 >= {k}: {c} ({100.0*c/len(rows):.2f}%)")
    top = sorted(rows, key=lambda r: -r["loss"])[:5]
    print("  最差 5 手：")
    for r in top:
        print(f"    损 {r['loss']:>3} | 向听{r['shanten']} 白{r['white']} 候选{r['n_cand']} "
              f"| {r['hand']} | 选 {r['chosen']} (最好 {'/'.join(map(str,r['best_t']))}) "
              f"| {r.get('cause','')}")
    cc = Counter(r.get("cause", "") for r in rows if r["loss"] > 0)
    print(f"  归因（有损的手）：{dict(cc)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=150.0)
    ap.add_argument("--cap", type=int, default=4000)
    a = ap.parse_args()

    rows, odd = [], 0
    t0 = time.time()
    for rec, n in iter_recs(a.seconds, a.cap):
        if n % 200 == 0:
            print(f"  … 已处理 {n} 个决策点（{time.time()-t0:.0f}s）", file=sys.stderr)
        try:
            r = measure(rec)
        except Exception as e:                                   # noqa: BLE001
            print(f"  跳过一手：{e}", file=sys.stderr)
            continue
        if r is None:
            continue
        if r.get("odd"):
            odd += 1
            continue
        rows.append(r)
    print(f"\n可用决策点 {len(rows)}（另有 {odd} 手『所选不在同向听桶内』，"
          f"耗时 {time.time()-t0:.0f}s）")
    nt = [r for r in rows if not r["tenpai"]]
    tp = [r for r in rows if r["tenpai"]]
    summarize(nt, "未听牌：进张损失（同向听桶内 vs 最大 _eff_total）")
    summarize(tp, "听牌：听张损失（同向听桶内 vs 最大 _wait_quality）")
    for w in (0, 1, 2, 3, 4):
        sub = [r for r in tp if r["white"] == w]
        if sub:
            nz = sum(1 for r in sub if r["loss"] > 0)
            print(f"  听牌·白={w}：{len(sub)} 手，有损 {nz} 手，"
                  f"max 损 {max(r['loss'] for r in sub)}")
    for s in sorted({r["shanten"] for r in nt}):
        sub = [r for r in nt if r["shanten"] == s]
        nz = sum(1 for r in sub if r["loss"] > 0)
        print(f"  未听·{s}向听：{len(sub)} 手，有损 {nz}，"
              f"max 损 {max(r['loss'] for r in sub)}")


if __name__ == "__main__":
    main()
