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

from hzbot.sim.game import DEALER_RULES, play_round
from hzbot.sim.runner import run_match
from hzbot.strategy.base import BaselinePolicy, RandomPolicy
from hzbot.strategy.hz import HzPolicy
from hzbot.strategy.mc import MCPolicy
from hzbot.strategy.smart import (SmartPolicy, SmartPolicyControl, SmartV3NoShape,
                                  SmartV3Policy, SmartV3NoBaotouChase, SmartV4Policy,
                                  SmartV4PolicyNet, SmartV5NoDrift, SmartV5NoK1,
                                  SmartV5NoSevenDiscard, SmartV5NoSevenLock,
                                  SmartV5NoTanki, SmartV5Policy,
                                  SmartV6No1, SmartV6No2, SmartV6No3, SmartV6No4,
                                  SmartV6No5, SmartV6No6, SmartV6No7, SmartV6No8,
                                  SmartV6No9, SmartV6Policy, SmartV8Policy)
from hzbot.strategy.smart7 import SmartV7Policy

REGISTRY = {
    # 统一命名：smart1(原 hz)/smart2(原 smart)/smart3/smart4(+mortal)；旧名 hz/smart 为别名
    "smart1": HzPolicy,
    "smart2": SmartPolicy,            # v2 弃牌（A/B 基线）+ P3b 副露/杠
    "smart3": SmartV3Policy,          # 迭代 v3：存量化进张弃牌 + P3b 副露/杠
    "smart3nb": SmartV3NoBaotouChase,  # smart3 关“有爆必爆”追爆头（消融对照）
    "smart3ns": SmartV3NoShape,        # smart3 关「搭子形状层」（消融对照，= HZ_SHAPE_KEY=0）
    "hz": HzPolicy,                   # 旧名别名
    "smart": SmartPolicy,             # 旧名别名
    "smartctl": SmartPolicyControl,   # smart2 弃牌 + 旧口径 碰/明杠/杠（P3b A/B 对照）
    "smart4": SmartV4Policy,          # smart3 + v4 网作同向听池内弃牌顾问（离线/真服）
    "smart4p": SmartV4PolicyNet,      # smart3 + policy 小网顾问（离线对照）
    "smart5": SmartV5Policy,          # v3 + 5 条 v5 策略（七对保护/存量弃牌/单骑转化/k1 分档/飘财副露）
    "smart5n7": SmartV5NoSevenLock,   # smart5 关 §1 七对保护（消融对照）
    "smart5d7": SmartV5NoSevenDiscard,  # smart5 关 §2 七对存量弃牌（消融对照）
    "smart5tk": SmartV5NoTanki,       # smart5 关 §3 听牌单骑转化（消融对照）
    "smart5k1": SmartV5NoK1,          # smart5 关 §4 k1 分档门（消融对照）
    "smart5df": SmartV5NoDrift,       # smart5 关 §5 爆头听飘财副露（消融对照）
    # smart6：v3 + 九条 Astra-0 复盘结论（每条一个开关，见 docs/STRATEGY §10）
    "smart6": SmartV6Policy,
    "smart6n1": SmartV6No1,           # 关 §1 非听牌同级副露（消融对照）
    "smart6n2": SmartV6No2,           # 关 §2 吃法比较（消融对照）
    "smart6n3": SmartV6No3,           # 关 §3 对子权重（消融对照）
    "smart6n4": SmartV6No4,           # 关 §4 早旬暗刻留手（消融对照）
    "smart6n5": SmartV6No5,           # 关 §5 刻子加价（消融对照）
    "smart6n6": SmartV6No6,           # 关 §6 碰门（消融对照）
    "smart6n7": SmartV6No7,           # 关 §7 七对/豪七（消融对照）
    "smart6n8": SmartV6No8,           # 关 §8 自持关联张（消融对照）
    "smart6n9": SmartV6No9,           # 关 §9 早旬弃胡（消融对照）
    # smart8：v6 的副露/杠/判胡 + 全新弃牌**主键链**（ΔE=HZ_V8_BAND）。见 docs/DISCARD_CHAIN.md
    "smart8": SmartV8Policy,
    "mc": MCPolicy,                   # P4 触发态蒙特卡罗（已听/将听+墙浅），慢、仅供消融
    # smart7：别人的杭麻 bot（mahjong-refs/Hangzhou-Mahjong）照搬进的移植臂 ——
    # **自带第二套规则口径**（缺口数/判胡/爆头/进张走他的 hzmj），只服务对拍，别处勿引用。
    "smart7": SmartV7Policy,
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


# ---- 连庄整场模式（多局串联，庄位跨局转移）----
# 与单局 bench 的区别：一场 = rounds 局连庄串联，庄位按 dealer_rule 在局间流转，
# 因此"庄家 ×8"的归属是**动态**的（连庄者长期吃 ×8）。每场的座位与起庄按 m 轮换
# 消除座/庄偏。**CI 按"场"聚合**（同场各局因连庄相关，按局算 CI 会低估方差）。


def _empty_match_stats() -> dict:
    return {"matches": 0, "n": 0, "hu": 0, "baotou": 0, "seven": 0, "gang_win": 0,
            "gang_hu": 0, "delta_sum": 0.0, "delta_sq": 0.0,
            "m_delta_sum": 0.0, "m_delta_sq": 0.0,        # 场级（算 CI 用）
            "dealer_rounds": 0, "dealer_hu": 0, "dealer_delta_sum": 0.0,
            "streak_keep": 0, "streak_max": 0,
            # 胡牌种类（只统计该策略胡的局）
            "lux1": 0, "lux2": 0, "lux3": 0,      # 豪华/双豪华/三豪华七对
            "drift_hu": 0, "drift_cnt": 0,        # 有飘的胡 / 飘动作总数
            "fan_sum": 0, "fan4": 0, "fan8": 0, "fan16": 0,   # 番之和 / ≥4 / ≥8 / ≥16
            "four_white_hu": 0}


def _run_match_seed(m: int, names: list[str], rounds: int, dealer_rule: str) -> dict:
    """按轮次 m 打一整场连庄赛，返回 {name: stats}（同名策略的多个座位已合并）。"""
    random.seed(m)                       # 固定 RandomPolicy 等全局随机流
    rng = random.Random(m)
    rotated = [names[(k + m) % 4] for k in range(4)]
    pols = [_policy(x)() for x in rotated]
    out = run_match(pols, rounds=rounds, seed=m, dealer0=m % 4, dealer_rule=dealer_rule)

    stats = {nm: _empty_match_stats() for nm in set(names)}
    for nm in stats:
        stats[nm]["matches"] += 1
    match_delta = {nm: 0 for nm in set(names)}   # 本场该策略各座位合计（同名多座先合并）
    for seat, ps in out["per_seat"].items():
        nm = rotated[seat]
        s = stats[nm]
        for k in ("n", "hu", "baotou", "seven", "gang_win", "gang_hu",
                  "dealer_rounds", "dealer_hu", "streak_keep"):
            s[k] += ps[k]
        s["streak_max"] = max(s["streak_max"], ps["streak_max"])
        s["dealer_delta_sum"] += ps["dealer_points"]
        s["delta_sum"] += ps["points"]
        s["delta_sq"] += sum(r.delta[seat] ** 2 for r in out["results"])
        match_delta[nm] += ps["points"]
    # 胡牌种类：按"胡家所在座位"归属到该座策略（只统计赢家）
    for res in out["results"]:
        if res.winner is None:
            continue
        s = stats[rotated[res.winner]]
        wd = res.winner_detail or {}
        q = int(wd.get("seven_quads", 0) or 0)
        if q == 1:
            s["lux1"] += 1
        elif q == 2:
            s["lux2"] += 1
        elif q >= 3:
            s["lux3"] += 1
        drift = int(wd.get("drift", 0) or 0)
        if drift > 0:
            s["drift_hu"] += 1
            s["drift_cnt"] += drift
        if wd.get("four_white"):
            s["four_white_hu"] += 1
        fan = int(wd.get("fan", 1) or 1)
        s["fan_sum"] += fan
        if fan >= 4:
            s["fan4"] += 1
        if fan >= 8:
            s["fan8"] += 1
        if fan >= 16:
            s["fan16"] += 1
    for nm, d in match_delta.items():            # 场级样本：一场一条 → CI 不低估方差
        stats[nm]["m_delta_sum"] += d
        stats[nm]["m_delta_sq"] += d * d
    return stats


def _run_match_chunk(args) -> dict:
    ms, names, rounds, dealer_rule = args
    acc = {nm: _empty_match_stats() for nm in set(names)}
    for m in ms:
        for nm, st in _run_match_seed(m, names, rounds, dealer_rule).items():
            a = acc[nm]
            for k in ("matches", "n", "hu", "baotou", "seven", "gang_win", "gang_hu",
                      "dealer_rounds", "dealer_hu", "streak_keep",
                      "lux1", "lux2", "lux3", "drift_hu", "drift_cnt",
                      "fan_sum", "fan4", "fan8", "fan16", "four_white_hu"):
                a[k] += st[k]
            a["streak_max"] = max(a["streak_max"], st["streak_max"])
            for k in ("delta_sum", "delta_sq", "m_delta_sum", "m_delta_sq",
                      "dealer_delta_sum"):
                a[k] += st[k]
    return acc


def bench_matches(names: list[str], n_matches: int, rounds: int = 8,
                  jobs: int = 1, dealer_rule: str = "winner") -> dict:
    """打 ``n_matches`` 场 × ``rounds`` 局连庄赛，返回合并统计。"""
    ms = list(range(n_matches))
    if jobs <= 1:
        parts = [_run_match_chunk((ms, names, rounds, dealer_rule))]
    else:
        step = (n_matches + jobs - 1) // jobs
        chunks = [(ms[i:i + step], names, rounds, dealer_rule)
                  for i in range(0, n_matches, step)]
        with Pool(jobs) as pool:
            parts = pool.map(_run_match_chunk, chunks)
    merged = {nm: _empty_match_stats() for nm in set(names)}
    for part in parts:
        for nm, st in part.items():
            a = merged[nm]
            for k in ("matches", "n", "hu", "baotou", "seven", "gang_win", "gang_hu",
                      "dealer_rounds", "dealer_hu", "streak_keep",
                      "lux1", "lux2", "lux3", "drift_hu", "drift_cnt",
                      "fan_sum", "fan4", "fan8", "fan16", "four_white_hu"):
                a[k] += st[k]
            a["streak_max"] = max(a["streak_max"], st["streak_max"])
            for k in ("delta_sum", "delta_sq", "m_delta_sum", "m_delta_sq",
                      "dealer_delta_sum"):
                a[k] += st[k]
    return merged, n_matches * rounds


def _report_match(merged: dict, names: list[str], n_matches: int, rounds: int,
                  dealer_rule: str):
    order = list(dict.fromkeys(names))
    print(f"== 连庄整场 bench：{n_matches} 场 × {rounds} 局，庄位规则={dealer_rule} ==")
    print(f"{'策略':<12}{'总分':>9}{'均分/场':>10}{'CI(场级95%)':>20}{'局数':>6}"
          f"{'胡率':>8}{'爆头':>6}{'坐庄局':>8}{'庄胡率':>8}{'连庄次':>8}{'庄均分/局':>10}")
    for nm in order:
        s = merged[nm]
        n = max(s["n"], 1)
        mt = max(s["matches"], 1)
        hu_r = s["hu"] / n
        total = s["m_delta_sum"]                    # 跨场总分（比赛口径）
        mmean = total / mt
        if mt > 1:
            mvar = s["m_delta_sq"] / mt - mmean * mmean
            ci = 1.96 * (max(mvar, 0.0) ** 0.5) / (mt ** 0.5)
        else:
            ci = 0.0
        dr = max(s["dealer_rounds"], 1)
        d_hu_r = s["dealer_hu"] / dr
        d_mean = s["dealer_delta_sum"] / dr
        print(f"{nm:<12}{total:>9.0f}{mmean:>10.2f}"
              f"{f'{mmean - ci:.2f} ~ {mmean + ci:.2f}':>20}"
              f"{s['n']:>6}{hu_r:>8.1%}{s['baotou']:>6}"
              f"{s['dealer_rounds']:>8}{d_hu_r:>8.1%}{s['streak_keep']:>8}{d_mean:>10.2f}")
    hu = sum(s["hu"] for s in merged.values())
    games = n_matches * rounds
    print(f"总 {games} 局：自摸胡 {hu}，流局 {games - hu}"
          f"（均分/场 CI 按 {n_matches} 场聚合，非按局）")

    # ---- 胡牌种类（只统计该策略自己胡的局；占该策略胡数比例）----
    print()
    print("== 胡牌种类（占该策略胡数）==")
    print(f"{'策略':<12}{'胡':>5}│{'七对':>7}{'豪华':>6}{'双豪':>6}{'三豪':>6}"
          f"│{'爆头':>7}{'杠花':>6}{'飘':>7}{'4白':>5}│{'均番':>6}{'≥4番':>7}{'≥8番':>7}{'≥16番':>7}")
    for nm in order:
        s = merged[nm]
        h = max(s["hu"], 1)

        def pc(key):                      # 占比
            return f"{s[key] / h:>6.1%}"

        def n3(key, width=6):
            return f"{s[key]:>{width}d}"

        print(f"{nm:<12}{s['hu']:>5}│"
              f"{pc('seven'):>7}{n3('lux1'):>6}{n3('lux2'):>6}{n3('lux3'):>6}│"
              f"{pc('baotou'):>7}{n3('gang_win', 6):>6}{pc('drift_hu'):>7}"
              f"{n3('four_white_hu', 5):>5}│"
              f"{s['fan_sum'] / h:>6.2f}{pc('fan4'):>7}{pc('fan8'):>7}{pc('fan16'):>7}")
    print("（'飘'= 胡时至少切过一次白的比例；'均番'= 平均番型倍率；"
          "豪华档 七对含 1/2/3 组四张）")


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
    ap.add_argument("--n", type=int, default=500,
                    help="--rounds 1 时=局数；连庄模式（--rounds>1）时=场数")
    ap.add_argument("--seats", nargs=4, required=True)
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--rounds", type=int, default=8,
                    help="每场局数（连庄串联）。默认 8=开连庄；--rounds 1 回到单局口径")
    ap.add_argument("--dealer-rule", choices=list(DEALER_RULES), default="winner",
                    help="连庄庄位轮转：winner=胡家上庄(默认) / classic=闲胡庄下家上庄")
    args = ap.parse_args(argv)
    t0 = time.time()
    names = list(args.seats)
    if args.rounds <= 1:
        merged, games = bench(names, args.n, args.jobs)
        dt = time.time() - t0
        print(f"== bench n={args.n} games jobs={args.jobs} "
              f"({args.n / max(dt, 1e-9):.0f} 局/s) ==")
        _report(merged, names, games)
    else:
        merged, games = bench_matches(names, args.n, args.rounds, args.jobs,
                                      args.dealer_rule)
        dt = time.time() - t0
        print(f"== 连庄 bench {args.n} 场×{args.rounds} 局 jobs={args.jobs} "
              f"({args.n / max(dt, 1e-9):.1f} 场/s, {games / max(dt, 1e-9):.0f} 局/s) ==")
        _report_match(merged, names, args.n, args.rounds, args.dealer_rule)
    return 0


if __name__ == "__main__":
    sys.exit(main())
