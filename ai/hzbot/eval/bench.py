"""离线评测（本地 duplicate lab 的 CLI）。

用法（在 ai/ 下）：
  python -m hzbot.eval.bench --n 2000 --seats hz hz baseline random
  python -m hzbot.eval.bench --n 2000 --seats hz hz hz hz --jobs 4

规则：
- 每局一个 seed（墙序 + RandomPolicy 随机流都确定性）；座位按 seed 轮换，消除庄/座偏。
- 只统计本局 delta（近似得点，P2 换 fan-calc 校准），不跨局累计。
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from multiprocessing import Pool

from hzbot.sim.game import play_round
from hzbot.strategy.base import BaselinePolicy, RandomPolicy
from hzbot.strategy.hz import HzPolicy
from hzbot.strategy.mc import MCPolicy
from hzbot.strategy.smart import (SmartPolicy, SmartPolicyControl, SmartV3Policy,
                                  SmartV3NoBaotouChase, SmartV4Policy,
                                  SmartV4PolicyNet)

REGISTRY = {
    # 统一命名：smart1(原 hz)/smart2(原 smart)/smart3/smart4(+mortal)；旧名 hz/smart 为别名
    "smart1": HzPolicy,
    "smart2": SmartPolicy,            # v2 弃牌（A/B 基线）+ P3b 副露/杠
    "smart3": SmartV3Policy,          # 迭代 v3：存量化进张弃牌 + P3b 副露/杠
    "smart3nb": SmartV3NoBaotouChase,  # smart3 关“有爆必爆”追爆头（消融对照）
    "hz": HzPolicy,                   # 旧名别名
    "smart": SmartPolicy,             # 旧名别名
    "smartctl": SmartPolicyControl,   # smart2 弃牌 + 旧口径 碰/明杠/杠（P3b A/B 对照）
    "smart4": SmartV4Policy,          # smart3 + v4 网作同向听池内弃牌顾问（离线/真服）
    "smart4p": SmartV4PolicyNet,      # smart3 + policy 小网顾问（离线对照）
    "mc": MCPolicy,                   # P4 触发态蒙特卡罗（已听/将听+墙浅），慢、仅供消融
    "baseline": BaselinePolicy,
    "random": RandomPolicy,
}


def _policy(name: str):
    if name not in REGISTRY:
        raise SystemExit(f"未知策略 {name}（可选 {list(REGISTRY)}）")
    return REGISTRY[name]


def _empty_stats() -> dict:
    return {"n": 0, "hu": 0, "baotou": 0, "seven": 0, "gang_win": 0,
            "delta_sum": 0.0, "delta_sq": 0.0}


def _run_seed(seed: int, names: list[str]) -> dict:
    """按 seed 打一局，返回 {name: stats}（4 家各出现一次）。"""
    random.seed(seed)          # 固定 RandomPolicy 等全局随机流
    rng = random.Random(seed)
    rotated = [names[(k + seed) % 4] for k in range(4)]
    pols = [_policy(x)() for x in rotated]
    res = play_round(rng, pols, dealer=seed % 4)
    stats = {nm: _empty_stats() for nm in set(names)}
    for seat, nm in enumerate(rotated):
        s = stats[nm]
        s["n"] += 1
        s["delta_sum"] += res.delta[seat]
        s["delta_sq"] += res.delta[seat] ** 2
        if res.winner == seat:
            s["hu"] += 1
            wd = res.winner_detail
            if wd:
                s["baotou"] += 1 if wd.get("baotou") else 0
                s["seven"] += 1 if wd.get("seven") else 0
                s["gang_win"] += 1 if wd.get("gang_win") else 0
    return stats


def _run_chunk(args):
    seeds, names = args
    acc = {nm: _empty_stats() for nm in set(names)}
    for seed in seeds:
        for nm, st in _run_seed(seed, names).items():
            a = acc[nm]
            for k in ("n", "hu", "baotou", "seven", "gang_win"):
                a[k] += st[k]
            a["delta_sum"] += st["delta_sum"]
            a["delta_sq"] += st["delta_sq"]
    return acc


def bench(names: list[str], n: int, jobs: int = 1) -> dict:
    seeds = list(range(n))
    if jobs <= 1:
        chunks = [(seeds, names)]
    else:
        step = (n + jobs - 1) // jobs
        chunks = [(seeds[i:i + step], names) for i in range(0, n, step)]
    if jobs <= 1:
        parts = [_run_chunk(c) for c in chunks]
    else:
        with Pool(jobs) as pool:
            parts = pool.map(_run_chunk, chunks)
    merged = {nm: _empty_stats() for nm in set(names)}
    for part in parts:
        for nm, st in part.items():
            a = merged[nm]
            for k in ("n", "hu", "baotou", "seven", "gang_win"):
                a[k] += st[k]
            a["delta_sum"] += st["delta_sum"]
            a["delta_sq"] += st["delta_sq"]
    return merged, n


def _report(merged: dict, names: list[str], games: int):
    order = list(dict.fromkeys(names))   # 去重并保序
    print(f"{'策略':<12}{'局数':>6}{'胡率':>8}{'爆头':>6}{'杠花':>6}{'七对':>6}"
          f"{'均分/局':>10}{'均分±95%CI':>18}")
    for nm in order:
        s = merged[nm]
        n = max(s["n"], 1)
        hu_r = s["hu"] / n
        mean = s["delta_sum"] / n
        var = s["delta_sq"] / n - mean * mean
        ci = 1.96 * (max(var, 0.0) ** 0.5) / (n ** 0.5)
        print(f"{nm:<12}{s['n']:>6}{hu_r:>8.1%}{s['baotou']:>6}{s['gang_win']:>6}"
              f"{s['seven']:>6}"
              f"{mean:>10.2f}{mean - ci:>9.2f} ~ {mean + ci:<8.2f}")
    hu = sum(s["hu"] for s in merged.values())
    print(f"总 {games} 局：自摸胡 {hu}，流局 {games - hu}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bench", description="离线 duplicate 评测")
    ap.add_argument("--n", type=int, default=500)
    ap.add_argument("--seats", nargs=4, required=True)
    ap.add_argument("--jobs", type=int, default=1)
    args = ap.parse_args(argv)
    t0 = time.time()
    merged, games = bench(list(args.seats), args.n, args.jobs)
    dt = time.time() - t0
    print(f"== bench n={args.n} games jobs={args.jobs} ({args.n / max(dt, 1e-9):.0f} 局/s) ==")
    _report(merged, list(args.seats), games)
    return 0


if __name__ == "__main__":
    sys.exit(main())
