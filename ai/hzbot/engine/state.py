"""手牌/副露记账共享实现（sim 引擎与 net 事件应用**同一份**）。

只做“自己 hand + melds”的纯变更（码串），不做随机/pub/追踪/日志——
避免同一条规则在 sim/net 各写一遍而漂移（如：补杠应把原碰升格为杠，net 曾漏删 peng
导致面子数虚高 → 手/听全错 → 乱拆对子）。任何修法都只需改这里，sim/net 同时生效。
"""
from __future__ import annotations

from hzbot.engine.tiles import parse


def _rm_one(hand: list[str], tile: str) -> bool:
    """从手牌删一张；**删不掉返回 False**（旧版 `except ValueError: pass` 会静默吞掉，
    于是「副露加了、手一张没减」这种事能无声发生 → 手比 14-3M 长 3 张 → 之后
    `shanten` 抛 `conc 张数须为 13-3M`。调用方必须看返回值，别丢。"""
    try:
        hand.remove(tile)
        return True
    except ValueError:
        return False


def apply_peng(hand: list[str], melds: list[dict], tile: str) -> bool:
    """碰：从手取 2 张 + 河牌 = peng 副露。返回「两张手牌是否都真的删掉了」。"""
    ok = all(_rm_one(hand, tile) for _ in range(2))
    melds.append({"kind": "peng", "tiles": [tile, tile, tile]})
    return ok


def apply_chi(hand: list[str], melds: list[dict], river: str,
              hand_two, run_tiles=None) -> bool:
    """吃：付手牌 2 张 + 河牌 river = chi 副露。

    hand_two：从手牌付出的两张；run_tiles：若上层已给成副露三张（net 依服务端
    tiles 原样），用之，否则按 river+hand_two 排序生成。
    返回「两张手牌是否都真的删掉了」。
    """
    ok = True
    for t in hand_two:
        ok = _rm_one(hand, t) and ok
    if run_tiles is None:
        run_tiles = sorted([river] + list(hand_two),
                           key=lambda c: parse([c])[0])
    melds.append({"kind": "chi", "tiles": list(run_tiles)})
    return ok


def apply_gang(hand: list[str], melds: list[dict], tile: str, kind: str) -> bool:
    """杠：an(手4)/bu(补杠=原碰升格)/ming(手3+河牌第4) → gang_* 副露。
    返回「该删的手牌是否都真的删掉了」。"""
    ok = True
    if kind == "bu":
        # 补杠：原碰升格为杠，删掉同张 peng（不得重复计一副）
        for i, m in enumerate(melds):
            if m.get("kind") == "peng" and (m.get("tiles") or [""])[0] == tile:
                del melds[i]
                break
        ok = _rm_one(hand, tile)
    elif kind == "an":
        for _ in range(4):
            ok = _rm_one(hand, tile) and ok
    else:  # ming
        for _ in range(3):
            ok = _rm_one(hand, tile) and ok
    melds.append({"kind": "gang_%s" % kind, "tiles": [tile] * 4})
    return ok
