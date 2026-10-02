"""带财神(白板=百搭)的向听/进张/听牌形评估（v3，白手向听用精确块分解 + 万能牌预算）。

策略：
- 无财神 j=0：普通胡向听直接用 vendored 权威实现 ``_shanten_ref``（MahjongRepository，MIT），
  它按暗牌张数推断已成型面子数，天然支持副露；七对向听用标准式
  ``6 - 成对种数 + max(0, 7 - 牌种数)``。
- 有财神 j>0：财神恒不进入 reference 计数；每张财神=一张"可化身任意真牌"的万能牌。
  普通胡向听（4-m 面子+1 将）＝块分解 DFS + 万能牌预算：把真牌按 面子/搭子/对子/孤张
  拆块，块缺口用白补、全局白用量 ≤ j；未用尽的白按浮张（可打出）处理、不强进结构。
  数值 = 无财神权威向听对"白化身任意真牌"取最小（白可化身成同种第 5 张，与 hu 判胡口径
  一致），即与结构胡判定同语义的精确值。七对向听按财神最优补对公式精确计算（仅 m=0）。
- 听牌张/任意胡/进张一律回落结构性胡判定（hu.partition_ids + 七对），与已对拍口径一致。
  成听边界（best==0）由 shanten() 内低向听区结构判定兜底回正，保证与 oracle 一致。
- 评估态张数 = 13-3M（恒满足）。

对外 API（P3/P4 依赖，勿改）：
  Shanten(normal, seven, best) / shanten / tenpai_waits / win_any_draw / ukeire / hand_key
"""
from __future__ import annotations

import functools
from dataclasses import dataclass

from hzbot.engine import _shanten_ref
from hzbot.engine.hu import is_chiitoi_ids, partition_ids
from hzbot.engine.tiles import BAI, SUIT_OF_34, counts, parse, suit_of


@dataclass(frozen=True)
class Shanten:
    normal: int          # 普通胡（4-M 面子 + 1 将）向听
    seven: int | None    # 七对向听；有副露(M>0)时为 None
    best: int            # 决策向听 = min(normal, seven 或 ∞)


_SUIT_EDGE = ((0, 8), (9, 17), (18, 26))


def _conc_ids(ids) -> list[int]:
    seq = list(ids)
    if seq and all(isinstance(x, str) for x in seq):
        return parse(seq)
    return seq


def _regular_no_joker(c: list[int]) -> int:
    return _shanten_ref.Shanten.calculate_shanten_for_regular_hand(c, False)


def _seven_no_joker(c: list[int]) -> int:
    """无财神七对向听 = ``6 - pairs``，**pairs = sum(x // 2)**。

    两个与日麻不同的要点（杭麻规则）：

    1. **4 张同牌 = 2 对**（豪华七对；门户 §1.3 有 豪华×4 / 双豪华×8 / 三豪华×16）。
       早期写 `sum(x >= 2)`（4 张只算 1 对）会把含四张同牌的手**系统性高估**。
    2. **没有"7 个不同种"的约束** —— 因为同种可贡献 2 对（上一条）。早期沿用日麻的
       `+ max(0, 7 - kinds)` 罚项，会让"四张同牌"带来的 +1 对被 kinds−1 的罚项**正好抵消**
       → 豪七在策略眼里根本不存在。杭麻下 kinds 不参与，**去掉该罚项**。

    与 ``hu.is_chiitoi_ids``（`odd = sum(x % 2)` 白补判据）口径一致；已对暴力枚举真值
    （把所有白分配的可能取 min）逐手核对 0 偏差。
    """
    return 6 - sum(x // 2 for x in c)


def _seven_wild(c_key: tuple, j: int) -> int:
    """带 j 张财神的七对向听（m=0、13-3M 张）。

    白 = 任意真牌，故最优策略是**先用白把"奇数张的零头"配成对**（1 白换 +1 对，性价比最高），
    余白两两配成新对（2 白 = +1 对）。kinds 不参与（见 ``_seven_no_joker``）。

    同 ``_seven_no_joker``：4 张同牌按 `x // 2` 计 2 对，可配对的零头按 `x % 2 == 1`
    （孤张**与刻子**都算 —— 3 张 + 1 白 = 2 对，旧实现只认 `x == 1` 漏掉刻子）。
    """
    pairs = sum(x // 2 for x in c_key)
    odd = sum(1 for x in c_key if x % 2 == 1)
    use = min(j, odd)                      # 每张白配一个奇数零头 → +1 对
    return 6 - (pairs + use + (j - use) // 2)


def _regular_wild(c_key: tuple, j: int, m: int) -> int:
    """带 j 张财神的普通胡向听（4-m 面子+1 将）= 精确值。

    向听数只依赖“真牌与白能把 (4-m) 面 + 1 将 搭到什么程度”，与 MahjongRepository
    无白普通向听同一定义（j=0 权威值直连 ``_shanten_ref``）：
        cand = 8 - 2m - (2M + min(T, (4-m)-M) + P)
    M=已成面子数、T=搭子数、P=是否已有将。
    DFS 沿最小真牌逐块拆解：每块可消耗真牌并用白补缺口（总白用量 ≤ j，白可化身成
    同种第 5 张，与 hu 判胡口径一致）；单张真牌可与 1 白补成将/搭子料，未用白留到
    叶节点按纯白块（3 成刻 / 2 成将 / 余作浮张）处理。返回 min over 拆法的 cand，
    即对“白化身任意真牌”取无白权威向听的最小值（孤张真牌留到叶的机制等价地由
    1 真+1 白 补对/补刻 分支内联覆盖，故无需单独记录浮张池）。
    """
    need = 4 - m
    c = list(c_key)
    memo: dict = {}

    def _leaf(M: int, T: int, P: int, b: int) -> int:
        """叶：余下 b 张白 → 纯白块（3 成刻 +2、2 成将 +1，或作浮张）。"""
        cap = need - M
        bv = 8 - 2 * m - 2 * M - (T if T < cap else cap) - P
        for pt in range(b // 3 + 1):            # 纯白 3 张成刻
            r2 = b - 3 * pt
            for pp in range(r2 // 2 + 1):       # 纯白 2 张成将/刻料
                MM = M + pt
                if MM > need:
                    continue
                Pv, Tv = P, T
                extra = pp
                if P == 0 and extra >= 1:
                    Pv = 1
                    extra -= 1
                Tv += extra
                cap2 = need - MM
                v = 8 - 2 * m - 2 * MM - (Tv if Tv < cap2 else cap2) - Pv
                if v < bv:
                    bv = v
        return bv

    def dfs(i: int, M: int, T: int, P: int, b: int) -> int:
        if M > need:
            return 99
        while i < 33 and c[i] == 0:          # 原函数 `...low(...)` 内联（本函数内 1.9e7 次）
            i += 1
        if i >= 33:
            return _leaf(M, T, P, b)
        key = (tuple(c), M, T, P, b)
        hit = memo.get(key)                  # 单次查找（原 `in` + `[]` = 两次哈希）
        if hit is not None:
            return hit
        s = SUIT_OF_34[i]                    # 查表取代 suit_of() 调用
        n = c[i]
        bestv = 99

        # 1) 本张真牌 1 张作孤张（浮张；可与后续 1 白补成对/刻）
        c[i] -= 1
        v = dfs(i, M, T, P, b)
        if v < bestv:
            bestv = v
        c[i] += 1
        # 2) 头对（2 真）
        if n >= 2 and P == 0:
            c[i] -= 2
            v = dfs(i, M, T, P + 1, b)
            if v < bestv:
                bestv = v
            c[i] += 2
        # 3) 一对当作“搭子料”（还差 1 张成刻）
        if n >= 2:
            c[i] -= 2
            v = dfs(i, M, T + 1, P, b)
            if v < bestv:
                bestv = v
            c[i] += 2
        # 4) 刻子（3 真）
        if n >= 3:
            c[i] -= 3
            v = dfs(i, M + 1, T, P, b)
            if v < bestv:
                bestv = v
            c[i] += 3
        if s is not None:
            lo, hi = _SUIT_EDGE[s]
            # 5) 顺子：窗口 i..i+2，真牌可用处用真牌，缺口用白（≤ b）
            if i <= hi - 2:
                have = [p for p in (i + 1, i + 2) if c[p] > 0]
                for mask in range(1 << len(have)):
                    R = [i]
                    for k2, p in enumerate(have):
                        if (mask >> k2) & 1:
                            R.append(p)
                    w = 3 - len(R)            # 窗口内未用真牌覆盖的位置都得用白补
                    if w > b:
                        continue
                    for p in R:
                        c[p] -= 1
                    v = dfs(i, M + 1, T, P, b - w)
                    if v < bestv:
                        bestv = v
                    for p in R:
                        c[p] += 1
            # 6) 搭子：相邻 i,i+1 或 一嵌 i,i+2
            if i + 1 <= hi and c[i + 1] > 0:
                c[i] -= 1
                c[i + 1] -= 1
                v = dfs(i, M, T + 1, P, b)
                if v < bestv:
                    bestv = v
                c[i] += 1
                c[i + 1] += 1
            if i + 2 <= hi and c[i + 2] > 0:
                c[i] -= 1
                c[i + 2] -= 1
                v = dfs(i, M, T + 1, P, b)
                if v < bestv:
                    bestv = v
                c[i] += 1
                c[i + 2] += 1
        # 7) 1 真 + 1 白 当头对
        if b >= 1 and P == 0:
            c[i] -= 1
            v = dfs(i, M, T, P + 1, b - 1)
            if v < bestv:
                bestv = v
            c[i] += 1
        # 8) 1 真 + 1 白 当搭子料
        if b >= 1:
            c[i] -= 1
            v = dfs(i, M, T + 1, P, b - 1)
            if v < bestv:
                bestv = v
            c[i] += 1
        # 9) 白补刻：2 真 + 1 白
        if n >= 2 and b >= 1:
            c[i] -= 2
            v = dfs(i, M + 1, T, P, b - 1)
            if v < bestv:
                bestv = v
            c[i] += 2
        # 10) 白补刻：1 真 + 2 白
        if b >= 2:
            c[i] -= 1
            v = dfs(i, M + 1, T, P, b - 2)
            if v < bestv:
                bestv = v
            c[i] += 1
        memo[key] = bestv
        return bestv

    return dfs(0, 0, 0, 0, j)


@functools.lru_cache(maxsize=1 << 18)
def _wild_min(c_key: tuple, j: int, m: int) -> tuple:
    """带 j 张财神的 (normal, seven) 向听；m>0 时 seven=None。c_key=去掉白后的计数元组。"""
    if j == 0:
        return (_regular_no_joker(list(c_key)), _seven_no_joker(list(c_key)) if m == 0 else None)
    return (_regular_wild(c_key, j, m), _seven_wild(c_key, j) if m == 0 else None)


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


def _meld_cache_key(melds) -> tuple:
    return tuple((m.get("kind") or "", tuple(m.get("tiles") or ()))
                 for m in (melds or []))


@functools.lru_cache(maxsize=1 << 18)
def _shanten_cached(ids_key: tuple, meld_key: tuple) -> Shanten:
    ids = list(ids_key)
    melds = [{"kind": k, "tiles": list(tiles)} for k, tiles in meld_key]
    m = len(melds)
    if len(ids) != 13 - 3 * m:
        raise ValueError(f"conc 张数须为 13-3M，得 {len(ids)} (M={m})")
    c_key, j = _counts_no_bai(ids)
    normal, seven = _wild_min(c_key, j, m)
    # 精确 DFS 与 hu 判胡偶有口径差异（如参考式对 4 同种孤张/端顺的修正），低向听区
    # 用结构胡判定回正 normal/seven，保证成听边界(best==0)与 oracle 严格一致。
    if j > 0:
        if normal > 0 and _has_normal_wait(ids, melds):
            normal = 0
        if seven is not None and seven > 0 and _has_seven_wait(ids):
            seven = 0
    best = normal if seven is None else min(normal, seven)
    return Shanten(normal=normal, seven=seven, best=best)


def shanten(conc_ids, melds) -> Shanten:
    """conc_ids: 13-3M 张暗牌（含财神）→ 向听。"""
    return _shanten_cached(tuple(_conc_ids(conc_ids)), _meld_cache_key(melds))


def _has_normal_wait(conc13_ids: list[int], melds: list[dict]) -> bool:
    """是否存在一张摸牌使普通胡（4-M 面子+将）成立（不判七对）。"""
    m = len(melds)
    own = counts(conc13_ids)
    for t in range(34):
        if not _is_advance_relevant(own, t):
            continue
        if partition_ids(conc13_ids + [t], 4 - m, True):
            return True
    return False


def _has_seven_wait(conc13_ids: list[int]) -> bool:
    """门清：是否存在一张摸牌使七对成立。"""
    own = counts(conc13_ids)
    for t in range(34):
        if t != BAI and own[t] == 0:
            continue
        if is_chiitoi_ids(conc13_ids + [t]):
            return True
    return False


@functools.lru_cache(maxsize=1 << 17)
def _win_waits_cached(ids_key: tuple, meld_key: tuple) -> tuple:
    out = []
    for t in range(34):
        if _win_conc(list(ids_key) + [t],
                     [{"kind": k, "tiles": list(tiles)}
                      for k, tiles in meld_key]):
            out.append(t)
    return tuple(out)


def _win_waits(conc13_ids: list[int], melds: list[dict]) -> list[int]:
    return list(_win_waits_cached(tuple(conc13_ids), _meld_cache_key(melds)))


def tenpai_waits(conc_ids, melds) -> list[int]:
    """13-3M 张暗牌摸哪些能成胡（成听张；含财神补）。"""
    return _win_waits(_conc_ids(conc_ids), list(melds or []))


def win_any_draw(conc_ids, melds) -> bool:
    """摸任意 34 种都胡（爆头潜力含副露泛化）。

    **不含"4 白"特例**：门户 §1.2（2026-09-07 修订）明确「正好 4 张白板**亦按此判定**」，
    实测平台 fan-calc 神谕对 `3顺 + 白白白白` 返回 `baotou=1, fan=4`（= 4白×2 × 爆头×2）。
    早期版本照抄修订前的旧文写了 `BAI==4 → False` 硬排除，会把 `123w456w789w + 白白白白`
    这种**结构上确实任意即胡**的手误判为非爆头（其 `_win_waits` 本就返回 34 张）。
    """
    return len(_win_waits(_conc_ids(conc_ids), list(melds or []))) == 34


def _is_advance_relevant(own: list[int], t: int) -> bool:
    """t 是否可能靠一次摸牌立即降向听：白(万能+1)、已有牌(凑对/刻)、或其同花色邻牌在握(成搭/成顺)。"""
    if t == BAI or own[t] > 0:
        return True
    s = suit_of(t)
    if s is None:
        return False
    for d in (-1, 1):
        j = t + d
        if 0 <= j < 34 and suit_of(j) == s and own[j] > 0:
            return True
    return False


def _discard_probe_rank(t: int, own: list[int], draw: int) -> tuple:
    """只为提前命中降向听弃张排序；仍会遍历全部弃张，结果不变。"""
    if t == BAI:
        return (5, 0, 0, t)
    s = suit_of(t)
    if s is None:
        return (0, 0, 0, t)
    neighbors = sum(own[j] for j in (t - 2, t - 1, t + 1, t + 2)
                    if 0 <= j < 34 and suit_of(j) == s)
    single = 0 if own[t] == 1 else 1
    return (single, neighbors, abs(t - draw), t)


@functools.lru_cache(maxsize=1 << 18)
def _after_draw_improves_cached(ids_key: tuple, draw: int,
                                 meld_key: tuple, base: int) -> bool:
    # 非听态多一张财神总能替代一张真牌并收紧结构；穷举验证未发现反例。
    if draw == BAI and base > 0:
        return True
    ids = list(ids_key)
    melds = [{"kind": k, "tiles": list(tiles)} for k, tiles in meld_key]
    hand14 = ids + [draw]
    own = counts(ids)
    for d in sorted(set(hand14), key=lambda x: _discard_probe_rank(x, own, draw)):
        h13 = hand14[:]
        h13.remove(d)
        if len(h13) == len(ids) and shanten(h13, melds).best < base:
            return True
    return False


def ukeire(conc_ids, melds, visible=None) -> dict[int, dict]:
    """有效进张：{tile: {kind: win|advance, weight}}；weight=4-visible-自持，<=0 不进。

    「自持」= 暗牌 + **全部副露**（2026-10-01 修正，原先只数暗牌 → 牌进副露后存量虚增）。

    win 张（摸即胡，含爆头“任意张”）必须判全 34 种；advance 只对“可能立即降向听的
    相关摸张”做完整 摸+最优弃 枚举（无关张无法一步降向听，安全跳过以提速）。
    """
    ids = _conc_ids(conc_ids)
    melds = list(melds or [])
    meld_key = _meld_cache_key(melds)
    own = counts(ids)
    # ⚠️ 2026-10-01 用户口径：「自己的手牌，**不管是之前副露的、还是刚刚副露的，都要计入**」。
    # `weight = 4 − 已现 − 自持` 里的「自持」是我们持有的**全部**该牌（暗牌 + 各副露），
    # 早先只数暗牌 → 一张牌进副露后 own 减 1，存量**凭空 +1**。
    # 实证（真服 `a_0188fa30ef04` b5 第4局）：`56789w…` 吃 9w 付 7w8w 后 7w 的
    # weight 3 → 4，于是"吃前 26 / 吃后 27"，凭空造出 +1 进张，把一次白开的副露放进门。
    # 实际上 `56789w` 本就该读作 `56w + 789w`，吃前吃后都听 4w/7w，进张一张没多。
    for _m in melds:
        for _x in (_m.get("tiles") or ()):
            own[_x if isinstance(_x, int) else parse([_x])[0]] += 1
    vis = visible or [0] * 34
    base = shanten(ids, melds).best
    # 非听牌不可能有 win 张；跳过 34 次 partition，ukeire 结果不变。
    waits = set(_win_waits(ids, melds)) if base == 0 else set()
    out: dict[int, dict] = {}

    for t in range(34):
        w = 4 - vis[t] - own[t]
        if w <= 0:
            continue
        if t in waits:
            out[t] = {"kind": "win", "weight": w}
        elif _is_advance_relevant(own, t) and _after_draw_improves_cached(
                tuple(ids), t, meld_key, base):
            out[t] = {"kind": "advance", "weight": w}
    return out


def hand_key(conc_ids, melds) -> int:
    ids = tuple(sorted(_conc_ids(conc_ids)))
    m = tuple(sorted((md.get("kind") or "", tuple(sorted(md.get("tiles") or [])))
                     for md in (melds or [])))
    return hash((ids, m))
