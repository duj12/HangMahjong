"""牌形枚举器：把一组同花色牌算成可比较的四个量（词典 §9~§11 的机械落地）。

词典 §12 明说「不需要真的使用这个数学公式，这是 Agent 的思考框架」，§15 又说
「不要机械按照优先级切牌」——所以本模块**只提供量，不做决策**；决策在 `strategy/smart.py`。

四个量（都以**该组牌本身**为范围，不牵扯全手）：

| 量 | 定义 | 词典依据 |
|---|---|---|
| `faces` | 这组牌最多能凑出几个面子 | §9 Step3 |
| `advance` | 摸到能**多凑一个面子**的牌；**并集去重** | §10「有效牌集合 = 所有结构有效牌的并集」 |
| `good` | `advance` 里摸完还剩**两面**的那部分（良形受入） | §12 `GoodShapeUkeire` |
| `improve` | 摸到**不**多凑面子、但能让**未来受入变多**的牌 | §11「改良：当前不一定降低向听数，但能增加未来受入」 |
| `overlap` | 各结构的有效牌**重复**了多少张（`Σ|各块待牌| − |并集|`） | §13 错误4：`13579` 不是 6 张有效牌 |

**与 `eval_hand.ukeire` 的分工**：`ukeire` 算的是**全手**降向听的进张（已对拍过，不动）；
本模块算的是**单个花色组**内部的结构量，补 `ukeire` 看不见的改良与重复。
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from hzbot.engine import blocks, shape_dict
from hzbot.engine.tiles import BAI, counts, ids2codes, suit_of

N_KINDS = 33


def _counts33(ids) -> tuple[int, ...]:
    c = [0] * N_KINDS
    for t in ids:
        if t != BAI:
            c[t] += 1
    return tuple(c)


@lru_cache(maxsize=1 << 14)
def _max_faces(state: tuple[int, ...]) -> int:
    """这组牌最多能凑出几个面子（刻子或顺子）—— 词典 §9 Step3。"""
    i = -1
    for k in range(N_KINDS):
        if state[k]:
            i = k
            break
    if i < 0:
        return 0
    s = list(state)
    lo = i % 9
    honor = i >= 27
    best = 0
    if s[i] >= 3:
        ns = s[:]; ns[i] -= 3
        best = max(best, 1 + _max_faces(tuple(ns)))
    if not honor and lo <= 6 and s[i + 1] and s[i + 2]:
        ns = s[:]; ns[i] -= 1; ns[i + 1] -= 1; ns[i + 2] -= 1
        best = max(best, 1 + _max_faces(tuple(ns)))
    ns = s[:]; ns[i] -= 1
    best = max(best, _max_faces(tuple(ns)))
    return best


def _all_draws(ids):
    """能再摸的牌（同花色 + 字牌一律不管；财神不参与本模块）。"""
    return [t for t in range(N_KINDS) if _counts33(ids)[t] < 4]


@lru_cache(maxsize=1 << 16)
def _advance_cached(state: tuple[int, ...]) -> tuple[int, ...]:
    """`_advance_of` 的缓存版（按 counts 缓存；一次决策里各候选手牌高度重叠）。"""
    ids = [t for t in range(N_KINDS) for _ in range(state[t])]
    return tuple(_advance_of(ids))


def _advance_of(ids) -> list[int]:
    """摸到能多凑一个面子的牌 —— 受入（并集，天然去重）。"""
    base = _max_faces(_counts33(ids))
    return [t for t in _all_draws(ids)
            if _max_faces(_counts33(list(ids) + [t])) > base]


def advance_tiles(ids) -> tuple[int, ...]:
    """受入（带缓存的外部入口）。"""
    return _advance_cached(_counts33(ids))


def is_lone_tile(t: int, conc_ids) -> bool:
    """``t`` 是否**真孤张**（用户口径 2026-09-13）。

    > 靠张数量，是在这个牌真正完全没有相邻手牌的时候才对比的。如果这张牌已经有和它相邻的
    > 其他搭子了，这张牌就记在那一搭里面、作为一组。

    判据：``t`` **不属于任何 ≥3 张的同花色成组形**（用 `shape_dict` 的「成组 ⟺ 已收录」查表）。
    反例：`889` 里的 `9` 属于「对子+相邻牌」这个成组形，**不是**孤张。

    ⚠️ **当前未接线**（2026-09-13）：`smart._primary_score` 曾用它来给组内牌豁免靠张惩罚，
    **净变差**（40 例靶误切 4 → 9）——因为靠张项还兼着"罚有靠张的牌 → 间接把字牌顶成最便宜的
    切张"这份职责。正确的接法是给组内牌换一个**按被拆形强弱定价的拆形代价**（本模块的
    单元价值思路），而非直接豁免。详见 `smart._primary_score` 的说明。
    """
    if t == BAI:
        return False
    if t >= 27:
        return _counts33(conc_ids)[t] == 1
    base = (t // 9) * 9
    digit = t % 9 + 1
    suit_digits = sorted(x % 9 + 1 for x in conc_ids if base <= x < base + 9)
    for lo in range(max(1, digit - 4), digit + 1):
        for hi in range(digit, min(9, lo + 4) + 1):
            win = tuple(d for d in suit_digits if lo <= d <= hi)
            if len(win) >= 3 and shape_dict.lookup(win) is not None:
                return False
    return True


def _has_ryanmen(ids) -> bool:
    """这组牌里是否存在两面搭子（良形判据）。"""
    return any(b.kind == blocks.RYANMEN for b in blocks.decompose(ids))


@dataclass(frozen=True)
class GroupAnalysis:
    tiles: tuple[int, ...]          # 该组的牌 id
    name: str | None                # 牌形名（查词典，散牌为 None）
    suit: str
    faces: int                      # 最多能凑几个面子
    advance: tuple[int, ...]        # 受入（能多凑面子的牌，去重）
    good: tuple[int, ...]           # 良形受入（受入里摸完还剩两面的）
    improve: tuple[int, ...]        # 改良（不多凑面子、但让未来受入变多）
    overlap: int                    # 有效牌重复张数
    decomp: str                     # 当前切分（调试用）

    @property
    def advance_n(self) -> int:
        return len(self.advance)


_SUIT_NAME = {0: "万", 1: "筒", 2: "条", 3: "字"}


def analyze_group(tile_ids, pub=None) -> GroupAnalysis:
    """分析一个同花色组（``tile_ids`` 必须同花色；字牌组只数面子）。

    带缓存：同一次决策的各候选弃张里，只有**含被切那张的花色组**变了，另外的组完全相同，
    故按 (牌, 可见) 缓存可省掉约 2/3 的重复枚举（实测 +126ms → 见 2026-09-13 记录）。
    """
    return _analyze_group_cached(tuple(sorted(tile_ids)),
                                 tuple(pub) if pub else ())


@lru_cache(maxsize=1 << 14)
def _analyze_group_cached(ids: tuple[int, ...], pub: tuple[int, ...]) -> GroupAnalysis:
    if ids:
        base = ids[0] // 9 if ids[0] < 27 else 3
        suit = _SUIT_NAME.get(base if ids[0] < 27 else 3, "?")
        digits = [(t % 9) + 1 for t in ids] if ids[0] < 27 else None
        name = shape_dict.lookup(digits).name if digits and shape_dict.lookup(digits) else None
    else:
        suit, name = "?", None

    faces = _max_faces(_counts33(ids))
    adv = advance_tiles(ids)
    good = tuple(t for t in adv
                 if _has_ryanmen(sorted(ids + (t,))))
    base_n = len(adv)
    improve = tuple(t for t in _all_draws(ids)
                    if t not in adv
                    and _max_faces(_counts33(list(ids) + [t])) == faces
                    and len(advance_tiles(sorted(ids + (t,)))) > base_n)

    # 重叠：各块待牌数之和 − 并集大小（词典 §13 错误4）
    dec = blocks.decompose(ids)
    per_block = [w for b in blocks.proper_blocks(dec)
                 for w in blocks._waits_of(b)
                 if 0 <= w < N_KINDS and suit_of(w) == suit_of(b.tiles[0])]
    overlap = max(0, len(per_block) - len(set(per_block)))

    return GroupAnalysis(tuple(ids), name, suit, faces, adv, good, improve, overlap,
                         blocks.format_blocks(dec))


def analyze_hand(conc_ids, melds=None, pub=None) -> list[GroupAnalysis]:
    """把一手暗牌按花色切组，逐组分析（字牌单独一组）。"""
    groups: dict[int, list[int]] = {}
    for t in conc_ids:
        if t == BAI:
            continue
        key = t // 9 if t < 27 else 3
        groups.setdefault(key, []).append(t)
    return [analyze_group(g, pub) for _, g in sorted(groups.items())]


def fmt(a: GroupAnalysis) -> str:
    """一行摘要（诊断用）。"""
    def cs(ts):
        return "".join(ids2codes(list(ts))) or "—"
    return (f"[{a.suit}] {' '.join(ids2codes(list(a.tiles))):<12} {a.name or '(散牌)':<12}"
            f" 面子{a.faces}  受入{cs(a.advance)}  良形{cs(a.good)}  "
            f"改良{cs(a.improve)}  重复{a.overlap}")
