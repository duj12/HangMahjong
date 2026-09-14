"""七对判定与出牌（纯函数，供碰决策 + 出牌共用一套口径）。

承诺态（优先做七对，用户口径）：
  - 5 对
  - 4 对 + 财神
  - 4 对、无成型面子(自然顺/刻)、无白板
  - 直线七对 = 3 对 + 财神，且余牌无好型（无成型面子/两面搭子）
对子数以“对子单位”计：同牌 2 张=1 对、4 张=2 对（豪华），3 张=1 对+1 孤张。

v5（2026-09-14，见 docs/STRATEGY §9.1/§9.2）在此之上加两个**独立**口径，
不改上面任何旧函数：
  - ``seven_lock``：七对保护闸门，**只有**「5 对」与「4 对+1 白」两态（不含旧的
    两条扩展规则），且**取消**「有自然刻子且无白可碰」例外——刻子是豪华七对的本钱；
  - ``pick_discard_seven_v5``：七对路线的弃牌（**存量优先** + 保留刻子等豪七）。
"""
from __future__ import annotations

import os
import random
from collections import Counter

from hzbot.engine.blocks import cut_priority
from hzbot.engine.eval_hand import shanten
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


# ---- v5 §1/§2：七对保护 + 存量优先弃牌（2026-09-14）----

def seven_lock(ids, has_meld: bool = False) -> bool:
    """v5 §1 七对保护：门清 且处于「5 对」或「4 对 + 财神」态 → 不副露、不拆刻子。

    与 ``seven_committed`` 的差别 = **取消**两条扩展规则
    （「4 对 + 无成型面子 + 无白」「3 对 + 白 + 无好型」），也**不再**有
    「有自然刻子且无白可以碰」的例外——刻子恰恰是豪华七对（龙七对）的本钱，
    要留着等豪七甚至豪七爆头，而不是碰掉当面子（用户 2026-09-14 口径）。

    对子数按 ``pair_units`` 计（4 张同牌 = 2 对），故刻子(3 张)贡献 1 对。
    """
    if has_meld:
        return False
    pu = pair_units(ids)
    return pu >= 5 or (pu >= 4 and _c(ids).get(BAI, 0) >= 1)


def _seven_wait_stock(ids13, pub) -> int:
    """13 张七对听牌手的「听张总存量」。

    无白手（有白的组合会走到真实听张判定，不该用这个近似）：七对的听口就是**计数为奇数**
    的那些种（凑成对即胡），存量 = ``4 − 可见 − 自持``。0-shanten 时通常只有 1 种听口；
    「5 对 + 1 刻子」这种形态听的就是**该刻子第 4 张**（``c[t]==3`` 是奇数）。
    """
    c = _c(ids13)
    return sum(max(0, 4 - pub[t] - c[t])
               for t in range(34) if t != BAI and c[t] % 2 == 1)


def _dead_trip_exception(ids14, pub):
    """v5 §2 刻子例外：返回「该切出的刻子 id」，无此例外则 None。

    场景（14-3M 手）：`5 对 + 1 刻子 + 1 孤张` 的七对听牌，**唯一**听「该刻子第 4 张」。
    这张一旦被人打出（``own==3 且 pub>=1`` → 绝张）就是**死听** —— 再捏着刻子等豪七是白等。
    此时切出刻子一张 → 手变 `6 对 + 1 孤张` → 改单骑听那张孤张（存量更广）。

    默认（第 4 张还活）**保留刻子**，等豪七 / 豪七爆头。

    ⚠️ 依赖：``pub`` 是「已亮出」34 计数且**含本轮别人打出的那张**
    （sim 在 `_discard` 里 +1 后才建 ctx、net 直接传 `_pub`），故 ``own==3 且 pub>=1``
    等价于绝张。若哪天改了 `_pub` 的更新时机，这个例外会**静默失效**。
    """
    if len(ids14) != 14:
        return None
    c = _c(ids14)
    if c.get(BAI, 0) > 0:
        return None                      # 有白 → 白能补对，不走这个交换
    trips = [t for t in range(34) if t != BAI and c[t] == 3 and pub[t] >= 1]
    if not trips:
        return None
    singles = [t for t in range(34) if t != BAI and c[t] == 1]
    if not singles:
        return None
    # 先确认「不拆刻子（按默认弃孤张）」这条路的听口**已全死**
    d0 = min(singles, key=lambda t: (4 - pub[t] - c[t], cut_priority(t)))
    a0 = list(ids14)
    a0.remove(d0)
    if shanten(a0, []).seven != 0 or _seven_wait_stock(a0, pub) > 0:
        return None                      # 还有活听（或已非七对听）→ 不动刻子
    # 再找「拆哪张刻子」能让听口活过来且最广
    best_t, best_stock = None, 0
    for t in trips:
        a = list(ids14)
        a.remove(t)
        if shanten(a, []).seven != 0:
            continue
        st = _seven_wait_stock(a, pub)
        if st > best_stock:
            best_t, best_stock = t, st
    return best_t


def pick_discard_seven_v5(ids, pub, rng=None):
    """v5 §2 七对路线弃牌：**存量优先**。

    候选 = 非白**单张**（``count==1``，绝不拆对子/刻子）。排序键
    ``(存量升序, 弃张优先级升序)``：先弃**存量最少**的（最难配成对的那张），
    存量相同再比 ``blocks.cut_priority`` —— 恰好就是用户口径的分档
    「5 → 4/6 → 3/7 → 2/8 → 1/9 → 字牌」（该函数值即「离中间 5 多远」，升序正是此序）。
    完全同级同存量 → 用 ``rng`` 随机切一张（``rng is None`` 取 id 最小者，保持确定性）。

    刻子默认保留，只有 `_dead_trip_exception` 那条例外会切刻子。

    返回 None = 无单张可切（退化形：全是对/刻/杠）→ **调用方必须回退 `_pick_discard_v3`**
    （强行按七对规则会拆对子自损向听）。
    """
    pub = list(pub) if pub is not None else [0] * 34
    exc = _dead_trip_exception(ids, pub)
    if exc is not None:
        return exc
    c = _c(ids)
    singles = [t for t in range(34) if t != BAI and c[t] == 1]
    if not singles:
        return None
    key = lambda t: (4 - pub[t] - c[t], cut_priority(t))
    best_key = min(key(t) for t in singles)
    tied = [t for t in singles if key(t) == best_key]
    if len(tied) == 1 or rng is None:
        return tied[0]
    return rng.choice(tied)
