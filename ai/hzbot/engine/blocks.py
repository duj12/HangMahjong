"""搭子/块(block)精确切分 —— 枚举全部读法取最优，正确处理复合型。

旧实现是贪心(刻→顺→对→差1~2)，复合型读法错误：

    3445t  贪心 → face 345t + 孤张 4t     （标准读法：两面 34 + 两面 45）
    2233t  贪心 → 对子 22 + 对子 33       （标准读法：两面 23 + 两面 23）

本实现改为在「最低剩余牌」处枚举**全部**读法、取目标函数最大者的记忆化 DFS，
复合型的正确性由此涌现，不做任何贪心剪枝。

**两张表分工不同，不可混用**：

- ``RANK``  —— 只用于**选读法**：同一手牌有多个读法时取 ``Σ RANK`` 最大者。
- ``BONUS`` —— 只用于**打分**：单位是「进张张数」，由 ``strategy.smart._shape_key``
  折进 ``_eff_total`` 一起排序。对碰 ``+2.5`` 张 = 杭麻「碰了再杠（杠 ×2 番）」的收益。

必须分开的理由：``RANK["face"] = 10 < RANK["ryanmen"] + RANK["kanchan"] = 11.5``
是一种**读法偏好**（倾向把 ``789`` 读成 ``78``+``89`` 这类搭子而非成型面子），
而 ``BONUS["face"] = 0`` 表示成型面子本身不再额外加分——向听数已保证不会去拆面子。

财神(``BAI``)不参与切分：所有候选都是从同一手牌切出来的，白张数恒等，
对候选之间排序无影响。已知近似：白能把坎张救成两面的改良价值未计。
"""
from __future__ import annotations

from functools import lru_cache
from typing import NamedTuple

from hzbot.engine.tiles import BAI, suit_of

N_KINDS = 33                      # 0..32；财神 BAI=33 不参与切分

FACE = "face"                     # 面子（刻/顺）
RYANMEN = "ryanmen"               # 两面（23~78）
KANCHAN = "kanchan"               # 坎张（差 2）
PENCHAN = "penchan"               # 边张（12 / 89）
PAIR = "pair"                     # 对子
FLOAT = "float"                   # 孤张

# 选读法用：取 Σ RANK 最大的读法。face=10 略低于「两面+坎张」=11.5，
# 故 789 会被读成 78+89（搭子读法）而不是 789+孤张 8；调到 13 可翻转为偏好成型面子。
RANK = {FACE: 10.0, RYANMEN: 8.0, PAIR: 6.5, KANCHAN: 4.0, PENCHAN: 3.5, FLOAT: 0.0}

# 对子权（单位＝「进张张数」）：杭麻「碰了再杠（杠 ×2 番）」的收益。
#
# 2026-09-13 起，**弃牌主键不再用这张表**——「这块值多少」改由 :func:`cut_loss`
# 按**该块自己的完成张**算（那几个常数没有牌理依据，实测在 10 例字牌翻切上 0/10）。
# 表本身保留：`best_bonus` 与 `test_blocks.BonusOrderingTest` 仍在用。
BONUS = {FACE: 0.0, RYANMEN: 0.5, KANCHAN: 0.25, PENCHAN: 0.1, PAIR: 1.5}
# 弃牌主键只取其中的对子权（碰/杠收益是「完成张」之外的额外价值，`cut_loss` 算不出来）
PAIR_VALUE = BONUS[PAIR]

# 收窄时「最好的那个对子」的额外权（雀头只有一个，其余对子才是可牺牲的对碰）
PAIR_HEAD_BONUS = 3.0

# 成型面子的贡献（远高于任何搭子 → 收窄永不会把面子列为最差搭）
FACE_CONTRIB = 1e9

# 「切这张的拆形代价」用（见 cut_loss）：浮张的靠张要**打折**——它离面子还差 2 步
# （先成搭子、再成面子），而搭子的完成张只差 1 步；同尺度会让浮张显得比搭子更值钱、
# 进而去拆搭子。实测 `3w6w8w9w4b5b7b9b1t1t8t9t南南`：不打折切 `6w`（拆 68w 坎张），
# 打折后切 `9w`（用户判定）。
FLOAT_LOSS_SCALE = 0.5
FACE_LOSS = 30.0          # 拆面子的代价（远大于任何搭子）

# 「真搭子」= 参与 5 搭计数的块；float 不算搭子（孤张随时可切，不吃槽位）。
PROPER = frozenset((FACE, RYANMEN, KANCHAN, PENCHAN, PAIR))

# 目标：4 面子 + 1 将 = 5 搭
BLOCK_TARGET = 5


class Block(NamedTuple):
    kind: str
    tiles: tuple[int, ...]


_HONOR = tuple(suit_of(i) is None for i in range(N_KINDS))


def _counts33(conc_ids) -> tuple[int, ...]:
    c = [0] * N_KINDS
    for t in conc_ids:
        if t != BAI:
            c[t] += 1
    return tuple(c)


@lru_cache(maxsize=1 << 12)
def _dfs(state: tuple[int, ...]) -> tuple[float, tuple[Block, ...]]:
    """在最低剩余牌处枚举全部读法，返回 (Σ RANK, blocks) 最大者。

    打平时保留**先出现**的读法（分支顺序固定 → 结果确定，方便写死测试）。
    """
    i = -1
    for k in range(N_KINDS):
        if state[k]:
            i = k
            break
    if i < 0:
        return (0.0, ())

    s = list(state)
    honor = _HONOR[i]
    lo = i % 9
    best: tuple[float, tuple[Block, ...]] = (-1.0, ())

    def take(kind: str, tiles: tuple[int, ...]) -> None:
        nonlocal best
        ns = s[:]
        for t in tiles:
            ns[t] -= 1
        sub_rank, sub_blocks = _dfs(tuple(ns))
        cand = (sub_rank + RANK[kind], (Block(kind, tiles),) + sub_blocks)
        if cand[0] > best[0]:
            best = cand

    if s[i] >= 3:
        take(FACE, (i, i, i))
    if not honor and lo <= 6 and s[i + 1] and s[i + 2]:
        take(FACE, (i, i + 1, i + 2))
    if s[i] >= 2:
        take(PAIR, (i, i))
    if not honor and lo <= 7 and s[i + 1]:
        take(PENCHAN if lo in (0, 7) else RYANMEN, (i, i + 1))
    if not honor and lo <= 6 and s[i + 2]:
        take(KANCHAN, (i, i + 2))
    take(FLOAT, (i,))

    return best


def decompose(conc_ids) -> list[Block]:
    """把暗牌切成块列表（face/ryanmen/kanchan/penchan/pair/float），复合型读法最优。

    副露 ``melds`` 不在此处参与——它们已是成型面子，用 :func:`proper_count` 计入。
    """
    return list(_dfs(_counts33(conc_ids))[1])


def _v6_shape(blocks_) -> tuple[int, ...]:
    """v6 结构向量：面子、搭子、两面/坎张/边张、对子。"""
    faces = sum(b.kind == FACE for b in blocks_)
    taatsu = sum(b.kind in (RYANMEN, KANCHAN, PENCHAN) for b in blocks_)
    ryanmen = sum(b.kind == RYANMEN for b in blocks_)
    kanchan = sum(b.kind == KANCHAN for b in blocks_)
    penchan = sum(b.kind == PENCHAN for b in blocks_)
    pairs = sum(b.kind == PAIR for b in blocks_)
    return faces, taatsu, ryanmen, kanchan, penchan, pairs


@lru_cache(maxsize=1 << 12)
def _dfs_v6(state: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[Block, ...]]:
    """v6 拆块：完整面子 > 搭子 > 对子/浮张，使用显式字典序而非权重。"""
    i = -1
    for k in range(N_KINDS):
        if state[k]:
            i = k
            break
    if i < 0:
        return ((0, 0, 0, 0, 0, 0), ())

    s = list(state)
    honor = _HONOR[i]
    lo = i % 9
    best: tuple[tuple[int, ...], tuple[Block, ...]] = ((-1,), ())

    def take(kind: str, tiles: tuple[int, ...]) -> None:
        nonlocal best
        ns = s[:]
        for t in tiles:
            ns[t] -= 1
        sub_shape, sub_blocks = _dfs_v6(tuple(ns))
        faces, taatsu, ryanmen, kanchan, penchan, pairs = sub_shape
        cand_shape = (
            faces + (kind == FACE),
            taatsu + (kind in (RYANMEN, KANCHAN, PENCHAN)),
            ryanmen + (kind == RYANMEN),
            kanchan + (kind == KANCHAN),
            penchan + (kind == PENCHAN),
            pairs + (kind == PAIR),
        )
        cand = (cand_shape, (Block(kind, tiles),) + sub_blocks)
        if cand[0] > best[0]:
            best = cand

    if s[i] >= 3:
        take(FACE, (i, i, i))
    if not honor and lo <= 6 and s[i + 1] and s[i + 2]:
        take(FACE, (i, i + 1, i + 2))
    if not honor and lo <= 7 and s[i + 1]:
        take(PENCHAN if lo in (0, 7) else RYANMEN, (i, i + 1))
    if not honor and lo <= 6 and s[i + 2]:
        take(KANCHAN, (i, i + 2))
    if s[i] >= 2:
        take(PAIR, (i, i))
    take(FLOAT, (i,))

    return best


def decompose_v6(conc_ids) -> list[Block]:
    """v6 专用块拆法：面子优先、其次搭子，不看牌种边缘/对子身份。"""
    return list(_dfs_v6(_counts33(conc_ids))[1])


def shape_v6(conc_ids) -> tuple[int, ...]:
    """v6 拆法的结构向量，供弃牌候选直接按面子/搭子/对子比较。"""
    return _v6_shape(decompose_v6(conc_ids))


def rank_sum(blocks) -> float:
    """选读法用的目标函数值（调试/测试用）。"""
    return sum(RANK[b.kind] for b in blocks)


def cut_loss(t: int, conc_ids, pub=None, decomposition=None) -> float:
    """切 ``t`` 的**拆形代价**——按拆分逐块计价（用户口径 2026-09-13）。

    > 有了形状拆分搭子……就能更好去判断切某一张损的进张。

    | 被切那张在块里的角色 | 代价 | 依据 |
    |---|---|---|
    | 孤张 | ``FLOAT_LOSS_SCALE ×`` 墙上靠张 | 浮张离面子还差 **2 步**（先成搭子再成面子），故打折 |
    | 对子 | 该对的完成张（第 3/4 张，存量加权） | 碰/杠价值另由 `PAIR_VALUE` 在键里计 |
    | 两面/坎张/边张 | **该块自己的完成张**（存量加权） | 差 **1 步** |
    | 面子 | ``FACE_LOSS``（不可拆） | |

    这是主键里唯一的形状项（``进张 + PAIR_VALUE×对子数 − BLOCK_LOSS_W×本值``）。
    它替掉了早期「``0.25 ×`` 对**任何**牌都算的墙上靠张」——那条既没区分浮张与搭子（尺度错），
    也看不见复合形（`889` 的 9 被当孤张、`6788` 的 88 被当独立对子）。
    """
    c = _counts33(conc_ids)
    vis = list(pub) if pub else [0] * N_KINDS
    for b in (decompose(conc_ids) if decomposition is None else decomposition):
        if t not in b.tiles:
            continue
        if b.kind == FACE:
            return FACE_LOSS
        if b.kind == FLOAT:
            return FLOAT_LOSS_SCALE * cut_connectivity(t, conc_ids, pub)
        tot = 0.0
        for w in _waits_of(b):
            if 0 <= w < N_KINDS and suit_of(w) == suit_of(b.tiles[0]):
                tot += max(0, 4 - vis[w] - c[w])
        return tot
    return 0.0


# 打分**专用**读法目标：面子给巨大常数（永不拆面子），只用来取**搭子**部分的加成。
# 与 RANK 分开是必须的——RANK 是「牌理上该怎么读」（如 2233→两面+两面），
# 而 BONUS 在乎「这手值多少」。用 RANK 选读法会让 `XYY`（667b/788t）被读成
# 「搭子+孤张」而**丢掉对子 credit**，于是「切一张凑成干净对子」看起来白赚 2 分。
#
# **对子不走读法**（2026-09-12 二次修）：任何「单读法」都会给复合型漏算——
# `2234b` 读成「面子 234b + 孤张 2b」时对子 22b 就没了 credit，读成「22b+34b」时面子又没了。
# 于是切一张把它拆成「干净对子」的牌会**假涨 2.5 分**（实测 #1/#3 就是错在这里）。
# 改为：对子直接由**暗牌张数**数（``pair_count``，与读法无关），读法只负责搭子部分。
_SCORE_OBJ = {FACE: 0.75, RYANMEN: 0.5, KANCHAN: 0.25, PENCHAN: 0.1, FLOAT: 0.0}
# FACE=0.75 只比 RYANMEN(0.5) 高一点点，是为了让「同一组牌的两种读法」优先取面子多的那个
# （`1t334455t789t` 应读成 345t+789t+34t，而不是 789t+13t+34t+45t）。
# 曾把面子给到 100 再整体减去，但那样会**反噬**：`2234b` 读成「面子 234b + 孤张 2b」时
# 对子 22b 没了 credit，切一张拆出「干净对子」就假涨 2.5 分——#1/#3 就错在这。
# 现在对子完全由 `pair_count`（数张数）负责，读法只管搭子与面子，两者互不干扰。
# 面子分**不再从加成里扣掉**：扣掉会让「多一个面子」反而少分（实测 #4 因此错切）。


@lru_cache(maxsize=1 << 12)
def _dfs_taatsu(state: tuple[int, ...]) -> float:
    """按 ``_SCORE_OBJ`` 取最优读法，返回目标值（含面子分，不另扣）。"""
    i = -1
    for k in range(N_KINDS):
        if state[k]:
            i = k
            break
    if i < 0:
        return 0.0

    s = list(state)
    honor = _HONOR[i]
    lo = i % 9
    best = -1.0

    def take(kind: str, tiles: tuple[int, ...]) -> None:
        nonlocal best
        ns = s[:]
        for t in tiles:
            ns[t] -= 1
        cand = _dfs_taatsu(tuple(ns)) + _SCORE_OBJ[kind]
        if cand > best:
            best = cand

    if s[i] >= 3:
        take(FACE, (i, i, i))
    if not honor and lo <= 6 and s[i + 1] and s[i + 2]:
        take(FACE, (i, i + 1, i + 2))
    if not honor and lo <= 7 and s[i + 1]:
        take(PENCHAN if lo in (0, 7) else RYANMEN, (i, i + 1))
    if not honor and lo <= 6 and s[i + 2]:
        take(KANCHAN, (i, i + 2))
    take(FLOAT, (i,))

    return best


def cut_connectivity(t: int, conc_ids, pub=None) -> int:
    """切这张牌的**靠张损失**：墙上还剩多少张能跟它配成搭子。字牌恒 0。

    对每个同花色 ±1、±2 的邻牌 `j`，累加 `4 − 可见 − 自持`。

    **数的是墙里剩的，不是手里已经握着的**——这是用户口径（2026-09-12）：
    孤张中张（如 `3b`）墙里 1b/2b/4b/5b 全活，靠张足；而 `8w` 只挨着手里那张 6w、
    `9b` 只挨着手里那张 7b，靠张少 → 该先切它。

    早期版本数「自持邻牌」，**正好数反了**：把手里有搭的牌罚掉、把真孤张放过，
    实测 B 类 8 例只对 2 例；改成数存量后对 6 例。
    """
    if _HONOR[t]:
        return 0
    c = _counts33(conc_ids)
    vis = list(pub) if pub else [0] * N_KINDS
    s = suit_of(t)
    tot = 0
    for d in (-2, -1, 1, 2):
        j = t + d
        if 0 <= j < N_KINDS and suit_of(j) == s:
            tot += max(0, 4 - vis[j] - c[j])
    return tot


def pair_count(conc_ids) -> int:
    """暗牌里能凑出的对子数（4 张同牌 = 2 对）。

    与读法无关——这是刻意的：任何「单读法」都会给复合型漏算对子 credit
    （`2234b` 读成面子 234b 时对子 22b 就消失了），于是「切一张凑成干净对子」会假涨分。
    """
    return sum(v // 2 for v in _counts33(conc_ids))


def cut_priority(i: int) -> int:
    """弃张优先级（越大越该切）：字牌 > 1/9 > 2/8 > 3/7 > 4/6 > 5。

    数值就是「离中间(数字 5)多远」。一套数同时实现两条用户口径：

    - **孤张分档**：字牌 < 边 1/9 < 2/8 < 中张（靠张能力 0/2/3/4 种邻牌）。
    - **筋牌**：一组筋 (14)(25)(36)(47)(58)(69) 里，**留靠中间的、切外侧**。
      同组两张相距 3，外侧那张必然离中间更远，故本表自动给出正确取舍：
      1/4→留4、2/5→留5、3/6→留6、4/7→留4、5/8→留5、6/9→留6。
      （筋的实质是**靠张重叠**：握着 6 时 9 的靠张 {7,8} 已被 6 的 {4,5,7,8} 覆盖，
      9 不提供任何多余进张；握着 4 时 1 的 {2,3} 同理被覆盖。）

    只用于「进张与搭子形状都打平」时的排序，且排在靠张**之前**——用户口径的顺序：
    #4 里 `1t`(边) 虽有 13t 坎张搭着仍该先切；#9 里 `1w`/`9t` 同为边、打平，才轮到靠张。

    早期版本只分三档（3~7 同档），实测 (3,6) 靠牌序撞对、(4,7) 判错；细化到「距中」后
    6 组筋牌全对，10 例人工靶仍 10/10。
    """
    return 5 if _HONOR[i] else abs(i % 9 - 4)


def best_bonus(conc_ids) -> float:
    """打分口径的形状加成 ＝ 对子数（数张数，与读法无关）+ 最优读法下的搭子/面子分。"""
    return BONUS[PAIR] * pair_count(conc_ids) + _dfs_taatsu(_counts33(conc_ids))


def proper_blocks(blocks) -> list[Block]:
    """真搭子（面子/对子/搭子），不含孤张。"""
    return [b for b in blocks if b.kind in PROPER]


def proper_count(blocks, melds=None) -> int:
    """真搭子总数（含副露面子）。> 5 表示超额，需收窄。"""
    return len(melds or ()) + len(proper_blocks(blocks))


def _waits_of(b) -> tuple[int, ...]:
    """搭子的补全牌（成型面子无待牌）。"""
    if b.kind == FACE:
        return ()
    if b.kind == PAIR:
        return (b.tiles[0],)
    a, c = b.tiles[0], b.tiles[1]
    if b.kind == RYANMEN:
        return (a - 1, c + 1)
    if b.kind == KANCHAN:
        return (a + 1,)
    return (c + 1,) if a % 9 == 0 else (a - 1,)      # PENCHAN：12→3 / 89→7


def _tile_weight(t: int, own, pub) -> int:
    return max(0, 4 - pub[t] - own[t])


def block_contributions(proper, own, pub) -> list[float]:
    """每个真搭子的**边际进张贡献**（用户口径 2026-09-12「切哪张损的最少」）。

    贡献 = 该搭子待牌的存量加权张数，**与其他搭子重叠的部分按重叠数打折**
    （重叠＝冗余，切掉不亏——这正是「56 已经有 7 的进张了，89 显得多余」的量化）。

    对子另有 ``PAIR_HEAD_BONUS`` 的碰/杠价值，**但只在它的待牌不跟别的搭子抢时才算**：
    一个对子的碰价值，只有在碰完不破坏别的搭子时才是净收益（`6788b` 里 `88b` 的 8b
    同时是 `67b` 的补全张，碰 8b 就把 `67b` 的 8b 进张吃掉了 → 那对子其实是多余的）。
    """
    waits_all = [_waits_of(b) for b in proper]
    contrib = []
    for i, b in enumerate(proper):
        if b.kind == FACE:
            contrib.append(FACE_CONTRIB)     # 成型面子永不动
            continue
        tot = 0.0
        overlapped = False
        for w in waits_all[i]:
            if not (0 <= w < 34) or suit_of(w) != suit_of(b.tiles[0]):
                continue
            overlap = sum(1 for j, o in enumerate(proper)
                          if j != i and w in waits_all[j])
            if overlap:
                overlapped = True
            tot += _tile_weight(w, own, pub) / (1 + overlap)
        if b.kind == PAIR and not overlapped:
            tot += PAIR_HEAD_BONUS
        contrib.append(tot)
    return contrib


def narrowed_candidates(conc_ids, melds=None, pub=None) -> list[int] | None:
    """真搭子 > 5 时的收窄候选：不属于最好的 5 个真搭子的牌。

    即「拆掉最差的一搭」——返回的那几搭的牌 + 全部孤张。
    未超额（≤5 搭）或收窄后为空时返回 ``None``，调用方保持原候选集。

    「最差」＝**边际进张贡献最低**（见 :func:`block_contributions`），不再用静态类型常数；
    打平时优先牺牲「含更该先切的牌」的那一搭（复用 :func:`cut_priority`）。
    """
    bl = decompose(conc_ids)
    if proper_count(bl, melds) <= BLOCK_TARGET:
        return None
    need = max(0, BLOCK_TARGET - len(melds or ()))
    proper = proper_blocks(bl)
    own = _counts33(conc_ids)
    pub = list(pub) if pub else [0] * 34
    contrib = block_contributions(proper, own, pub)

    def keep_key(item):
        b, c = item
        # 贡献高的先留；贡献打平时，含「更该先切的牌」的那一搭更该牺牲 → 排后面
        return (-c, max(cut_priority(t) for t in b.tiles), b.tiles)

    kept: list[int] = []
    for b, _ in sorted(zip(proper, contrib), key=keep_key)[:need]:
        kept.extend(b.tiles)
    out = []
    for t in conc_ids:
        if t in kept:
            kept.remove(t)               # 多重集：块占用的每一张都要消掉
        else:
            out.append(t)
    return out or None


def format_blocks(blocks) -> str:
    """调试/测试：``face:1w2w3w ryanmen:2t3t ...``。"""
    from hzbot.engine.tiles import ids2codes

    return " ".join(f"{b.kind}:{''.join(ids2codes(list(b.tiles)))}" for b in blocks)
