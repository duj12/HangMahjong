"""快照解析：把 GET /api/games/{id}/state 返回的快照变成便于决策的 Board。

快照无 allowed_actions —— 客户端依 seat/phase/turn/responding_seats/drawn_tile/
god.* 自行判定可执行动作（自研动作判定，指南 v2+）。本模块只做类型化访问，
判胡/杠/吃组合等规则语义在 engine/actions.py。
"""
from __future__ import annotations


class Board:
    """对一张桌/一场比赛的当前局面（权威快照）。"""

    def __init__(self, snap: dict):
        self.raw = snap or {}
        self.seat: int = self.raw.get("seat", -1)
        self.phase: str = self.raw.get("phase", "")
        self.turn: int = self.raw.get("turn", -1)
        self.dealer: int = self.raw.get("dealer", -1)
        self.round_no: int = self.raw.get("round_no", 0)
        self.wall_remaining: int = self.raw.get("wall_remaining", 0)
        self.drawn_tile: str | None = self.raw.get("drawn_tile")
        self.last_discard: str | None = self.raw.get("last_discard")
        self.god: dict = self.raw.get("god") or {}

    # ---- 我的信息 ----
    def _melds_raw(self):
        """服务端副露为按座序 list（[[seat0]…[seat3]]）；兼容旧 dict{seat:list}。"""
        m = self.raw.get("melds")
        if isinstance(m, list):
            return m
        if isinstance(m, dict):
            return m
        return []

    @property
    def my_hand(self) -> list[str]:
        return list(self.raw.get("my_hand") or [])

    @property
    def my_melds(self) -> list[dict]:
        """我的副露：{kind: chi|peng|gang, tiles:[...]}。服务端 list/dict 两种形态都解析。"""
        m = self._melds_raw()
        if isinstance(m, list):
            return list(m[self.seat]) if 0 <= self.seat < len(m) else []
        return list(m.get(self.seat, []))

    @property
    def baotou(self) -> bool:
        return bool(self.god.get("baotou"))

    @property
    def chain_count(self) -> int:
        return int(self.god.get("chain_count") or 0)

    @property
    def catch_play(self) -> bool:
        return bool(self.god.get("catch_play"))

    # ---- 公开信息 ----
    def melds_of(self, seat: int) -> list[dict]:
        m = self._melds_raw()
        if isinstance(m, list):
            return list(m[seat]) if 0 <= seat < len(m) else []
        return list(m.get(seat, []))

    def discards_of(self, seat: int) -> list[str]:
        """某家的牌河。兼容 JSON 对象（键为 **字符串** 座位号，服务端实际形态）、
        整数键 dict、以及 [[seat0], [seat1], ...] 的 list 形态；取不到 → 空列表。
        """
        d = self.raw.get("discards")
        if isinstance(d, dict):
            v = d.get(seat, d.get(str(seat)))
            return list(v or [])
        if isinstance(d, list) and 0 <= seat < len(d):
            return list(d[seat] or [])
        return []

    def hand_count(self, seat: int) -> int:
        hc = self.raw.get("hand_counts")
        if isinstance(hc, list) and len(hc) == 4:
            return int(hc[seat])
        return -1

    @property
    def responding_seats(self) -> list[int]:
        return list(self.raw.get("responding_seats") or [])

    @property
    def scores(self) -> list[int] | None:
        s = self.raw.get("scores")
        return s if isinstance(s, list) else None

    # ---- 决策权判定 ----
    def is_my_turn(self) -> bool:
        return self.seat >= 0 and self.phase == "draw" and self.turn == self.seat

    def in_window(self) -> bool:
        return self.seat >= 0 and self.phase in ("response_peng", "response_chi") and self.seat in self.responding_seats

    def can_act(self) -> bool:
        return self.is_my_turn() or self.in_window()

    def __repr__(self):
        return (f"<Board seat={self.seat} phase={self.phase} turn={self.turn} "
                f"hand={len(self.my_hand)} r{self.round_no} wall={self.wall_remaining}>")
