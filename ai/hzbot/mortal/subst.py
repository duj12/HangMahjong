"""财神（白板 id 33，百搭）→ 具体真牌的确定性“最优替身”（纯 python，只依赖 hzbot.engine）。

用途：mortal 是立直模型，不理解杭麻百搭；喂 obs 前把手中仍持有的每张 白 具体化为一张真牌，
让 obs 反映“白 最可能在代什么”。规则层弃牌仍用真实手牌，真实 白 永不成为候选。

算法（v1，贪心、确定性）：
- 每次放一张真牌 t（非白、计数上限内），用“评估基”打分——把当前真牌+t 减去 1..k 张
  “最没结构价值”的原真牌，凑到 13-3M 张做无财神权威向听（eval_hand.shanten，j=0 走
  MahjongRepository，快）；向听越小越好。
- 当真牌数不足以凑出 13-3M（罕见的多白手），退化为轻量结构分（邻牌/对子完成度）。
实现刻意保守：多白手只作近似，A/B 阶段用 HZ_MORTAL_PASSTHROUGH=1 可量化“具体化 vs 白当
普通字牌(P)”的差异。
"""
from __future__ import annotations

from hzbot.engine.eval_hand import shanten
from hzbot.engine.tiles import BAI, counts, is_honor, suit_of


def _need_concealed(melds) -> int:
    return 13 - 3 * len(melds)


def _isolation(t: int, c: list) -> int:
    """结构价值分（越大越该留，越小越废）。与 smart._struct 同向：对/刻 > 邻多中张 > 孤张。"""
    if c[t] >= 2:
        return 200 + 30 * c[t]
    if is_honor(t):                       # 孤张字牌最废
        return 3
    if t % 9 in (0, 8):                   # 一九孤张次废
        return 10
    pot = 0
    s = suit_of(t)
    lo, hi = (s * 9, s * 9 + 8)
    for d in (-2, -1, 1, 2):
        j = t + d
        if lo <= j <= hi and c[j] > 0:
            pot += 1
    return 30 + 15 * pot                  # 中张孤张价值高、邻牌越多越高


def _cands_in_order(c: list, cap_by_tile: list) -> list:
    """候选 33 张真牌按“补结构可能性”粗略排序（启发，供缺基时打分也按此序取前若干）。"""
    out = []
    for t in range(33):
        if cap_by_tile[t] <= 0:
            continue
        if t == BAI:
            continue
        gain = 0
        if c[t] >= 1:
            gain += 8                       # 已有同牌：成对/成刻
        s = suit_of(t)
        if s is not None:
            lo, hi = (s * 9, s * 9 + 8)
            for d in (-2, -1, 1, 2):
                j = t + d
                if lo <= j <= hi and c[j] > 0:
                    gain += 2               # 邻牌在握：可成顺/搭
        out.append((gain, t))
    out.sort(reverse=True)
    return [t for _, t in out]


def _heuristic_score(c: list, t: int) -> int:
    """缺基退化的结构分：能补成对/邻顺/搭的优先；字牌补对尚可、成顺不行。"""
    sc = 0
    if c[t] >= 1:
        sc += 12                            # 与已有牌成对/刻料
    s = suit_of(t)
    if s is not None:
        lo, hi = (s * 9, s * 9 + 8)
        for d in (-2, -1, 1, 2):
            j = t + d
            if lo <= j <= hi and c[j] > 0:
                sc += 4
    return sc


def _trim_to(values: list, t: int, need: int) -> list:
    """把 values（无白）删到 need 张作评估基：从最没价值的牌删起，尽量保住候选 t。"""
    vals = list(values)
    while len(vals) > need:
        removable = [i for i in range(len(vals)) if vals[i] != t]
        if not removable:
            removable = list(range(len(vals)))        # 只剩 t 的极端情况，随便删
        def _key(i):
            return _isolation(vals[i], counts(vals))
        i = min(removable, key=_key)
        vals.pop(i)
    return vals


def _eval_score(committed: list, t: int, melds: list, need: int) -> int | float:
    """给候选替身 t 打分。优先无财神权威向听（越大越好）；牌数凑不出 13-3M 用结构分。

    committed = 原始真牌 + 前面已放入的化身（都无白）。只有 len(committed)+1 >= need 时
    才可能凑出完整 13-3M 评估基（从最废牌删掉多出的部分）。
    """
    if len(committed) + 1 >= need:
        basis = _trim_to(committed + [t], t, need)
        if len(basis) == need:
            return -shanten(basis, melds).best        # 无白 → j=0 权威路径，快
    # 缺基（罕见多白手）：退化结构分（量纲不同，仅缺基步内部可比）
    return _heuristic_score(counts(committed), t)


def best_substitutes(conc_ids, melds, visible=None):
    """每张仍在手财神的最优真牌替身（按入队顺序返回 w 张）。conc_ids 可为 13-3M 或 14-3M。"""
    ids = list(conc_ids)
    reals = [x for x in ids if x != BAI]
    w = len(ids) - len(reals)
    if w == 0:
        return []
    melds = list(melds or [])
    need = _need_concealed(melds)
    vis = visible or [0] * 34
    placed: list[int] = []
    pc = counts(reals)
    cur = counts(reals)
    choices = []
    for _ in range(w):
        # 计数上限：化身不使“真牌+化身”数超过 4-可见（plausibility）
        cap = [max(0, 4 - vis[t] - pc[t]) for t in range(34)]
        best_t, best_sc = None, None
        for t in _cands_in_order(cur, cap):
            if placed.count(t) >= cap[t]:
                continue
            sc = _eval_score(reals + placed, t, melds, need)
            if best_sc is None or sc > best_sc:
                best_sc, best_t = sc, t
        if best_t is None:                    # 无可行候选（罕见）→ 退化为不重复地取真牌
            best_t = next((t for t in range(33) if t != BAI and pc[t] < 4), 5)
        placed.append(best_t)
        cur[best_t] += 1
        choices.append(best_t)
    return choices


def concretize_hand(conc_ids, melds, visible=None):
    """返回 (concrete_ids, choices)：同长具体化手牌（无白）+ 每张白的替身清单。"""
    ids = list(conc_ids)
    choices = best_substitutes(ids, melds, visible)
    if not choices:
        return ids, []
    out = []
    it = iter(choices)
    for x in ids:
        if x == BAI:
            out.append(next(it))
        else:
            out.append(x)
    return out, choices
