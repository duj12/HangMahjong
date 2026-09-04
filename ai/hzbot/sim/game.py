"""单局杭州麻将引擎 + 旧策略驱动（P0）。

职责：
- 权威合法动作与回合推进（自摸制、白板=财神不吃碰杠、抓打圈、牌底禁杠、流局连庄）。
- 以与真服一致的方式驱动任一 `Policy`：摸牌后引擎先判胡/杠（纪律镜像
  net/game_loop._plan_action），再在出牌态调用 `policy.decide(view)` 挑弃张；
  他人出牌窗口按**旧口径**处理（镜像 net/game_loop._try_claim：明杠/碰 + 绝张与护七对门槛；
  P0 版本无吃 chi）。
- 判胡用**结构性口径**：杠计为 1 组面子，补摸后 concealed 恰为 14-3M，能 partition 即胡。
  注意与 net 侧 hu.win_from_state 默认 gang_extra_credit=True 的差异（它会让"杠上花"判不出来）——
  离线引擎取正确口径，差异记入 docs/SIMULATOR.md，待 P2 统一。
- 公开计数（绝张）增量维护 self.pub，镜像 game_loop._reveal_meld 的 +2/+3/+4/+1 口径。

约定：本模块只 import engine 与 strategy.seven（纯函数），不 import net/。
Policy 仅做鸭子类型访问（claims/gangs/hu_on_win/decide）。
"""
from __future__ import annotations

import logging

from hzbot.engine.hu import is_baotou, is_chiitoi_ids
from hzbot.engine.tiles import BAI, counts, ids2codes, parse
from hzbot.sim.board_view import BoardView
from hzbot.sim.wall import TAIL_TILES, Wall
from hzbot.engine import scoring as _sc
from hzbot.strategy.claim import (
    chi_consumes,   # noqa: F401  从本模块 re-export（tests/test_sim 直接导入）
    legacy_claim,
    legacy_gang,
)
from hzbot.strategy.claim import ClaimCtx, GangCtx  # noqa: F401（类型标注/构造 ctx）


log = logging.getLogger("hzbot.sim.game")

BAI_CODE = "白"
_ALL_CODE = ids2codes(range(34))


class RoundResult:
    """单局结果。"""

    __slots__ = ("winner", "dealer", "next_dealer", "reason", "delta",
                 "winner_detail", "wall_left", "moves")

    def __init__(self, winner, dealer, next_dealer, reason, delta,
                 winner_detail=None, wall_left=0, moves=0):
        self.winner = winner          # None = 流局
        self.dealer = dealer
        self.next_dealer = next_dealer
        self.reason = reason          # "tsumo" | "draw"
        self.delta = delta            # 4 家净得点（近似公式，P2 用 fan-calc 校准）
        self.winner_detail = winner_detail or {}
        self.wall_left = wall_left
        self.moves = moves


class _Seat:
    __slots__ = ("policy", "conc", "melds", "discards", "pending_baotou")

    def __init__(self, policy, hand_codes):
        self.policy = policy
        self.conc: list[str] = list(hand_codes)
        self.melds: list[dict] = []   # {kind: chi|peng|gang_an|gang_bu|gang_ming, tiles:[codes]}
        self.discards: list[str] = [] # 出牌历史（P5 回放 / 绝张 / 视图用）
        self.pending_baotou = False   # 摸牌前为"摸任意即胡"爆头听则置位

    @property
    def four_white(self) -> int:
        return self.conc.count(BAI_CODE)

    def gang_count(self) -> int:
        return sum(1 for m in self.melds if (m.get("kind") or "").startswith("gang"))

    def meld_code(self, i: int):
        return (self.melds[i].get("tiles") or [None])[0]


def _can_win(conc_codes: list[str], melds: list[dict]) -> bool:
    """结构性判胡：concealed（含刚摸/杠后补摸）成 4-|melds| 面子+1 将；门清额外允许七对。"""
    from hzbot.engine.hu import is_chiitoi_ids as _ci, partition_ids

    m = len(melds)
    if m > 4:
        return False
    if m == 0:
        if len(conc_codes) != 14:
            return False
        ids = parse(conc_codes)
        return partition_ids(ids, 4, True) or _ci(ids)
    if len(conc_codes) != 14 - 3 * m:
        return False
    return partition_ids(parse(conc_codes), 4 - m, True)


class _Game:
    def __init__(self, rng, policies, dealer: int, round_no: int, tail: int):
        self.rng = rng
        self.wall = Wall(rng)
        self.tail = tail
        self.dealer = dealer
        self.round_no = round_no
        self.catch_discarder = -1
        self.last_discard: str | None = None
        self.last_discarder = -1
        self.pub = [0] * 34           # 已亮出计数（各家打出+副露，镜像 game_loop._pub）
        self.moves = 0
        self.seats = [
            _Seat(pol, ids2codes(sorted([self.wall.draw() for _ in range(13)])))
            for pol in policies
        ]

    # ---- 纪律 ----
    @property
    def catch_active(self) -> bool:
        return self.catch_discarder >= 0

    def _claim_ctx(self, seat_idx: int) -> ClaimCtx:
        """构造他人出牌窗口的决策上下文（口径与 net/game_loop 一致）。"""
        seat = self.seats[seat_idx]
        return ClaimCtx(
            conc=tuple(seat.conc),
            melds=tuple(dict(m) for m in seat.melds),
            tile=parse([self.last_discard])[0],
            visible=tuple(self.pub),
            wall_remaining=self.wall.remaining(),
            tail=self.tail,
            catch_play=self.catch_active,
            up_player=((self.last_discarder + 1) % 4 == seat_idx),
            chi_count=sum(1 for m in seat.melds if m.get("kind") == "chi"),
        )

    def _gang_candidates(self, seat_idx: int) -> list[tuple[str, str]]:
        """合法杠候选（旧优先级：暗杠 id 升序 → 补杠首个命中），不含禁项。"""
        seat = self.seats[seat_idx]
        c = counts(parse(seat.conc))
        out: list[tuple[str, str]] = []
        for i, n in enumerate(c):
            if i != BAI and n >= 4:
                out.append(("gang_an", ids2codes([i])[0]))
        if not self.catch_active:
            for md in seat.melds:
                if md.get("kind") == "peng":
                    x = (md.get("tiles") or [None])[0]
                    if x and x != BAI_CODE and seat.conc.count(x) >= 1:
                        out.append(("gang_bu", x))
        return out

    def _gang_ctx(self, seat_idx: int, cands) -> GangCtx:
        seat = self.seats[seat_idx]
        return GangCtx(
            conc=tuple(seat.conc),
            melds=tuple(dict(m) for m in seat.melds),
            visible=tuple(self.pub),
            wall_remaining=self.wall.remaining(),
            tail=self.tail,
            catch_play=self.catch_active,
            candidates=tuple(cands),
        )

    def _claim_decision(self, seat_idx: int) -> dict | None:
        """询问该座是否要吃/碰/明杠；无 decide_claim 的鸭子策略走旧口径兜底。"""
        pol = self.seats[seat_idx].policy
        fn = getattr(pol, "decide_claim", None)
        if fn is None:
            return legacy_claim(self._claim_ctx(seat_idx))
        return fn(self._claim_ctx(seat_idx))

    def _gang_decision(self, seat_idx: int, cands) -> dict | None:
        """询问该座是否暗/补杠；无 decide_gang 的鸭子策略走旧口径兜底（=候选首项）。"""
        pol = self.seats[seat_idx].policy
        fn = getattr(pol, "decide_gang", None)
        if fn is None:
            return legacy_gang(self._gang_ctx(seat_idx, cands))
        return fn(self._gang_ctx(seat_idx, cands))

    def _visible_view(self) -> list[int]:
        return list(self.pub)

    def _view(self, seat_idx: int, drawn_tile) -> BoardView:
        seat = self.seats[seat_idx]
        return BoardView(
            seat=seat_idx, phase="draw", turn=seat_idx, dealer=self.dealer,
            round_no=self.round_no, my_hand=list(seat.conc), drawn_tile=drawn_tile,
            my_melds=list(seat.melds), catch_play=self.catch_active,
            wall_remaining=self.wall.remaining(), last_discard=self.last_discard,
            discards=[list(s.discards) for s in self.seats],
            melds_by_seat={i: list(s.melds) for i, s in enumerate(self.seats)},
            visible=self.pub, scores=None,
        )

    # ---- 动作执行 ----
    def _draw_code(self) -> str:
        """从墙摸一张并转成牌码。"""
        return ids2codes([self.wall.draw()])[0]

    def _discard(self, seat_idx: int, tile_code: str):
        """把 tile_code 从 seat 手牌移除、入河、更新公开计数与抓打圈。"""
        seat = self.seats[seat_idx]
        if tile_code not in seat.conc:
            tile_code = seat.conc[-1]
        seat.conc.remove(tile_code)
        seat.discards.append(tile_code)
        self.pub[parse([tile_code])[0]] += 1
        self.last_discard = tile_code
        self.last_discarder = seat_idx
        if tile_code == BAI_CODE:
            self.catch_discarder = seat_idx
        elif self.catch_discarder == seat_idx:
            self.catch_discarder = -1

    def _do_gang(self, seat_idx: int, code: str, kind: str, n: int):
        """从手牌移除 n 张同牌并上杠；补杠需把原 peng 升格为 gang。"""
        seat = self.seats[seat_idx]
        if kind == "gang_bu":
            for i, md in enumerate(seat.melds):
                if md.get("kind") == "peng" and (md.get("tiles") or [""])[0] == code:
                    del seat.melds[i]
                    break
            seat.melds.append({"kind": "gang_bu", "tiles": [code] * 4})
            for _ in range(n):
                seat.conc.remove(code)
        else:
            seat.melds.append({"kind": kind, "tiles": [code] * 4})
            for _ in range(n):
                seat.conc.remove(code)
        add = {"gang_an": 4, "gang_ming": 3, "gang_bu": 1}[kind]
        self.pub[parse([code])[0]] += add

    def _apply_peng(self, seat_idx: int):
        """他人打出 last_discard、本座碰：取 2 张入副露。"""
        seat = self.seats[seat_idx]
        code = self.last_discard
        seat.melds.append({"kind": "peng", "tiles": [code] * 3})
        for _ in range(2):
            seat.conc.remove(code)
        self.pub[parse([code])[0]] += 2   # 河牌已 +1，这里补 2

    def _apply_chi(self, seat_idx: int, consumes: list[str]):
        """他人打出 last_discard、本座吃 consumes（付张 2 张）：入副露 + 亮付张。"""
        seat = self.seats[seat_idx]
        code = self.last_discard
        run = sorted([code] + list(consumes), key=lambda c: parse([c])[0])
        seat.melds.append({"kind": "chi", "tiles": run})
        for c in consumes:
            seat.conc.remove(c)
        for c in consumes:                      # 河牌已 +1，付张各补 1
            self.pub[parse([c])[0]] += 1

    def _choose_discard(self, seat_idx: int) -> str:
        """出牌态：policy.decide 挑弃张（镜像 game_loop._plan_action 出牌段）。"""
        seat = self.seats[seat_idx]
        act = seat.policy.decide(self._view(seat_idx, None))
        if act and act.get("action") == "discard" and act.get("tile") in seat.conc:
            return act["tile"]
        return seat.conc[-1]

    def _resolve_claims(self) -> tuple[int, dict] | None:
        """收集本轮所有想 claim 的座并裁决（P3b）。

        从 last_discarder 下家起依次询问 decide_claim；碰/杠(强) 优先于 吃(chi)，
        强档内取座序最前者；无吃 或 全部过 → None。只上家可吃、chi≤2 由 ctx/策略把守。
        返回 (claimer, act) 或 None。
        """
        code = self.last_discard
        if code == BAI_CODE or self.catch_active:
            return None
        d = self.last_discarder
        strong: list[tuple[int, dict]] = []
        chi: list[tuple[int, dict]] = []
        for k in (1, 2, 3):
            s = (d + k) % 4
            if len(self.seats[s].melds) >= 4:
                continue
            if any(not isinstance(c, str) for c in self.seats[s].conc):
                continue               # 含非法牌的桩手（定向测试注入）不可 claim
            act = self._claim_decision(s)
            if not act:
                continue
            if act.get("action") == "chi":
                chi.append((s, act))
            else:
                strong.append((s, act))
        if strong:
            return strong[0]
        if chi:
            return chi[0]
        return None

    def _scan_claim(self) -> int | None:
        """兼容测试的薄壳：返回强档（碰/明杠）首座的座号，无则 None。"""
        r = self._resolve_claims()
        if r is None or r[1].get("action") == "chi":
            return None
        return r[0]


def play_round(rng, policies, dealer: int = 0, round_no: int = 0,
               tail: int = TAIL_TILES) -> RoundResult:
    """打一整局：13 张发牌 → 庄家先摸 → 至自摸胡或流局。policies = 4 个 Policy。"""
    g = _Game(rng, policies, dealer, round_no, tail)
    winner = None

    def step_draw(seat_idx: int):
        """摸牌→判胡→（可）杠链→弃牌。返回 None 或 (win_idx,)。"""
        seat = g.seats[seat_idx]
        if g.wall.remaining() <= g.tail:
            return "draw_end"
        pre = list(seat.conc)
        seat.conc.append(g._draw_code())
        # 爆头判定极贵（34 次判听）；无财神必不可能"任意摸即胡"，先按财神预筛
        seat.pending_baotou = (len(pre) == 13 and BAI_CODE in pre
                               and is_baotou(parse(pre)))
        if getattr(seat.policy, "hu_on_win", True) and _can_win(seat.conc, seat.melds):
            return ("win", seat_idx)
        # 杠：自家杠链走 policy.decide_gang（默认=旧口径 暗杠>补杠；补杠限非抓打圈）
        while getattr(seat.policy, "gangs", False) and g.wall.remaining() > g.tail:
            cands = g._gang_candidates(seat_idx)
            if not cands:
                break
            act = g._gang_decision(seat_idx, cands)
            if not act:
                break
            kind = act.get("kind")
            code = act.get("tile")
            if (kind, code) not in cands:
                break                       # 策略返回非法 → 兜底不杠
            g._do_gang(seat_idx, code, kind, 4 if kind == "gang_an" else 1)
            seat.conc.append(g._draw_code())
            seat.pending_baotou = False
            if getattr(seat.policy, "hu_on_win", True) and _can_win(seat.conc, seat.melds):
                return ("win", seat_idx)
        # 出牌：抓打圈内只能打刚摸的
        d = seat.conc[-1] if g.catch_active else g._choose_discard(seat_idx)
        g._discard(seat_idx, d)
        return None

    def resolve_discard(seat_idx: int):
        """处理刚被打出的牌：抓打圈/副露(碰/明杠/chi)窗口。返回下家或 (win,) 。"""
        # _discard 已更新 pub / catch / last_discarder
        code = g.last_discard
        claims_allowed = code != BAI_CODE and not g.catch_active
        if not claims_allowed:
            return (seat_idx + 1) % 4
        r = g._resolve_claims()
        if r is None:
            return (seat_idx + 1) % 4
        claimer, act = r
        seat = g.seats[claimer]
        a = act["action"]
        if a == "gang_ming":
            # 明杠：取 3 张，杠后补摸（进入此动作说明墙尚有余量）
            g._do_gang(claimer, code, "gang_ming", 3)
            seat.conc.append(g._draw_code())
            seat.pending_baotou = False
            if getattr(seat.policy, "hu_on_win", True) and _can_win(seat.conc, seat.melds):
                return ("win", claimer)
        elif a == "peng":
            g._apply_peng(claimer)
        elif a == "chi":
            consumes = act.get("consumes") or []
            if any(c not in seat.conc for c in consumes):
                return (seat_idx + 1) % 4    # 付张不齐 → 视为过（防策略损坏状态）
            g._apply_chi(claimer, consumes)
        else:
            return (seat_idx + 1) % 4         # 未知动作兜底：当无人 claim
        c_code = seat.conc[-1] if g.catch_active else g._choose_discard(claimer)
        g._discard(claimer, c_code)
        # claimer 的出牌继续开窗口（可被再碰/明杠/吃，形成链）
        nxt = resolve_discard(claimer)
        if isinstance(nxt, tuple):
            return nxt
        return nxt

    seat = dealer
    while winner is None and g.moves < 1000:
        g.moves += 1
        out = step_draw(seat)
        if isinstance(out, tuple):
            winner = out[1]
            break
        if out == "draw_end":
            break
        nxt = resolve_discard(seat)
        if isinstance(nxt, tuple):
            winner = nxt[1]
            break
        seat = nxt
        if g.wall.remaining() <= g.tail:
            break  # 无墙可摸 → 流局

    delta = [0, 0, 0, 0]
    wdetail = {}
    if winner is not None:
        wseat = g.seats[winner]
        seven = not wseat.melds and is_chiitoi_ids(parse(wseat.conc))
        baotou = wseat.pending_baotou
        tally = _sc.compute_fan_tally(parse(wseat.conc), wseat.melds,
                                      seat_baotou=baotou,
                                      seat_is_dealer=(winner == dealer))
        delta = _sc.score_round(winner, dealer, base=1,
                                fan_factors=_sc.FanFactors(), tally=tally)
        wdetail = {"seven": seven, "baotou": baotou, "gangs": tally.gangs,
                   "four_white": tally.four_white, "fan": tally.fan,
                   "breakdown": tally.breakdown}
    next_dealer = winner if winner is not None else dealer
    return RoundResult(winner=winner, dealer=dealer, next_dealer=next_dealer,
                       reason="tsumo" if winner is not None else "draw",
                       delta=delta, winner_detail=wdetail,
                       wall_left=g.wall.remaining(), moves=g.moves)
