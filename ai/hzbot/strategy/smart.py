"""smart —— 基于 eval_hand 的统一弃牌策略（P3a）。

相对旧 hz 的升级：
- 弃牌逐候选比较「弃后 13-张态」的向听（普通胡 / 七对取 min，自动含七对 vs 普通胡权衡，
  取代 seven.py 硬承诺阈值）；
- 向听相同 → 听牌态比「加权听牌张数 + 爆头/任意胡」，非听牌态用轻量结构分（进张细化留后续）；
- 硬约束：永不出财神；抓打圈只打刚摸（由引擎强制，这里兜底）。

接入：模拟器/真服都经 Policy.decide 出牌；claims/gangs 沿用引擎的旧口径驱动
（先隔离验证弃牌本身的收益，P3b 再上吃碰杠与杠时机）。
"""
from __future__ import annotations

from hzbot.engine.eval_hand import shanten, tenpai_waits, win_any_draw
from hzbot.engine.tiles import BAI, counts, ids2codes, is_honor, parse, suit_of
from hzbot.strategy.base import Policy

_SUIT_EDGE = ((0, 8), (9, 17), (18, 26))


class SmartPolicy(Policy):
    name = "smart"
    hu_on_win = True
    claims = True     # P3a 沿用引擎旧口径的碰/明杠（公平对照弃牌收益）
    gangs = True      # 自家回合杠沿用引擎旧口径自动杠

    def decide(self, board):
        if not board.is_my_turn():
            return None
        if board.catch_play and board.drawn_tile:
            return {"action": "discard", "tile": board.drawn_tile}
        hand = board.my_hand
        if not hand:
            return None
        ids = parse(hand)
        melds = list(board.my_melds)
        pub = board.visible_counts()
        t = _pick_discard(ids, melds, pub)
        if t is None:
            return {"action": "discard", "tile": hand[-1]}
        return {"action": "discard", "tile": ids2codes([t])[0]}


def _wait_quality(after_ids, melds, pub) -> int:
    own = counts(after_ids)
    tot = 0
    for w in tenpai_waits(after_ids, melds):
        tot += max(0, 4 - pub[w] - own[w])
    return tot


def _struct_score(ids) -> int:
    """轻量结构分（同向听时的次级排序；仅作占位，P3 后续换 ukeire 进张细化）。"""
    c = counts(ids)
    sc = 0
    for i, n in enumerate(c):
        if n == 0 or i == BAI:
            continue
        if is_honor(i):
            sc += 40 * n * n
            continue
        s = suit_of(i)
        pot = 0
        for d in (-2, -1, 1, 2):
            j = i + d
            if j < 0 or j > 33:
                continue
            if suit_of(j) == s:
                pot += c[j]
        edge = 3 if i % 9 in (0, 8) else 6
        sc += 24 * n * n + 10 * pot + edge
    return sc


def _pick_discard(ids, melds, pub):
    """返回要打出的牌 id（含刚摸的 14-3M 张手牌）。永不出财神。"""
    m = len(melds)
    cands = [t for t in sorted(set(ids)) if t != BAI]
    if not cands:
        return ids[-1] if ids else None
    best = 1 << 30
    keep = []
    for t in cands:
        after = ids[:]
        after.remove(t)
        if len(after) != 13 - 3 * m:
            continue
        s = shanten(after, melds).best
        if s < best:
            best, keep = s, [(t, after)]
        elif s == best:
            keep.append((t, after))
    if not keep:
        return cands[0]
    # 爆头/任意胡听优先（同张数内取最早命中）
    if best == 0:
        for t, after in keep:
            if win_any_draw(after, melds):
                return t
    if best == 0:
        return max(keep, key=lambda kv: _wait_quality(kv[1], melds, pub))[0]
    return max(keep, key=lambda kv: _struct_score(kv[1]))[0]
