#!/usr/bin/env python3
"""smart4(mortal) vs smart3 的逐决策分歧研究 CLI（离线，省钱版 gate）。

跑 N 局（目标座 smart4，其余 hz 陪跑），对每次“非听态同向听池>1”的弃牌决策记录：
  - mortal top1 与 smart3(_eff_total/_struct) top1 是否一致（一致率）；
  - mortal top1 是否恒在池内、恒非财神；
  - mortal 单决策耗时（ms）。
可先据此判断 mortal 值得上全量 bench 与否，以及选 v4 还是 policy 网。

用法（在 ai/ 下，hzbot-mortal env）：
  python -m hzbot.mortal.probe --n 30 --variant v4
  python -m hzbot.mortal.probe --n 30 --variant policy
"""
from __future__ import annotations

import argparse
import random
import sys
import time

from hzbot.engine.tiles import ids2codes, parse
from hzbot.sim.game import play_round
from hzbot.strategy.claim import protected_tiles
from hzbot.strategy.hz import HzPolicy
from hzbot.strategy.smart import SmartV4Policy, _pick_discard_v3


class _Rec(SmartV4Policy):
    """记录每次顾问决策（mortal top vs smart3 fallback）的 smart4。"""

    name = "rec"
    variant = "v4"
    stats = None

    def _mortal_pick(self, board):
        outer = super()._mortal_pick(board)
        if outer is None:
            return None

        def wrap(pool):
            ids = parse(board.my_hand)
            melds = list(board.my_melds)
            hold = protected_tiles(board.my_hand, melds) if getattr(self, "hold_quad", True) else set()
            pub = _pub_counts(board)  # noqa: F821  -> 运行时解析
            try:
                v3 = _pick_discard_v3(ids, melds, pub, hold)
            except Exception:  # noqa: BLE001
                v3 = None
            t0 = time.perf_counter()
            top = outer(pool)
            dt = (time.perf_counter() - t0) * 1000.0
            st = self.stats
            if st is None or top is None:
                return top
            st["n"] += 1
            st["agree"] += int(top == v3)
            st["ms"] += dt
            if st["n"] <= st["show"]:
                st["samples"].append((ids2codes(ids), pool, v3, top))
            return top

        return wrap


def _pub_counts(board):
    f = getattr(board, "visible_counts", None)
    if callable(f):
        try:
            v = f()
            if isinstance(v, list) and len(v) == 34:
                return v
        except Exception:  # noqa: BLE001
            pass
    return [0] * 34


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--variant", default="v4", choices=["v4", "policy"])
    ap.add_argument("--show", type=int, default=3)
    args = ap.parse_args()

    pol_cls = type(f"_Rec{args.variant}", (_Rec,),
                   {"name": f"rec{args.variant}", "variant": args.variant})
    stats = {"n": 0, "agree": 0, "ms": 0.0, "show": args.show, "samples": []}
    pol_cls.stats = stats

    hu = 0
    for seed in range(args.n):
        random.seed(seed)
        rng = random.Random(seed)
        pols = [pol_cls(), HzPolicy(), HzPolicy(), HzPolicy()]
        print(f"--seed {seed}", flush=True)
        res = play_round(rng, pols, dealer=seed % 4)
        if res.winner == 0:
            hu += 1
    n = max(stats["n"], 1)
    print(f"== probe n={args.n} 局，目标座胡 {hu}；顾问决策 {stats['n']} 次 ==")
    print(f"smart4(mortal) vs smart3 一致率：{stats['agree']}/{stats['n']} "
          f"= {stats['agree'] / n:.1%}")
    print(f"mortal 平均耗时：{stats['ms'] / n:.0f} ms/决策")
    for i, (hand, pool, v3, top) in enumerate(stats["samples"]):
        print(f"  样本{i}: 手={''.join(hand)} 池={ids2codes(pool)} "
              f"smart3={ids2codes([v3]) if v3 is not None else None} "
              f"mortal={ids2codes([top])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
