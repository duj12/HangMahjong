"""胡牌/爆头/听牌判定（口径与对局、官方 fan-calc 一致）。

白板（id 33）= 财神 = 百搭：可当作任意牌补成顺/刻/将，但不能以"白板"本身
组成副露。普通胡 = 4 组面子 + 1 对将（面子=顺/刻/杠）；七对仅限无副露。
"""
from __future__ import annotations

import functools

from hzbot.engine.tiles import BAI, suit_of


def _finish(c: list[int], jokers: int, need_sets: int, need_pair: int,
            start: int = 0) -> bool:
    """非财神计数 c（不含白）+ jokers 张百搭 → 组成 need_sets 面子 + need_pair 将？

    锚点=最小非空牌，穷举其拆分（将/刻/顺，缺口用白补），用光全部 tiles 才算成立。

    ``start``：锚点扫描起点。**语义不变**——递归里下一轮锚点必然 ≥ 本轮锚点
    （本轮只动 i 及其右侧；i 左侧全是 0，顺子窗口对左侧位置也只是"用白补"、
    不会把牌加回去）。省掉每次从 0 扫 34 格。外部调用方用默认 0。
    """
    if jokers < 0 or need_sets < 0:
        return False
    i = -1
    for k in range(start, 34):
        if c[k] > 0:
            i = k
            break
    if i < 0:
        # 手牌已清空：剩余 jokers 恰好填完剩余结构（将 2 / 面子 3）
        rest = need_sets * 3 + (2 if need_pair else 0)
        return jokers == rest

    # 拆选项都在 c 拷贝上进行；用掉的财神记入 used。
    # （原版在这里每次调用都新建一个 `_try` 闭包 —— 7.9e6 次/次剖析，已展开为直接递归）
    # 1) 做将
    if need_pair:
        if c[i] >= 2:
            rem = c[:]; rem[i] -= 2
            if _finish(rem, jokers, need_sets, need_pair - 1, i):
                return True
        elif c[i] >= 1 and jokers >= 1:
            rem = c[:]; rem[i] -= 1
            if _finish(rem, jokers - 1, need_sets, need_pair - 1, i):
                return True
    # 2) 刻子
    if need_sets:
        take = c[i] if c[i] < 3 else 3      # 原 min(c[i], 3)：省一次内建调用
        used = 3 - take
        if jokers >= used:
            rem = c[:]; rem[i] -= take
            if _finish(rem, jokers - used, need_sets - 1, need_pair, i):
                return True
    # 3) 顺子（仅 万/筒/条，且须在同一花色块内——窗口不能跨到下一花色，
    #    否则会把 e.g. 9w 当 8w 的 i+2 去吞相邻花色的 1b，误拼出假顺子导致假阳性胡）。
    #    锚点 i 是当前最小真牌；真牌也可充当顺子的 高/中/低 张——当它是 中/高 张时，
    #    低位缺的牌由白补（例如真 8w9w + 白=7w 成 789w）。旧版只试"从 i 起顺"，漏掉
    #    "白补低位顺子" 的所有胡/听（假阴性）。逐窗口穷举 i 在窗口内的位置即可。
    if need_sets and suit_of(i) is not None:
        lo, hi = (i // 9) * 9, (i // 9) * 9 + 8
        # 窗口起点 s 取 [i-2 .. i]，保证窗口含锚点 i 且不越花色/越界
        for s in range(max(lo, i - 2), min(hi - 2, i) + 1):
            used = 0
            rem = c[:]
            for d in range(3):
                p = s + d
                if rem[p] > 0:
                    rem[p] -= 1
                else:
                    used += 1
            if used <= jokers and _finish(rem, jokers - used, need_sets - 1,
                                         need_pair, i):
                return True
    return False


@functools.lru_cache(maxsize=1 << 16)
def partition(tiles_key: tuple[int, ...], need_sets: int, need_pair: int) -> bool:
    """tiles_key=含白的全部 id 计数元组 → 能否分成 need_sets 面子 + need_pair 将。"""
    c = list(tiles_key)
    jokers = c[BAI]
    c[BAI] = 0
    return _finish(c, jokers, need_sets, need_pair)


def partition_ids(ids, need_sets: int, need_pair: bool = True) -> bool:
    return partition(tuple(counts_key(ids)), need_sets, 1 if need_pair else 0)


def counts_key(ids) -> list[int]:
    c = [0] * 34
    for i in ids:
        c[i] += 1
    return c


def is_chiitoi_ids(ids) -> bool:
    """七对子：7 对，无副露前提下由调用方保证。白作百搭补对。"""
    real = [i for i in ids if i != BAI]
    j = len(ids) - len(real)
    c = counts_key(real)
    if sum(c) + j != 14:
        return False
    odd = sum(1 for x in c if x % 2 == 1)
    if odd > j:
        return False
    if (j - odd) % 2 != 0:
        return False
    # 物理约束粗查：任何型总张数（实+补）≤4 大致由 real≤4 与 j 小保证；跳过
    return True


# ---- 对局视角：门清 或 副露 ----

def win_ids(ids, has_meld: bool = False) -> bool:
    """14 张（或含副露归并后的结构牌）能否胡。

    has_meld=True 时只允许普通胡（4 面子+将）；False 时额外允许七对。
    """
    if len(ids) != 14:
        return False
    if partition_ids(ids, 4, True):
        return True
    if not has_meld and is_chiitoi_ids(ids):
        return True
    return False


def win_from_state(conc: list[int], melds: list[dict], gang_extra_credit: bool = False) -> bool:
    """由快照构造 win 判定。

    conc = 手上暗牌（含自摸/杠后补摸的那张）；melds = 副露列表（含 kind: chi/peng/gang 及 tiles）。
    每副露 = 一组已成面子（**杠也只算 1 组**）；conce 恒为 14-3M，故杠不再补“虚拟白”——
    结构性口径（与 sim.game._can_win 一致），使“杠上花/补杠后补摸胡”能正常判出
    （旧默认 gang_extra_credit=True 会为每杠补 1 白导致长度不匹配 → 杠上花永远判不出，已修）。
    对局仅自摸可胡，胡牌判定用普通结构；七对只在无副露时允许。
    """
    m = len(melds)
    if m > 4:
        return False
    if m == 0:
        return win_ids(conc, has_meld=False)
    need_sets = 4 - m
    ids = list(conc)
    if gang_extra_credit:   # 仅旧口径显式要求时才补“杠宽容白”（默认不再补）
        for md in melds:
            if (md.get("kind") or "").startswith("gang"):
                ids.append(BAI)
    if len(ids) != need_sets * 3 + 2:
        return False
    return partition_ids(ids, need_sets, True)


# ---- 听牌 / 爆头 ----

def wait_tiles(ids13: list[int]) -> list[int]:
    """13 张听牌集：摸哪张能胡（返回 34 中的 id 列表）。"""
    if len(ids13) != 13:
        return []
    out = []
    base = counts_key(ids13)
    for t in range(34):
        c = base[:]
        c[t] += 1
        jokers = c[BAI]
        c[BAI] = 0
        if _finish(c, jokers, 4, 1):
            out.append(t)
        elif is_chiitoi_counts(c, jokers):
            out.append(t)
    return out


def is_chiitoi_counts(c_no_bai: list[int], jokers: int) -> bool:
    c = c_no_bai
    odd = sum(1 for x in c if x % 2 == 1)
    if sum(c) + jokers != 14:
        return False
    if odd > jokers:
        return False
    return (jokers - odd) % 2 == 0


def is_baotou(ids13: list[int]) -> bool:
    """爆头：13 张听牌态摸任意 1 张即胡。

    结构判定 = 摸遍 34 种都能成胡（**不看白板张数**）。

    门户 §1.2（2026-09-07 修订）：「正好 4 张白板**亦按此判定**——4 白听任意即胡时计爆头
    并与「4 个白板 ×2」叠加」。平台 fan-calc 神谕实测 `3顺 + 白白白白` → `baotou=1, fan=4`。
    早期版本照抄修订前旧文写了"4 白不视为爆头"的硬排除，与平台不符，已删。
    """
    if len(ids13) != 13:
        return False
    return len(wait_tiles(ids13)) == 34
