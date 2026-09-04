"""牌墙：136 张（34 种 ×4），洗牌/摸牌。

确定性由外部 `random.Random` 保证：同 seed → 同墙序 → 同对局结果。
"""
from __future__ import annotations

import random

# 牌底：最后 10 墩（20 张）不摸且禁杠。
TAIL_TILES = 20


class Wall:
    """整堵墙（一次对局用完即弃）。"""

    __slots__ = ("_tiles",)

    def __init__(self, rng: random.Random):
        self._tiles = [i for i in range(34) for _ in range(4)]
        rng.shuffle(self._tiles)

    @classmethod
    def from_tiles(cls, tiles) -> "Wall":
        """按给定剩余墙序构造（续跑/采样用；list 末端先摸）。"""
        w = cls.__new__(cls)
        w._tiles = list(tiles)
        return w

    def tiles(self) -> list[int]:
        """当前剩余墙序（list 末端先摸）。"""
        return list(self._tiles)

    def remaining(self) -> int:
        return len(self._tiles)

    def can_draw(self, tail: int = TAIL_TILES) -> bool:
        """还可正常摸牌（不触及牌底）。"""
        return len(self._tiles) > tail

    def draw(self) -> int | None:
        return self._tiles.pop() if self._tiles else None

    def __len__(self) -> int:
        return len(self._tiles)
