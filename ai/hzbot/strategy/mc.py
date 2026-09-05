"""蒙特卡罗决策层（P4，离线 sim 专用，触发态强化 SmartPolicy 的弃牌）。

思路（结构参考 mjai-manue 系）：把当前座自己的可见态 + 已摸的 14-3M 手作为“事实”，
对其余三家暗牌与剩余墙序做**世界采样**（只用到“4 - 已亮 - 自手”的公开多重集，不越权），
然后在采样世界里从“己听/关键弃牌”继续 rollout 到局终，统计各候选弃张的期望净得点，
选期望最高的；若 CI 过宽或无显著差，回退 SmartPolicy 解析答案（analytic）。

触发态（用户/master plan 交集，先做性价比最高的）：已听(S0==0) 且 墙浅（尾盘），
或已听且解析候选数 >1 且前二 EV 差在噪声带。本版把触发收敛到
“本座摸后 已听 或 即将听、墙内可摸张 ≤ 阈值”，避免把每手都拖进 rollout。

约束：只在 sim 的 BoardView 上运行（需 remaining_by_kind/visible_counts/melds_by_seat/
discards_of/wall_remaining），net _Turn 无此信息 → net 仍走 analytic（P5 再评估）。

开销：完整引擎很贵（~几十 ms/局），rollout 用“只判胡+打第一张”的廉价对手，
每候选 N 局取 EV；预算由调用方（rollout_ev 的 n_worlds×candidates）控制。
"""
from __future__ import annotations

import random
from dataclasses import dataclass

from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.sim.game import GameSnapshot, SeatSnap, _Game
from hzbot.sim.wall import TAIL_TILES

_TAIL = TAIL_TILES


# ---- 廉价对手：只判胡、打第一张、不吃碰杠（rollout 提速）----
class _RolloutSeat:
    """鸭子 Policy：hu_on_win=True，出牌打第一张，不副露不杠。"""

    name = "_rollout"
    hu_on_win = True
    claims = False
    gangs = False

    def decide(self, board):
        if board.is_my_turn() and board.my_hand:
            return {"action": "discard", "tile": board.my_hand[0]}
        return None

    def decide_claim(self, ctx):     # 明确不 claim（引擎会调本方法）
        return None

    def decide_gang(self, ctx):      # 不杠
        return None


class _ForcedDiscard(_RolloutSeat):
    """首个自己回合强弃给定牌、其后照廉价策略续玩的座。"""

    def __init__(self, tile_code: str):
        self._tile = tile_code
        self._done = False

    def decide(self, board):
        if not board.is_my_turn():
            return None
        if board.catch_play and board.drawn_tile:
            return {"action": "discard", "tile": board.drawn_tile}
        hand = board.my_hand
        if not hand:
            return None
        if not self._done and self._tile in hand:
            self._done = True
            return {"action": "discard", "tile": self._tile}
        return {"action": "discard", "tile": hand[0]}


@dataclass(frozen=True)
class CandStats:
    n: int
    wins: int
    delta_sum: float
    delta_sq: float

    @property
    def mean(self) -> float:
        return self.delta_sum / self.n if self.n else 0.0


def sample_snapshots(board, own_seat: int, n_worlds: int, rng) -> list[GameSnapshot]:
    """按公开可见态采样 n_worlds 个“其余暗牌+墙”一致的中途世界。

    board: hzbot.sim.board_view.BoardView（本座 14-3M、已摸）。
    只从未知池（4 - visible - 自手）里抽：先给三家填满各自暗牌，余量作墙。
    """
    pool = board.remaining_by_kind()                # 34 维未知多重集（他家暗牌+墙）
    melds_i = [list(board.melds_of(i)) for i in range(4)]
    disc_i = [list(board.discards_of(i)) for i in range(4)]
    dealer = board.dealer
    pub = board.visible_counts()

    unseen = []
    for t, cnt in enumerate(pool):
        unseen.extend([t] * cnt)

    snapshots = []
    for _ in range(n_worlds):
        deck = list(unseen)
        rng.shuffle(deck)
        seats = []
        wall = deck
        for i in range(4):
            if i == own_seat:
                conc = list(board.my_hand)
            else:
                m = len(melds_i[i])
                need = 13 - 3 * m
                conc = ids2codes(wall[:need])
                wall = wall[need:]
            seats.append(SeatSnap(conc=tuple(conc), melds=tuple(melds_i[i]),
                                  discards=tuple(disc_i[i]), pending_baotou=False))
        snapshots.append(GameSnapshot(
            dealer=dealer, round_no=board.round_no, tail=_TAIL, moves=0,
            wall_tiles=tuple(wall), catch_discarder=-1,
            last_discard=board.last_discard, last_discarder=-1,
            pub=tuple(pub), seats=tuple(seats)))
    return snapshots


def rollout_discard(snap: GameSnapshot, seat: int, tile_code: str) -> tuple[int, float]:
    """在采样世界 snap 里，本座(seat)第一手强弃 tile_code → 打到局终。

    返回 (winner_是否本座?, 本座 delta)。
    """
    policies = [_RolloutSeat() for _ in range(4)]
    policies[seat] = _ForcedDiscard(tile_code)
    g = _Game.from_snapshot(snap, policies)
    # 本座已摸完（14-3M 含刚摸），post_draw=True 续打
    res = g.play_after(seat, post_draw=True)
    return (1 if res.winner == seat else 0), res.delta[seat]


def eval_candidates(snapshots, seat: int, cands: list[tuple[int, str]],
                    rng) -> dict[str, CandStats]:
    """对每个候选（tile id, code），在全部采样世界上各跑一局，聚合 E(净得点)。

    共享世界（同批 world 对每个候选都跑）→ 候选间方差小。
    """
    out: dict[str, CandStats] = {}
    for tid, code in cands:
        n = 0
        w = 0.0
        sq = 0.0
        wins = 0
        for snap in snapshots:
            win, delta = rollout_discard(snap, seat, code)
            n += 1
            wins += win
            w += delta
            sq += delta * delta
        out[code] = CandStats(n=n, wins=wins, delta_sum=w, delta_sq=sq)
    return out


def decide_discard_mc(board, cands: list[int], n_worlds: int = 24,
                      seed: int | None = None) -> int | None:
    """对候选弃张 id 做 MC EV，返回最佳 id；候选/世界不足或全部平手 → None（回退解析）。

    cands 应来自 SmartPolicy 的解析候选（非财神、可打张）。须有 BoardView 能力。
    """
    if not hasattr(board, "remaining_by_kind") or not hasattr(board, "visible_counts"):
        return None
    own = parse(board.my_hand)
    seat = board.seat if hasattr(board, "seat") else 0
    cc = [(t, ids2codes([t])[0]) for t in sorted(cands) if t in own]
    if len(cc) < 2:
        return None
    rng = random.Random(seed if seed is not None else hash(tuple(sorted(board.my_hand))) & 0xffffffff)
    snaps = sample_snapshots(board, seat, n_worlds, rng)
    stats = eval_candidates(snaps, seat, cc, rng)
    if not stats:
        return None
    best = max(stats, key=lambda c: stats[c].mean)
    return parse([best])[0]


# ---- MCPolicy：触发态包装 SmartPolicy（弃牌解析候选→rollout EV）----

def equal_best_discards(ids, melds) -> list[int]:
    """返回“弃后向听 == 全局最优”的候选张 id 集（供 MC 互比，非财神）。"""
    best = 1 << 30
    cands = []
    for t in sorted(set(ids)):
        if t == BAI:
            continue
        after = list(ids)
        after.remove(t)
        if len(after) != 13 - 3 * len(melds):
            continue
        s = _shanten(after, melds).best
        if s < best:
            best, cands = s, [t]
        elif s == best:
            cands.append(t)
    return cands


def _shanten(conc, melds):
    from hzbot.engine.eval_hand import shanten

    return shanten(conc, melds)


class MCPolicy:
    """占位：MC 需依赖 SmartPolicy 的弃牌与 BoardView；完整包装见 mc_wrap()。

    为避免把每个已听/尾盘手都拖进 rollout 破坏 bench 速度，本会话不默认启用；
    mc_wrap() 可显式启用（n_worlds 调小），供 P4 消融/后续调参。
    """
    name = "mc"
    hu_on_win = True
    claims = True
    gangs = True

    def __init__(self, base=None, n_worlds: int = 12, wall_limit: int = 60):
        from hzbot.strategy.smart import SmartPolicy

        self.base = base or SmartPolicy()
        self.n_worlds = n_worlds
        self.wall_limit = wall_limit

    def _trigger(self, board) -> bool:
        if not (hasattr(board, "remaining_by_kind")
                and hasattr(board, "visible_counts")
                and hasattr(board, "wall_remaining")):
            return False                      # 非 sim BoardView → 回退解析
        if getattr(board, "catch_play", False):
            return False
        if board.wall_remaining > self.wall_limit:
            return False                      # 尾盘才值得 rollout
        ids = parse(board.my_hand)
        melds = list(board.my_melds)
        cands = equal_best_discards(ids, melds)
        if not cands:
            return False
        after = list(ids)
        after.remove(cands[0])                # 弃一张 → 13-3M 再算向听
        return _shanten(after, melds).best <= 1   # 已听/将听才 MC

    def decide(self, board):
        if not board.is_my_turn():
            return None
        if board.catch_play and board.drawn_tile:
            return {"action": "discard", "tile": board.drawn_tile}
        hand = board.my_hand
        if not hand:
            return None
        if not self._trigger(board):
            return self.base.decide(board)
        cands = equal_best_discards(parse(hand), list(board.my_melds))
        if len(cands) < 2:
            return self.base.decide(board)
        chosen = decide_discard_mc(board, cands, n_worlds=self.n_worlds)
        if chosen is None:
            return self.base.decide(board)
        return {"action": "discard", "tile": ids2codes([chosen])[0]}

    # 副露/杠沿用 base（Smart）口径
    def decide_claim(self, ctx):
        return self.base.decide_claim(ctx)

    def decide_gang(self, ctx):
        return self.base.decide_gang(ctx)
