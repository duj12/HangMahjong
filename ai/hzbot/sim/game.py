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
from hzbot.engine.tiles import BAI, counts, ids2codes, parse, suit_of
from hzbot.sim.board_view import BoardView
from hzbot.sim.wall import TAIL_TILES, Wall
from hzbot.strategy.seven import seven_committed
from hzbot.engine import scoring as _sc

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


def chi_consumes(discard_code: str, conc_codes: list[str]) -> list[tuple[str, str]]:
    """他人打出 discard_code 时，本座手牌能与之凑成顺子的"另两张"候选（可吃组合）。

    只返回需要从手牌付出的两张；吃牌上限(≤2 摊)/抓打圈/不可吃白等纪律由调用方处理。
    字牌/白不可吃；顺子仅在万/筒/条内。
    """
    t = parse([discard_code])[0]
    if suit_of(t) is None:
        return []
    lo, hi = ((0, 8), (9, 17), (18, 26))[suit_of(t)]
    c = counts(parse(conc_codes))
    out = []
    for low in range(max(lo, t - 2), min(t, hi - 2) + 1):
        run = [low, low + 1, low + 2]
        if t not in run:
            continue
        others = [x for x in run if x != t]
        if all(c[x] >= 1 for x in others):
            out.append(tuple(ids2codes(others)))
    return out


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

    def _trip_no_white(self, seat: _Seat) -> bool:
        c = counts(parse(seat.conc))
        return any(n >= 3 for i, n in enumerate(c) if i != BAI) and c[BAI] == 0

    def _peng_allowed(self, seat_idx: int, tile_code: str) -> bool:
        """绝张不碰 + 护七对门槛（镜像 game_loop._peng_allowed）。"""
        seat = self.seats[seat_idx]
        t = parse([tile_code])[0]
        if 4 - self.pub[t] - seat.conc.count(tile_code) <= 0:
            return False
        if seat.melds:
            return True
        if seven_committed(parse(seat.conc)):
            return self._trip_no_white(seat)
        return True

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

    def _choose_discard(self, seat_idx: int) -> str:
        """出牌态：policy.decide 挑弃张（镜像 game_loop._plan_action 出牌段）。"""
        seat = self.seats[seat_idx]
        act = seat.policy.decide(self._view(seat_idx, None))
        if act and act.get("action") == "discard" and act.get("tile") in seat.conc:
            return act["tile"]
        return seat.conc[-1]

    def _scan_claim(self) -> int | None:
        """从 last_discarder 下家起找第一个想碰/明杠的座；无则 None。"""
        d = self.last_discarder
        code = self.last_discard
        order = [(d + k) % 4 for k in (1, 2, 3)]
        for seat_idx in order:
            seat = self.seats[seat_idx]
            n = seat.conc.count(code)
            if n >= 2 and len(seat.melds) < 4:
                if n >= 3 and self.wall.remaining() > self.tail:
                    return seat_idx
                if n == 2 and self._peng_allowed(seat_idx, code):
                    return seat_idx
        return None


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
        # 杠：暗杠>补杠；抓打圈内只许暗杠；杠后补摸可连锁
        while getattr(seat.policy, "gangs", False) and g.wall.remaining() > g.tail:
            c = counts(parse(seat.conc))
            an = [ids2codes([i])[0] for i, n in enumerate(c) if i != BAI and n >= 4]
            bu = None
            if not g.catch_active:
                for md in seat.melds:
                    if md.get("kind") == "peng":
                        x = (md.get("tiles") or [None])[0]
                        if x and x != BAI_CODE and seat.conc.count(x) >= 1:
                            bu = x
                            break
            if an:
                g._do_gang(seat_idx, an[0], "gang_an", 4)
            elif bu:
                g._do_gang(seat_idx, bu, "gang_bu", 1)
            else:
                break
            seat.conc.append(g._draw_code())
            seat.pending_baotou = False
            if getattr(seat.policy, "hu_on_win", True) and _can_win(seat.conc, seat.melds):
                return ("win", seat_idx)
        # 出牌：抓打圈内只能打刚摸的
        d = seat.conc[-1] if g.catch_active else g._choose_discard(seat_idx)
        g._discard(seat_idx, d)
        return None

    def resolve_discard(seat_idx: int):
        """处理刚被打出的牌：抓打圈/吃碰杠窗口。返回下家或 (win,) 或 None(=流局/已完成)。"""
        # _discard 已更新 pub / catch / last_discarder
        code = g.last_discard
        claims_allowed = code != BAI_CODE and not g.catch_active
        if not claims_allowed:
            return (seat_idx + 1) % 4
        claimer = g._scan_claim()
        if claimer is None:
            return (seat_idx + 1) % 4
        seat = g.seats[claimer]
        n = seat.conc.count(code)
        if n >= 3 and g.wall.remaining() > g.tail:
            # 明杠：取 3 张，杠后补摸（能进此分支说明墙尚有余量）
            g._do_gang(claimer, code, "gang_ming", 3)
            seat.conc.append(g._draw_code())
            seat.pending_baotou = False
            if getattr(seat.policy, "hu_on_win", True) and _can_win(seat.conc, seat.melds):
                return ("win", claimer)
        else:
            # 碰：取 2 张，碰后须出牌（不补摸）
            g._apply_peng(claimer)
        c_code = seat.conc[-1] if g.catch_active else g._choose_discard(claimer)
        g._discard(claimer, c_code)
        # claimer 的出牌继续开窗口（可被再碰/明杠，形成链）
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
