"""HZ 牌 id(0..33) ↔ mjai 牌串 / 立直 obs 轴 的对照（纯 python）。

杭麻项目牌序（engine/tiles.py）：0-8 万 9-17 筒 18-26 条，字牌 27 东 28 南 29 西 30 北
31 中 32 发 33 白(财神)。
立直/mjai(十京序) 34 种：0-8 m 9-17 p 18-26 s，字牌轴 27-33 = E 東 S 南 W 西 N 北
P 白 F 发 C 中 —— 与杭麻的字牌序不同，需换位：杭麻 中(31)→C(轴33)、发(32)→F(轴32)、
白(33)→P(轴31)；花色 0-26 恒等。东=27 恒等。
"""
from __future__ import annotations

from hzbot.engine.tiles import CODE2ID, ID2CODE

# 立直 obs 轴序的字牌串（轴 27..33）
MJAI_HONOR_AXIS = ("E", "S", "W", "N", "P", "F", "C")   # 東南西北 白 发 中

_SUIT_PREFIX = ("m", "p", "s")                            # 万 筒 条


def _mjai_tiles() -> list:
    tiles = []
    for s in range(3):
        tiles += [f"{n}{_SUIT_PREFIX[s]}" for n in range(1, 10)]
    tiles += list(MJAI_HONOR_AXIS)
    return tiles


# 轴 -> mjai 串（全 34）
MJAI_TILES = _mjai_tiles()
AXIS2MJAI = MJAI_TILES
MJAI2AXIS = {t: i for i, t in enumerate(MJAI_TILES)}

# HZ id -> mjai 串
HZ2MJAI: dict = {}
for hz, code in enumerate(ID2CODE):
    if hz <= 26:                                   # 花色
        HZ2MJAI[hz] = f"{int(code[0])}{_SUIT_PREFIX[hz // 9]}"
    else:                                          # 字牌（杭麻序→立直串）
        HZ2MJAI[hz] = {27: "E", 28: "S", 29: "W", 30: "N",
                       31: "C", 32: "F", 33: "P"}[hz]
MJAI2HZ = {v: k for k, v in HZ2MJAI.items()}

# HZ id -> 立直 obs 轴
HZ2AXIS: dict = {hz: MJAI2AXIS[t] for hz, t in HZ2MJAI.items()}
AXIS2HZ: dict = {a: hz for hz, a in HZ2AXIS.items()}

# 无 dora：恒定哨兵 indicator（obs 需要 dora 标记；内容对弃牌策略无意义但保持稳定可复现）
DORA_SENTINEL = "1m"


def hz_id_to_mjai(hz_id: int) -> str:
    return HZ2MJAI[hz_id]


def hz_id_to_axis(hz_id: int) -> int:
    return HZ2AXIS[hz_id]


def mjai_to_hz_id(mjai_tile: str) -> int:
    return MJAI2HZ[mjai_tile]


def axis_to_hz_id(axis: int) -> int:
    return AXIS2HZ[axis]


def hz_code_to_mjai(code: str) -> str:
    """杭麻牌码('3w'/'中'/'白') -> mjai 串。"""
    return HZ2MJAI[CODE2ID[code]]


def self_view_tehais(seat: int, self_13: list) -> list:
    """mjai start_kyoku 的 tehais：自手 13 真牌、他家一律 '?'（自视角不泄底）。"""
    out = [["?"] * 13 for _ in range(4)]
    out[seat] = list(self_13)
    return out
