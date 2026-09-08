"""E：完整 EV 追番门（判胡点 decide_hu 用）——纯函数，sim 与 net 共用。

指南口径（2026-09-05 确认）：摸牌后可胡**不强制自动胡**，客户端自行判胡——可 hu，
也可弃胡切白进入"财飘"（每飘 = 本局再胡总番 ×2，可连飘）；可胡但超时未响应才由
服务端自动胡兜底（那是 net/P5 层的保底）。

**飘的前提（用户强调）：切白后必须仍是"摸任意一张都胡"(win_any_draw 爆头态)**，
否则打白下一张未必能胡 = 白搭 → 不飘。连飘同理逐次判：每次判胡点切白前都校验切后
是否仍任意即胡（剩 ≥1 白 + 完整面子）。

决策（保守，只追确定性高番）：
- 手里无白 / 墙浅（wall-tail < min_wall_after_tail）→ 不弃（hu）。
- 枚举"切一张白"后的 13-3M 态：**仅当仍任意即胡**才考虑飘——下一自摸必爆头：
  target = 结构底番 × 爆头×2 × 飘×2，P≈p_anywin（只需扛过一轮别家自摸）。
- 切白后非任意即胡（退听/普通听）→ 一律不飘（hu）。
- 仅当 EV_pass = target×P > 现番(含已爆头) × hu_margin 才弃胡切白；否则 hu。
数值（fan 因子走 scoring.FanFactors；p/hu_margin 在本模块 EvConfig 可调）标"待对拍"。
"""
from __future__ import annotations

from dataclasses import dataclass

from hzbot.engine.eval_hand import win_any_draw
from hzbot.engine.hu import is_chiitoi_ids
from hzbot.engine.scoring import FanFactors, compute_fan_tally
from hzbot.engine.tiles import BAI, counts


@dataclass
class EvConfig:
    """追番门保守阈值（离线默认；真服对拍后调）。"""
    min_wall_after_tail: int = 10     # 墙-tail 少于该值不追（末盘弃胡风险大）
    hu_margin: float = 1.15           # 要明显跑赢现番才弃胡
    p_anywin: float = 0.9             # 切白后任意即胡 → 下一自摸必胡，P≈0.9
    seven_chase_max_fan: int = 2      # 七对追爆头上限：现番>该值(豪华/白多高番)不弃胡追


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
    """判胡点 EV 决策：返回 {"action":"pass","discard":BAI}（弃胡切白飘）或 None（hu）。

    仅当"切一张白后 13-3M 仍任意即胡(爆头)"才可能飘（用户口径：切白后不保任意即胡=白搭）。
    conc14_ids：摸后 14-3M 暗牌 id（含刚摸那张，含白）。melds：副露 dict 列表。
    """
    ids = list(conc14_ids)
    melds = list(melds or [])
    if BAI not in ids:
        return None
    cfg = cfg or EvConfig()
    ff = factors or FanFactors()
    if wall_remaining - tail < cfg.min_wall_after_tail:
        return None

    f_now = compute_fan_tally(ids, melds, seat_baotou=pending_baotou,
                              seat_drift=0, seat_is_dealer=False, factors=ff).fan
    f_base = compute_fan_tally(ids, melds, seat_baotou=False,
                               seat_drift=0, seat_is_dealer=False, factors=ff).fan

    after = ids[:]
    after.remove(BAI)                     # 切一张白
    if not win_any_draw(after, melds):
        return None                       # 切白后不是任意即胡 → 不飘（飘的前提不满足）
    # 切白后仍任意即胡：下一自摸 = 爆头(×2) × 飘(×2)
    target = f_base * ff.drift_coef * ff.baotou_coef
    if target * cfg.p_anywin > f_now * cfg.hu_margin:
        return {"action": "pass", "discard": BAI}
    return None


def chase_baotou(
    conc14_ids,
    melds,
    *,
    pending_baotou: bool,
    wall_remaining: int = 0,
    tail: int = 0,
    cfg: EvConfig | None = None,
):
    """判胡点爆头追番（STRATEGY §4 B）：普通平胡若能"弃一张非白 → 任意即胡(爆头听)"，则弃胡追爆头。

    返回 {"action":"pass","discard":d}（拒胡、弃 d，等下一旬自摸爆头×2）或 None（胡）。

    保守约束：
    - 已在爆头圈(pending_baotou) 的胡 → 不追（那本身就是爆头胡；摸白财飘走 chase）。
    - 手里需有白（任意即胡一般要靠白富余）且墙够深（wall-tail ≥ min_wall_after_tail）。
    - 只认"弃后 win_any_draw 成立"的真·任意即胡；弃张取非白、按牌序取第一个稳定可复现。
    - 七对(白补单成对、fan=基础2)若弃一张可**立即**任意即胡 且 ≥2白 且现番低(≤seven_chase_max_fan)
      → 也追爆头（如 7788w8b116799t白白 摸6t 本可七对2番，弃8b/7t 即任意即胡等下巡爆头）；
      高番/豪华七对仍不追（弃了可能不如直接胡）。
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

    def _immediate(after):
        return win_any_draw(after, melds)

    def _one_draw_to_any(after):
        """A 能否"再摸一张(真/白) → 最优弃一 → 任意即胡"（双白拆搭→靠再摸收紧到爆头听）。"""
        if len(after) != need:
            return False
        base = counts(after)
        for t in range(34):
            if t == BAI:
                if base[BAI] >= 4:
                    continue
                b = after + [BAI]
            else:
                if base[t] >= 4:
                    continue
                b = after + [t]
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

    # 候选弃张里挑“能最快到任意即胡”的：0=立刻，1=再摸一把
    best_d, best_k = None, 9
    for d in sorted(set(x for x in ids if x != BAI)):
        after = list(ids)
        after.remove(d)
        if len(after) != need:
            continue
        k = 0 if _immediate(after) else (1 if _one_draw_to_any(after) else 9)
        if k < best_k:
            best_k, best_d = k, d
    if best_k <= 1 and n_white >= 1:
        # 单白普通胡通常走不了“非立即”这条；双白才值得为追爆头拆搭(见 STRATEGY §4 B/C)
        if best_k == 1 and n_white < 2:
            return None
        if is_chiitoi:
            # 七对(白补单成对、fan=基础2) 弃一张孤张 → 立即任意即胡 → 追爆头大赚；
            # 但只在「立即(best_k==0)+≥2白+现番低(非豪华/白多高番)」时才弃胡——
            # 高番七对弃了可能不如直接胡，保持保守不追。
            if best_k != 0 or n_white < 2:
                return None
            f_now = compute_fan_tally(ids, melds, seat_baotou=False, seat_drift=0,
                                      seat_is_dealer=False).fan
            if f_now > cfg.seven_chase_max_fan:
                return None
        return {"action": "pass", "discard": best_d}
    return None
