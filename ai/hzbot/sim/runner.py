"""多轮对局驱动器：按真服口径打一整场（连庄串联）。

连庄口径由 ``dealer_rule`` 决定（见 ``game.next_dealer_seat``）：
- ``"winner"``（默认）：胡家上庄 + 流局连庄。
- ``"classic"``：庄家胡连庄 / 闲家胡庄家下家上庄 / 流局连庄。

**连庄不额外翻倍**：赔付仍由 ``scoring.score_round`` 按固定 ×8/×1 计算，连庄只改变
下一局谁坐庄（谁长期享受/承担庄位 ×8）。统计里 ``dealer_*`` 字段即"坐庄收益"，
``streak_*`` 字段即"连庄发生次数"。

确定性：传入同一个 seed → 墙序与随机流可复现。
"""
from __future__ import annotations

import random

from hzbot.sim.game import next_dealer_seat, play_round


def _empty_seat_stats() -> dict:
    return {
        "matches": 0, "n": 0, "hu": 0, "seven": 0, "baotou": 0,
        "gang_win": 0, "gang_hu": 0, "points": 0, "win_points": 0,
        # 庄位相关
        "dealer_rounds": 0,   # 坐庄局数
        "dealer_hu": 0,       # 坐庄且自摸胡的局数
        "dealer_points": 0,   # 坐庄时累计净得点
        "streak_keep": 0,     # 连庄次数（本座坐庄期间庄位未转移的次数 = 连续坐庄局数−1）
        "streak_max": 0,      # 最长连庄局数（最长的一段连续坐庄）
    }


def run_match(policies, rounds: int = 8, seed: int = 0, dealer0: int = 0,
              dealer_rule: str = "winner") -> dict:
    """打 ``rounds`` 局连庄赛，返回逐局结果 + 累计统计（按座位 0..3）。

    ``policies``：4 个 Policy，座位序固定整场不变（换座由上层 bench 的 seed 轮换负责）。
    """
    rng = random.Random(seed)
    dealer = dealer0
    results = []
    per_seat = {i: _empty_seat_stats() for i in range(4)}
    run = 1            # 当前庄家**连续坐庄局数**（刚接手即为 1）

    def _close_run(seat: int):
        """一段庄期结束：累计连庄次数（=局数−1）与最长连庄局数。"""
        s = per_seat[seat]
        s["streak_keep"] += max(run - 1, 0)
        s["streak_max"] = max(s["streak_max"], run)

    for i in range(rounds):
        res = play_round(rng, policies, dealer=dealer, round_no=i,
                         dealer_rule=dealer_rule)
        results.append(res)
        nxt = res.next_dealer            # play_round 已按同一 rule 算好

        for seat in range(4):
            s = per_seat[seat]
            s["n"] += 1
            s["points"] += res.delta[seat]
            if seat == dealer:
                s["dealer_rounds"] += 1
                s["dealer_points"] += res.delta[seat]
            if res.winner == seat:
                s["hu"] += 1
                s["win_points"] += res.delta[seat]
                if seat == dealer:
                    s["dealer_hu"] += 1
                wd = res.winner_detail
                if wd:
                    s["seven"] += 1 if wd["seven"] else 0
                    s["baotou"] += 1 if wd["baotou"] else 0
                    s["gang_win"] += 1 if wd.get("gang_win") else 0
                    if wd["gangs"]:
                        s["gang_hu"] += 1

        if nxt == dealer:
            # 末局的连庄不会落到任何一局上 → 不计入长度（否则每场多算 1）
            if i < rounds - 1:
                run += 1
        else:                            # 下庄：结算本段，新庄起算
            _close_run(dealer)
            run = 1
        dealer = nxt

    _close_run(dealer)
    for seat in range(4):
        per_seat[seat]["matches"] += 1
    return {"results": results, "per_seat": per_seat,
            "final_dealer": dealer, "dealer_rule": dealer_rule}


__all__ = ["run_match", "next_dealer_seat"]
