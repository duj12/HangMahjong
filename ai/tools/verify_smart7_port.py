#!/usr/bin/env python3
"""smart7 移植保真核对：把 `hzbot/strategy/smart7.py` 里**照搬**的两层，分别与
`mahjong-refs/Hangzhou-Mahjong` 的原版逐手/逐决策对拍。

用法（在 ai/ 下）：
    python tools/verify_smart7_port.py [--ref <参考仓根>]

两层各一次：
  1. 规则层：我的 `standard_missing/qidui_missing/missing/is_baotou/can_hu/useful_tiles`
     vs 他的 `hzmj/hu.py`。
  2. 策略层：我的 `_Rule` vs 他的 `hzmj/bots.py::RuleBot` —— 同一状态、同一动作表，
     比 出牌/碰吃杠 的返回动作（覆盖 `_on_turn` 与 `_respond` 两条路）。

只在"核对移植"时用；smart7 本身**不依赖**参考仓（那个仓删了也能跑 bench）。
"""
from __future__ import annotations

import argparse
import collections
import pathlib
import random
import sys

def _find_up(start: pathlib.Path, name: str) -> pathlib.Path | None:
    """从 start 逐级向上找名字为 name 的目录（避开硬编码层级）。"""
    for d in [start, *start.parents]:
        cand = d / name
        if cand.is_dir():
            return cand
    return None


_REPO_AI = pathlib.Path(__file__).resolve().parents[1]      # .../HangMahjong/ai
sys.path.insert(0, str(_REPO_AI))                           # 让 `import hzbot` 生效
DEFAULT_REF = _find_up(_REPO_AI.parent, "mahjong-refs")
DEFAULT_REF = (DEFAULT_REF / "Hangzhou-Mahjong") if DEFAULT_REF else _REPO_AI / "_missing_ref_"


def check_rules(his, mine, n_hands: int = 30000) -> dict:
    random.seed(20260930)
    bad = collections.Counter()
    n = 0
    for _ in range(n_hands):
        mc = random.choice((0, 0, 0, 1, 2))
        size = (14 if random.random() < 0.5 else 13) - 3 * mc
        counts = [0] * 34
        jok = random.choice((0, 0, 1, 2, 3, 4))
        for _ in range(max(0, size - jok)):
            t = random.randrange(34)
            if counts[t] < 4:
                counts[t] += 1
        counts[33] = min(4, jok + counts[33])
        if sum(counts) != size:
            continue
        n += 1
        for name, a, b in (
            ("standard", his.standard_missing(counts, mc), mine.standard_missing(counts, mc)),
            ("qidui", his.qidui_missing(counts, mc), mine.qidui_missing(counts, mc)),
            ("missing", his.missing(counts, mc), mine.missing(counts, mc)),
            ("is_baotou", his.is_baotou(counts, mc), mine.is_baotou(counts, mc)),
            ("can_hu", his.can_hu(counts, mc, False, False), mine.can_hu(counts, mc, False, False)),
            ("useful", his.useful_tiles(counts, mc), mine.useful_tiles(counts, mc)),
        ):
            if a != b:
                bad[name] += 1
    return {"hands": n, "mismatch": dict(bad)}


def check_strategy(adapter_mod, his_bots, mine, n_trials: int = 20000) -> dict:
    GameView, MeldView, legal_actions = (adapter_mod.GameView, adapter_mod.MeldView,
                                         adapter_mod.legal_actions)
    random.seed(4242)
    diff = collections.Counter()
    n = collections.Counter()

    def mk_melds(mc):
        out = []
        for _ in range(mc):
            if random.random() < 0.5:
                t = random.randrange(33)
                out.append(("peng", t, [t] * 3))
            else:
                base = random.choice((0, 9, 18)) + random.randrange(0, 7)
                out.append(("chi", base, [base, base + 1, base + 2]))
        return out

    def state(hand, melds, discards, **kw):
        v = GameView()
        v.seat = 0; v.phase = kw["phase"]; v.turn = 0; v.dealer = 0
        v.drawable = kw["drawable"]; v.catch_play = kw["catch"]
        v.responding_seats = [0]; v.last_discard = kw["last"]
        p = v.players[0]
        for t in hand:
            p.counts[t] += 1
        p.baotou = kw["baotou"]; p.chain_count = kw["chain"]; p.piao = kw["piao"]
        p.melds = [MeldView(kind=k, tile=tl, tiles=ts) for k, tl, ts in melds]
        p.discards = list(discards)
        p.chi_count = sum(1 for k, _, _ in melds if k == "chi")
        v.drawn_tile = kw["drawn"]
        g = mine._G([mine._P()], drawable=kw["drawable"], catch_play=kw["catch"],
                    last_discard=kw["last"])
        q = g.players[0]
        for t in hand:
            q.counts[t] += 1
        q.baotou = kw["baotou"]; q.chain_count = kw["chain"]; q.piao = kw["piao"]
        q.melds = [mine._Meld(k, tl, ts) for k, tl, ts in melds]
        q.discards = list(discards)
        q.chi_count = p.chi_count
        g.phase = kw["phase"]
        return v, g

    his_bot, my_bot = his_bots.RuleBot(), mine._Rule()
    for _ in range(n_trials):
        mode = random.random()
        mc = random.choice((0, 0, 0, 1, 1, 2))
        size = (14 if mode < 0.55 else 13) - 3 * mc
        hand = [random.randrange(34) for _ in range(size)]
        if random.random() < 0.1:
            hand = []
        melds = mk_melds(mc)
        discards = [random.randrange(34) for _ in range(random.randrange(0, 8))]
        kw = dict(
            drawable=random.choice((0, 1, 2, 30, 60)), catch=random.random() < 0.2,
            last=random.randrange(34) if mode >= 0.55 else None,
            baotou=random.random() < 0.3, chain=random.randrange(0, 6),
            piao=random.randrange(0, 4),
            phase="draw" if mode < 0.55 else random.choice(("response_peng", "response_chi")),
        )
        kw["drawn"] = (hand[-1] if hand else None) if kw["phase"] == "draw" else None
        v, g = state(hand, melds, discards, **kw)
        acts = legal_actions(v, 0)
        if not acts:
            continue
        n[kw["phase"]] += 1
        if his_bot(v, 0, list(acts)) != my_bot(g, 0, list(acts)):
            diff[kw["phase"]] += 1
    return {"decisions": dict(n), "mismatch": dict(diff)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="smart7 移植保真核对（规则层 + 策略层逐位对拍）")
    ap.add_argument("--ref", type=pathlib.Path, default=DEFAULT_REF,
                    help=f"参考仓根（缺省 {DEFAULT_REF}）")
    args = ap.parse_args(argv)
    sys.path.insert(0, str(args.ref))
    from hzmj import adapter as his_adapter
    from hzmj import bots as his_bots
    from hzmj import hu as his_hu
    from hzbot.strategy import smart7 as mine

    r1 = check_rules(his_hu, mine)
    print(f"规则层：{r1['hands']} 手 → 分歧 {r1['mismatch'] or '无'}")
    r2 = check_strategy(his_adapter, his_bots, mine)
    print(f"策略层：{sum(r2['decisions'].values())} 次决策 {r2['decisions']} "
          f"→ 分歧 {r2['mismatch'] or '无'}")
    ok = not r1["mismatch"] and not r2["mismatch"]
    print("结论:", "两层均逐位一致 ✅" if ok else "存在分歧 ❌")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
