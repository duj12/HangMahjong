"""带财神(白板=百搭)的向听/进张/听牌形评估（v2，数值对齐权威实现）。

策略：
- 无财神：普通胡向听直接用 vendored 权威实现 ``_shanten_ref``（MahjongRepository，MIT），
  它按暗牌张数推断已成型面子数，天然支持副露；七对向听用标准式
  ``6 - 成对种数 + max(0, 7 - 牌种数)``。
- 有财神 j：按 white0dew 思路把每张财神当作"已握的最佳牌"，枚举财神可补回的所有牌型 τ
  （size j 的可重排列）逐张求无财神向听并取 min——癞子向听的通行近似。
- 听牌张/任意胡/进张一律回落结构性胡判定（hu.partition_ids + 七对），与已对拍口径一致。
- 白(33)在此模块恒不进入 reference 计数（财神只作预算/枚举）；评估态张数 = 13-3M。

对外 API（P3/P4 依赖，勿改）：
  Shanten(normal, seven, best) / shanten / tenpai_waits / win_any_draw / ukeire / hand_key
"""
from __future__ import annotations

import functools
from dataclasses import dataclass

from hzbot.engine import _shanten_ref
from hzbot.engine.hu import is_chiitoi_ids, partition_ids
from hzbot.engine.tiles import BAI, counts, parse, suit_of


@dataclass(frozen=True)
class Shanten:
    normal: int          # 普通胡（4-M 面子 + 1 将）向听
    seven: int | None    # 七对向听；有副露(M>0)时为 None
    best: int            # 决策向听 = min(normal, seven 或 ∞)


_SUIT_EDGE = ((0, 8), (9, 17), (18, 26))


def _restricted_fill(c) -> list[int]:
    """财神现实可化身的最有价值候选：手牌已持有种类 + 其同花色邻牌（±1/±2）。

    足以覆盖"补对/补刻/补边/补嵌"等现实成胡路径，避免对全 33 种做 j≥2 的组合爆炸。
    """
    f = set()
    for i, n in enumerate(c):
        if i == BAI or n <= 0:
            continue
        f.add(i)
        s = suit_of(i)
        if s is None:
            continue
        lo, hi = _SUIT_EDGE[s]
        for d in (-2, -1, 1, 2):
            j = i + d
            if lo <= j <= hi and c[j] < 4:
                f.add(j)
    # 兜底：至少保留字牌本身；空手牌场景给常见中张
    if not f:
        f.update((0, 1, 4, 9, 13, 18, 22, 27, 28, 29, 30, 31, 32))
    return sorted(t for t in f if c[t] < 4)


def _conc_ids(ids) -> list[int]:
    seq = list(ids)
    if seq and all(isinstance(x, str) for x in seq):
        return parse(seq)
    return seq


def _regular_no_joker(c: list[int]) -> int:
    return _shanten_ref.Shanten.calculate_shanten_for_regular_hand(c, False)


def _seven_no_joker(c: list[int]) -> int:
    pairs = sum(1 for x in c if x >= 2)
    kinds = sum(1 for x in c if x >= 1)
    return 6 - pairs + max(0, 7 - kinds)


@functools.lru_cache(maxsize=1 << 18)
def _wild_min(c_key: tuple, j: int, m: int) -> tuple:
    """带 j 张财神的 (normal, seven) 向听；m>0 时 seven=None。c_key=去掉白后的计数元组。"""
    c = list(c_key)
    if j == 0:
        return (_regular_no_joker(c), _seven_no_joker(c) if m == 0 else None)

    best_n = 8
    best_s7 = 6 if m == 0 else None
    fill = _restricted_fill(c)  # 现实候选集合，避免全 33 种组合爆炸

    def _leaf() -> None:
        nonlocal best_n, best_s7
        n = _regular_no_joker(c)
        if n < best_n:
            best_n = n
        if m == 0:
            s = _seven_no_joker(c)
            if s < best_s7:
                best_s7 = s

    def _done() -> bool:
        return best_n <= 0 and (m > 0 or (best_s7 is not None and best_s7 <= 0))

    def dfs(start: int, rem: int) -> None:
        if _done():
            return
        if rem == 0:
            _leaf()
            return
        for i in range(start, len(fill)):
            t = fill[i]
            c[t] += 1
            dfs(i, rem - 1)
            c[t] -= 1
            if _done():
                return

    dfs(0, j)
    return (best_n, best_s7)


def _counts_no_bai(conc_ids: list[int]) -> tuple:
    c = counts(conc_ids)
    j = c[BAI]
    c[BAI] = 0
    return (tuple(c), j)


# ---- 结构性胡判定（与 sim 同口径：杠=1 面子，不补虚拟白）----

def _win_conc(conc14_ids: list[int], melds: list[dict]) -> bool:
    m = len(melds)
    if m == 0:
        if len(conc14_ids) != 14:
            return False
        return partition_ids(conc14_ids, 4, True) or is_chiitoi_ids(conc14_ids)
    if len(conc14_ids) != 14 - 3 * m:
        return False
    return partition_ids(conc14_ids, 4 - m, True)


def shanten(conc_ids, melds) -> Shanten:
    """conc_ids: 13-3M 张暗牌（含财神）→ 向听。"""
    ids = _conc_ids(conc_ids)
    melds = list(melds or [])
    m = len(melds)
    if len(ids) != 13 - 3 * m:
        raise ValueError(f"conc 张数须为 13-3M，得 {len(ids)} (M={m})")
    c_key, j = _counts_no_bai(ids)
    normal, seven = _wild_min(c_key, j, m)
    # 财神静态枚举只可能高估向听（低估灵活性）→ 低向听区用结构胡判定精确回正 normal/seven。
    if j > 0:
        if normal > 0 and _has_normal_wait(ids, melds):
            normal = 0
        if seven is not None and seven > 0 and _has_seven_wait(ids):
            seven = 0
    best = normal if seven is None else min(normal, seven)
    return Shanten(normal=normal, seven=seven, best=best)


def _has_normal_wait(conc13_ids: list[int], melds: list[dict]) -> bool:
    """是否存在一张摸牌使普通胡（4-M 面子+将）成立（不判七对）。"""
    m = len(melds)
    for t in range(34):
        if partition_ids(conc13_ids + [t], 4 - m, True):
            return True
    return False


def _has_seven_wait(conc13_ids: list[int]) -> bool:
    """门清：是否存在一张摸牌使七对成立。"""
    for t in range(34):
        if is_chiitoi_ids(conc13_ids + [t]):
            return True
    return False


def _win_waits(conc13_ids: list[int], melds: list[dict]) -> list[int]:
    out = []
    for t in range(34):
        if _win_conc(conc13_ids + [t], melds):
            out.append(t)
    return out


def tenpai_waits(conc_ids, melds) -> list[int]:
    """13-3M 张暗牌摸哪些能成胡（成听张；含财神补）。"""
    return _win_waits(_conc_ids(conc_ids), list(melds or []))


def win_any_draw(conc_ids, melds) -> bool:
    """摸任意 34 种都胡（爆头潜力含副露泛化）；门清镜像 is_baotou（恰 4 白除外）。"""
    ids = _conc_ids(conc_ids)
    melds = list(melds or [])
    if not melds and counts(ids)[BAI] == 4:
        return False
    return len(_win_waits(ids, melds)) == 34


def ukeire(conc_ids, melds, visible=None) -> dict[int, dict]:
    """有效进张：{tile: {kind: win|advance, weight}}；weight=4-visible-自持，<=0 不进。"""
    ids = _conc_ids(conc_ids)
    melds = list(melds or [])
    own = counts(ids)
    vis = visible or [0] * 34
    waits = set(_win_waits(ids, melds))
    base = shanten(ids, melds).best
    out: dict[int, dict] = {}

    def _after_draw_best(draw: int) -> int:
        hand14 = ids + [draw]
        bestv = 8
        for d in sorted(set(hand14)):
            h13 = hand14[:]
            h13.remove(d)
            if len(h13) == len(ids):
                s = shanten(h13, melds).best
                if s < bestv:
                    bestv = s
        return bestv

    for t in range(34):
        w = 4 - vis[t] - own[t]
        if w <= 0:
            continue
        if t in waits:
            out[t] = {"kind": "win", "weight": w}
        elif _after_draw_best(t) < base:
            out[t] = {"kind": "advance", "weight": w}
    return out


def hand_key(conc_ids, melds) -> int:
    ids = tuple(sorted(_conc_ids(conc_ids)))
    m = tuple(sorted((md.get("kind") or "", tuple(sorted(md.get("tiles") or [])))
                     for md in (melds or [])))
    return hash((ids, m))
