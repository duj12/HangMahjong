"""smart7 —— 把别人的杭麻 bot（`mahjong-refs/Hangzhou-Mahjong`）的**策略与规则口径照搬**进本仓。

出处（逐行对应，只改「状态来源」与「动作格式」）：
  - `hzmj/hu.py`         → 本文件「一、他的规则口径」
  - `hzmj/bots.py`       → 本文件「二、他的策略」（`RuleBot` / `best_discard` / `seen_counts` …）
  - `hzmj/adapter.py`    → 本文件「二」里的 `chi_options` / `gang_options`（他的动作判定）

牌索引与对方**逐位一致**（0-8 万 / 9-17 筒 / 18-26 条 / 27-32 风箭 / 33 白），所以只搬规则与
策略，不搬他的 `tiles.py`（直接用 `hzbot.engine.tiles`）。

⚠️ 本模块是本仓的**第二套规则实现**：缺口数 / 判胡 / 七对 / 爆头 / 进张一律走**他的口径**，
不换成 `hzbot.engine` 的原语（用户 2026-09-30 明确要求，为的是"他的策略原样"对拍）。
因此：
  - 除 `SmartV7Policy` 外，**别处不许 import 本模块**（尤其 net/ 与其它策略，避免口径漂移）；
  - 计分仍用我们的 `hzbot.engine.scoring`（fan-calc 校准过），不用他的 `fan.py`。

移植时**不修他的策略口径**（后续优化再动）。已知与平台/本仓不一致、照搬保留的三处：
  1. `is_baotou` 把「正好 4 张白」判为**非爆头**（平台按"亦按此判定"算爆头）。判胡点喂给他的
     `baotou` 用的是**主机权威值**（= 平台 `god.baotou`，他真服上也拿这个），所以他这条只在
     内部的 `_baotou_switch` / `_should_piao` 生效。
  2. `chain_count` 用 `飘数 + 杠副露数` 做**上界近似**（他的链遇非白弃牌/副露会清零，主机没有
     这个量）。只影响 `chain_count >= 5` 的飘封顶门。
  3. `seen_counts` 把「副露牌 + 弃牌河」相加 → 被吃掉的那张算两次（他自己的引擎也这样）。
     只影响 `best_discard` 的进张破平。

内部约定：本座恒摆在 `players[0]`（其余三家只提供 melds/discards 供 `seen_counts` 用），
这样四个回调不必知道真实座号 —— 他的函数只按 `players[seat]` 取自己的状态，与座号无关。
"""
from __future__ import annotations

import random
from functools import lru_cache

from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.strategy.base import Policy

# ---------------------------------------------------------------------------
# 他的 tiles.py / engine.py 常量（索引与我们逐位一致，故只需这几个数字）
# ---------------------------------------------------------------------------
GOD_IDX = BAI              # 33 = 白板 = 财神
TILE_KINDS = 34
TILES_PER_KIND = 4
MAX_CHI_PER_PLAYER = 2     # 他 engine.py：吃 ≤ 2 摊
YOU_CAI_BI_KAO = False     # 平台 177 个房全 False
_INF = 99

# 本座在内部 `_G.players` 里的固定下标（见模块 docstring）
_SELF = 0


# ===========================================================================
# 一、他的规则口径（照搬 hzmj/hu.py）
# ===========================================================================
# 缺口数 missing：把手牌补成合法胡牌型还需要的张数
#   missing == 0 已胡 / == 1 听牌（向听 = missing - 1）
#   财神（白板）先填缺口：missing = max(0, 实牌缺口 - 财神张数)
# ===========================================================================


@lru_cache(maxsize=1 << 20)
def _dfs(counts, pos, sets_need, pair_need, honor):
    """单组（一个花色 9 位 / 字牌 6 位）内的最小缺口数。

    缺口 = 凑齐 sets_need 个面子与 pair_need 个将还差的牌张数；
    该组牌不足时允许「空面子」（缺 3）与「空将」（缺 2）。
    """
    if sets_need == 0 and pair_need == 0:
        return 0
    size = len(counts)
    while pos < size and counts[pos] == 0:
        pos += 1
    if pos >= size:
        return sets_need * 3 + pair_need * 2

    lst = list(counts)
    n = lst[pos]

    # 分支 1：本位置的牌全部弃用
    lst[pos] = 0
    best = _dfs(tuple(lst), pos + 1, sets_need, pair_need, honor)
    lst[pos] = n

    # 分支 2：将（对子），用 k 张实牌
    if pair_need:
        for k in (2, 1):
            if n >= k:
                lst[pos] = n - k
                r = _dfs(tuple(lst), pos, sets_need, 0, honor) + (2 - k)
                lst[pos] = n
                if r < best:
                    best = r

    if sets_need:
        # 分支 3：刻子
        for k in (3, 2, 1):
            if n >= k:
                lst[pos] = n - k
                r = _dfs(tuple(lst), pos, sets_need - 1, pair_need, honor) \
                    + (3 - k)
                lst[pos] = n
                if r < best:
                    best = r
        # 分支 4：顺子，起手位置 == pos
        if not honor and pos <= size - 3:
            for use_b in (1, 0):
                for use_c in (1, 0):
                    if use_b and lst[pos + 1] == 0:
                        continue
                    if use_c and lst[pos + 2] == 0:
                        continue
                    lst[pos] = n - 1
                    if use_b:
                        lst[pos + 1] -= 1
                    if use_c:
                        lst[pos + 2] -= 1
                    r = _dfs(tuple(lst), pos, sets_need - 1, pair_need,
                             honor) + (2 - use_b - use_c)
                    lst[pos] = n
                    if use_b:
                        lst[pos + 1] += 1
                    if use_c:
                        lst[pos + 2] += 1
                    if r < best:
                        best = r
        # 分支 5：顺子，起手位置 == pos - 1（即缺最低位那张，如 89 听 7）
        #
        # 扫描指针只前进、且经过的位置都已清零，因此 pos 以下必然无牌；
        # 分支 4 只枚举「起手位就是 pos」的顺子，这类缺低位的搭子永远进不了
        # 搜索空间，导致缺口数偏大 1。起手位再往下（pos - 2）时组内实牌
        # 最多 1 张，代价 >= 2，不优于刻子分支，无需枚举。
        if not honor and pos >= 1 and pos + 1 < size and lst[pos + 1] > 0:
            lst[pos] = n - 1
            lst[pos + 1] -= 1
            r = _dfs(tuple(lst), pos, sets_need - 1, pair_need, honor) + 1
            lst[pos] = n
            lst[pos + 1] += 1
            if r < best:
                best = r
    return best


@lru_cache(maxsize=1 << 16)
def _group_profile(counts, honor):
    """该组对 (面子数 m, 将数 p) 的缺口表，扁平索引 m * 2 + p。"""
    return tuple(_dfs(counts, 0, m, p, honor)
                 for m in range(5) for p in range(2))


@lru_cache(maxsize=1 << 18)
def _standard_missing(counts, meld_count):
    sets_need = 4 - meld_count
    if sets_need < 0:
        return _INF
    groups = (
        _group_profile(counts[0:9], False),
        _group_profile(counts[9:18], False),
        _group_profile(counts[18:27], False),
        _group_profile(counts[27:33], True),
    )
    # dp[(已用面子, 已用将)] = 最小缺口
    dp = {(0, 0): 0}
    for prof in groups:
        nxt = {}
        for (used_s, used_p), cost in dp.items():
            for m in range(sets_need - used_s + 1):
                for p in range(2 - used_p):
                    add = prof[m * 2 + p]
                    key = (used_s + m, used_p + p)
                    val = cost + add
                    if nxt.get(key, _INF) > val:
                        nxt[key] = val
        dp = nxt
    raw = dp.get((sets_need, 1), _INF)
    return max(0, raw - counts[GOD_IDX])


def standard_missing(counts, meld_count=0):
    """普通胡（4 面子 + 1 将）的缺口数，counts 长度 34（含财神）。"""
    return _standard_missing(tuple(counts), meld_count)


def qidui_missing(counts, meld_count=0):
    """七对子缺口数；有任何副露直接判不可能。"""
    if meld_count:
        return _INF
    jokers = counts[GOD_IDX]
    pairs = 0
    singles = 0
    for c in counts[:33]:
        pairs += c // 2
        singles += c % 2
    if pairs >= 7:
        return 0
    need = 7 - pairs

    # 财神优先与单张配对（1 财神 + 1 单张 = 1 对）
    x = min(need, singles, jokers)
    need -= x
    singles -= x
    jokers -= x
    # 其次两张财神自成一对
    y = min(need, jokers // 2)
    need -= y
    jokers -= 2 * y
    if need == 0:
        return 0
    # 剩余对子：每对若能贴 1 张现成牌则缺 1，否则缺 2
    avail = singles + jokers
    covered = min(need, avail)
    return covered + (need - covered) * 2


def missing(counts, meld_count=0):
    """胡牌缺口数：普通胡与七对取较小者。"""
    return min(standard_missing(counts, meld_count),
               qidui_missing(counts, meld_count))


def shanten(counts, meld_count=0):
    """向听数：0 = 听牌，-1 = 已胡。"""
    return missing(counts, meld_count) - 1


def hand_size(meld_count, drawn=False):
    """合法手牌张数：未摸牌 13-3n，摸牌后 14-3n。"""
    return (14 if drawn else 13) - 3 * meld_count


def can_hu(counts, meld_count=0, you_cai_bi_kao=False, baotou=False):
    """判胡。counts 须为摸牌后的完整手牌（14 - 3*meld_count 张）。

    you_cai_bi_kao：有财必拷响 —— 手上有财神时不允许平胡，须爆头/杠开。
    baotou：当前是否爆头态（含杠开等链上状态，由调用方传入）。
    """
    total = sum(counts)
    if total != hand_size(meld_count, drawn=True):
        return False
    if missing(counts, meld_count) != 0:
        return False
    if you_cai_bi_kao and counts[GOD_IDX] > 0 and not baotou:
        return False
    return True


def winning_tiles(counts, meld_count=0):
    """13 张（折算后）听哪些牌：返回可胡的牌索引集合。"""
    if sum(counts) != hand_size(meld_count, drawn=False):
        return set()
    if missing(counts, meld_count) > 1:
        return set()
    out = set()
    probe = list(counts)
    for t in range(TILE_KINDS):
        if probe[t] >= 4:
            continue
        probe[t] += 1
        if missing(probe, meld_count) == 0:
            out.add(t)
        probe[t] -= 1
    return out


def is_tenpai(counts, meld_count=0):
    return bool(winning_tiles(counts, meld_count))


def is_baotou(counts, meld_count=0):
    """爆头：听牌态摸任意 1 张牌上来即胡。

    平台规则：财神数不限、支持副露；**正好 4 张白板不视为爆头**。
    已在手上凑满 4 张的牌不可能再摸到，判定时跳过。
    """
    if counts[GOD_IDX] == 4:
        return False
    if sum(counts) != hand_size(meld_count, drawn=False):
        return False
    if missing(counts, meld_count) != 1:
        return False
    probe = list(counts)
    for t in range(TILE_KINDS):
        if probe[t] >= 4:
            continue
        probe[t] += 1
        ok = missing(probe, meld_count) == 0
        probe[t] -= 1
        if not ok:
            return False
    return True


def useful_tiles(counts, meld_count=0):
    """进张：摸哪些牌能让缺口数下降。返回 {牌索引: 下降后的缺口}。"""
    base = missing(counts, meld_count)
    if base == 0:
        return {}
    out = {}
    probe = list(counts)
    for t in range(TILE_KINDS):
        if probe[t] >= 4:
            continue
        probe[t] += 1
        m = missing(probe, meld_count)
        probe[t] -= 1
        if m < base:
            out[t] = m
    return out


def four_kind_groups(counts):
    """七对牌型里「四张一组」的组数（用于豪华七对分支）。"""
    return sum(1 for c in counts if c == 4)


# ===========================================================================
# 二、他的策略（照搬 hzmj/bots.py + adapter.py 的动作判定）
# ===========================================================================
# `_Meld` / `_P` / `_G` 是**状态来源的替身**：他的函数签名是 (game, seat)，这里用 `_G`
# 扮演 `game`（`hzmj.engine.Game` 的鸭子类型），字段名与他逐一对齐。
# ===========================================================================


class _Meld:
    """对应他的 `engine.Meld` / `adapter.MeldView` 的最小字段集。"""

    __slots__ = ("kind", "tile", "tiles")

    def __init__(self, kind="unknown", tile=None, tiles=()):
        self.kind = kind
        self.tile = tile
        self.tiles = list(tiles)

    @property
    def is_gang(self):
        return "gang" in str(self.kind) or self.kind == "杠"


class _P:
    """对应他的 `engine.PlayerState` / `adapter.PlayerView`（我们只填用得到的字段）。"""

    __slots__ = ("counts", "melds", "discards", "chi_count", "baotou",
                 "chain_count", "piao")

    def __init__(self):
        self.counts = [0] * TILE_KINDS
        self.melds: list = []
        self.discards: list = []
        self.chi_count = 0
        self.baotou = False
        self.chain_count = 0
        self.piao = 0

    @property
    def meld_count(self):
        return len(self.melds)


class _G:
    """对应他的 `engine.Game`（只放策略真会读的字段）。"""

    def __init__(self, players, drawable, catch_play=False, last_discard=None):
        self.players = players
        self.drawable = drawable
        self.catch_play = catch_play
        self.last_discard = last_discard


def _counts_of(ids_or_codes) -> list:
    """id 列表 / 牌码列表 → 34 长计数表。"""
    c = [0] * TILE_KINDS
    for x in ids_or_codes:
        c[x if isinstance(x, int) else parse([x])[0]] += 1
    return c


def _meld_of_host(md) -> _Meld:
    """主机副露 `{kind, tiles:[码]}` → `_Meld`（tile 回填口径同他的 `_parse_meld`）。"""
    tiles = parse(md.get("tiles") or [])
    kind = str(md.get("kind") or "unknown")
    if not tiles:
        return _Meld(kind, None, ())
    tile = min(tiles) if kind in ("chi", "吃") else tiles[0]
    return _Meld(kind, tile, tiles)


def chi_options(game, seat, tile):
    """他能吃的两种付张组合（照搬 adapter.chi_options）。"""
    p = game.players[seat]
    if tile is None or tile >= 27 or p.chi_count >= MAX_CHI_PER_PLAYER:
        return []
    r = tile % 9
    base = tile - r
    out = []
    for lo in (r - 2, r - 1, r):
        if lo < 0 or lo + 2 > 8:
            continue
        need = [base + lo + k for k in range(3) if base + lo + k != tile]
        if all(p.counts[x] > 0 for x in need):
            if need[0] == need[1] and p.counts[need[0]] < 2:
                continue
            out.append(tuple(need))
    return out


def gang_options(game, seat):
    """他的杠候选（照搬 adapter.gang_options）：牌底禁杠；暗杠 / 补杠。"""
    p = game.players[seat]
    out = []
    if game.drawable <= 0:
        return out
    for t in range(TILE_KINDS):
        if t == GOD_IDX:
            continue
        if p.counts[t] == 4:
            out.append(("gang", t, "an"))
        elif p.counts[t] == 1:
            for m in p.melds:
                if m.kind in ("peng", "碰") and m.tile == t:
                    out.append(("gang", t, "bu"))
                    break
    return out


def seen_counts(game, seat):
    """本家视角已见牌：自己手牌 + 全场副露 + 全场弃牌。"""
    seen = [0] * TILE_KINDS
    for i, c in enumerate(game.players[seat].counts):
        seen[i] += c
    for p in game.players:
        for m in p.melds:
            for t in m.tiles:
                seen[t] += 1
        for t in p.discards:
            seen[t] += 1
    return seen


def remaining(seen, tile):
    return max(0, TILES_PER_KIND - seen[tile])


def hand_value(counts, meld_count, seen):
    """(缺口数, 加权进张数)：缺口越小越好，进张越多越好。"""
    m = missing(counts, meld_count)
    gain = sum(remaining(seen, t) for t in useful_tiles(counts, meld_count))
    return m, gain


def best_discard(game, seat, discards, keep_god_bonus=True):
    """出牌选择：先按缺口数筛选，再在最优组内比加权进张（省去无谓的进张枚举）。"""
    p = game.players[seat]
    scored = []
    best_m = None
    for a in discards:
        t = a[1]
        p.counts[t] -= 1
        m = missing(p.counts, p.meld_count)
        p.counts[t] += 1
        scored.append((m, a))
        if best_m is None or m < best_m:
            best_m = m
    finalists = [a for m, a in scored if m == best_m]
    if len(finalists) == 1:
        return finalists[0]

    seen = seen_counts(game, seat)
    best, best_key = None, None
    for a in finalists:
        t = a[1]
        p.counts[t] -= 1
        gain = sum(remaining(seen, x)
                   for x in useful_tiles(p.counts, p.meld_count))
        baotou_bonus = 1 if is_baotou(p.counts, p.meld_count) else 0
        p.counts[t] += 1
        god_penalty = 1 if (keep_god_bonus and t == GOD_IDX) else 0
        key = (-baotou_bonus, god_penalty, -gain, -t)
        if best_key is None or key < best_key:
            best, best_key = a, key
    return best


class _Rule:
    """照搬 `hzmj/bots.py::RuleBot`：向听 + 加权进张 + 爆头/财飘链博弈 + 副露收益。"""

    def __init__(self, seed=None, style="balanced", epsilon=0.0):
        self.rng = random.Random(seed)
        self.style = style
        self.epsilon = epsilon

    def __call__(self, game, seat, actions):
        if self.epsilon and self.rng.random() < self.epsilon:
            return self.rng.choice(actions)
        if game.phase in ("response_peng", "response_chi"):
            return self._respond(game, seat, actions)
        return self._on_turn(game, seat, actions)

    # ---------------- 自己回合 ----------------

    def _on_turn(self, game, seat, actions):
        hu_act = next((a for a in actions if a[0] == "hu"), None)
        gangs = [a for a in actions if a[0] == "gang"]
        discards = [a for a in actions if a[0] == "discard"]

        if hu_act is not None:
            piao = self._piao_option(game, seat, discards)
            if piao is not None and self._should_piao(game, seat):
                return piao
            switch = self._baotou_switch(game, seat, discards)
            if switch is not None:
                return switch
            g = self._gang_before_hu(game, seat, gangs)
            if g is not None:
                return g
            return hu_act

        if gangs:
            g = self._pick_gang(game, seat, gangs)
            if g is not None:
                return g
        if discards:
            return best_discard(game, seat, discards)
        return actions[0]

    def _piao_option(self, game, seat, discards):
        """爆头态且手上有财神 -> 打出财神即「飘」，链 +1。"""
        p = game.players[seat]
        if not p.baotou or p.counts[GOD_IDX] <= 0:
            return None
        return next((a for a in discards if a[1] == GOD_IDX), None)

    def _baotou_switch(self, game, seat, discards):
        """杭麻核心 alpha：可胡但非爆头时，若打出某张即成爆头态，则弃胡改听爆头。

        爆头保证下一轮摸任意牌都能胡，代价仅是让出一圈；番型直接 ×2，
        且若下轮摸进财神还能续飘 ×4。剩余牌墙不足或已是爆头态时不做。
        """
        p = game.players[seat]
        if p.baotou or self.style == "safe" or game.drawable < 2:
            return None
        cands = []
        for a in discards:
            t = a[1]
            p.counts[t] -= 1
            ok = is_baotou(p.counts, p.meld_count)
            p.counts[t] += 1
            if ok:
                cands.append(a)
        if not cands:
            return None
        # 优先打非财神（留财神续飘）；其次打大牌号（信息价值低）
        cands.sort(key=lambda a: (a[1] == GOD_IDX, -a[1]))
        return cands[0]

    def _should_piao(self, game, seat):
        """弃胡打财神博财飘：飘出后必须仍爆头，且牌墙还摸得到。"""
        if self.style == "safe":
            return False
        p = game.players[seat]
        if game.drawable < 2 or p.chain_count >= 5:
            return False
        p.counts[GOD_IDX] -= 1
        still = is_baotou(p.counts, p.meld_count)
        p.counts[GOD_IDX] += 1
        if not still:
            return False
        # 飘完手留白 + 已飘 = 4 时，4 白板 ×2 会顶掉爆头 ×2，净收益打平
        if p.counts[GOD_IDX] - 1 + p.piao + 1 == 4:
            return self.style == "aggressive"
        return True

    def _gang_before_hu(self, game, seat, gangs):
        """已可胡时先暗杠博杠开 ×2：要求杠后仍保持可胡或听牌。"""
        if not gangs or self.style == "safe" or game.drawable <= 0:
            return None
        p = game.players[seat]
        for a in gangs:
            if a[2] != "an":
                continue
            tile = a[1]
            p.counts[tile] -= 4
            ok = missing(p.counts, p.meld_count + 1) <= 1
            p.counts[tile] += 4
            if ok:
                return a
        return None

    def _pick_gang(self, game, seat, gangs):
        """未听牌时的杠：不劣化缺口即杠（链 ×2 且多摸一张）。"""
        if game.drawable <= 1:
            return None
        p = game.players[seat]
        base = missing(p.counts, p.meld_count)
        # 已接近七对成型时不杠（杠即副露，七对分支作废）
        if qidui_missing(p.counts, p.meld_count) <= 1 < base:
            return None
        for a in gangs:
            tile, mode = a[1], a[2]
            take = 4 if mode == "an" else 1
            p.counts[tile] -= take
            after = missing(p.counts, p.meld_count + (0 if mode == "bu" else 1))
            p.counts[tile] += take
            if after <= base:
                return a
        return None

    # ---------------- 响应窗口 ----------------

    def _respond(self, game, seat, actions):
        pass_act = next((a for a in actions if a[0] == "pass"), None)
        p = game.players[seat]
        tile = game.last_discard
        base = missing(p.counts, p.meld_count)
        qidui = qidui_missing(p.counts, p.meld_count)

        # 仅在七对已接近成型且优于普通胡时放弃副露
        if qidui < base and qidui <= 2:
            return pass_act or actions[0]

        best, best_key = None, None
        for a in actions:
            if a[0] == "pass":
                continue
            after = self._meld_missing(game, seat, a, tile)
            if after is None:
                continue
            gain = 1 if a[0] == "gang" else 0
            key = (after, -gain)
            if best_key is None or key < best_key:
                best, best_key = a, key

        if best is None:
            return pass_act or actions[0]
        after = best_key[0]
        if after < base:
            return best
        if after == base and best[0] in ("peng", "gang") and base <= 2:
            return best
        return pass_act or actions[0]

    def _meld_missing(self, game, seat, action, tile):
        """试算副露后的缺口数；不可行返回 None。"""
        p = game.players[seat]
        kind = action[0]
        if kind == "peng":
            if p.counts[tile] < 2:
                return None
            p.counts[tile] -= 2
            m = missing(p.counts, p.meld_count + 1)
            p.counts[tile] += 2
            return m
        if kind == "gang":
            if p.counts[tile] < 3:
                return None
            p.counts[tile] -= 3
            m = missing(p.counts, p.meld_count + 1)
            p.counts[tile] += 3
            return m
        if kind == "chi":
            a, b = action[1], action[2]
            if p.counts[a] < 1 or p.counts[b] < 1:
                return None
            p.counts[a] -= 1
            p.counts[b] -= 1
            m = missing(p.counts, p.meld_count + 1)
            p.counts[a] += 1
            p.counts[b] += 1
            return m
        return None


# ===========================================================================
# 三、SmartV7Policy —— 把上面的策略接到本仓 Policy 接口的四个回调
# ===========================================================================

# 诊断计数（模块级累计；Pool 子进程各算各的，故有效性验算臂用 jobs=1 就地读）
_DIAG = {
    "decisions": 0,        # 四个回调被问的总次数
    "no_hu": 0,            # 主机已判胡、他的口径不认（4 白是已知分歧点）
    "chi_gated": 0,        # 他想吃、但被 上家/2 摊 门拦掉（主机不查，我们查）
    "peng_discipline": 0,  # 他碰了、而主机自己的绝张/护七对纪律会拒绝（只计数不拦）
    "exc": 0,              # 适配器内部异常（应为 0）
}


def smart7_diag() -> dict:
    """当前进程的 smart7 诊断计数（快照）。"""
    return dict(_DIAG)


def reset_smart7_diag() -> None:
    for k in _DIAG:
        _DIAG[k] = 0


class SmartV7Policy(Policy):
    """把 `mahjong-refs/Hangzhou-Mahjong` 的 RuleBot 原样接进本仓的策略臂。

    口径照搬（缺口数/判胡/爆头/进张全是他的），**不改他的任何决策逻辑**；只做三件事：
      1. 把四个回调的 ctx 摆成他认识的 `_G`；
      2. 把他的动作元组翻成本仓的动作 dict；
      3. 主机合法表是权威（他的杠/吃不在主机候选里就放弃）+ 补上主机不查的两条规则
         （吃只给上家、吃 ≤ 2 摊）。
    """

    name = "smart7"
    hu_on_win = True
    claims = True
    gangs = True

    def __init__(self, style: str = "balanced", epsilon: float = 0.0):
        self.rule = _Rule(style=style, epsilon=epsilon)
        # `decide_hu` 里他选了「先暗杠博杠开」时留下的 hint：下一手 `decide_gang` 认领
        self._hint: tuple | None = None

    # ---- 内部：摆状态 ----

    def _g_from_board(self, board) -> _G:
        """弃牌视角：他的 `seen_counts` 要看到**四家**副露与弃牌（本座在 index 0）。"""
        me = int(getattr(board, "seat", 0))
        players = []
        for s in range(4):
            p = _P()
            if s == me:
                p.counts = _counts_of(board.my_hand)
                p.melds = [_meld_of_host(m) for m in (board.my_melds or [])]
            else:
                p.melds = [_meld_of_host(m) for m in (board.melds_of(s) or [])]
            p.discards = parse(board.discards_of(s) or [])
            players.append(p)
        if me != 0:                       # 本座恒摆 0（座号对本移植无意义）
            order = [me] + [s for s in range(4) if s != me]
            players = [players[s] for s in order]
        return _G(players, drawable=max(0, int(board.wall_remaining) - 20),
                  catch_play=bool(board.catch_play), last_discard=None)

    def _g_self(self, conc, melds, *, drawable, catch_play, last_discard=None,
                baotou=False, piao=0, chain=0, chi_count=None) -> _G:
        """自家视角（判胡点/杠点/副露窗口）：其余三家只留空壳（这些路径不读它们）。"""
        p = _P()
        p.counts = _counts_of(conc)
        p.melds = [_meld_of_host(m) for m in (melds or [])]
        p.baotou = bool(baotou)
        p.piao = int(piao)
        p.chain_count = int(chain)
        p.chi_count = (sum(1 for m in p.melds if m.kind in ("chi", "吃"))
                       if chi_count is None else int(chi_count))
        return _G([p, _P(), _P(), _P()], drawable=max(0, int(drawable)),
                  catch_play=bool(catch_play), last_discard=last_discard)

    # ---- 四个回调 ----

    def decide(self, board) -> dict | None:
        """出牌态：他的 `best_discard`（只给弃牌动作，胡/杠另有回调）。"""
        self._hint = None
        _DIAG["decisions"] += 1
        try:
            g = self._g_from_board(board)
            p = g.players[_SELF]
            discards = [("discard", t) for t in range(TILE_KINDS) if p.counts[t]]
            if not discards:
                return None
            act = best_discard(g, _SELF, discards)
            if act is None:
                return None
            return {"action": "discard", "tile": ids2codes([act[1]])[0]}
        except Exception:                                    # noqa: BLE001
            _DIAG["exc"] += 1
            return None

    def decide_hu(self, ctx: HuCtx):
        """判胡点：给他**全套**动作（胡/杠/弃牌），按他的优先级拆回本仓的三个回调。"""
        self._hint = None
        _DIAG["decisions"] += 1
        try:
            conc = list(ctx.conc14)                  # 他的 counts 也要 14-3M 含刚摸
            if not conc:
                return "hu"
            gang_melds = sum(1 for m in (ctx.melds or [])
                             if str(m.get("kind") or "").startswith("gang"))
            g = self._g_self(conc, ctx.melds,
                             drawable=int(ctx.wall_remaining) - int(ctx.tail),
                             catch_play=bool(ctx.catch_play),
                             baotou=bool(ctx.pending_baotou),
                             piao=int(getattr(ctx, "drift", 0) or 0),
                             # 他的链长：遇非白弃牌/副露清零，主机没有这个量 → 上界近似
                             chain=int(getattr(ctx, "drift", 0) or 0) + gang_melds)
            g.phase = "draw"
            p = g.players[_SELF]
            actions = []
            if can_hu(p.counts, p.meld_count, YOU_CAI_BI_KAO, p.baotou):
                actions.append(("hu",))
            else:
                _DIAG["no_hu"] += 1                      # 主机判胡、他的口径不认
            actions.extend(gang_options(g, _SELF))
            actions.extend(("discard", t) for t in range(TILE_KINDS) if p.counts[t])
            if not actions:
                return "hu"
            act = self.rule(g, _SELF, actions)
            kind = act[0]
            if kind == "hu":
                return "hu"
            if kind == "gang":
                # 他选了「先暗杠博杠开」→ 记 hint，让 decide_gang 认领（引擎会接着问）
                self._hint = ("gang_an" if act[2] == "an" else "gang_bu",
                              ids2codes([act[1]])[0])
                return {"action": "pass"}
            if kind == "discard":
                code = ids2codes([act[1]])[0]
                if code in _ids2code_set(ctx.conc14):
                    return {"action": "pass", "discard": code}
            return {"action": "pass"}
        except Exception:                                    # noqa: BLE001
            _DIAG["exc"] += 1
            return "hu"          # 兜底：主机已判胡，按胡处理（正常路径不会走到）

    def decide_claim(self, ctx) -> dict | None:
        """副露窗口：**两趟** —— 先碰/明杠窗，他过再问吃窗（真服上两窗都固定走满）。"""
        self._hint = None
        _DIAG["decisions"] += 1
        try:
            tile = int(ctx.tile)
            if tile == GOD_IDX or ctx.catch_play:
                return None
            n = parse(list(ctx.conc)).count(tile)
            drawable = max(0, int(ctx.wall_remaining) - int(ctx.tail))
            g = self._g_self(ctx.conc, ctx.melds, drawable=drawable,
                             catch_play=bool(ctx.catch_play), last_discard=tile,
                             chi_count=int(ctx.chi_count))
            # 第一趟：碰/明杠窗（他能碰才有这一窗）
            if n >= 2:
                g.phase = "response_peng"
                acts = [("pass",), ("peng",)]
                if n == 3 and drawable > 0:
                    acts.append(("gang", tile, "ming"))
                act = self.rule(g, _SELF, acts)
                out = self._claim_action(act, ctx, tile)
                if out is not None:
                    if act[0] == "peng":
                        # 主机自己的碰纪律（绝张/护七对）会不会也允许 —— 只计数，不拦
                        _DIAG["peng_discipline"] += 0 if self._peng_ok(ctx) else 1
                    return out
            # 第二趟：吃窗（只有上家可吃；2 摊上限在 chi_options 里）
            if not ctx.up_player:
                if chi_options(g, _SELF, tile):
                    _DIAG["chi_gated"] += 1
                return None
            combos = chi_options(g, _SELF, tile)
            if not combos:
                return None
            g.phase = "response_chi"
            acts = [("pass",)] + [("chi",) + c for c in combos]
            act = self.rule(g, _SELF, acts)
            return self._claim_action(act, ctx, tile)
        except Exception:                                    # noqa: BLE001
            _DIAG["exc"] += 1
            return None

    def decide_gang(self, ctx) -> dict | None:
        """自家杠点：先认领判胡点留下的 hint（他的 `_gang_before_hu`），否则走 `_pick_gang`。"""
        hint, self._hint = self._hint, None
        _DIAG["decisions"] += 1
        try:
            cands = tuple(ctx.candidates or ())
            if hint is not None and hint in cands:
                return {"kind": hint[0], "tile": hint[1]}
            g = self._g_self(ctx.conc, ctx.melds,
                             drawable=int(ctx.wall_remaining) - int(ctx.tail),
                             catch_play=bool(ctx.catch_play))
            g.phase = "draw"
            p = g.players[_SELF]
            acts = [("gang", parse([code])[0],
                     "an" if kind == "gang_an" else "bu") for kind, code in cands]
            acts.extend(("discard", t) for t in range(TILE_KINDS) if p.counts[t])
            if not acts:
                return None
            act = self.rule(g, _SELF, acts)
            if act is None or act[0] != "gang":
                return None
            kind = "gang_an" if act[2] == "an" else "gang_bu"
            code = ids2codes([act[1]])[0]
            return {"kind": kind, "tile": code} if (kind, code) in cands else None
        except Exception:                                    # noqa: BLE001
            _DIAG["exc"] += 1
            return None

    # ---- 小工具 ----

    @staticmethod
    def _claim_action(act, ctx, tile: int) -> dict | None:
        """他的副露动作 → 本仓动作 dict；不在主机合法表里就当没发生。"""
        if not act or act[0] == "pass":
            return None
        kind = act[0]
        if kind == "peng":
            return {"action": "peng", "tile": ids2codes([tile])[0]}
        if kind == "gang":
            return {"action": "gang_ming", "tile": ids2codes([tile])[0]}
        if kind == "chi":
            return {"action": "chi", "tile": ids2codes([tile])[0],
                    "consumes": ids2codes([act[1], act[2]])}
        return None

    @staticmethod
    def _peng_ok(ctx) -> bool:
        """主机自己的碰纪律（绝张/护七对）是否也会允许 —— 只用于计数口径分歧。"""
        try:
            from hzbot.strategy.claim import peng_allowed

            return bool(peng_allowed(ctx.conc, ctx.melds, ctx.visible, int(ctx.tile)))
        except Exception:                                    # noqa: BLE001
            return True


def _ids2code_set(ids) -> set:
    """id 序列 → 牌码集合（`HuCtx.conc14` 是 id，主机动作要牌码）。"""
    return set(ids2codes(list(ids)))
