"""模拟器暴露给策略的最小只读视图。

字段刻意对齐真服快照 `net/state.Board` / `_Turn`（my_hand 是牌码 str 列表），
让 Baseline/Random/HzPolicy 等旧策略**不改一行**即可在模拟器里决策。
额外提供 `remaining_by_kind()`：每张牌「墙内 + 他家暗牌」尚不可见张数（= 4 − 可见 − 自手），
供蒙特卡罗采样墙用（等价复活 engine.tiles.remaining_unseen 并纳入自手修正）。
"""
from __future__ import annotations

from hzbot.engine.tiles import counts, parse


class BoardView:
    """对一个行动座的当前局面快照（只读）。构造后即与引擎状态解耦（浅拷贝当时值）。"""

    def __init__(self, *, seat: int, phase: str, turn: int, dealer: int, round_no: int,
                 my_hand: list, drawn_tile, my_melds: list, catch_play: bool,
                 wall_remaining: int, last_discard,
                 discards: list | None = None, melds_by_seat: dict | None = None,
                 visible: list[int] | None = None,
                 scores=None, baotou=False, chain_count=0):
        self.seat = seat
        self.phase = phase
        self.turn = turn
        self.dealer = dealer
        self.round_no = round_no
        self.my_hand = list(my_hand)
        self.my_melds = list(my_melds)
        self.drawn_tile = drawn_tile
        self.catch_play = bool(catch_play)
        self.wall_remaining = int(wall_remaining)
        self.last_discard = last_discard
        self.scores = scores
        self._baotou = baotou
        self._chain_count = chain_count
        self._discards = discards or [[], [], [], []]
        self._melds_by_seat = melds_by_seat or {i: [] for i in range(4)}
        self._visible = list(visible) if visible is not None else self._compute_visible()

    # ---- 只读便捷属性（对齐 Board / _Turn）----
    @property
    def god(self) -> dict:
        return {"catch_play": self.catch_play, "baotou": self._baotou,
                "chain_count": self._chain_count}

    def is_my_turn(self) -> bool:
        return self.seat >= 0 and self.phase == "draw" and self.turn == self.seat

    def in_window(self) -> bool:
        return False  # 模拟器 P0 不吃碰窗口决策（claim 由引擎按旧口径处理）

    def can_act(self) -> bool:
        return self.is_my_turn() or self.in_window()

    @property
    def responding_seats(self) -> list:
        return []

    def melds_of(self, seat: int) -> list:
        return self._melds_by_seat.get(seat, [])

    def discards_of(self, seat: int) -> list:
        return self._discards[seat]

    def hand_count(self, seat: int) -> int:
        return -1  # 模拟器不维护他人暗牌计数

    # ---- 蒙特卡罗 / 牌效要用 ----
    def remaining_by_kind(self) -> list[int]:
        """每张牌尚未被本座看到也未握在手中的张数（采样墙的源多重集）。"""
        own = counts(parse(self.my_hand))
        return [4 - self._visible[i] - own[i] for i in range(34)]

    def visible_counts(self) -> list[int]:
        return list(self._visible)

    def _compute_visible(self) -> list[int]:
        """可见 = 各家打出 + 各家副露翻出的牌（不含本座暗牌）。"""
        v = [0] * 34
        for seat in range(4):
            for c in self._discards[seat]:
                v[parse([c])[0]] += 1
            for md in self._melds_by_seat.get(seat, []):
                for c in md.get("tiles") or []:
                    v[parse([c])[0]] += 1
        return v

    def __repr__(self):
        return (f"<View seat={self.seat} phase={self.phase} hand={len(self.my_hand)} "
                f"r{self.round_no} wall={self.wall_remaining}>")
