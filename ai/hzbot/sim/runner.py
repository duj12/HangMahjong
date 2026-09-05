"""多轮对局驱动器：按真服口径打一整场（默认 16 局、胡家上庄/流局连庄）。

用于"每场正分/胡率"与日后 duplicate（同 seed 各角色轮庄/换座）评测。
确定性：传入同一个 seed → 墙序与随机流可复现。
"""
from __future__ import annotations

import random

from hzbot.sim.game import play_round


def run_match(policies, rounds: int = 16, seed: int = 0, dealer0: int = 0):
    """打 rounds 局连庄赛，返回逐局结果 + 累计统计（按座位 0..3）。"""
    rng = random.Random(seed)
    dealer = dealer0
    results = []
    per_seat = {i: {"n": 0, "hu": 0, "seven": 0, "baotou": 0, "gang_win": 0,
                    "points": 0, "win_points": 0, "gang_hu": 0} for i in range(4)}
    for i in range(rounds):
        res = play_round(rng, policies, dealer=dealer, round_no=i)
        results.append(res)
        for seat in range(4):
            s = per_seat[seat]
            s["n"] += 1
            s["points"] += res.delta[seat]
            if res.winner == seat:
                s["hu"] += 1
                wd = res.winner_detail
                if wd:
                    s["seven"] += 1 if wd["seven"] else 0
                    s["baotou"] += 1 if wd["baotou"] else 0
                    s["gang_win"] += 1 if wd.get("gang_win") else 0
                    if wd["gangs"]:
                        s["gang_hu"] += 1
        dealer = res.next_dealer
    return {"results": results, "per_seat": per_seat}
