"""判胡点“追番”决策（decide_hu 用）——纯函数，sim 与 net 共用。

指南口径：摸牌后可胡**不强制自动胡**，客户端自行判胡——可 hu，也可**弃胡追番**：
- 财飘：切白 → 每飘 = 本局再胡总番 ×2（可连飘）；
- 追爆头：弃一张非白 → 下一自摸 = 爆头（×2）。

**当前口径（用户拍板：有爆必爆 / 摸到可飘就无脑飘，不加 EV 门）**：
- **飘的前提 = 切白后仍"摸任意一张都胡"(win_any_draw 爆头态)**，否则打白=白搭 → 不飘；
- **追爆头前提 = 弃一张非白后立即 win_any_draw**（任意牌型适用）。
- 唯一保留闸门 = **墙深（wall-tail ≥ min_wall_after_tail，还有摸牌机会）**；末盘无机会不弃胡。
- 旧的 fan/margin 数值比较（target×P > 现番×hu_margin，EvConfig.hu_margin/p_anywin）已按
  用户口径移除，EvConfig 仅保留 min_wall_after_tail。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

from hzbot.engine.eval_hand import win_any_draw
from hzbot.engine.hu import is_chiitoi_ids
from hzbot.engine.scoring import FanFactors, compute_fan_tally
from hzbot.engine.tiles import BAI, counts, ids2codes, parse, suit_of

_SUITS_LOHI = ((0, 8), (9, 17), (18, 26))


def _most_expendable(cands, ids):
    """弃张平手时挑“最该切”的（§4 E 口径：切孤张/字牌、保留两面活搭）。

    目的：追爆头弃胡时别再把两面（如 67t）当 id 最小拆了——字牌先切，其次同花色邻张越少
    （孤张/边张）越先切，尽量保留进张面广的搭子。返回弃张 id（cands 里必有）。
    """
    c = counts(ids)

    def key(d):
        s = suit_of(d)
        if s is None:                      # 字牌：无邻，最可弃
            return (0, d)
        lo, hi = _SUITS_LOHI[s]
        nb = (1 if lo <= d - 1 <= hi and c[d - 1] else 0) + \
             (1 if lo <= d + 1 <= hi and c[d + 1] else 0)
        return (1 + nb, d)                 # 孤张(1) < 单邻边张(2) < 两面(3)；同档按 id 兜底
    return min(cands, key=key)


@dataclass
class EvConfig:
    """追番门保守阈值（离线默认；真服对拍后调）。"""
    # 活墙（= wall_remaining − tail，已扣牌底 20 张死牌）剩几张才允许弃胡追番。
    # 4 的来源（用户口径 2026-09-12）：弃胡后要**轮到自己再摸一张**，中间下家到下下下家
    # 三家各摸一张 → 至少还要 4 张活牌，自己才确定有下一次摸牌机会，否则飘/追都是白搭。
    min_wall_after_tail: int = 4
    hu_margin: float = 1.15           # 要明显跑赢现番才弃胡
    p_anywin: float = 0.9             # 切白后任意即胡 → 下一自摸必胡，P≈0.9


# ---- v5 §4：k1 的「白数 × 墙深 × 庄闲」分档门（2026-09-14）----
# 「总有效牌墙」= 136 张 − 4 家 ×13 张发牌 − 20 张牌底死牌 = 64（与 net 侧
# `game_loop._DEAD_WALL` 同源）。「活墙」= wall_remaining − tail（tail 恒 = 20）。
TOTAL_LIVE_WALL = 136 - 4 * 13 - 20          # = 64
K1_LIVE_HALF = TOTAL_LIVE_WALL // 2          # = 32：牌局进行到一半
K1_LIVE_THIRD = -(-TOTAL_LIVE_WALL * 2 // 3)  # = 43：64×2/3 上取整（牌局 1/3 处）


def k1_allowed(n_white: int, live_wall: int, is_dealer: bool,
               live_half: int = K1_LIVE_HALF,
               live_third: int = K1_LIVE_THIRD) -> bool:
    """v5 §4：k1（弃一张 → 再摸一把收紧到爆头听）的准入分档（用户 2026-09-14 口径）。

    | 手牌白数 | 活墙门 | 庄家 | 闲家 |
    |---|---|---|---|
    | >= 3  | >= ``live_half`` (32)  | 做 | 做 |
    | 1 ~ 2 | >= ``live_third`` (43) | **不做** | 做 |
    | 0     | —                      | 不做 | 不做 |

    白越多越接近爆头、值得越早开始投机；庄家"庄胡 ×8 求稳"，只在白 >=3 时才做。
    纯函数、无依赖——`chase_baotou` 不认识策略口径，分档判定由调用方（`SmartV5Policy`）做。
    """
    if n_white >= 3:
        return live_wall >= live_half
    if n_white >= 1:
        return (not is_dealer) and live_wall >= live_third
    return False


def anywin_discard(ids, melds):
    """出牌回合：能否弃一张非白 → 立即任意即胡(爆头听)？能则返回该张 id，否则 None。"""
    for d in sorted(set(x for x in ids if x != BAI)):
        a = list(ids)
        a.remove(d)
        if win_any_draw(a, melds):
            return d
    return None


def find_gang_baotou(conc_codes, melds, allow_bu: bool = True):
    """“杠爆先杠”：是否存在 补杠/暗杠，使抽掉杠张后手仍任意即胡(win_any_draw)？

    命中 = 杠后补摸**必胡**（杠上花 + 爆头 = 杠爆，比“现在直接胡/拒胡追爆头”都大），
    应优先杠。返回 (kind: gang_bu|gang_an, tile_code) 或 None。
    conc_codes：自家回合摸后手牌（码串）；melds：副露 dict（tiles 为码串）。
    """
    from collections import Counter

    if not conc_codes:
        return None
    try:
        ids = parse(list(conc_codes))
    except Exception:  # noqa: BLE001 畸形输入（个别测试手牌）→ 不杠
        return None
    ml = list(melds or [])
    if BAI not in ids:
        return None
    # 廉价预筛：没有可杠候选就不跑昂贵的 win_any_draw
    bu_cands = []
    if allow_bu:
        bu_cands = [m for m in ml
                    if m.get("kind") == "peng"
                    and (m.get("tiles") or [""])[0] not in ("", "白")
                    and ids.count(parse([(m.get("tiles") or [""])[0]])[0]) >= 1]
    an_cands = [ti for ti, n in Counter(ids).items() if ti != BAI and n >= 4]
    if not bu_cands and not an_cands:
        return None
    # 补杠：碰 X 且手里有第 4 张 X（抓打圈禁补杠时 allow_bu=False）
    for md in bu_cands:
        t = (md.get("tiles") or [""])[0]
        ti = parse([t])[0]
        rem = list(ids)
        rem.remove(ti)
        # 补杠 = 该碰升格为 gang_bu（不另计一副）
        ml_after = [m for m in ml
                    if not (m.get("kind") == "peng" and (m.get("tiles") or [""])[0] == t)] \
            + [{"kind": "gang_bu", "tiles": [t] * 4}]
        if win_any_draw(rem, ml_after):
            return ("gang_bu", t)
    # 暗杠：手里 4 张（抓打圈内仍允许暗杠）
    for ti in an_cands:
        t = ids2codes([ti])[0]
        rem = list(ids)
        for _ in range(4):
            rem.remove(ti)
        if win_any_draw(rem, ml + [{"kind": "gang_an", "tiles": [t] * 4}]):
            return ("gang_an", t)
    return None


def chase(
    conc14_ids,
    melds,
    *,
    pending_baotou: bool,
    visible=(),
    wall_remaining: int = 0,
    tail: int = 0,
    factors: FanFactors | None = None,
    cfg: EvConfig | None = None,
):
    """判胡点财飘（用户口径：**摸到可飘就无脑飘，不加 EV 门**）。

    只要"切一张白后 13-3M 仍任意即胡(爆头)"就弃胡切白飘（返回 {"action":"pass","discard":BAI}）；
    唯一不飘 = 切白后不保任意即胡(白搭) 或 墙太浅没摸牌机会(wall-tail<min_wall_after_tail)。
    conc14_ids：摸后 14-3M 暗牌 id（含刚摸那张，含白）。melds：副露 dict 列表。
    """
    ids = list(conc14_ids)
    melds = list(melds or [])
    if BAI not in ids:
        return None
    cfg = cfg or EvConfig()
    if wall_remaining - tail < cfg.min_wall_after_tail:
        return None

    after = ids[:]
    after.remove(BAI)                     # 切一张白
    if not win_any_draw(after, melds):
        return None                       # 切白后不是任意即胡 → 不飘（飘的前提不满足）
    # 切白后仍任意即胡：有飘必飘——无脑弃胡切白，等下一自摸 = 爆头 × 飘（不再比较 fan/margin）
    return {"action": "pass", "discard": BAI}


def _visible_tuple(visible):
    if visible is None or len(visible) != 34:
        return tuple([0] * 34)
    return tuple(visible)


def _meld_cache_key(melds):
    return tuple((m.get("kind", ""), tuple(m.get("tiles") or ()))
                 for m in melds or ())


@lru_cache(maxsize=4096)
def _one_draw_to_any_cached(ids_key, meld_key, visible_key) -> bool:
    conc_ids = list(ids_key)
    melds = [{"kind": k, "tiles": list(tiles)} for k, tiles in meld_key]
    need = 13 - 3 * len(melds)
    if len(conc_ids) != need:
        return False
    base = counts(conc_ids)
    for t in range(34):
        if 4 - visible_key[t] - base[t] <= 0:
            continue
        if t == BAI:
            if base[BAI] >= 4:
                continue
            b = list(conc_ids) + [BAI]
        else:
            if base[t] >= 4:
                continue
            b = list(conc_ids) + [t]
        seen = set()
        for u in range(34):
            if u == BAI or u in seen or b.count(u) <= 0:
                continue
            seen.add(u)
            c = list(b)
            c.remove(u)
            if len(c) == need and win_any_draw(c, melds):
                return True
    return False


def one_draw_to_any(conc_ids, melds, visible=()) -> bool:
    """`conc_ids` 能否摸一张活牌后弃一张进入爆头听；死张不计。"""
    return _one_draw_to_any_cached(tuple(conc_ids), _meld_cache_key(melds),
                                   _visible_tuple(visible))


@lru_cache(maxsize=4096)
def _baotou_tier_cached(ids_key, meld_key, visible_key, skip_white=False):
    conc_ids = list(ids_key)
    melds = [{"kind": k, "tiles": list(tiles)} for k, tiles in meld_key]
    if win_any_draw(conc_ids, melds):
        return 0, 0
    need = 13 - 3 * len(melds)
    if len(conc_ids) != need:
        return 2, 0
    base = counts(conc_ids)
    # `skip_white`：不把「摸白 → 弃一张 → 爆头」这条路径算成爆头进张。
    # 用户 2026-10-02 口径：白（财神）**不可见**（永不出现在副露里，唯一来源是河，
    # 而真服 93.7% 的局面河里一张白都没有）→ `left(白)=4−可见−自持` 把对手手里的白
    # 也算成自己能摸到的，系统性高估。此路径一关，**tier 1 就要求手里有白**，
    # 顺带得到一条快路径（下面）。
    if skip_white and base[BAI] == 0:
        return 2, 0
    total = 0
    for t in range(34):
        if skip_white and t == BAI:
            continue
        left = 4 - visible_key[t] - base[t]
        if left <= 0:
            continue
        b = list(conc_ids) + [t]
        hit = False
        seen = set()
        for u in range(34):
            if u == BAI or u in seen or b.count(u) <= 0:
                continue
            seen.add(u)
            c = list(b)
            c.remove(u)
            if len(c) == need and win_any_draw(c, melds):
                hit = True
                break
        if hit:
            total += left
    return (1, total) if total else (2, 0)


def baotou_tier(conc_ids, melds, visible=(), skip_white=False):
    """爆头潜力的三档度量，返回 ``(tier, 加权摸张数)``。

    - **Tier 0**：当前暗牌已是「摸任意即胡」→ 摸张数 = 全活墙（无意义，返回 0）。
    - **Tier 1**：存在未绝摸张 `w`，摸到后弃一张即「摸任意即胡」→ 返回可用的摸张数之和。
    - **Tier 2**：无明确路径。

    ``skip_white=True``：**不把「摸白」当作爆头进张**（用户 2026-10-02 口径，
    白不可见 → 高估可用张数；见 `ai/docs/DISCARD_CHAIN.md` §12）。默认 False = 旧口径。

    v6 的 §1（同级副露）/ §3（对子）/ §6（碰门）/ §9（早旬弃胡）
    共用同一判据 —— 分散写会漂移。
    """
    return _baotou_tier_cached(tuple(conc_ids), _meld_cache_key(melds),
                               _visible_tuple(visible), skip_white)
    if win_any_draw(conc_ids, melds):
        return 0, 0
    need = 13 - 3 * len(melds or ())
    if len(conc_ids) != need:
        return 2, 0
    base = counts(conc_ids)
    total = 0
    for t in range(34):
        left = 4 - (base[BAI] if t == BAI else base[t])
        if left <= 0:
            continue
        b = list(conc_ids) + [t]
        hit = False
        seen = set()
        for u in range(34):
            if u == BAI or u in seen or b.count(u) <= 0:
                continue
            seen.add(u)
            c = list(b)
            c.remove(u)
            if len(c) == need and win_any_draw(c, melds):
                hit = True
                break
        if hit:
            total += left
    return (1, total) if total else (2, 0)


def chase_baotou(
    conc14_ids,
    melds,
    *,
    pending_baotou: bool,
    visible=(),
    wall_remaining: int = 0,
    tail: int = 0,
    cfg: EvConfig | None = None,
    allow_k1: bool = False,
    k1_min_white: int = 2,
):
    """判胡点爆头追番（STRATEGY §4 B）——**有爆必爆**：任意牌型，只要判胡点能"弃一张非白 →
    任意即胡(爆头听)"就弃胡追爆头；唯一不追 = 墙太浅(没摸牌机会/末盘)。

    返回 {"action":"pass","discard":d}（拒胡、弃 d，等下一旬自摸爆头×2）或 None（胡）。

    规则（用户口径，任意牌型统一）：
    - 已在爆头圈(pending_baotou) 的胡 → 不追（那本身就是爆头胡；摸白财飘走 chase）。
    - 活墙 ≥ ``min_wall_after_tail``（=4，扣死牌后还够自己再摸一次）才追；末盘无机会不追。
    - 弃一张**立即** win_any_draw 成立（真·任意即胡）→ 必追，**不看牌型/番/白数/豪华**——
      七对同样适用（例：7788w8b116799t白白 摸6t 白补单成七对，弃8b/7t 即任意即胡 → 追爆头）。

    ``k1``（双白拆搭、再摸一把收紧到爆头听）**默认关**：非爆头的自摸直接胡掉，不拆牌等下一手
    （用户 2026-09-12 口径）。``allow_k1=True`` 可恢复；恢复时白数下限由 ``k1_min_white`` 给
    （**默认 2 = 旧口径，逐字节不变**；smart5 传 1，见 STRATEGY §9.4）。k1 的墙深/庄闲分档由
    调用方经 ``ev.k1_allowed`` 判定后从 ``allow_k1`` 传入——本函数不认识"策略口径"。
    """
    ids = list(conc14_ids)
    melds = list(melds or [])
    if pending_baotou or BAI not in ids:
        return None
    cfg = cfg or EvConfig()
    if wall_remaining - tail < cfg.min_wall_after_tail:
        return None
    is_chiitoi = (not melds) and is_chiitoi_ids(ids)
    m = len(melds)
    n_white = ids.count(BAI)
    need = 13 - 3 * m

    def _one_draw_to_any(after):
        """见模块级 `one_draw_to_any`（同一实现，此处保留壳以免改动调用点）。"""
        return one_draw_to_any(after, melds)

    # 候选弃张里挑“能最快到任意即胡”的：0=立刻(有爆必爆)，1=再摸一把(仅普通双白旧扩展)
    best_k, cands = 9, []
    for d in sorted(set(x for x in ids if x != BAI)):
        after = list(ids)
        after.remove(d)
        if len(after) != need:
            continue
        k = 0 if win_any_draw(after, melds) else (
            1 if one_draw_to_any(after, melds, visible) else 9)
        if k < best_k:
            best_k, cands = k, [d]
        elif k == best_k:
            cands.append(d)
    if best_k == 0:
        return {"action": "pass", "discard": _most_expendable(cands, ids)}   # 有爆必爆：任意牌型
    if allow_k1 and best_k == 1 and not is_chiitoi and n_white >= k1_min_white:
        # k1（已停用，默认不走到）：普通平胡“双白拆搭、再摸一把收紧到爆头听”。
        # 弃张选“最该切”的：字牌孤张/边张先切，保留两面活搭（§4 E 口径），不再按 id 平手。
        return {"action": "pass", "discard": _most_expendable(cands, ids)}
    return None


# ---------------------------------------------------------------------------
# 判胡点单一真源（2026-10-03，用户口径）：链 → 飘 → 白数分档 → k0/k1
# ---------------------------------------------------------------------------
#
# 设计见对话（用户逐条拍板）与 docs/STRATEGY.md §4。三条铁律：
#   ① **财飘（切白）永远最高优先，且对任何白数一视同仁**（切白后当下仍 `win_any_draw`）；
#   ② **不硬追财飘**：白数分档只是「切白不成立」后的兜底，且要过早旬/进张门；
#   ③ **链保护**：本局已有未断的动作链（飘或杠）时，除「续飘」外一律直接胡 ——
#      打出非飘非杠的牌会按平台规则**断链清零**，把 ×2^链 白扔。


def _env_int(name: str, default: int) -> int:
    """读整型 env 覆盖（坏值回落默认）。"""
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


@dataclass
class HuCfg:
    """判胡点阈值（全部 env 可覆盖，供消融）；单位＝张。"""

    # 飘（切白）的活墙下限：弃张后要轮到自己再摸，中间三家各摸一张 → 至少 4 张。
    piao_wall: int = 4
    # 非爆头 k1（白=2）的早旬门（活墙）。
    early_wall: int = 44
    # 爆头态（pb）+ 白≥3「摸切等再飘」的**早旬门**（活墙）。
    piao_early_wall: int = 30
    # 爆头态（pb）+ **2 白**的早旬门（活墙）。
    # 2026-10-04（用户口径重定）：白=2 原为「一律胡」，但玄武在**活墙≥44** 时
    # **15/15 全弃胡**、活墙≤39 只有 ~13%（40-43 是 44% 的过渡带）⇒ 恢复分档。
    # 依据与全量靶子对照见 `docs/XUANWU_ALIGN.md`「2026-10-04 追加」。
    baotou_w2_wall: int = 44
    # 爆头态（pb）+ 白≥3 的「飘进张」门槛（不含白口径见 `piao_draw_count`）。
    # 2026-10-04：14 → 10 —— 该子集错手 8/20 → 4/20；14 会挡掉
    # 「活墙 43 / 飘进张 12」这类玄武实际弃胡的手。
    piao_draw_min: int = 7
    # **飘张下限（保险，2026-10-04 用户口径：这一条刻意不对齐玄武）**：
    # 爆头态弃胡**不是免费的** —— 弃胡要等下一巡，中间三家各摸一次，任何一家先自摸
    # 就把这手胡吞掉。飘进张只剩 ≤ 此值时，等到的那个 ×2 几乎不会发生，
    # 不值得拿确定的胡去换。玄武在这档照样弃胡（白2 他弃胡 31 手里飘进张低到 3），
    # 但那是他的口径，我们宁可偏离也要收下已经到手的爆头。
    # `飘进张 <= 此值` → 直接胡（**白≥3** 用这个）。**`-1` 才是关闭**。
    piao_draw_floor: int = 4
    # ★ 2026-10-05（用户口径）：**白=2 专用**的飘张下限（3）—— 白只有 2 张时飘进张更难得，
    #   门槛压低一档（4→3）；超过它就交给活墙门（`baotou_w2_wall`）。
    piao_floor_w2: int = 3
    # 非爆头 k1（白=2）的不含白爆头进张门槛。
    # ⚠️ 2026-10-04 **试过 12 → 14，已回退**：全量判胡靶子 652 手上分歧总数**一动不动**
    # （39/652），只翻转 1 手；且按 F1 扫二维门，(活墙44, 摸张12) = 0.500 是**全扫最优**，
    # (44,14) 只有 0.429。根因：白=2 且 k1 的全样本只有 55 手、其中弃胡仅 **9** 手
    # —— 12 与 14 之间只差 2 手，**调的是噪声**，还会连带改到 v3/v5/v6（阈值共用）。
    k1_draw_min: int = 12
    # 非爆头 k1：手里白 ≥ 此值直接追（玄武实测 k1 弃胡率 白1→4% / 白2→16% / 白3→86%）。
    k1_min_white: int = 3
    # 非爆头 k1 的「白=2 双门」开关（消融用；关掉即 2 白 k1 一律胡）。
    k1_w2_enabled: bool = True


def hu_cfg() -> HuCfg:
    """从 env 造一份 `HuCfg`（每次调用都读 → 测试/消融改 env 立即生效）。"""
    return HuCfg(
        piao_wall=_env_int("HZ_HU_PIAO_WALL", 4),
        early_wall=_env_int("HZ_HU_EARLY_WALL", 44),
        piao_early_wall=_env_int("HZ_HU_PIAO_EARLY_WALL", 30),
        piao_draw_min=_env_int("HZ_PIAO_DRAW_MIN", 7),
        piao_draw_floor=_env_int("HZ_HU_PIAO_FLOOR", 4),
        piao_floor_w2=_env_int("HZ_HU_PIAO_FLOOR_W2", 3),
        baotou_w2_wall=_env_int("HZ_HU_BAOTOU_W2_WALL", 44),
        k1_draw_min=_env_int("HZ_K1_DRAW_MIN", 12),
        k1_min_white=_env_int("HZ_K1_MIN_WHITE", 3),
        k1_w2_enabled=os.environ.get("HZ_HU_K1_W2", "1") != "0",
    )


def _chase_metric(ids, melds, visible=()):
    """追爆头判定量：``(k, draws, cands)``。

    - ``k=0``：存在弃张使**立刻**「摸任意即胡」→ cands = 所有这样的弃张。
    - ``k=1``：存在弃张使**再摸一张**可进爆头听；``draws`` = 不含白爆头进张（取最大）。
    - ``k=9``：无路径（cands 空）。
    """
    melds = list(melds or ())
    need = 13 - 3 * len(melds)
    best_k, best_draws, cands = 9, 0, []
    for d in sorted(set(x for x in ids if x != BAI)):
        a = list(ids)
        a.remove(d)
        if len(a) != need:
            continue
        if win_any_draw(a, melds):
            k, dr = 0, 0
        elif one_draw_to_any(a, melds, visible):
            k, dr = 1, baotou_tier(a, melds, visible, skip_white=True)[1]
        else:
            continue
        if k < best_k or (k == best_k and dr > best_draws):
            best_k, best_draws, cands = k, dr, [d]
        elif k == best_k and dr == best_draws:
            cands.append(d)
    return best_k, best_draws, cands


@lru_cache(maxsize=4096)
def _piao_draw_count_cached(ids_key, meld_key, visible_key) -> int:
    """`B`（摸切回去的 13-3M 爆头手）下一摸有多少张能**再开飘**。

    口径（= 用户 2026-10-03 拍板的「进张飘财的进张枚数」）：对每个未现张 X，
    看 `B+X` 是否存在一张白 W 使 `(B+X)−W` 仍 `win_any_draw`。计数**含摸白**这一路
    （摸到白即可原样切出去续飘），与拍板时的校准脚本逐字一致。
    """
    B = list(ids_key)
    melds = [{"kind": k, "tiles": list(t)} for k, t in meld_key]
    if len(B) != 13 - 3 * len(melds):
        return 0
    base = counts(B)
    total = 0
    for t in range(34):
        left = 4 - visible_key[t] - base[t]
        if left <= 0:
            continue
        b = list(B) + [t]
        if BAI not in b:
            continue
        for i, x in enumerate(b):
            if x != BAI:
                continue
            rest = [y for j, y in enumerate(b) if j != i]
            if win_any_draw(rest, melds):
                total += left
                break
    return total


def piao_draw_count(conc13_ids, melds, visible=()) -> int:
    """`conc13_ids` 的「飘进张」（见 `_piao_draw_count_cached`）。"""
    return _piao_draw_count_cached(tuple(conc13_ids), _meld_cache_key(melds),
                                   _visible_tuple(visible))


def hu_decision(ctx, cfg: HuCfg | None = None, pick=None, k1_veto=None):
    """**判胡点唯一真源**：返回 ``"hu"`` 或 ``{"action": "pass", "discard": id}``。

    决策顺序（写死；**完整条件 + 流程图见 `docs/HU_DECISION.md`**）：
      1. 抓打圈 → 胡（护）。
      2. 活墙 < `piao_wall`(4) → 胡（弃了也轮不到自己再摸）。
      3. 财飘/续飘（**任何白数**，切白后当下仍 `win_any_draw`）→ **切白**。
      4. 已有未断动作链（`chain>0`）且不能续飘 → 胡（弃胡会断链清零 2^链）。
      5. 摸前已爆头：白≤1 胡；**飘进张 ≤ `piao_draw_floor`(4) → 胡**（保险，刻意不对齐玄武）；
         白=2 要 活墙≥`baotou_w2_wall`(44)；白≥3 要 活墙≥`piao_early_wall`(30)
         且 飘进张≥`piao_draw_min`(10)；其余胡。
      6. 普通可胡：k0 → 追；k1 按白数分档（白≤1 胡 / 白=2 双门 / 白≥3 追）。

    ``pick``：可选的弃张选择回调 ``pick(ctx, cands, fallback) -> id``；缺省
    = `_most_expendable`（字牌/孤张/边张先切，保两面活搭）。
    ``k1_veto``：可选的 k1 否决回调 ``k1_veto(ctx) -> bool``（True = 不做 k1）；
    供 v5 保留「对手 3 副露以上不投机」这类**追加**风控（白数/墙深分档是新口径，不再由它管）。

    只要**决策**时用这个；要看「为什么这么判」用 `hu_decision_ex`（同一份代码）。
    """
    return hu_decision_ex(ctx, cfg, pick, k1_veto)[0]


def hu_decision_ex(ctx, cfg: HuCfg | None = None, pick=None, k1_veto=None):
    """`hu_decision` 的**带依据版**：返回 ``(decision, reason)``。

    `reason` 是给复盘/对拍文档看的中文短句（哪条闸门放行/拦下、当时量是多少），
    **不参与任何分支** —— 决策本身与 `hu_decision` 逐字节一致（同一份代码，
    `hu_decision` 就是取本函数的 `[0]`）。用户 2026-10-04 要求「每条判胡分歧要写出
    smart8 做出胡/弃胡的原因（活牌数量是否达到设定值、爆头/财飘进张够不够）」。
    """
    cfg = cfg or hu_cfg()
    melds = list(getattr(ctx, "melds", ()) or ())
    ids = list(ctx.conc14)
    visible = getattr(ctx, "visible", ())
    live = getattr(ctx, "wall_remaining", 0) - getattr(ctx, "tail", 0)
    n_white = sum(1 for x in ids if x == BAI)

    if getattr(ctx, "catch_play", False):
        return "hu", "抓打圈：别家打白把本座圈住 → 护住这一胡"

    # **活墙下限（所有弃胡路的公共闸门）** —— 用户 2026-10-03 生产实证：
    # b3 桌第 8 局，手 `3b2t3t4t白` + 3 副露，弃 `3b` 即进爆头（k0），但那一刻**真实活墙只剩 2 张**
    # （赛后事件流：累计摸牌 61 → 64−62=2），这一局最后**流局** —— 等于白扔一手胡。
    # 口径（沿用旧 `chase_baotou` 的 `min_wall_after_tail`）：弃张后要轮到自己再摸，中间三家各摸
    # 一张 → **活墙 ≥ 4** 才有意义；不足 4 张一律直接胡（飘 / k0 / k1 都不例外）。
    if live < cfg.piao_wall:
        return "hu", f"活墙 {live} < {cfg.piao_wall}：弃胡后轮不到自己再摸"

    # 2) 财飘 / 续飘 —— 最高优先，任何白数一视同仁
    r = chase(ids, melds, pending_baotou=getattr(ctx, "pending_baotou", False),
              visible=visible, wall_remaining=getattr(ctx, "wall_remaining", 0),
              tail=getattr(ctx, "tail", 0),
              cfg=EvConfig(min_wall_after_tail=cfg.piao_wall))
    if r:
        return r, f"财飘/续飘：手里白 {n_white} 张，切白后仍「摸任意即胡」"

    # 3) 链保护：有链（飘/杠）且不能续飘 → 断链 = 白扔 ×2^链
    chain = int(getattr(ctx, "chain", 0) or 0)
    if chain > 0:
        return "hu", f"断链保护：已有 chain={chain}，弃胡打出非飘非杠会清零 ×2^{chain}"

    # 4) 摸前已爆头 —— 白数分档（2026-10-04 用户口径重定，依据见 docs/XUANWU_ALIGN.md）
    if getattr(ctx, "pending_baotou", False):
        drawn = getattr(ctx, "drawn", None)
        if drawn is None or drawn not in ids:
            drawn = ids[-1]
        back = list(ids)
        back.remove(drawn)                    # 摸切 → 回到摸前的爆头手
        cnt = piao_draw_count(back, melds, visible)
        if n_white <= 1:
            return "hu", f"摸前已爆头，但白只有 {n_white} 张 → 不赌，直接胡"
        # **飘张下限（保险，不对齐玄武）**：弃胡不是免费的 —— 爆头虽"摸任意即胡"，
        # 但弃胡要**等下一巡**，中间三家各摸一次，任何一家先自摸就把这手胡吞掉。
        # 飘进张只剩几张时，等到的那个 ×2 几乎不会发生，纯拿确定的胡去换它（用户 2026-10-04）。
        _floor = cfg.piao_floor_w2 if n_white == 2 else cfg.piao_draw_floor
        if cnt <= _floor:
            return "hu", (f"摸前已爆头（白 {n_white}），但飘进张只剩 {cnt} ≤ "
                          f"{_floor}（白{n_white} 档的下限）：等到的 ×2 基本不会发生，"
                          f"不拿已经到手的胡去换 → 直接胡")
        if n_white == 2:
            if live >= cfg.baotou_w2_wall:
                return ({"action": "pass", "discard": drawn},
                        f"摸前已爆头 2 白 + 早旬活墙 {live} ≥ {cfg.baotou_w2_wall}"
                        f"、飘进张 {cnt} > {cfg.piao_draw_floor} → 弃胡摸切等飘/杠")
            return "hu", (f"摸前已爆头 2 白，但活墙 {live} < {cfg.baotou_w2_wall}"
                          f"（非早旬）→ 直接胡")
        if live < cfg.piao_early_wall:
            return "hu", (f"摸前已爆头（白 {n_white}），但活墙 {live} < "
                          f"{cfg.piao_early_wall}（非早旬）→ 直接胡")
        if cnt >= cfg.piao_draw_min:
            return ({"action": "pass", "discard": drawn},
                    f"摸前已爆头（白 {n_white}）+ 早旬活墙 {live} ≥ {cfg.piao_early_wall}"
                    f"，飘进张 {cnt} ≥ {cfg.piao_draw_min} → 弃胡摸切等杠/飘")
        return "hu", (f"摸前已爆头（白 {n_white}）但飘进张 {cnt} < "
                      f"{cfg.piao_draw_min} → 不够追，直接胡")

    # 5) 普通可胡
    k, draws, cands = _chase_metric(ids, melds, visible)
    if not cands:
        return "hu", "无追番候选：弃任何一张都进不了爆头听"
    if k == 0:
        return ({"action": "pass", "discard": _pick(pick, ctx, cands)},
                f"k0：切一张**立刻**进爆头听（弃后爆头摸张 {draws}）→ 弃胡追爆头")
    if k == 1:
        if k1_veto is not None and k1_veto(ctx):
            return "hu", "k1 被 k1_veto 否决（如对手副露过多）→ 不投机"
        if n_white >= cfg.k1_min_white:
            # ★ 2026-10-04（用户口径）：**与 C5【同一个语义、同一个参数】—— 「能胡不胡去追 ×2」
            #   的最后期限**。活墙 < `piao_early_wall`(30) 就不追了，能胡直接胡。
            #   理由：白≥3 的 k1 追爆头 与 白≥3 爆头態追飘 是同一件事（都是拿确定的胡换 ×2），
            #   不该一个有时限、一个**完全没有活墙门**（此前白≥3 k1 只受 P2 的 活墙≥4 约束）。
            if live >= cfg.piao_early_wall:
                return ({"action": "pass", "discard": _pick(pick, ctx, cands)},
                        f"k1 且手里白 {n_white} ≥ {cfg.k1_min_white}，活墙 {live} ≥ "
                        f"{cfg.piao_early_wall}（未过追番期限）→ 弃胡追")
            return "hu", (f"k1 且手里白 {n_white} ≥ {cfg.k1_min_white}，但活墙 {live} < "
                          f"{cfg.piao_early_wall}（已过追番期限）→ 直接胡")
        if (n_white == 2 and cfg.k1_w2_enabled
                and live >= cfg.early_wall and draws >= cfg.k1_draw_min):
            return ({"action": "pass", "discard": _pick(pick, ctx, cands)},
                    f"k1 白=2 双门过（活墙 {live} ≥ {cfg.early_wall} 且 爆头摸张 "
                    f"{draws} ≥ {cfg.k1_draw_min}）→ 弃胡追")
        return "hu", (f"k1 门槛未过（白 {n_white}<{cfg.k1_min_white}，活墙 "
                      f"{live}/{cfg.early_wall}，爆头摸张 {draws}/{cfg.k1_draw_min}）→ 直接胡")
    return "hu", f"追番价值不足（k={k}、爆头摸张 {draws}）→ 直接胡"



def _pick(pick, ctx, cands):
    if pick is not None:
        return pick(ctx, cands, cands[0])
    return _most_expendable(cands, list(ctx.conc14))
