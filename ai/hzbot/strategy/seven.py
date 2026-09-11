"""七对判定与出牌（纯函数，供碰决策 + 出牌共用一套口径）。

承诺态（优先做七对，用户口径）：
  - 5 对
  - 4 对 + 财神
  - 4 对、无成型面子(自然顺/刻)、无白板
  - 直线七对 = 3 对 + 财神，且余牌无好型（无成型面子/两面搭子）
对子数以“对子单位”计：同牌 2 张=1 对、4 张=2 对（豪华），3 张=1 对+1 孤张。
"""
from __future__ import annotations

import os
from collections import Counter

from hzbot.engine.tiles import BAI, suit_of

SUITS = ((0, 8), (9, 17), (18, 26))


def seven_guard_on() -> bool:
    """护七对闸门开关（用户 2026-09-12：**默认关**）。

    关掉后副露**纯按牌效**：`value_claim`/`claim_reform` 只剩 `_accept_open` 的"退向听不收"
    兜底，而它比的是 `shanten().best = min(面子, 七对)` → **七对向听更优时仍被自然保住；
    相等时会副露**（明确接受的代价）。`HZ_SEVEN_GUARD=1` 可恢复旧的启发式闸门（代码保留）。
    """
    return os.environ.get("HZ_SEVEN_GUARD") == "1"


def _c(ids) -> Counter:
    return Counter(ids)


def pair_units(ids) -> int:
    c = _c(ids)
    return sum(v // 2 for k, v in c.items() if k != BAI)


def has_completed_meld(ids) -> bool:
    """手中是否已有自然成型面子（顺/刻；不含以白补的）。"""
    c = _c(ids)
    for k, v in c.items():
        if k != BAI and v >= 3:
            return True
    for lo, hi in SUITS:
        for i in range(lo, hi - 1):
            if c[i] and c[i + 1] and c[i + 2]:
                return True
    return False


def has_good_shape(ids) -> bool:
    """普通胡是否有好型：成型面子，或两面搭子(23~78)。"""
    if has_completed_meld(ids):
        return True
    c = _c(ids)
    for lo, hi in SUITS:
        for i in range(lo + 1, hi - 1):
            if c[i] and c[i + 1]:
                return True
    return False


def seven_committed(ids, has_meld: bool = False) -> bool:
    """是否处于“优先做七对”的承诺态（门清前提）。"""
    if has_meld:
        return False  # 已副露不可能七对
    c = _c(ids)
    white = c.get(BAI, 0)
    pu = pair_units(ids)
    if pu >= 5:
        return True
    if pu >= 4 and white >= 1:
        return True
    if pu >= 4 and white == 0 and not has_completed_meld(ids):
        return True
    if pu >= 3 and white >= 1 and not has_good_shape(ids):
        return True
    return False


def pick_discard_seven(ids) -> int:
    """承诺七对时的出牌：保对子、优先丢孤张（字牌>边张>其它），白不丢。

    规则优先级：
      1) 有 count==1 的单张 → 从中选最该丢的（字牌>边张>中张）；
      2) 没有单张 → 拆刻子(3 张→留对) 优于 拆四张；不拆对。
    """
    c = _c(ids)

    def single_rank(i: int) -> tuple:
        if 27 <= i <= 32:          # 字牌单张最该丢
            return (0, i)
        if suit_of(i) is not None and i % 9 in (0, 8):  # 边张(1/9)
            return (1, i)
        return (2, i)

    singles = [i for i, v in c.items() if i != BAI and v == 1]
    if singles:
        return min(singles, key=single_rank)
    trips = [i for i, v in c.items() if i != BAI and v == 3]
    if trips:
        return trips[0]            # 拆刻留对
    quads = [i for i, v in c.items() if i != BAI and v >= 4]
    if quads:
        return quads[0]
    pairs = [i for i, v in c.items() if i != BAI and v == 2]
    if pairs:
        return pairs[0]            # 理论不会走到（会先判胡）
    return ids[0] if ids else BAI
