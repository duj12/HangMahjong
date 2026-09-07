#!/usr/bin/env python3
"""离线打牌审计：扫策略在 sim 里每一手出牌有没有“明显打错”。

判据（每个 decide 返回的弃牌）：
  1. 弃的是财神白板（规则层永不该从 decide 出白）→ BUG_BAI。
  2. 弃后向听 比“本手可行最优弃法”更差（= 有效率上明显的打错 / 退向听类）→ MISPRINT。
     最优 = min over 合法真牌弃张 of shanten(弃后 13-3M)。
     （只标记“明显更差”，tie 内选型差异不算。）
用法（ai/ 下）：
  python -m tools.audit_misplay --target hz   --n 150
  python -m tools.audit_misplay --target smart3 --n 150
  python -m tools.audit_misplay --target smart  --n 150
"""
from __future__ import annotations

import argparse
import random
import sys

from hzbot.engine.eval_hand import shanten
from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.sim.game import play_round
from hzbot.strategy.claim import protected_tiles
from hzbot.strategy.hz import HzPolicy
from hzbot.strategy.smart import SmartPolicy, SmartV3Policy


class _Audit:
    """包一层 policy，decide 返回后对“这一手”审计。其它属性/方法透传。"""

    def __init__(self, inner, stats):
        self._inner = inner
        self._stats = stats

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def decide(self, board):
        act = self._inner.decide(board)
        try:
            self._check(board, act)
        except Exception:  # noqa: BLE001
            pass
        return act

    def _check(self, board, act):
        if not act or act.get("action") != "discard":
            return
        tile = act.get("tile")
        if not tile or tile not in (board.my_hand or []):
            return
        ids = parse(board.my_hand)
        melds = list(board.my_melds or [])
        hand_code = "".join(ids2codes(sorted(ids)))
        tile_id = parse([tile])[0]
        if tile_id == BAI:
            self._stats["bai"].append((hand_code, tile, len(melds)))
            return
        # 与 decide 同口径的候选集：排除 保护张(等补杠/暗杠) —— 真实决策也不会拆这些
        hold = protected_tiles(list(board.my_hand), melds) if getattr(
            self._inner, "hold_quad", False) else set()
        cands = [t for t in sorted(set(ids)) if t != BAI and t not in hold]
        if not cands:
            cands = [t for t in sorted(set(ids)) if t != BAI]
        # 枚举合法真牌弃张，找最小向听
        best = 99
        best_t = None
        for t in cands:
            after = list(ids)
            after.remove(t)
            if len(after) != 13 - 3 * len(melds):
                continue
            s = shanten(after, melds).best
            if s < best:
                best, best_t = s, t
        if best == 99:
            return
        after = list(ids)
        after.remove(tile_id)
        s_chosen = shanten(after, melds).best if len(after) == 13 - 3 * len(melds) else 99
        if s_chosen > best:
            self._stats["mis"].append(
                (hand_code, tile, f"向听{s_chosen}", f"最优({ids2codes([best_t])[0]},向听{best})",
                 len(melds)))


def _names(pol):
    return getattr(pol, "name", type(pol).__name__)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default="smart1", choices=["smart1", "smart2", "smart3",
                                                           "hz", "smart"])  # 旧名兼容
    ap.add_argument("--opp", default="hz", choices=["hz", "smart3"], help="对手策略（hz 快、smart3 强但慢）")
    ap.add_argument("--n", type=int, default=150)
    ap.add_argument("--show", type=int, default=8)
    args = ap.parse_args()
    stats = {"bai": [], "mis": []}

    _MAP = {"smart1": HzPolicy, "hz": HzPolicy,
            "smart2": SmartPolicy, "smart": SmartPolicy,
            "smart3": SmartV3Policy}
    inner = _MAP[args.target]()
    target = _Audit(inner, stats)
    # 对手默认用 hz（快）；--opp smart3 用较强对手
    opp_cls = HzPolicy if args.opp == "hz" else SmartV3Policy
    opps = [opp_cls() for _ in range(3)]
    for seed in range(args.n):
        random.seed(seed)
        rng = random.Random(seed)
        pols = [target, *_opps_rotated(opps, seed)]
        play_round(rng, pols, dealer=seed % 4)
    bai, mis = stats["bai"], stats["mis"]
    print(f"== {args.target} 审计 n={args.n} 局 ==")
    print(f"弃白板(BUG): {len(bai)}")
    for i, (hand, tile, m) in enumerate(bai[:args.show]):
        print(f"  手={hand} 弃={tile} 副露数={m}")
    print(f"明显打错/退向听: {len(mis)}")
    for i, (hand, tile, chosen, alt, m) in enumerate(mis[:args.show]):
        print(f"  手={hand} 弃={tile}({chosen}) 优于{alt} 副露数={m}")
    return 0


def _opps_rotated(opps, seed):
    return [opps[(k + seed) % 3] for k in range(3)]


if __name__ == "__main__":
    sys.exit(main())
