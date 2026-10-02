"""牌编解码与基础运算。

牌码：1w-9w（万） / 1b-9b（筒） / 1t-9t（条） / 东南西北中发白。
白板（"白"）= 财神 = 百搭（id 33），可替代任意牌，但不能被吃碰杠胡。
内部用 0..33 整数编码，顺子只在万/筒/条三类内组成；字牌只能刻/将。
"""
from __future__ import annotations

# 34 种牌的标准序（与 FC_ALL_TILES / 官方对局口径一致）
CODES = (
    "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
    "1b", "2b", "3b", "4b", "5b", "6b", "7b", "8b", "9b",
    "1t", "2t", "3t", "4t", "5t", "6t", "7t", "8t", "9t",
    "东", "南", "西", "北", "中", "发", "白",
)
CODE2ID = {c: i for i, c in enumerate(CODES)}
ID2CODE = CODES
BAI = 33  # 财神（白板）

# 花色区间（含端值）。m/p/t 可组顺子；honors 只能刻/将；白单独是百搭。
M_RANGE = (0, 8)
P_RANGE = (9, 17)
T_RANGE = (18, 26)
HONOR_START = 27  # 东=27 .. 发=32；33=白
SUIT_RANGES = [M_RANGE, P_RANGE, T_RANGE]

ALL_IDS = list(range(34))


def code2id(code: str) -> int:
    return CODE2ID[code]


def ids2codes(ids) -> list[str]:
    return [ID2CODE[i] for i in ids]


_HONOR_CHARS = set("东南西北中发白")


def tokenize(s) -> list[str]:
    """把 '1w2w…白' 字符串切成牌码列表；传 list/tuple 原样返回。"""
    if isinstance(s, (list, tuple)):
        return list(s)
    toks = []
    i = 0
    while i < len(s):
        if s[i] in _HONOR_CHARS:
            toks.append(s[i])
            i += 1
        else:
            toks.append(s[i:i + 2])
            i += 2
    return toks


def parse(codes) -> list[int]:
    """牌码 -> id 列表（顺序保留）。字符串或 list 均可。"""
    return [CODE2ID[c] for c in tokenize(codes)]


def counts(ids) -> list[int]:
    c = [0] * 34
    for i in ids:
        c[i] += 1
    return c


def is_bai(i: int) -> bool:
    return i == BAI


def is_honor(i: int) -> bool:
    return HONOR_START <= i < BAI  # 东南西北中发（不含白）


# 34 种牌 → 花色（0/1/2），字牌与白 = None。**查表替代循环**：
# 这个函数在向听 DFS / 结构分析的最内层被调用（一次 `decide()` 上百万次），
# 循环版实测 0.098µs/call vs 查表 0.009µs/call（≈10×）。
SUIT_OF_34 = tuple(0 if i <= 8 else 1 if i <= 17 else 2 if i <= 26 else None
                   for i in range(34))


def suit_of(i: int) -> int | None:
    """返回 0/1/2（万/筒/条），字牌/白返回 None；越界返回 None。"""
    return SUIT_OF_34[i] if 0 <= i < 34 else None


def sort_ids(ids) -> list[int]:
    return sorted(ids)


def sort_codes(codes) -> list[str]:
    return ids2codes(sorted(parse(codes)))


def remaining_unseen(visible_ids, base=4) -> list[int]:
    """34 张牌各自尚不可见的张数（可见=打出+副露+自己手牌里能确定的？不含自手）。"""
    c = counts(visible_ids)
    return [base - c[i] for i in range(34)]


# 顺子邻牌：m/p/t 内 i±1/i±2（用于价值启发式）
def neighbors(i: int) -> list[int]:
    """返回可与 i 组成顺子的同位花色邻牌 id（i 只保留对/刻/邻接权重）。"""
    if suit_of(i) is None:
        return []
    lo, hi = SUIT_RANGES[suit_of(i)]
    n = []
    for d in (-2, -1, 1, 2):
        j = i + d
        if lo <= j <= hi:
            n.append(j)
    return n
