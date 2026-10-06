"""吃/碰/明杠 与自家杠(暗杠/补杠) 的统一决策层（P3b）。

职责：
- 定义 claim/gang 决策的统一上下文（ClaimCtx / GangCtx）。sim 与 net 引擎都在副露窗口 /
  自家回合询问 ``Policy.decide_claim / decide_gang``；base 默认 = 旧口径（行为与 P3a 前
  逐字节一致），SmartPolicy 覆盖 = 带牌效评估的 P3b 口径。
- 纯函数集中共用纪律谓词（绝张 / 护七对 / 碰例外刻+无白）、旧口径决策
  （legacy_claim / legacy_gang）与 Smart 牌效决策（value_claim / value_gang）。

本模块只 import engine.* 与 strategy.seven（纯函数），不 import net/sim，避免环。
行动返回约定：
  claim 动作: {"action":"peng"|"gang_ming"|"chi", "tile": code,
               "consumes": [付张code, 付张code]}   # chi 才带付张
  gang 动作:  {"kind":"gang_an"|"gang_bu", "tile": code}
  无动作统一返回 None。
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from hzbot.engine import blocks
from hzbot.engine.eval_hand import shanten, tenpai_waits, win_any_draw
from hzbot.engine.tiles import BAI, counts, ids2codes, parse, suit_of
from hzbot.strategy.seven import seven_committed, seven_guard_on

_SUITS = ((0, 8), (9, 17), (18, 26))


def full_claim() -> bool:
    """全牌效副露（用户 2026-09-12 口径）：吃/碰**不看向听**，有得吃碰就吃碰。

    只保留一条牌效底线——**退向听不收**（吃了反而离胡更远，那不是牌效）；原先的
    "严格推进向听才算数 / 两面好型远态不吃 / 听牌态非爆头不吃"全部取消。
    ``HZ_CLAIM_LIMITS=1`` 恢复旧门控（消融对照臂）。
    """
    return os.environ.get("HZ_CLAIM_LIMITS") != "1"


def has_draw_chance(ctx) -> bool:
    """弃胡/副露追爆头前先确认自己还有下一次摸牌机会。

    活墙 = ``wall_remaining − tail``（tail = 牌底 20 张死牌）。弃牌后要轮到自己再摸，
    中间还有 3 家各摸一张 → **活墙 ≥ 4** 才确定摸得到（用户 2026-09-12 口径）。
    """
    from hzbot.strategy.ev import EvConfig

    return (ctx.wall_remaining - ctx.tail) >= EvConfig().min_wall_after_tail


def already_baotou(conc_ids, melds) -> bool:
    """当前暗牌是否**已在爆头听**（摸任意一张即胡）。

    用途：**爆头听时不要用副露换掉马上到手的那次摸牌**（用户 2026-09-12）。
    吃只可能来自上家 —— 不吃就立刻轮到自己摸、**必胡**；吃了则把这次摸牌顶掉、下次要等
    4 张之后（碰也要推后 1~3 张，视出牌者座次）。所以"吃进来再打一张、仍是爆头"是
    拿一个必胡去换一个不确定的延后 —— 纯亏。

    无财神不可能"任意摸即胡"（13 张无白至多单钓）→ 先按白预筛，省掉 34 次判胡。
    """
    if BAI not in conc_ids:
        return False
    return win_any_draw(conc_ids, list(melds or []))


@dataclass(frozen=True)
class ClaimCtx:
    """他人出牌窗口本座的一次可碰/吃/杠评估。conc = 13-3M 暗牌（不含被提出张）。"""
    conc: tuple                     # 牌码 str
    melds: tuple                    # {kind, tiles:[codes]}
    tile: int                       # 被提出张 id
    visible: tuple                  # 34 已亮出计数（不含自己暗牌）
    wall_remaining: int
    tail: int
    catch_play: bool
    up_player: bool                 # 出牌者为本座上一家（只有它可吃）
    chi_count: int                  # 已有 chi 摊数
    # 本局本座是否为庄（与 base.HuCtx.is_dealer 同语义）。v5 §3 的庄家豁免用：
    # 庄胡 ×8 求稳，不做「转单骑」这类投机（用户 2026-09-16）。默认 False =
    # 不豁免，旧调用方（未填该字段）行为逐字节不变。
    is_dealer: bool = False
    # v6 策略实例（`SmartV6Policy` 经 `decide_claim` 注入）。默认 None → 全部 v6 分支关闭，
    # v3/v5 与引擎自建的 ctx 行为逐字节不变。
    v6: object = None


@dataclass(frozen=True)
class GangCtx:
    """自家回合（摸后 14-3M）的一次杠评估。candidates = 引擎按旧优先级排好的合法杠。"""
    conc: tuple                     # 牌码 str，14-3M（含刚摸）
    melds: tuple
    visible: tuple                  # 34 已亮出
    wall_remaining: int
    tail: int
    catch_play: bool
    candidates: tuple               # ((kind, code), ...) kind ∈ gang_an/gang_bu
    # 本局本座是否为庄（与 HuCtx.is_dealer 同语义）。v6/v8 的杠门要按
    # `k1_allowed`（白数 × 墙深 × 庄闲）分档，故需要它。默认 False = 不豁免，
    # 旧调用方（未填该字段）行为逐字节不变。
    is_dealer: bool = False
    # v6 策略实例（`SmartV6Policy.decide_gang` 注入）。默认 None → v6 分支全关。
    v6: object = None


# ---- 基础工具 ----

def _ids(codes) -> list[int]:
    return parse(list(codes))


def _code(i: int) -> str:
    return ids2codes([i])[0]


def chi_consumes(discard_code: str, conc_codes) -> list[tuple[str, str]]:
    """他人打出 discard_code 时，手牌能与之凑成顺子的“另两张”付张候选（可吃组合）。

    字牌/白不可吃；顺子仅在万/筒/条内。只返回从手牌付出的两张。
    """
    t = parse([discard_code])[0]
    if suit_of(t) is None:
        return []
    lo, hi = _SUITS[suit_of(t)]
    c = counts(parse(list(conc_codes)))
    out = []
    for low in range(max(lo, t - 2), min(t, hi - 2) + 1):
        run = [low, low + 1, low + 2]
        if t not in run:
            continue
        others = [x for x in run if x != t]
        if all(c[x] >= 1 for x in others):
            out.append(tuple(ids2codes(others)))
    return out


def _is_ryanmen(a: int, b: int) -> bool:
    """付张两枚是否构成“两面好型”(23~78 顺搭)：邻张、且不在边 (12/89)。

    远态 chi 用它：吃两面会把好型做死、浪费日后自摸/再吃机会 → 远态不吃；
    愚形(坎张 46/79、边张 12/89)无此顾虑 → 远态也能吃。
    """
    lo, hi = sorted((a, b))
    return hi - lo == 1 and lo % 9 not in (0, 7)


# ---- 共用纪律谓词（net 与 sim 同一套口径）----

def left_unseen(conc_codes, visible: tuple, tile: int) -> int:
    """该张还剩几张未亮/未握：4 - 已亮出 - 自手。绝张=0。"""
    return 4 - visible[tile] - _ids(conc_codes).count(tile)


def trip_no_white(conc_codes) -> bool:
    """手中是否有自然刻（≥3 同非白）且无白板——护七对时的“可碰例外”判据。"""
    c = counts(parse(list(conc_codes)))
    return any(n >= 3 for i, n in enumerate(c) if i != BAI) and c[BAI] == 0


def peng_allowed(conc_codes, melds, visible: tuple, tile: int) -> bool:
    """绝张不碰 + 护七对门槛（口径 = sim/game 与 net/game_loop 的 _peng_allowed）。"""
    if left_unseen(conc_codes, visible, tile) <= 0:
        return False
    if melds:
        return True
    if seven_guard_on() and seven_committed(_ids(conc_codes)):
        return trip_no_white(conc_codes)
    return True


# ---- 旧口径（base Policy 默认 / 无 decide_* 鸭子策略的引擎兜底）----

def legacy_claim(ctx: ClaimCtx) -> dict | None:
    """旧口径：仅 碰/明杠，无吃。= sim/game._scan_claim 与 net/game_loop._try_claim。"""
    n = _ids(ctx.conc).count(ctx.tile)
    if n < 2 or len(ctx.melds) >= 4:
        return None
    if n >= 3:
        # 明杠受“牌底禁杠”约束；net 旧行为不查墙深 → 引擎以极大墙深传入即可复现。
        if ctx.wall_remaining > ctx.tail:
            return {"action": "gang_ming", "tile": _code(ctx.tile)}
        return None
    if peng_allowed(ctx.conc, ctx.melds, ctx.visible, ctx.tile):
        return {"action": "peng", "tile": _code(ctx.tile)}
    return None


def legacy_gang(ctx: GangCtx) -> dict | None:
    """旧口径：暗杠>补杠，取引擎序首候选。"""
    if not ctx.candidates:
        return None
    kind, code = ctx.candidates[0]
    return {"kind": kind, "tile": code}


# ---- 牌效小工具 ----

def _remove(hand_ids: list[int], tile: int, k: int) -> list[int]:
    out = list(hand_ids)
    for _ in range(k):
        if tile in out:
            out.remove(tile)
    return out


def _best_after_discard(hand_ids: list[int], melds) -> tuple[int, int | None]:
    """14-3M 手 → 弃一张（不弃财神）的最佳向听 (best, 该弃张 id)。"""
    best = 8
    pick = None
    want = 13 - 3 * len(melds)
    for d in sorted(set(hand_ids)):
        if d == BAI:
            continue
        h = list(hand_ids)
        h.remove(d)
        if len(h) != want:
            continue
        s = shanten(h, melds).best
        if s < best:
            best, pick = s, d
    return best, pick


def _best_after_meld(conc_ids: list[int], melds2) -> tuple[int, list[int] | None]:
    """评估“已成新面子、手牌已扣付张、还需弃一张”后的最优 13-3(M+1) 手。

    conc_ids = 13-3M 扣掉付张后的手（11-3M），melds2 = 含新面子的完整 melds。
    返回 (best_shanten, 对应的 13-3(M+1) ids)。
    """
    best = 8
    best_h = None
    for d in sorted(set(conc_ids)):
        if d == BAI:
            continue
        h = list(conc_ids)
        h.remove(d)
        if len(h) != 13 - 3 * len(melds2):
            continue
        s = shanten(h, melds2).best
        if s < best:
            best, best_h = s, h
    return best, best_h


def _wait_value(conc_ids: list[int], melds, visible: tuple) -> int:
    """13-3M 听牌态的听牌质量（听张剩余之和）；非听态 = 0。"""
    if shanten(conc_ids, melds).best != 0:
        return 0
    own = counts(conc_ids)
    return sum(max(0, 4 - visible[w] - own[w])
               for w in tenpai_waits(conc_ids, melds))


def _env_int(name: str, default: int) -> int:
    """读整型 env 覆盖（坏值回落默认，不让一个笔误掀桌）。"""
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _tenpai_retune_enabled() -> bool:
    """听牌态副露是否允许「仅换听（爆头 tier 不变）」—— 用户 2026-10-01 口径，默认开。

    实证（真服 `a_0188fa30ef04` b2 第2局）：`99w45668b11789t白` 已是听牌
    （听 `9w/7b/1t/白`，存量 10）；上家打 `7b` 时**吃它付 `6b/8b`、弃 `9t`**
    换成 `9w/1t/6t/9t/白` **五面听、存量 15（+5）**。旧口径只认「爆头 tier 改善」，
    连比都不比就 `return False`，把这一手判成「过」。

    `HZ_V6_TENPAI_RETUNE=0` 回旧口径。
    """
    # 默认开（2026-10-01）。门槛 = 听口至少多 `HZ_V6_RETUNE_LOSS`(=2) 张：
    #   +5 / +7 张的换听放行（真服实证）；+1 张的小幅同级仍拦。
    # `HZ_V6_TENPAI_RETUNE=0` 回旧口径（听牌态只认爆头 tier 改善）。

    # `HZ_V6_TANKI_NEEDS_WHITE`（默认开）：无白时不做「副露转单骑」，按听口切。
    return os.environ.get("HZ_V6_TENPAI_RETUNE", "1") != "0"


def _retune_loss_budget() -> int:
    """v6 听牌态副露允许的**听口枚数损失上限**（用户 2026-09-30 口径，默认 2）。

    0 = v3 `_retune_ok` 的严格口径（一枚都不许掉）；调大 = 允许拿更多听口宽度
    去换爆头 tier / 单骑转化。见 `_v6_candidate_accepted` 里那段注释。
    """
    return _env_int("HZ_V6_RETUNE_LOSS", 2)


def _open_hand(conc_ids: list[int], melds, paid: list[int],
               meld: dict) -> tuple[int, list[int] | None]:
    """在 13-3M 手 open paid 付张成 meld，返回 _best_after_meld 结果。"""
    base = list(conc_ids)
    for p in paid:
        if p in base:
            base.remove(p)
        else:
            return 8, None
    return _best_after_meld(base, melds + [meld])


def _reaches_baotou(conc_ids: list[int], melds, paid: list[int],
                    meld: dict) -> bool:
    """开 meld（付 paid）后，弃一张非财神能否到"摸任意即胡"（爆头）。

    与 _open_hand 不同：不只看 _best_after_meld 挑出的单条弃法（同向听里排序第一的
    未必是爆头弃法），而是看**是否存在一条弃法**让 13-3(M+1) 手成爆头——真实弃牌侧
    _pick_discard 在 best==0 里会优先选爆头弃法，所以开这副露后确实能站上爆头。
    """
    base = list(conc_ids)
    for p in paid:
        if p not in base:
            return False
        base.remove(p)
    melds2 = melds + [meld]
    want = 13 - 3 * len(melds2)
    for d in sorted(set(base)):
        if d == BAI:
            continue
        a = list(base)
        a.remove(d)
        if len(a) != want:
            continue
        if win_any_draw(a, melds2):
            return True
    return False


def _ming_gang_ok(conc_ids: list[int], melds: list[dict], tile: int) -> bool:
    """claim 窗口“明杠别人第 4 张”的判据 —— 与自家回合补杠(value_gang gang_bu)同口径：

    **已听(0 向听) 才杠，且杠后(把手中 3 张全上、记 1 组杠面子)仍听才杠** —— 即杠张必须是
    已成面子/不承载听牌，收这根 ×2 杠番 + 杠上补摸才不拆听。爆头/财飘态(任意即胡 ⊂ 0 向听)
    自动满足：杠后仍任意即胡 → 杠上补摸必胡(杠上花×爆头)。
    第二句同时拦“杠张其实承载听牌(跨 顺+对 复用，如 456+55 里的三张 5b)”——那种杠会拆听。
    """
    if conc_ids.count(tile) < 3:
        return False
    if shanten(conc_ids, melds).best != 0:          # 已听才杠（同补杠 S_keep==0）
        return False
    base = list(conc_ids)
    for _ in range(3):
        base.remove(tile)
    melds2 = list(melds) + [{"kind": "gang_ming", "tiles": [ids2codes([tile])[0]] * 4}]
    return shanten(base, melds2).best == 0          # 杠后仍听（同“抽掉第 4 张仍听”）


def ming_gang_claim(ctx: ClaimCtx) -> dict | None:
    """他人出牌窗口的明杠决策：持 ≥3 张、非抓打圈、墙底外、已听且杠后仍听 → gang_ming。

    无 → None（交回碰/吃/过判断）。net/sim 共用（legacy 仍无条件明杠=对照）。
    """
    if ctx.catch_play or ctx.tile == BAI or len(ctx.melds) >= 4:
        return None
    if ctx.wall_remaining <= ctx.tail:              # 牌底禁杠（net 传 1/0 恒过，服务端兜底 409）
        return None
    ids = _ids(ctx.conc)
    if ids.count(ctx.tile) < 3:
        return None
    if not _ming_gang_ok(ids, list(ctx.melds), ctx.tile):
        return None
    return {"action": "gang_ming", "tile": _code(ctx.tile)}


# ---- Smart 决策（P3b 口径）----

def value_claim(ctx: ClaimCtx) -> dict | None:
    """Smart 副露决策（用户口径 2026-09-12：**全牌效，吃碰不看向听**）：

    - **暗刻(手 3 张) + 别家打第 4 张**：能明杠就明杠（杠后仍听才杠）；否则收成明刻碰，
      多出的那张留手当浮张——只要**不退向听**（不劣）就碰。
    - **对子(n==2) + 别家打第 3 张**：能碰就碰（明刻=补杠种子）；绝张不碰；
      能吃碰去爆头 → 一定碰（先于绝张启发式）；其余只要不退向听就碰。
    - **吃**：有得吃就吃（严格推进/两面好型远态不吃/听牌态非爆头不吃 三个门已全部取消），
      只保留**退向听不吃**。
    - **听牌态不得拿唯一摸牌机会换副露**（用户 2026-09-12）：吃只可能来自上家，而那时正是
      你马上要摸牌的时点；吃了就把这次摸牌顶掉、下次要等 4 张之后（碰同理）。所以听牌态
      副露后必须仍摸得到牌（活墙 ≥4），否则不吃不碰 —— 保住那次自摸机会。
      **明杠豁免**（杠后立刻补摸，不占摸牌机会）；**非听牌不受限**（还没到能胡的形）。
    - **追爆头类副露需有摸牌机会**：吃碰是为了"进任意即胡听"时，须 `has_draw_chance`
      （活墙 ≥4，还能轮到自己摸）——否则进爆头听也是白搭。

    纪律（不变）：财神不可碰吃 / 抓打圈不 claim / 吃只上家且 ≤2 摊 / 承诺七对不 open。
    ``HZ_CLAIM_LIMITS=1`` 恢复旧门控（消融对照臂）。
    """
    conc_ids = _ids(ctx.conc)
    melds = list(ctx.melds)
    tile = ctx.tile
    v6 = getattr(ctx, "v6", None)          # v6 策略实例；None = 全部 v6 分支关闭
    n = conc_ids.count(tile)
    full = full_claim()
    can_draw = has_draw_chance(ctx)

    if tile == BAI or ctx.catch_play or len(melds) >= 4:
        return None
    if n < 2 and not (ctx.up_player and ctx.chi_count < 2 and suit_of(tile) is not None):
        return None                      # 无碰/吃可能 → 过
    # 护七对闸门（**默认关**，HZ_SEVEN_GUARD=1 恢复）：承诺七对则任何 open 都杀七对 → 过。
    # 关掉后纯按牌效——七对向听更优时由 _accept_open 的退向听守卫自然保住。
    if seven_guard_on() and not melds and seven_committed(conc_ids):
        return None

    s0 = shanten(conc_ids, melds).best
    # 听牌态"别拿唯一摸牌机会换副露"（用户 2026-09-12）：
    # **吃只可能来自上家**，而那时正是你马上要摸牌的时点 —— 不吃就轮到你摸（活墙 ≥1 即有），
    # 吃了则把这次摸牌顶掉、下次摸牌要等 4 张之后（3 家各摸一张才轮回自己）。碰同理：
    # 副露后必经 s+1/s+2/s+3 三家摸牌才轮到自己。所以副露后仍要摸得到牌才值得副露：
    # 活墙 ≥4（= `has_draw_chance`）。听牌态若达不到，副露等于断掉唯一的自摸机会 → 不吃不碰。
    # **明杠豁免**：杠后立刻补摸，不消耗摸牌机会（见上面 n>=3 分支先返回）。
    # 非听牌不受此限 —— 本来也还没到能胡的形，副露推进牌效为先。
    tenpai_no_meld = (s0 == 0 and not can_draw)
    # 已在爆头听 → 不吃不碰（明杠豁免，见下）。理由见 already_baotou 的 docstring：
    # 吃只来自上家、不吃就立刻轮到自己摸且必胡，吃了等于把必胡换成延后。
    baotou_now = already_baotou(conc_ids, melds)

    # ---- 暗刻(n==3，别家打第 4 张)：能明杠就明杠；否则先碰（留张浮张） ----
    if n >= 3:
        if ctx.wall_remaining > ctx.tail and _ming_gang_ok(conc_ids, melds, tile):
            return {"action": "gang_ming", "tile": _code(tile)}   # 已听 & 杠后仍听
        # **明杠不占摸牌机会**（杠后立刻补摸，且补摸必胡=杠上花+爆头），故不受 baotou_now 限制
        if baotou_now or tenpai_no_meld:
            return None
        if full or s0 >= 1:
            meld2 = {"kind": "peng", "tiles": [_code(tile)] * 3}
            s_a, h_a = _open_hand(conc_ids, melds, [tile, tile], meld2)  # 拿 2 留 1 当浮张
            if h_a is not None and s_a <= s0:          # 不退向听(不劣)就碰
                return {"action": "peng", "tile": _code(tile)}
        return None                      # 碰后退向听 → 过（不白碰）

    # ---- 对子(n==2，别家打第 3 张)：能吃碰去爆头一定碰；否则不退向听就碰 ----
    if n == 2:
        if baotou_now or tenpai_no_meld:
            return None
        meld2 = {"kind": "peng", "tiles": [_code(tile)] * 3}
        # 能吃碰去爆头 → 一定碰（先于绝张等启发式，用户口径）；但要有摸牌机会才算数
        if can_draw and _reaches_baotou(conc_ids, melds, [tile, tile], meld2):
            return {"action": "peng", "tile": _code(tile)}
        s_a, h_a = _open_hand(conc_ids, melds, [tile, tile], meld2)
        if left_unseen(ctx.conc, ctx.visible, tile) <= 0:
            # §6 绝张**不硬拒**：绝张只降低「补杠」价值，不该阻止当前副露本身的
            # 结构/爆头收益（`bugs/pengcuo.txt` 的 `8w` 那手就是绝张 —— 但那是**死对子**，
            # 碰掉它未必坏）。仅当碰后爆头潜力明确变好时才放行，否则维持 v3 的「绝张不碰」。
            if not (v6 is not None and getattr(v6, "peng_gate_enabled", False)
                    and h_a is not None
                    and _tier_gain(conc_ids, melds, h_a, melds + [meld2],
                                   ctx.visible)):
                return None
        if h_a is not None and _accept_open(conc_ids, melds, ctx.visible,
                                            s_a, h_a, len(melds) + 1,
                                            allow_same_shanten=True,   # 同级(不退向听)也收
                                            draw_chance=can_draw):
            return {"action": "peng", "tile": _code(tile)}

    # chi：全牌效——退向听不吃，其余都吃（两面好型远态不吃 / 听牌态非爆头不吃 已取消）
    if ctx.up_player and ctx.chi_count < 2 and suit_of(tile) is not None:
        if baotou_now or tenpai_no_meld:
            return None                  # 已在爆头听/摸不到牌 → 保住这次摸牌，不吃
        # §2 v6：吃法**跨吃法比较**（v3 是「首个通过就 return」，从不比较）
        best = None
        for paid in chi_consumes(_code(tile), ctx.conc):
            pay_ids = [parse([c])[0] for c in paid]
            tiles3 = sorted([tile] + pay_ids)
            meld2 = {"kind": "chi", "tiles": [_code(i) for i in tiles3]}
            act = {"action": "chi", "tile": _code(tile), "consumes": [c for c in paid]}
            if can_draw and _reaches_baotou(conc_ids, melds, pay_ids, meld2):
                return act               # 副露即进爆头听 = 升级，任何口径都直接收
            if (not full) and _is_ryanmen(pay_ids[0], pay_ids[1]) and s0 >= 2:
                continue                 # 旧门控：吃两面 = 把两面好型拆死 → 远态不吃
            s_a, h_a = _open_hand(conc_ids, melds, pay_ids, meld2)
            if h_a is None:
                continue
            if not _accept_open(
                    conc_ids, melds, ctx.visible, s_a, h_a, len(melds) + 1,
                    allow_tenpai_retune=full,
                    strict_retune=full,     # 全牌效：听牌态换听须**严格变宽**（不吃零收益）
                    # §1 v6：非听牌态同级也收 —— 但**只在朝爆头/单骑靠**时
                    # （用户原话「往往也可以副露去改善形状，但**要注意副露的必要性**」）
                    allow_same_shanten=bool(
                        v6 is not None and getattr(v6, "open_same_enabled", False)
                        and s0 != 0
                        and _open_worth_it(conc_ids, melds, h_a, melds + [meld2],
                                           ctx.visible)),
                    draw_chance=can_draw):
                continue
            if v6 is None or not getattr(v6, "chi_best_enabled", False):
                return act                   # v3/v5：首个通过即返回
            key = _chi_key(h_a, melds + [meld2], ctx.visible)
            if best is None or key > best[0]:
                best = (key, act)
        if best is not None:
            return best[1]
    return None


def _v6_candidate(ctx: ClaimCtx, act: dict, paid: list[int], meld: dict):
    """评估一个 v6 吃/碰候选，返回 (action, 弃张code, 排序key) 或 None。"""
    from hzbot.strategy.smart import (_breaks_pair, _breaks_trip,
                                      _connection_score, _eff_total,
                                      _pick_discard_v6, _pick_discard_v8)

    ids = _ids(ctx.conc)
    rem = list(ids)
    for p in paid:
        if p not in rem:
            return None
        rem.remove(p)
    melds2 = list(ctx.melds) + [meld]
    visible = list(ctx.visible) if ctx.visible else [0] * 34
    # ★ 2026-10-04（用户口径，B 方案）：**副露后的切牌与「摸牌后」用同一条规则**。
    # 此前这里恒调 `_pick_discard_v6` ⇒ smart8 的副露后切牌走的是 **v6 老键**
    # （听牌键第一位是 `(-爆头tier, 摸张)`，即 `tier1`/`n1` 排在进张 `eff1` **前面**），
    # 于是出现「拆雀头保爆头、丢听口」—— 与 v8 摸牌后的口径不一致，是**第三套逻辑**
    # （真服 `a_0188fa30ef04_r1_b0_t0` 第1局：副露后手 `1w3w2b2b7b8b9b白`，
    #   v6 键选 `弃2b`（听口 9 / 爆头摸张 3），v8 与玄武都选 `弃1w`（听口 19 / 爆头摸张 2））。
    # v8 的弃牌链本就**把爆头降进带内、听口才是唯一有权淘汰的维度**
    # （见 `_pick_discard_v8` docstring 与 DISCARD_CHAIN.md §2.1）⇒ 正是要的「听口优先」。
    # ⚠️ v6 分支**逐字不动**（`claim_tiebreak` 是 v6 专有参数）—— 保证 v6 线上行为不变。
    eff = ctx.v6._discard_eff() if hasattr(ctx.v6, "_discard_eff") else "v6"
    if eff == "v8":
        hold = protected_tiles(ids2codes(rem), melds2, protect_all_quads=True)
        d = _pick_discard_v8(rem, melds2, visible, hold=hold,
                             shape=getattr(ctx.v6, "shape_key", True), v8=ctx.v6)
    else:
        d = _pick_discard_v6(rem, melds2, visible, v6=ctx.v6,
                             claim_tiebreak=True)
    if d is None or d not in rem:
        return None
    after = list(rem)
    after.remove(d)
    dcode = ids2codes([d])[0]
    # ★ 2026-10-06（用户口径）：**即将切出的 `d` 必须计入「已现」** —— 它马上要进自己的
    #   牌河，不可能再被自己摸到。`visible`（= 四家牌河 + 四家副露，含自家，与真服 `_pub`
    #   同源）是**切牌前**的快照，那张牌此刻还没落地，于是「切后」局面被算成「这张牌还剩
    #   满 4 张」。真服 `a_132ad955fdbd_r1_b9_t0` 第5局（座3 `345b 45w 44t` + `chi123t`
    #   + `peng999b`，上家打 `3w`）：弃 `3b` 后听 `3b/6b/白`，`3b` 被记成 4 枚 → 听口
    #   9→11（+2）⇒ 恰好压线过 `_retune_loss_budget`；**实为 3 枚**（自己刚切一张）→
    #   9→10（+1）⇒ 本该直接拒收。这一手「吃掉 `45w` 两面搭子升成面子、再把已成型的
    #   `345b` 拆回 `4b5b` 搭子」，面子的块构成原地不动，只换了听口，却要付出一副露 +
    #   放弃自己那一次摸牌（吃 = 用上家的弃张替换自己的摸牌）。
    vis_after = list(visible)
    vis_after[d] += 1

    # 白富余飘优先：副露后切一张白仍任意即胡。
    if rem.count(BAI) > 0:
        drift_hand = list(rem)
        drift_hand.remove(BAI)
        if win_any_draw(drift_hand, melds2):
            return act, "白", (100, 0, 0, 0, 0)

    sh1 = shanten(after, melds2).best
    if win_any_draw(after, melds2):
        return act, dcode, (99, 0, 0, 0, 0)
    tier1, n1 = _baotou_tier_visible(after, melds2, vis_after)
    eff1 = _eff_total(after, melds2, vis_after)
    sh0 = _claim_shanten(ids, list(ctx.melds))          # ★ 七对远态用面子手向听
    tier0, _ = _baotou_tier_visible(ids, list(ctx.melds), visible)
    shape_decomp = getattr(ctx.v6, "shape_decomp", False)
    if (_breaks_pair(d, after, shape_decomp)
            or _breaks_trip(d, after, shape_decomp)) and not (
            sh1 < sh0 or tier1 < tier0):
        return None
    if (left_unseen(ctx.conc, ctx.visible, ctx.tile) <= 0
            and ctx.wall_remaining - ctx.tail < 32
            and not (sh1 < sh0 or tier1 < tier0)):
        return None
    key = (-sh1, -tier1, n1, eff1, _connection_score(after))
    return act, dcode, key


def _baotou_tier_visible(conc_ids, melds, visible):
    from hzbot.strategy.ev import baotou_tier

    return baotou_tier(conc_ids, melds, visible)



def _back_to_own_meld(d, paid) -> bool:
    """副露后要切的 `d`，与**付出去的那两张**是否构成一个完整面子 —— 是 ⇒ 白开。

    用户 2026-10-05 口径：**「用一副『原来就是面子』的牌去副露，再把面子剩下的那张打出去」**。
    三个范例（自摸已成型的面子被拆成明面子 + 一张废牌）：

    | 手里原本 | 副露                     | 剩下 | |
    | -------- | ------------------------ | ---- | - |
    | `789`  | 吃 6 付 `7,8` → 明 `678` | `9` | 吃6打9 |
    | `678`  | 吃 6 付 `7,8` → 明 `678` | `6` | 吃6打6 |
    | `666`  | 碰 6 付 `6,6` → 明 `666` | `6` | 碰6打6 |

    ⚠️ 判据是 **`d` + 付张**（不是 `d` + 明面子的三张）—— 后者会把 `4b`+`567b`→`456b`
    也误判成白开（`4b` 本是手里另一张，不在被拆的那副里）。
    ⚠️ **不是** 3/6/9 立直「筋牌」—— 那个会误伤 `6679w45799b78t白白` 打 `6b`
    期望吃 6b 后弃 `9b` 那手。
    """
    s = sorted(list(paid) + [d])
    if len(s) != 3:
        return False
    if s[0] == s[1] == s[2]:                       # 刻子（碰 6 付 6,6 打 6）
        return True
    return (suit_of(s[0]) is not None
            and suit_of(s[0]) == suit_of(s[1]) == suit_of(s[2])
            and s[1] == s[0] + 1 and s[2] == s[1] + 1)      # 顺子（吃 6 付 7,8 打 9 / 打 6）


def _claim_shanten(conc_ids, melds) -> int:
    """副露判据里用的**基准向听**：七对**远态**时不按七对的向听数算。

    用户 2026-10-05 口径：**七对的 2 向听（4 对子）比面子手的 2 向听本身就更远**
    （七对要凑齐 7 对、只能自摸，面子手 2 向听却有大量进张与副露加成）。
    拿 `min(normal, seven)` 当基准，会让"**碰掉七对、走面子手**"看起来像**退向听**
    或**亏进张** ⇒ 副露被白拒。

    真服 `a_2b89273b4d89` b9 第 3 局：`11225889w3566b南`（4 对子）
      · `best=2`（来自七对）/ `normal=3`（面子手）/ `seven=2`
      · 碰 1w 弃南后 `normal=2` ⇒ 用 **normal** 基准是 `2 < 3` **严格推进** ✓
      用 best 基准则是 `2 == 2`、再撞"进张 −1"那条门 ⇒ 误拒（玄武碰了）。

    ⚠️ **七对近态（`seven <= 1`，一向听 / 听牌）必须保持 `best`** —— 那时开手清
    是真断掉一条路，七对保护必须原样生效。所以只在 `seven >= 2` 时改用 `normal`。
    （`seven is None` = 七对已不可能，`best` 本来就等于 `normal`，无需处理。）
    """
    s = shanten(conc_ids, melds)
    if s.seven is not None and s.seven >= 2:
        return s.normal
    return s.best


def _v6_candidate_accepted(ctx: ClaimCtx, after, melds2, vis_after=None) -> bool:
    """副露后这一手能不能收。

    `vis_after`：**切后**的「已亮出」计数 —— 调用方须把即将切出的那张计入（见
    `_v6_candidate` 里 2026-10-06 那段注释）。默认 `None` = 退回切牌前的 `ctx.visible`
    （旧调用方行为不变，但会**高估**那一张的存量）。
    """
    from hzbot.strategy.smart import _eff_total

    ids = _ids(ctx.conc)
    melds = list(ctx.melds)
    visible = list(ctx.visible) if ctx.visible else [0] * 34
    v_after = list(visible) if vis_after is None else list(vis_after)
    sh0 = _claim_shanten(ids, melds)                    # ★ 七对远态用面子手向听
    sh1 = shanten(after, melds2).best
    if sh1 > sh0:
        return False
    tier0, n0 = _baotou_tier_visible(ids, melds, visible)
    tier1, n1 = _baotou_tier_visible(after, melds2, v_after)
    eff0 = _eff_total(ids, melds, visible)
    eff1 = _eff_total(after, melds2, v_after)
    if sh1 < sh0:
        return True
    if sh0 == 0:
        # 已听牌时的副露（吃/碰）满足其一即可：
        #   ① 直接改善爆头 tier；或
        #   ② **听口不变差**（换听）—— 用户 2026-10-01 口径。
        # 枚数含财神通道、按 `ukeire` 的成胡判定（`555t+6t` 摸 `4t/7t` 会重读成
        # `456t/567t + 55t`，不能用「单骑那一张」当听口 —— 那是错的，踩过）。
        loss = (_wait_value(ids, melds, visible)
                - _wait_value(after, melds2, v_after))
        if tier1 < tier0:
            # ★ 2026-10-04（用户口径）：**无白也走交换律**。
            #   原先这里是 `tier1 < tier0 and (not tanki_needs_white or 白>0)` ——
            #   无白时把整条路封死，理由是"单骑只有摸到白才能爆头 = 纯损进张"。
            #   但那是个 **blanket 假设**，实测有反例：真服 `a_1e73456cdb35_r1_b1_t0`
            #   第7局 `2w3w4w5w6w7w5b5b6b8b`+peng:888w，**碰前已听**（听口 8），
            #   碰 5b + 弃 8b → tier 2→1、摸张 0→4、听口 8→7（**只损失 1 张**）、白=0
            #   —— 交换律 `4 ≥ 1` 本就该放行，是白门把它挡了。
            #   `tanki_needs_white` **仍管弃牌侧**（无白时关掉三个等待罚项，见
            #   `smart.py` 的 `_needs_white`）—— 那是"弃哪张"的问题，与这里不同，本次不动。
            # 爆头 tier 降 **且摸张变多** = 实打实的爆头升级 → 不为听口损失设限。
            # 真服 `a_0188fa30ef04` b8 第6局：`2245w56789t白`+吃123w（已听 3w/6w/4t/7t/白，
            # 存量 17、爆头 tier2/摸张0），上家打 **6w（正是听张）** → 吃 6w 付 4w5w、
            # 弃 2w → 听 2w/4t/7t/白（存量 13，−4）但 **tier1/摸张 10** —— ±2 的门把它拦了。
            # 交换率：**爆头摸张的增量 ≥ 听口损失** 才收（两例定的界）：
            #   吃 6w（该吃）：损失 4 / 爆头摸张 +10 → 10 ≥ 4 ✓
            #   宽听被碰成单骑（该拦）：损失 5 / 爆头摸张 +4 → 4 < 5 ✗
            if (n1 - n0) >= loss:
                return True
            return loss <= _retune_loss_budget()      # ① 拿一点听口换爆头 tier
        if _tenpai_retune_enabled():
            # ② 换听：听口要**多出至少 `RETUNE_LOSS_BUDGET` 张**才值得开手清。
            # 门槛 2 的来由（三例真服/回归手）：
            #   +7 张（`3355667w3378t白白` 打 4w）→ 吃；
            #   +5 张（`a_0188fa30ef04` b2 4 面听→5 面听）→ 吃；
            #   +1 张（`12333w5678b北北白白` 打 4w）→ **仍拦**（小幅同级不值得开）。
            return loss <= -_retune_loss_budget()
        # 旧口径：已听牌时同级改听必须直接改善爆头 tier；仅多几张普通听口不值得副露。
        return False
    if tier1 < tier0:
        return True
    if tier1 == tier0:
        # ⚠️ 2026-10-01：**进张只多 1 张不算改善** —— 副露要付门清 + 一次摸牌机会，
        # 门槛与听牌态换听同源（`HZ_V6_RETUNE_LOSS` = 2）。
        # 用户：「不进向听、也没改善进张枚数，就不该吃」。
        # 真服 `a_0188fa30ef04` b5 第4局 `56789w335b3478t白` 打 9w：
        # 吃 9w 付 7w8w 后向听仍 1、进张 25→26（+1）→ 旧门放行，实际等于白开一次副露
        # （吃掉 9w 又把手里那张 9w 打回去）。
        if n1 > n0 or eff1 >= eff0 + _retune_loss_budget():
            return True
        # 到这里 eff1 < eff0 + budget。分两段判（2026-10-05 修正）：
        if eff1 != eff0:
            # ★ 进张**变了但没够 budget** —— 变少（`< eff0`）或**只多 1 张**（`eff0 < eff1`）——
            #   都**不算改善**，仍不收。
            #   ⚠️ 这一条是用户 2026-10-01 的口径，原来写在上一行（`if eff1 < eff0`），
            #   我 2026-10-05 加"持平就收"时把**只多 1 张**那半段漏到了 `return True` 里 ⇒
            #   把 `56789w335b3478t白` + 打 9w 那手翻成了「吃」。
            #   吃 9w 付 7w8w 后向听仍 1、进张 **25→26（+1）** ⇒ 白开一次副露
            #   （而且吃了**只能切回 9w**，见 `value_claim_v6` 的白开门）。
            #   注：`n1 > n0`（爆头摸张变多）在上面已经放行了，所以这里不误伤爆头升级。
            return False
        # eff1 == eff0：**严格持平**才收 —— 原版还要求 `best_bonus(after) > best_bonus(ids)`
        # （形状必须变好），于是"向听/爆头/进张全平、只是形状分不涨"的**纯开手副露被一律拒**。
        # 实测「他要我们没要」60 手里约 30 手死在那一行，且全是闲家/早旬。
        # `HZ_V6_OPEN_NEEDS_SHAPE=1` 回到旧口径。
        if os.environ.get("HZ_V6_OPEN_NEEDS_SHAPE", "0") == "1":
            return blocks.best_bonus(after) > blocks.best_bonus(ids)
        return True
    return False


def _claim_candidates(ctx, conc_ids=None, tile=None):
    """该副露窗口的合法候选 → ``[(act, paid_ids, meld), ...]``（碰 + 吃）。

    `value_claim_v6` 与 `any_claim_reaches_tenpai` **共用同一份枚举** —— 两处各写一遍
    迟早会漂移（副露口径的坑踩过太多次）。
    """
    conc_ids = _ids(ctx.conc) if conc_ids is None else conc_ids
    tile = ctx.tile if tile is None else tile
    out = []
    if conc_ids.count(tile) >= 2:
        out.append(({"action": "peng", "tile": _code(tile)}, [tile, tile],
                    {"kind": "peng", "tiles": [_code(tile)] * 3}))
    if (ctx.up_player and ctx.chi_count < 2 and suit_of(tile) is not None
            and getattr(ctx.v6, "enable_chi", True)):
        for paid in chi_consumes(_code(tile), ctx.conc):
            pay_ids = [parse([c])[0] for c in paid]
            tiles3 = sorted([tile] + pay_ids)
            out.append(({"action": "chi", "tile": _code(tile),
                         "consumes": [c for c in paid]},
                        pay_ids, {"kind": "chi", "tiles": [_code(i) for i in tiles3]}))
    return out


def any_claim_reaches_tenpai(ctx) -> bool:
    """该副露窗口里，是否存在一种吃/碰（+随后一次弃张）把**未听牌**的手打到**听牌**（向听 0）。

    用途：`SmartV6Policy.decide_claim` 的 §7 七对保护（**2026-10-04 用户口径**）——
    保护只该保**已经听牌的七对**（开手清确实破坏了那一路），**不该拦"还在半路、
    这一手副露正好能听到牌"**的手 —— 那种保护是白丢一手听。

    ⚠️ **已听牌（向听 0）恒返回 False** ⇒ 调用方的七对保护对"已听牌"**照旧生效**，
    不会影响「七对已经听牌」的情形。
    """
    conc_ids = _ids(ctx.conc)
    melds = list(ctx.melds)
    if len(melds) >= 4 or ctx.tile == BAI:
        return False
    if shanten(conc_ids, melds).best == 0:
        return False                       # 已听牌 → 不算"靠副露听到"，仍交回七对保护
    for _act, paid, meld in _claim_candidates(ctx, conc_ids):
        rem = list(conc_ids)
        if any(p not in rem for p in paid):
            continue
        for p in paid:
            rem.remove(p)
        m2 = melds + [meld]
        need = 13 - 3 * len(m2)
        for d in sorted(set(rem)):
            if d == BAI:
                continue
            after = list(rem)
            after.remove(d)
            if len(after) == need and shanten(after, m2).best == 0:
                return True
    return False


def trip4_chase_route(ctx) -> bool:
    """暗刻(手 3 张) + 别家打第 4 张、**且要走「碰、留杠」路线**吗？

    路线 ⟺ **有白 且 尚未爆头/飘财态 且 `k1_allowed` 放行**（白数 × 墙深 × 庄闲分档）。
    命中时**必须拦住入口的 `ming_gang_claim`** —— 否则它先抢明杠，碰那条路永远走不到
    （用户 2026-10-05 口径：有白是留着第 4 张走 k1 爆头 + 加杠，不是现在就杠掉）。

    其余情形（没白 / 已爆头或飘财 / k1 门不放行）一律 False → 交回原来的明杠判定。
    `HZ_V6_TRIP4=0` 恒 False（A/B 对照臂）。
    """
    if os.environ.get("HZ_V6_TRIP4", "1") == "0":
        return False
    ids = _ids(ctx.conc)
    if ids.count(ctx.tile) < 3:
        return False
    n_white = sum(1 for x in ids if x == BAI)
    if n_white == 0:
        return False                      # 没白 → 没有爆头路线，直接明杠
    if already_baotou(ids, list(ctx.melds)):
        return False                      # 已是爆头/飘财态 → 期权到手，明杠即杠爆
    from hzbot.strategy.ev import k1_allowed

    return k1_allowed(n_white, ctx.wall_remaining - ctx.tail, ctx.is_dealer)


def _quad_keep_discard(ctx, conc_ids, melds2, paid, keep_id) -> str | None:
    """「留杠碰」之后该弃哪张 —— **把留下的第 4 张显式 hold 住**，返回弃张的 code。

    与 `_v6_candidate` 的正常碰/吃路径走**同一条**弃牌入口（v8/v6 按 `_discard_eff()` 分派），
    唯一区别是 `hold` 里多塞了 `keep_id`。原因：`protected_tiles` 的门槛是
    「**浅态（≤1 向听）才保护**」，而 `n>=3` 的留杠碰常常在深态发生 ——
    真服 `a_2117008b5e35` b9 第 1 局碰「中」后是 3 向听，`protected_tiles` 返回**空集**，
    副露后的弃牌层就把刚留的补杠种子当孤张切了（**留杠白留**）。

    ⚠️ 传进来的是 **`conc_ids`（14-3M，含待弃的那张）**，本函数自己扣掉 `paid`——
    弃牌入口要的是 14-3M。**不能传 `_open_hand` 的返回值**：那是 13-3M（10 张，含它
    自己挑的弃张），再让弃牌入口扣一张会变 9 张 ⇒ 候选全被跳过 ⇒ 走 `cands[0]` 兜底、
    返回一张没算过的牌（踩过）。

    取不到合法弃张（`None` / 不在手里）→ 返回 `None`，由调用方走正常路径。
    """
    from hzbot.strategy.smart import _pick_discard_v6, _pick_discard_v8

    rem = list(conc_ids)
    for p in paid:
        if p not in rem:
            return None
        rem.remove(p)
    visible = list(ctx.visible) if ctx.visible else [0] * 34
    v6 = getattr(ctx, "v6", None)
    eff = v6._discard_eff() if hasattr(v6, "_discard_eff") else "v6"
    hold = protected_tiles(ids2codes(rem), melds2, protect_all_quads=True) | {keep_id}
    if eff == "v8":
        d = _pick_discard_v8(rem, melds2, visible, hold=hold,
                             shape=getattr(v6, "shape_key", True), v8=v6)
    else:
        d = _pick_discard_v6(rem, melds2, visible, hold=hold, v6=v6,
                             claim_tiebreak=True)
    if d is None or d not in rem:
        return None
    return ids2codes([d])[0]


def value_claim_v6(ctx: ClaimCtx) -> dict | None:
    """smart6 的统一吃/碰入口：不再回落到 v3 的普通开口决策。"""
    if ctx.tile == BAI or ctx.catch_play or len(ctx.melds) >= 4:
        return None
    if not has_draw_chance(ctx):
        return None

    conc_ids = _ids(ctx.conc)
    melds = list(ctx.melds)
    tile = ctx.tile
    n = conc_ids.count(tile)

    # ★ 2026-10-05（用户口径）：**暗刻(手 3 张) + 别家打第 4 张** → 接回 v3 那条
    #   「留杠」口径（`value_claim` 的 `n>=3` 分支），其余一律仍走 v6 评分。
    #   - **已听** → 先按**大明杠**处理（`_ming_gang_ok`：杠后仍听才杠；明杠补摸不占摸牌机会）
    #   - **没听** → 碰、**拿 2 留 1 当浮张**（那张留着将来补杠），只要不退向听
    #   为什么必须单独接回：v6 的 `_v6_candidate_accepted` 判据里**没有「杠」这个维度**
    #   （只有 shanten / 爆头 tier / 进张 eff / 听口 value / best_bonus），"留第 4 张等
    #   补杠"的价值根本算不出来。真服 `a_1e73456cdb35_r1_b2_t0` 第 2 局
    #   （`88w22279b344789t`，座2 打 2b）：碰+弃 4t 同向听（1→1），但进张 19→15，
    #   被 `eff1 < eff0` 直接拒 —— 而这正是玄武要的那一手。
    #   开关：`HZ_V6_TRIP4=0` 回到 v6 原行为（A/B 对照臂）。
    if n >= 3 and os.environ.get("HZ_V6_TRIP4", "1") != "0":
        can_draw = has_draw_chance(ctx)
        s0 = shanten(conc_ids, melds).best
        tenpai_no_meld = (s0 == 0 and not can_draw)
        bao = already_baotou(conc_ids, melds)
        chase = trip4_chase_route(ctx)          # 判据与入口拦 `ming_gang_claim` 同源
        if (not chase and ctx.wall_remaining > ctx.tail
                and _ming_gang_ok(conc_ids, melds, tile)):
            return {"action": "gang_ming", "tile": _code(tile)}
        # 明杠不占摸牌机会，故不受 baotou_now 限制；碰则要（见下）
        if bao or tenpai_no_meld:
            return None
        if full_claim() or s0 >= 1:
            meld2 = {"kind": "peng", "tiles": [_code(tile)] * 3}
            s_a, h_a = _open_hand(conc_ids, melds, [tile, tile], meld2)
            if h_a is not None and s_a <= s0:      # 不退向听（不劣）就碰
                # ★ 2026-10-05（用户口径）：碰完之后**必须把剩下的第 4 张留住**（补杠种子）。
                #   这里**不能**指望 `protected_tiles` —— 它的门槛是「浅态（≤1 向听）才保护」，
                #   而 `n>=3` 的留杠碰常常发生在**深态**：真服 `a_2117008b5e35` b9 第 1 局
                #   碰「中」后是 **3 向听** → `protected_tiles` 返回**空集** → 副露后的弃牌层
                #   把刚留的那张「中」当孤张切了（**留杠白留**，而玄武弃的是 1t）。
                #   所以在这里**直接把弃张算好**（显式 `hold={tile}`），照抄 `_v6_candidate`
                #   正常碰/吃路径的绑法，用 `_forced_discard` 交给副露后的那一次弃牌。
                dkeep = _quad_keep_discard(ctx, conc_ids, melds + [meld2],
                                           [tile, tile], tile)
                if dkeep is not None:
                    ctx.v6._forced_discard = dkeep
                    ctx.v6._forced_expect_melds = len(melds) + 1
                return {"action": "peng", "tile": _code(tile)}
        return None                                # 碰后退向听 → 过（不白碰）

    if not has_draw_chance(ctx):
        return None

    if n < 2 and not (ctx.up_player and ctx.chi_count < 2
                      and suit_of(tile) is not None):
        return None
    already = already_baotou(conc_ids, melds)
    sh0 = _claim_shanten(conc_ids, melds)               # ★ 七对远态用面子手向听

    candidates = _claim_candidates(ctx, conc_ids, tile)

    best = None
    for act, paid, meld in candidates:
        cand = _v6_candidate(ctx, act, paid, meld)
        if cand is None:
            continue
        _, dcode, key = cand
        rem = list(conc_ids)
        for p in paid:
            rem.remove(p)
        d = parse([dcode])[0]
        if d not in rem:
            continue
        after = list(rem)
        after.remove(d)
        if already and key[0] < 100:
            continue
        # ★ 2026-10-05（用户口径）：**白开门** —— 副露后要切回「刚被提出的那张」（或它同筋张）
        #   就等于"用一组面子开了手清、再把面子里的牌打回去"，净亏一次摸牌机会+门清。
        #   真服/fixture `56789w335b3478t白` + 别家打 `9w`：吃 9w 付 7w8w，手里还剩
        #   5w6w**9w** ⇒ 最好的弃张就是那张 9w ⇒ 白开。用户原话：「**这个吃了只能切 9w**」
        #   「看看是不是和他是同一张或者是筋牌，也就是一组面子直接副露用掉，切出面子中的牌」。
        #   判据：`d` 与**刚形成的面子**（`meld.tiles`）本来就构成一个完整面子 ⇒ 白开。
        #   ⚠️ 不是 3/6/9 筋牌（那个会误伤 `6679w45799b78t白白` 打 6b 期望弃 9b 那手）。
        if d in rem and _back_to_own_meld(d, paid):
            continue
        if (key[0] < 99 and shanten(after, melds + [meld]).best == sh0
                and not getattr(ctx.v6, "open_same_enabled", True)):
            continue
        # ★ 2026-10-06：切后判据的「已现」必须含**即将切出的这张 `d`**（口径与
        #   `_v6_candidate` 里同源）—— 见那里的长注释。
        vis_after = [0] * 34 if not ctx.visible else list(ctx.visible)
        vis_after[d] += 1
        if key[0] >= 99 or _v6_candidate_accepted(ctx, after, melds + [meld],
                                                  vis_after=vis_after):
            if best is None or key > best[0]:
                best = (key, act, dcode)
    if best is None:
        return None
    # ★ 2026-10-03：绑定「期望副露数」——副露没吃成时手牌副露数不变 ⇒ `decide` 里
    # 与 `want_melds` 不符 ⇒ 自动弃用预置弃张，走正常弃牌（原来只校验向听，拦不住残留）。
    ctx.v6._forced_discard = best[2]
    ctx.v6._forced_expect_melds = len(ctx.melds or ()) + 1
    return best[1]


def _tier_gain(conc_ids, melds, h_after, melds_after, visible=()) -> bool:
    """副露后「爆头潜力」是否变好（v6 §6 用）。

    比较 `ev.baotou_tier` 的 `(tier, 摸张数)`：tier 变小（更接近爆头），或 tier 相同而
    摸张数变多 → 视为变好。tier 2→2 且摸张数不增 → False（不得以此为借口乱副露）。
    """
    from hzbot.strategy.ev import baotou_tier

    t0, n0 = baotou_tier(conc_ids, melds, visible)
    t1, n1 = baotou_tier(h_after, melds_after, visible)
    return t1 < t0 or (t1 == t0 and n1 > n0)


def _open_worth_it(conc_ids, melds, h_after, melds_after, visible=()) -> bool:
    """§1 的「副露必要性」门：同向听副露只在**进张不亏**时才收。

    用户原话「往往也可以副露去改善形状，**但要注意副露的必要性**」。
    实测只用「爆头 tier 改善」当门太严：`bugs/baotou.txt` 的
    `6667w223356b78t白` 打 `1b`（Astra 吃 `2b/3b`）副露后 tier 2→2 不变，
    但进张（`_eff_total`）不亏 —— 那正是用户说的「改善形状」。

    进张（`ukeire` 的 win+advance 权重和）是 v3 的通用尺度，前后手牌都是 13−3M 可比。
    """
    from hzbot.strategy.smart import _eff_total

    return _eff_total(h_after, melds_after, visible) >= _eff_total(conc_ids, melds, visible)


def _chi_key(h_after, melds_after, visible) -> tuple:
    """§2 跨吃法的比较键（越大越好）：向听低 → 爆头 tier 低 → 爆头摸张多 → 听口存量多。"""
    from hzbot.strategy.ev import baotou_tier

    sh = shanten(h_after, melds_after).best
    tier, n = baotou_tier(h_after, melds_after, visible)
    return (-sh, -tier, n, _wait_value(h_after, melds_after, visible))


def _accept_open(conc_ids: list[int], melds, visible: tuple,
                 s_a: int, h_a: list[int], m2: int,
                 allow_tenpai_retune: bool = True,
                 allow_same_shanten: bool = False,
                 strict_retune: bool = False,
                 draw_chance: bool = True) -> bool:
    """开副露的接受判据（与“过”相比）：
    - 开后任意摸即胡(win_any_draw 爆头必胡) → 收（含 已听转爆头）；但 **爆头听要能摸到才
      算数**（``draw_chance``，活墙 ≥4），否则进听也白搭 —— 与 ``value_claim`` 里
      ``_reaches_baotou`` 分支同一道门，不能一条路拦一条路放。
    - 已听(S0==0)：只收“仍是听态 且 质量不降/成爆头”的换听，绝不退听；
      ``strict_retune=True`` → **听口必须严格变宽**才算数。因为副露不免费：
      吃≤2 摊、破门清（杀七对）、暴露手牌 —— "持平"的换听（吃进一张外来的牌把手里
      已有的顺子变成明副露，再把多余那张打出去）是纯浪费。实测听牌态被接受的吃里
      31 次里 5 次零收益、3 次"吃哪张打哪张"，strict 后归零。
    - 未听：**严格推进(向听-1)就收、深浅不限**（远态吃/碰推进也吃碰）；同级(不退向听)
      仅在 ``allow_same_shanten=True`` 时收 —— 那是“对子留料碰/暗刻先碰留浮张”的用户口径。
    """
    if win_any_draw(h_a, melds + [{"kind": "_eval", "tiles": []}]):
        return draw_chance      # 爆头听：没摸牌机会是白搭（与 _reaches_baotou 同一道门）
    s0 = shanten(conc_ids, melds).best
    if s0 == 0:
        if s_a != 0:
            return False
        if not allow_tenpai_retune:
            return False
        w_new = _wait_value(h_a, melds + [{"kind": "_eval", "tiles": []}], visible)
        w_old = _wait_value(conc_ids, melds, visible)
        return w_new > w_old if strict_retune else w_new >= w_old
    if s_a > s0:
        return False
    if s_a < s0:
        return True
    return allow_same_shanten


def value_gang(ctx: GangCtx) -> dict | None:
    """Smart 自家回合杠时机。

    先降到“不杠、最佳弃张”的 13-3M 手再评估（eval_hand 只收 13-3M）。

    暗杠（分情况，用户口径“远捏/近听才杠”）：
      - 承诺七对（门清 seven 路径不劣于 normal）→ 捏（4 张可当两对，杠杀七对）；
      - 不杠的最优 13-手已“任意摸即胡”(爆头听) → 捏（弃张进爆头，不杠）；
      - 已听(S_keep==0) → 杠（杠后补摸可直胡，×2 滚）；
      - 1 向听且刻为“死重”（去掉第 4 张成 3 张刻不比捏 4 张差）→ 杠；
      - 其余（≥2 向听或刻仍有用）→ 捏。
    补杠（等窗口）：仅已听(S_keep==0)才补杠去博杠上花；其余捏第 4 张，
    由弃牌侧 protected_tiles 保证不打。
    """
    if not ctx.candidates:
        return None
    kind, code = ctx.candidates[0]
    tile = parse([code])[0]
    conc_ids = _ids(ctx.conc)
    melds = list(ctx.melds)

    v6 = getattr(ctx, "v6", None)

    # ★ 2026-10-05（用户口径）：**暗杠与补杠同一策略** —— 暗杠**跳过自己的分支**，
    #   直接走下面的补杠判据（**杠了别拆听**：不杠时弃一张能听牌，且抽掉第 4 张后仍听 → 杠），
    #   只把返回的 kind 映射回 `gang_an`。
    #   **为什么原来的"暗杠自有一套"要撤**：那套里最硬的两条在实践中过度压制了杠 ——
    #     · 「不杠的最优 13 手已『任意摸即胡』→ 捏（弃张进爆头听，不杠）」——
    #       但**爆头态直接杠就是杠爆**（杠后补摸必胡），捏反而慢一巡；
    #     · 「承诺七对 → 捏」和「≥2 向听 → 远捏」也把杠挡得比实际该有的多。
    #   **实测（玄武-2346，真服杠决策点）**：
    #     · 暗杠子集 78 点：**65.4% → 80.8%（+15.4pp）**
    #     · 全部 315 点：**83.5% → 87.0%（+3.5pp）**
    #   `HZ_V6_AN_AS_BU=0` 可回退到暗杠自有一套（A/B 对照臂）。
    _an_as_bu = (kind == "gang_an"
                 and os.environ.get("HZ_V6_AN_AS_BU", "1") != "0")

    if kind == "gang_an" and not _an_as_bu:
        # §4 v6：早旬**捏暗刻**，等摸白杠爆
        # （`bugs/gang.txt`：「手里已经有暗刻的情况，如果牌墙还比较深，可以考虑先留着不暗杠，
        #  等摸到白板进行杠爆」）。
        # 与 v5 §2「刻子是豪七本钱」同源，但这里守的是**杠爆** —— 杠后补摸必胡（杠上花+爆头）。
        # v3 的原口径是「已听(s_keep==0) 就直接杠」，这条把它按墙深挡回去。
        if v6 is not None and getattr(v6, "hold_trip_enabled", False):
            # 用户 2026-10-01：留杠的判据是**杠完是不是单骑听牌**（不是墙深）——
            # 「主要是要等摸到白板的杠爆机会：**不是单骑听牌可以直接杠，是单骑听牌就要
            # 等到摸白板的杠爆机会**」。
            # 真服/Astra `5555w2346789b`+碰东：暗杠 5w 后 `2346789b` = `234b + 678b + 9b`
            # → **单骑 9b** → 该捏着。
            # ⚠️ 暗杠会**新增**一副，单骑判据要把新杠算进 melds，否则 `need` 差 1。
            # ⚠️ 两条口径取**交集**（缺一不可）：
            #   ① 早旬（活墙 ≥ `hold_trip_wall`）—— 2026-09-27「早旬暗刻留手」；
            #   ② **杠完是单骑听牌** —— 2026-10-01「是单骑听牌就要等到摸白板的杠爆机会；
            #      不是单骑听牌可以直接杠」。
            # 非单骑 → 直接杠；晚旬的单骑也等不到，退回 v3 的「已听就杠」。
            # ⚠️ 暗杠会**新增**一副，单骑判据要把新杠算进 melds，否则 `need` 差 1。
            live = ctx.wall_remaining - ctx.tail
            if live >= getattr(v6, "hold_trip_wall", 40):
                _rest = _remove(conc_ids, tile, 4)
                if _tanki_wait(_rest, melds + [{"kind": "gang", "tiles": [code] * 4}]) is not None:
                    return None
        # 捏着 quad、弃一张非 quad 的最优 13-手（评估七对/爆头用）
        _, h_keep = _best_discard_avoid(conc_ids, melds, tile)
        if h_keep is not None:
            shk = shanten(h_keep, melds)
            if shk.seven is not None and shk.seven <= shk.normal:
                return None                     # 正走七对 → 捏
            if win_any_draw(h_keep, melds):
                return None                     # 弃张即可爆头听 → 捏（走弃牌）
        s_keep, _ = _best_after_discard(conc_ids, melds)
        if s_keep is None:
            return None
        if s_keep == 0:
            return {"kind": "gang_an", "tile": code}          # 已听 → 杠
        if s_keep == 1:
            # 死重判据：弃 quad 第 4 张成 3 张刻 不比 捏 4 张 差
            s_brk = shanten(_remove(conc_ids, tile, 1), melds).best
            if s_brk <= s_keep:
                return {"kind": "gang_an", "tile": code}
            return None
        return None                                           # ≥2 向听 → 远捏

    # gang_bu：等窗口（已听才补杠博杠上花）
    if ctx.catch_play or ctx.wall_remaining <= ctx.tail:
        return None
    # ★ 2026-10-05：**杠后的形状要把"暗杠"和"补杠"分开算** —— 两者账法不同：
    #     补杠：碰**升格**为杠 ⇒ 副露数 **M 不变**，只把手里的第 4 张上桌（抽 **1** 张）
    #     暗杠：**新增**一副杠面子 ⇒ **M+1**，手里 4 张全上桌（抽 **4** 张）
    #   抽掉的张数要和"新增的副露"配套，否则 `13-3M` 对不上、算出来的是**另一个形状**：
    #   暗杠若照抄补杠的 `_remove(..., 1)`，手里会剩 3 张（那是**碰**的形状）、
    #   而且少算了一副杠 ⇒ 判据完全失真。（曾这么错过一版，见 commit 372dbe5。）
    if kind == "gang_an":
        rest = _remove(conc_ids, tile, 4)
        melds2 = melds + [{"kind": "gang", "tiles": [code] * 4}]
    else:
        rest = _remove(conc_ids, tile, 1)
        melds2 = melds
    # §4 v6 补杠的留杠判据是**听牌形状**，不是墙深（用户 2026-10-01）：
    # 「这个杠主要是要等摸到白板的杠爆机会 —— **不是单骑听牌可以直接杠，
    #   是单骑听牌就要等到摸白板的杠爆机会**」。
    # 真服 `a_0188fa30ef04` b5 第8局 `1w234789b8t`+碰中碰888t：补杠 8t 会变成
    # **单骑 1w** → 该捏着（Astra 弃 1w）；v6 原先「已听就补」照补了。
    if v6 is not None and getattr(v6, "hold_trip_enabled", False):
        if (ctx.wall_remaining - ctx.tail) >= getattr(v6, "hold_trip_wall", 40):
            if _tanki_wait(rest, melds2) is not None:
                return None             # 早旬 + 单骑 → 捏着等摸白杠爆
    s_keep, _ = _best_after_discard(conc_ids, melds)
    if s_keep != 0:
        return None
    # 已听才考虑杠；但杠张不能承载听牌（如 碰5b + 手 5b 正作 345 顺/单钓部件）。
    # 按上面 kind 配套的 `rest`/`melds2` 算：杠掉之后**仍听**才杠；否则继续捏，防"杠=拆听"。
    if shanten(rest, melds2).best != 0:
        return None
    return {"kind": "gang_an" if _an_as_bu else "gang_bu", "tile": code}


def _code_has_white(conc_ids) -> bool:
    """手里是否有财神（白）—— §4 的「杠爆潜力」预筛。"""
    return BAI in conc_ids


def _best_discard_avoid(hand_ids: list[int], melds, avoid: int) -> tuple[int, list[int] | None]:
    """14-3M 手 → 弃一张【非 avoid、非财神】的最佳 13-3M 手 (向听, ids)。"""
    best = 8
    best_h = None
    for d in sorted(set(hand_ids)):
        if d == BAI or d == avoid:
            continue
        h = list(hand_ids)
        h.remove(d)
        if len(h) != 13 - 3 * len(melds):
            continue
        s = shanten(h, melds).best
        if s < best:
            best, best_h = s, h
    return best, best_h


def protected_tiles(conc_codes, melds, protect_all_quads: bool = False) -> set[int]:
    """Smart 出牌侧保护集：本轮不该打的“捏着等杠/等窗口”的牌 id。

    保护两类，**都不看向听深浅**：

    1. **碰的种子**（`peng` 刻已握 1 张同牌）—— 补杠候选；
    2. **手里的 4 张刻** —— 暗杠候选（同时也是七对的两对）。

    ★ 2026-10-05（用户口径）：这两类**一路保到听牌**，不看浅态。

    旧写法有一道 `if s_keep >= 2: return set()` 的浅态门槛（口径「深态不保护，
    死张照打、不长期占槽」）—— 那把它俩和普通死张混为一谈了：它们都是**确定能成杠**
    的牌（+番 + 补摸），价值与向听深浅无关；而深态本来就有的是烂牌可打，不差这一张槽。
    用户原话：「**远态也要保护的，先碰了留着杠张，反正有很多烂牌可以打出去的**」
    「**应该是保护到需要补杠的决策点**」—— 即保到**听牌**，之后由 `value_gang` 的
    杠判据决定什么时机补。把两类都提到门槛之前后，那道门槛已无物可挡，故一并删除。

    两个真服实例（都是深态被拆）：
    - `a_2117008b5e35` b9 第 1 局：碰「中」后 **3 向听**，旧写法下副露后切了它、
      之后每巡又切（模拟摸 3w/9b/5t 三次都弃「中」）—— **留杠白留**；
    - `a_1603b5c17475` b6 第 2 局：`36w1359b367t西西西西白`，**3 向听**，
      旧写法返回空集 ⇒ 弃牌链**直接把 `西西西西` 拆了去追进张**（弃西）。
    """
    conc_ids = _ids(conc_codes)
    melds = list(melds)
    prot: set[int] = set()
    for md in melds:                       # ① 碰的种子（补杠候选）
        if md.get("kind") == "peng":
            xc = (md.get("tiles") or [""])[0]
            xi = parse([xc])[0] if xc else BAI
            if xi != BAI and xi in conc_ids:
                prot.add(xi)
    _, best_pick = _best_after_discard(conc_ids, melds)
    c = counts(parse(list(conc_codes)))
    for i, cnt in enumerate(c):            # ② 手里的 4 张刻（暗杠候选）
        if i != BAI and cnt >= 4:
            if protect_all_quads or best_pick != i:
                prot.add(i)
    return prot


def claim_reform(ctx):
    """持白·听牌·他人打出我的待牌 → 副露(chi/peng)把它做成面子，改听朝爆头收敛。

    返回 (act_dict|None, discard_code|None)：act 为要提交的吃/碰；discard_code 为该副露后
    应切掉的张（副露后由 decide 强制打出）。
    **白富余飘优先**：若吃完/碰完弃 1 张白仍“任意即胡(爆头)”（=爆头圈出白=财飘）→ 优先
    弃白记飘（discard_code="白"）。硬约束：
      - 当前暗牌须听牌且含白；被提出张 ∈ 我方听口；
      - 副露后切一张仍听牌、且手里仍留 ≥1 白；
      - 切法：在所有“切后仍听”的弃张里，选所在搭子进张面最窄的（孤立/窄口优先）；
        但能弃白保爆头的组合优先于“弃最窄非白”。
    不满足 → (None, None)。

    **已在爆头听（`already`）时的口径**（用户 2026-09-14）：
    「不吃不碰、保住本次摸牌（不吃就立刻轮到自己摸且必胡）」**只有明杠和飘两个例外**。
    本函数负责其中的**飘**：副露后弃 1 张白仍 `win_any_draw`（= 财飘 ×2 的升级）→ 照做；
    **前提是还有摸牌机会**（`has_draw_chance`，活墙 ≥4 —— 本函数开头已统一把守，
    摸不到牌时飘也是白搭）。其余持平/降级的副露（②进爆头听、③换听保听）在爆头听一律不做。

    ⚠️ 2026-09-14 修 bug：上面这条「爆头听只认飘」原先用循环体内的 `return None, None`
    实现 —— **首个吃法不飘就把整张牌的副露窗口关掉**，后面的吃法再也不试。
    实测 M=2 漏 3/73 例（`1b2b3b5b6b白白` 打 `4b`，见 docs/STRATEGY §9.5），
    M=1/M=3 恰好没漏（吃法少 / 首个就能飘）。
    现改为「碰分支用 `if not already:` 包住 ②③ 后**继续往下走**；chi 分支不飘则
    `continue` 试下一种」。语义：`already` 时只收飘，全都不飘才落回 `(None, None)`。
    （碰分支那处早退同理，会连带走不到 chi；但穷举 M=2/M=3 未找到「碰不飘、吃能飘」
    的实例，属**防御性**修正、无可观测差异。）
    """
    from hzbot.engine.eval_hand import tenpai_waits
    from hzbot.engine.tiles import BAI, ids2codes, parse

    if ctx.catch_play:
        return None, None
    if not has_draw_chance(ctx):
        return None, None                # 活墙不足以轮到自己再摸 → 进爆头听也是白搭
    ids = parse(list(ctx.conc))          # 13-3M 暗牌（含白，不含被提出张）
    melds = list(ctx.melds)
    if BAI not in ids or len(melds) >= 4:
        return None, None
    waits = set(tenpai_waits(ids, melds))
    if ctx.tile not in waits:
        return None, None
    v6 = getattr(ctx, "v6", None)      # v6 策略实例；碰/吃两个分支都要用，故在分支前取
    tcode = ids2codes([ctx.tile])[0]
    m_after = len(melds) + 1
    # 已在爆头听 → **只保留"切白记飘"这一条**（那是 ×2 升级）；②进爆头听 / ③换听保听 都失去意义
    # ——手牌本来就已经"摸任意即胡"，副露只会把马上到手的那次摸牌顶掉（见 already_baotou）。
    already = already_baotou(ids, melds)

    def _newness(discard_ok_ids):
        """在所有能保持听牌的弃张里，选进张面最窄（孤立/窄口优先）的那张。"""
        best_d, best_sc = None, None
        for d in sorted(discard_ok_ids):
            c = counts(parse(list(ctx.conc)))
            # 用“弃后仍听且至少剩1白”之外的形态并不需要此函数
            if d == BAI:
                continue
            nb = 0
            if c[d] >= 2:
                nb += 6
            if suit_of(d) is not None:
                lo2, hi2 = _SUITS[suit_of(d)]
                for k in (d - 2, d - 1, d + 1, d + 2):
                    if lo2 <= k <= hi2 and c[k] > 0:
                        nb += 2
            # 越小=进张面越窄（搭子越没潜力）→ 越先切
            if best_sc is None or nb < best_sc:
                best_sc, best_d = nb, d
        return best_d

    # ---- peng：待牌成对子（对碰） ----
    if ids.count(ctx.tile) >= 2:
        rem = list(ids)
        for _ in range(2):
            rem.remove(ctx.tile)
        # ---- ① 白富余飘优先：碰后弃 1 白仍“任意即胡(爆头)”→ 碰并切白记飘 ----
        # ★ 这一支**不受 `_standalone_pair` 限制**：飘是 **×2 的升级**，跟"对子是不是独立块"
        #   毫无关系 —— 只要"副露后切白仍爆头"就该做。2026-09-16 复核发现把它套进
        #   `_standalone_pair` 是个回归：复合形对子要么改走吃（能兜住）、要么**直接丢掉飘**
        #   （不是上家 / 已吃满 2 摊时 chi 不可用）。
        if rem.count(BAI) >= 1:
            _wa = list(rem)
            _wa.remove(BAI)
            if win_any_draw(_wa, melds + [{"kind": "peng", "tiles": [tcode] * 3}]):
                return {"action": "peng", "tile": tcode}, "白"
        # 已在爆头听：**只认「飘」这一条升级**（上面已试过）——②③ 都是持平/降级，
        # 而爆头听不吃不碰就立刻轮到自己摸且必胡。**但不 return**：同一张牌可能同时
        # 可碰可吃（手上有 5b5b 与 6b7b，别家打 5b），吃那一支也许能飘 → 交给 chi 分支；
        # 全部吃法都不飘才自然落回 (None, None)。
        #
        # ②③（进爆头听 / 换听保听）**才**受 `_standalone_pair` 限制：只碰**独立成块**的对子
        # （双碰听的两对 / 雀头）；复合形状里的对子不许碰（用户口径 2026-09-14：
        # 「我要碰的是双碰、以及雀头，不是直接碰这种中膨胀的形状」）。反例 `88w + 6778b + 白`
        # （M=2）别家打 `7b`：碰后弃 `8w` 仍听，但**听口从 7 种掉到 2 种**，而正解是等 `8w`
        # 碰掉直接爆头（碰 8w → 弃 7b → 678b + 白 = 摸任意即胡）。
        if not already and _standalone_pair(ids, ctx.tile):
            # ② 弃一张非白 → 立即任意即胡(爆头听)：副露后进爆头听，下一摸任意即胡
            _peng_meld = {"kind": "peng", "tiles": [tcode] * 3}
            for d in sorted(set(x for x in rem if x != BAI)):
                _aa = list(rem)
                _aa.remove(d)
                if win_any_draw(_aa, melds + [_peng_meld]):
                    return {"action": "peng", "tile": tcode}, ids2codes([d])[0]
            # §6 v6：**绝张不碰**这一支（`bugs/pengcuo.txt`）。v3 的 `claim_reform` 碰分支
            # **完全没有绝张检查**（`value_claim` 的碰分支才有）—— 实测 `6788w999b56t白`
            # +吃345b 打 `8w`（绝张）时，v3 碰掉 `8w8w` 再弃 `9b`，**拆掉了 `999b` 刻子**；
            # Astra 选择过。绝张只降低「补杠」价值，② 的爆头升级仍照收，只挡 ③ 换听保听。
            # **不早退**：同一张牌可能同时可碰可吃（沿用 §9.5 修 bug 时的写法）。
            if (v6 is not None and getattr(v6, "peng_gate_enabled", False)
                    and left_unseen(ctx.conc, ctx.visible, ctx.tile) <= 0):
                keep_tenpai = []
            else:
                keep_tenpai = []
                for d in sorted(set(rem)):
                    if d == BAI:
                        continue
                    H = list(rem)
                    H.remove(d)
                    if BAI in H and tenpai_waits(
                            H, melds + [{"kind": "peng", "tiles": [tcode] * 3}]):
                        keep_tenpai.append(d)
            if keep_tenpai:
                d = _newness_after(list(rem), keep_tenpai)
                if d is not None and _retune_ok(
                        ids, melds, rem, d, ctx.visible, len(melds) + 1,
                        {"kind": "peng", "tiles": [tcode] * 3}):
                    return {"action": "peng", "tile": tcode}, ids2codes([d])[0]

    # ---- chi：仅上家；待牌能凑顺（付张2张） ----
    # §2 v6：**跨吃法比较**。v3 是「首个通过的吃法就 return」，从不比较 ——
    # 实测 `bugs/chicuo.txt` 的 `3355667w3378t白白` 打 `4w`：吃 `3w/5w` 的听口存量是 28、
    # 吃 `5w/6w` 是 34（更好），但 `chi_consumes` 把 `3w/5w` 排在前面，后者**从没被算过**。
    compare = v6 is not None and getattr(v6, "chi_best_enabled", False)
    best = None
    if ctx.up_player and ctx.chi_count < 2:
        for (c1, c2) in chi_consumes(tcode, ctx.conc):
            rem = list(ids)
            for cc in (c1, c2):
                rem.remove(parse([cc])[0])
            # 白富余飘优先：吃后弃 1 白仍“任意即胡(爆头)”→ 吃并切白记飘
            if rem.count(BAI) >= 1:
                _wa = list(rem)
                _wa.remove(BAI)
                if win_any_draw(_wa, melds + [{"kind": "chi", "tiles": sorted([tcode, c1, c2])}]):
                    return ({"action": "chi", "tile": tcode, "consumes": [c1, c2]}, "白")
            if already:
                # 已在爆头听：**本吃法不飘 → 试下一种吃法**，不得整体早退。
                # 旧写法是 `return None, None` 写在 for 循环体内——首个吃法不满足就
                # 把整张牌的副露窗口关掉，后面那些吃法（可能是唯一能飘的那种）再也不试。
                # 实测 M=2 的吃分支因此漏 3/73 例（`1b2b3b5b6b白白` 打 `4b`：三种吃法
                # 只有 (5b,6b) 能飘，却在 (2b,3b) 就 return 了）。见 docs/STRATEGY §9.5。
                continue
            # ② 弃一张非白 → 立即任意即胡(爆头听)：副露后进爆头听，下一摸任意即胡
            _chi_meld = {"kind": "chi", "tiles": sorted([tcode, c1, c2])}
            _hit = None
            for d in sorted(set(x for x in rem if x != BAI)):
                _aa = list(rem)
                _aa.remove(d)
                if win_any_draw(_aa, melds + [_chi_meld]):
                    _hit = d
                    break
            if _hit is None:
                keep_tenpai = []
                for d in sorted(set(rem)):
                    if d == BAI:
                        continue
                    H = list(rem)
                    H.remove(d)
                    if BAI in H and tenpai_waits(
                            H, melds + [{"kind": "chi", "tiles": sorted([tcode, c1, c2])}]):
                        keep_tenpai.append(d)
                if keep_tenpai:
                    d = _newness_after(list(rem), keep_tenpai)
                    if d is not None and _retune_ok(
                            ids, melds, rem, d, ctx.visible, len(melds) + 1,
                            {"kind": "chi", "tiles": sorted([tcode, c1, c2])}):
                        _hit = d
            if _hit is None:
                continue
            act = ({"action": "chi", "tile": tcode, "consumes": [c1, c2]},
                   ids2codes([_hit])[0])
            if not compare:
                return act                       # v3/v5：首个通过即返回
            after = list(rem)
            after.remove(_hit)
            key = _chi_key(after, melds + [_chi_meld], ctx.visible)
            if best is None or key > best[0]:
                best = (key, act)
    if best is not None:
        return best[1]
    return None, None


def _retune_ok(conc_ids, melds, rem_ids, d, visible, m2, meld) -> bool:
    """`claim_reform` ③「换听保听」的**听口不得变窄**守卫（2026-09-14 加）。

    ③ 原来的判据只有「副露 + 弃 d 之后仍听」，**从不比较听口宽窄** —— 于是可以在
    一个很宽的听牌上开刀。实测 `88w + 6778b + 白`（M=2，**听 7 种**：`8w/5b6b7b8b9b/白`）
    别家打 `7b`：碰或吃进复合形 `6778b` 的一块、再弃 `8w`，听口只剩 `7b/8w` 两种
    （`7b` 自握 3 张、`8w` 自握 1 张，都快绝）—— 而正解是**过**，等 `8w` 碰掉直接爆头。

    口径与 `_accept_open` 的 `strict_retune` 一致（副露不免费：吃 ≤2 摊、破门清、暴露手牌），
    这里取**非严格**版（`>=`）：听口持平/变宽都收，只拦变窄。
    """
    w_old = _wait_value(conc_ids, melds, visible)
    after = list(rem_ids)
    after.remove(d)
    w_new = _wait_value(after, melds + [meld], visible)
    return w_new >= w_old


def _newness_after(rem_ids, candidates):
    """candidates 里切“进张面最窄”的搭子（保留听牌）：对子(只等自己) < 坎张/边张 < 两面。"""
    from hzbot.engine.tiles import suit_of

    c = counts(rem_ids)

    def _width(d):
        if c[d] >= 2:                      # 对子：只等同张，进张最窄 → 最先切
            return 2
        s = suit_of(d)
        if s is None:                      # 孤张字牌
            return 1
        lo2, hi2 = _SUITS[s]
        nb = (1 if lo2 <= d - 1 <= hi2 and c[d - 1] > 0 else 0) + \
             (1 if lo2 <= d + 1 <= hi2 and c[d + 1] > 0 else 0)
        return 6 - 2 * nb                  # 无邻孤张→6 最该切；单邻(嵌/边)→4；双邻(两面)→2
    best_d, best_sc = None, None
    for d in candidates:
        w = _width(d)
        if best_sc is None or w < best_sc:
            best_sc, best_d = w, d
    return best_d


# ---- v5 §3/§5：听牌单骑转化 + 爆头听的飘财副露例外（2026-09-14）----

# 「牌局进行到一半」= 活墙仍有**总有效牌墙**（136 − 4×13 发牌 − 20 张牌底死牌 = 64）的一半。
TANKI_LIVE_MIN = 32




def _standalone_pair(conc_ids, t) -> bool:
    """`t t` 是否是 `conc_ids` 拆分之下的一个**独立对子块**。

    §3 的碰只许碰**独立成块**的对子（用户 2026-09-14：「我要碰的是**双碰**、以及**雀头**，
    不是直接碰这种**中膨胀的形状**」）。复合形状里的那个对子不许碰 —— 例如
    `88w + 6778b + 白` 里的 `7b7b`：它属于 `6778b`，碰掉它做单骑是在复合形上开刀。

    判据用 `blocks.decompose` 的**最优读法**（ΣRANK 最大）：`6778b` 会被读成
    `67b + 78b` 两个两面（8+8=16）而不是 `77b 对子 + 6b/8b 孤张`（6.5+0+0），
    所以复合形里的对子**自然不是**独立 PAIR 块 —— 正是要的效果。而真正的双碰
    （`55b+77b`）与雀头（`55b+67b`、`55b+89b`）都读得出独立 PAIR 块，不受影响。
    """
    for b in blocks.decompose(conc_ids):
        if b.kind == blocks.PAIR and len(b.tiles) == 2 and b.tiles[0] == b.tiles[1] == t:
            return True
    return False


def any_meld_reaches_baotou(ctx) -> bool:
    """副露窗口里**是否存在一种碰/吃 → 弃一张非财神即「摸任意即胡」(爆头)** 的升级。

    给 v5 §1 的七对保护闸门用：保护七对是为了追豪七，但**「副露一口直接进爆头听」比它更大**
    —— 闸门不该把更大的升级一起挡掉（用户 2026-09-15 反例：

        `1w1w 444t 78899t 中 白白`（4 对 + 2 白 → `seven_lock` 为真）别家打 `7t`
        吃 `7t`（付 `8t9t`）再弃 `中` = 摸任意即胡；旧写法被 §1 直接 `return None` 吃掉，
        而 v3 的 `claim_reform` ② 本来会做这一手。

    也只用来**放行**：返回 True 表示"这口副露是升级"，调用方应跳过保护闸门、交给
    父类的 `claim_reform` ② 去执行。
    """
    if ctx.catch_play or len(ctx.melds) >= 4 or ctx.tile == BAI:
        return False
    ids = _ids(ctx.conc)
    melds = list(ctx.melds)
    tile = ctx.tile
    tcode = _code(tile)
    if ids.count(tile) >= 2:
        if _reaches_baotou(ids, melds, [tile, tile],
                           {"kind": "peng", "tiles": [tcode] * 3}):
            return True
    if ctx.up_player and ctx.chi_count < 2:
        for (c1, c2) in chi_consumes(tcode, ctx.conc):
            paid = [parse([c1])[0], parse([c2])[0]]
            if _reaches_baotou(ids, melds, paid,
                               {"kind": "chi", "tiles": sorted([tcode, c1, c2])}):
                return True
    return False




def _all_faces(ids, n) -> bool:
    """`ids` 能否**恰好**拆成 `n` 个完整面子（顺子/刻子；不含将）。字牌只能成刻。"""
    if n == 0:
        return not ids
    if len(ids) != 3 * n:
        return False
    ids = sorted(ids)
    t = ids[0]
    if ids.count(t) >= 3:                       # 刻子
        rest = list(ids)
        for _ in range(3):
            rest.remove(t)
        if _all_faces(rest, n - 1):
            return True
    s = suit_of(t)                              # 顺子（只在万/筒/条内）
    if s is not None and t + 1 in ids and t + 2 in ids and suit_of(t + 2) == s:
        rest = list(ids)
        for x in (t, t + 1, t + 2):
            rest.remove(x)
        if _all_faces(rest, n - 1):
            return True
    return False


def _tanki_wait(after, melds2):
    """`after`（13-3M'）若是**真单骑**手 → 返回听张 id，否则 None。

    真单骑 ⟺ **存在一张 `x`，去掉它后剩下的恰好是 (4-M') 个完整面子**（x 就是那个单骑）。

    ⚠️ 这比"听口恰一种"准得多，两处都踩过坑：
    - `2b2b3b3b3b5b7b` 听 `6b` **只有一种**，但那是**嵌张**（5b_7b），不是单骑 ——
      用户口径要的是单骑，这种"拆面子留嵌张"必须拦住（真服 `a_2d04715ac66b` b7 桌第 3 局）。
    - `3456t`（`34t + 56t` 两个两面）听 `3t/6t` **两种**，但它**确实是单骑形**
      （丢一张后剩下的正是 面子 + 单张）—— 用户 2026-09-15 的 `44b 34568t` 就是这一手，
      按"恰一种"会被误杀。
    """
    need = 4 - len(melds2)
    if need < 0:
        return None
    for x in sorted(set(after)):
        if x == BAI:
            continue
        rest = list(after)
        rest.remove(x)
        if _all_faces(rest, need):
            return x
    return None


def reform_to_tanki(ctx, live_min: int = TANKI_LIVE_MIN):
    """v5 §3 听牌单骑转化（用户 2026-09-14 口径）。

    非七对、听牌态、**活墙 >= ``live_min``（= 总有效牌墙 64 的一半）** 时，允许
    「**碰掉雀头** → 拆一搭 → 转单骑」，也允许「**吃**成面子 → 转单骑」。

    **不要求**转化后仍是爆头、**不要求**听口变宽 —— 即刻意绕过 ``_accept_open`` 的
    ``w_new >= w_old`` 与 ``strict_retune``。被碰的雀头即使**绝张也碰**；
    **双碰听**（两个对子）出现哪个都碰 —— 由「枚举每个可碰/可吃张」自然覆盖，
    不需要专门写 ``if 双碰`` 分支。

    返回 ``(act, discard_code)`` 或 ``(None, None)``；``discard_code`` 由调用方经
    ``SmartV3Policy._forced_discard`` 强制打出。
    """
    if ctx.catch_play or len(ctx.melds) >= 4:
        return None, None
    if ctx.wall_remaining - ctx.tail < live_min:
        return None, None                  # 只在牌局前半段做这个转化
    ids = _ids(ctx.conc)
    melds = list(ctx.melds)
    if ctx.tile == BAI or shanten(ids, melds).best != 0:
        return None, None                  # 财神不可副露；只在听牌态
    if already_baotou(ids, melds):
        return None, None                  # 爆头听不拆（那是必胡，见 drift_claim 的飘例外）
    tcode = _code(ctx.tile)
    visible = list(ctx.visible)

    def _best_tanki(rem, meld):
        """rem = 副露后 11-3M 手 → 「弃一张成**真单骑**」里听张存量最广的弃张 id（无 → None）。"""
        melds2 = melds + [meld]
        best = None
        for d in sorted(set(rem)):
            if d == BAI:
                continue
            a = list(rem)
            a.remove(d)
            w = _tanki_wait(a, melds2)
            if w is None:
                continue                   # 弃完不是真单骑（嵌张/两面/退听）→ 不收
            ac = counts(a)
            stock = 4 - visible[w] - ac[w]
            if stock <= 0:
                continue                   # 换个死听，不划算
            key = (stock, blocks.cut_priority(d))
            if best is None or key > best[0]:
                best = (key, d)
        return best[1] if best else None

    # ---- 碰掉雀头 ----
    if ids.count(ctx.tile) >= 2 and _standalone_pair(ids, ctx.tile):
        rem = list(ids)
        for _ in range(2):
            rem.remove(ctx.tile)
        d = _best_tanki(rem, {"kind": "peng", "tiles": [tcode] * 3})
        if d is not None:
            return {"action": "peng", "tile": tcode}, _code(d)
    # ---- 吃成面子 ----
    if ctx.up_player and ctx.chi_count < 2:
        for (c1, c2) in chi_consumes(tcode, ctx.conc):
            rem = list(ids)
            for cc in (c1, c2):
                rem.remove(parse([cc])[0])
            d = _best_tanki(rem, {"kind": "chi", "tiles": sorted([tcode, c1, c2])})
            if d is not None:
                return ({"action": "chi", "tile": tcode, "consumes": [c1, c2]},
                        _code(d))
    return None, None


def drift_claim(ctx):
    """v5 §5 爆头听时的「飘财副露」例外（用户 2026-09-14 口径）。

    ``already_baotou`` 的默认口径是**一律不吃不碰**（不吃就立刻轮到自己摸且必胡，
    副露等于把必胡换成延后）。本函数给它开第二个例外（第一个是明杠）：

    **已在爆头听 + 副露后弃 1 张白仍 ``win_any_draw``（= 财飘 ×2 的升级）
    + 还有摸牌机会（``has_draw_chance``，活墙 >=4）→ 允许吃/碰**。

    与 ``claim_reform`` 的「白富余飘」分支是同一判据，但**有两处不同**：

    1. 不要求 ``ctx.tile ∈ 听口``；
    2. **遍历全部吃法/碰法，命中才返回** —— ``claim_reform`` 把
       ``if already: return None, None`` 写在了 chi 的 ``for`` **循环体内**，
       首个吃法不满足就整体早退（实测 M=2 漏 3/73 例，例如
       ``1b2b3b5b6b白白`` 打 ``4b`` 时只有吃 ``5b6b`` 能飘，却先被吃 ``2b3b`` 早退掉）。

    返回 ``(act, "白")`` 或 ``(None, None)``。
    """
    if ctx.catch_play or len(ctx.melds) >= 4:
        return None, None
    if not has_draw_chance(ctx):
        return None, None                  # 副露后摸不到牌 → 飘也是白搭
    ids = _ids(ctx.conc)
    if ctx.tile == BAI or BAI not in ids:
        return None, None
    melds = list(ctx.melds)
    if not already_baotou(ids, melds):
        return None, None                  # 只在**已在爆头听**时生效
    tcode = _code(ctx.tile)

    def _drift(rem, meld):
        """副露后手 rem 弃 1 白仍「摸任意即胡」→ True。"""
        if rem.count(BAI) < 1:
            return False
        wa = list(rem)
        wa.remove(BAI)
        return win_any_draw(wa, melds + [meld])

    # ---- 碰 ----
    if ids.count(ctx.tile) >= 2:
        rem = list(ids)
        for _ in range(2):
            rem.remove(ctx.tile)
        if _drift(rem, {"kind": "peng", "tiles": [tcode] * 3}):
            return {"action": "peng", "tile": tcode}, "白"
    # ---- 吃：遍历每一种吃法，**不早退** ----
    if ctx.up_player and ctx.chi_count < 2:
        for (c1, c2) in chi_consumes(tcode, ctx.conc):
            rem = list(ids)
            for cc in (c1, c2):
                rem.remove(parse([cc])[0])
            if _drift(rem, {"kind": "chi", "tiles": sorted([tcode, c1, c2])}):
                return ({"action": "chi", "tile": tcode, "consumes": [c1, c2]}, "白")
    return None, None
