#!/usr/bin/env python3
"""mortal 接线 spike：加载两网 → 合成自视角 mjai 事件 → libriichi Bot obs → 池内弃牌。

门槛（接线成败的先行 gate）：
  (1) 完整合成 round replay 无异常；
  (2) 已知手 mortal top-1 落在我们给的候选池内、且 != 财神；
  (3) 牌轴映射正确（中/发/白/万 的池单选 probe 返回预期 mjai 串）。

用法（在 ai/ 下，hzbot-mortal 环境）：
  python -m tools.mortal_spike --model v4        # 只跑 v4
  python -m tools.mortal_spike --model both      # v4 + policy
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_AI = Path(__file__).resolve().parent.parent
if str(_AI) not in sys.path:
    sys.path.insert(0, str(_AI))

from hzbot.engine.tiles import ids2codes, parse  # noqa: E402
from hzbot.mortal import const as C  # noqa: E402
from hzbot.mortal import encode, model_paths, subst  # noqa: E402


def _engine_ok(variant: str):
    from hzbot.mortal.adviser import MortalAdviser  # 懒加载

    adv = MortalAdviser(variant=variant)
    adv._ensure()  # noqa: SLF001 触发加载
    return adv


def scenario(adv, variant: str, *, seat=0, dealer=0, initial_codes, drawn_code, pool,
             tag="", concrete=None):
    """合成“发牌后直摸一张即决策”的最小局，跑 rank，返回 meta。

    concrete 不传则先做财神具体化；传 concrete 则用它（如“白当普通字牌”的映射 probe）。
    """
    ids = parse(initial_codes)
    drawn = parse([drawn_code])[0]
    conc = ids + [drawn]                      # 14-3M（m=0）
    records = [("draw", seat, drawn)]
    if concrete is None:
        concrete, _ = subst.concretize_hand(conc, [], visible=[0] * 34)
    events = encode.build_mjai_events(seat=seat, dealer=dealer, round_no=0,
                                      initial_self=initial_codes, records=records,
                                      concrete_ids=concrete)
    top, meta = adv.rank(events, seat=seat, pool=pool)
    print(f"[{variant}] {tag} top1={ids2codes([top]) if top is not None else None} "
          f"reason={meta.get('reason')}")
    if meta.get("q") is not None:
        q = meta["q"]
        qs = sorted(range(34), key=lambda a: q[a], reverse=True)[:5]
        print(f"    obs/reason 候选池内 top1 轴={meta.get('axis')} 池={pool} "
              f"全轴top5(axis)={qs} q_top={meta.get('q_top'):.3f}")
    return top, meta


def probe_single(adv, variant: str, target_hz: int):
    """池单选 probe：手牌只有一张目标（摸入），池={目标}，验证 Bot 弃的牌映射正确。

    为了隔离“轴↔牌”映射，把目标当普通真牌喂（含 白 时不做替身、当字牌 P）。
    """
    t = C.hz_id_to_mjai(target_hz)
    filler = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
              "1b", "2b", "3b", "4b"]         # 13 张真牌（与目标不同型）
    top, _ = scenario(adv, variant, seat=0, dealer=0, initial_codes=filler,
                      drawn_code=ids2codes([target_hz])[0], pool=[target_hz],
                      tag=f"map-probe 目标={t}",
                      concrete=parse(filler) + [target_hz])
    return top


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="v4", choices=["v4", "policy", "both"])
    ap.add_argument("--n", type=int, default=1)
    args = ap.parse_args()
    print("model_paths:", model_paths())
    variants = ["v4", "policy"] if args.model == "both" else [args.model]

    # 固定无财神手（同一向听候选很多，验证池内含 + 非财神）
    hand = ["1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
            "1b", "2b", "3b", "4b"]
    drawn = "9b"
    pool = [parse([c])[0] for c in ["9b", "1b", "1w", "8w"]]  # 候选池样例

    for variant in variants:
        t0 = time.time()
        adv = _engine_ok(variant)
        print(f"== engine {variant} 装载耗时 {time.time() - t0:.2f}s ==")
        # 场景 A：无财神
        top, meta = scenario(adv, variant, seat=0, dealer=0, initial_codes=hand,
                             drawn_code=drawn, pool=pool, tag="场景A(无财神)")
        assert top is not None and top in pool and top != 33
        # 场景 B：含财神具体化
        hand_b = ["1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w",
                  "1b", "2b", "3b", "4b", "白"]
        top_b, _ = scenario(adv, variant, seat=0, dealer=0, initial_codes=hand_b,
                            drawn_code="9t", pool=[parse([c])[0] for c in ["9t", "4b", "1w"]],
                            tag="场景B(含财神->替身)")
        # 映射 probe：万/中/发/白
        for hz in [parse(["5w"])[0], 31, 32, 33]:
            got = probe_single(adv, variant, hz)
            exp = C.hz_id_to_mjai(hz)
            print(f"    probe {exp}: pool top->{ids2codes([got]) if got else None}")
    print("spike done")


if __name__ == "__main__":
    sys.exit(main())
