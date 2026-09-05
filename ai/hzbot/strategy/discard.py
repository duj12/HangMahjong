"""出牌选择（MVP 启发式）。

目标：最快进入「4 组面子 + 富余财神」的爆头听 / 高价值听。
原则：永远不丢财神；优先丢孤张/字牌/边张；保留对子与顺子潜力；
若出某张后成听（含爆头），大幅加分（听牌集越广、剩余越多越好）。
决策须快（<100ms）：只算 unique 候选 + wait_tiles(13) 一次成听判断。
"""
from __future__ import annotations

import functools

from hzbot.engine.hu import is_baotou, wait_tiles
from hzbot.engine.tiles import BAI, counts, is_honor, neighbors, suit_of


@functools.lru_cache(maxsize=4096)
def _wait_bonus(key: tuple[int, ...]) -> tuple[int, list[int]]:
    """13 张（排序元组）的听牌质量：(是否听, waits)。"""
    waits = wait_tiles(list(key))
    if not waits:
        return (0, [])
    own = counts(list(key))
    # 加权：该张自己手里越少，越可能摸到
    bonus = sum(max(0, 4 - own[t]) for t in waits)
    return (bonus, waits)


def hand_after_discard(hand14: list[int], tile: int) -> tuple[int, ...]:
    out = hand14[:]
    out.remove(tile)
    return tuple(sorted(out))


def _structural_score(ids13) -> int:
    """快速手牌结构价值（保留取向）：孤张字牌最该先切，一九次之，中张/邻牌高。"""
    c = counts(ids13)
    score = 0
    for i, n in enumerate(c):
        if n == 0:
            continue
        if i == BAI:
            score += 600 * n          # 财神：金矿
        elif is_honor(i):
            score += 60 * n * n if n >= 2 else 3   # 字牌单张近废→先切
        else:
            s = suit_of(i)
            # 同花顺邻张（含隔一张）提供的成顺潜力
            pot = 0
            for d in (-2, -1, 1, 2):
                j = i + d
                if 0 <= j < 34 and suit_of(j) == s:
                    pot += c[j]
            # 孤张中张也留一点（后期还能靠它做搭子）；一九边张价值低
            base = 26 if i % 9 in (0, 8) else 40
            score += (40 * n * n if n >= 2 else base) + 14 * pot
    return score


def pick_discard(hand14: list[int]) -> int:
    """在手牌里挑要打出的那张（正常是含刚摸的 14 张）。保证不丢财神。"""
    if not hand14:
        raise ValueError("empty hand")
    cands = sorted(set(hand14))
    if len(cands) == 1:
        return cands[0]
    non_bai = [t for t in cands if t != BAI]
    if non_bai:
        cands = non_bai
    best = None
    best_score = -10**18
    own_c = counts(hand14)
    for t in cands:
        key13 = hand_after_discard(hand14, t)
        if len(key13) == 13 and is_baotou(list(key13)):
            return t  # 打这张=爆头听（摸任意即胡），最优
        waits = _wait_bonus(key13) if len(key13) == 13 else (0, [])
        if waits[0]:
            # 成听：听牌面广/余量多占优
            sc = 1_000_000 + waits[0] - 40 * own_c[t]
        else:
            sc = _structural_score(list(key13)) - 40 * own_c[t]
        if sc > best_score:
            best_score = sc
            best = t
    return best if best is not None else non_bai[0]
