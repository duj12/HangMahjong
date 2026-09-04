"""smart —— 基于 eval_hand 的统一策略（P3a 弃牌 + P3b 副露/杠时机）。

弃牌（P3a）：逐候选比较「弃后 13-张态」的向听（普通胡/七对取 min，自动含七对权衡），
向听相同 → 听牌态比加权听牌张 + 爆头/任意胡，非听牌态用轻量结构分。

副露/杠（P3b，用户口径，见 strategy/claim.py）：
- 明杠 → 先碰：对手打出第 4 张而手有 3 张时不立刻明杠，碰成明刻、手里留第 4 张捏着，
  待窗口补杠去博杠上花/×2（明杠永不在 claim 窗口主动发起）；
- 暗杠分情况：承诺七对不杠、远死刻变现、近听非死刻捏着；
- 补杠等窗口：已听才补杠，其余捏第 4 张（由 discard 侧 protected_tiles 保证不打）；
- chi 保守：只上家、≤2 摊、明确推进才吃。

接入：sim 与 net 引擎都经 decide/decide_claim/decide_gang 驱动。
"""
from __future__ import annotations

from hzbot.engine.eval_hand import shanten, tenpai_waits, win_any_draw
from hzbot.engine.tiles import BAI, counts, ids2codes, is_honor, parse, suit_of
from hzbot.strategy.base import Policy
from hzbot.strategy.claim import protected_tiles, value_claim, value_gang

_SUIT_EDGE = ((0, 8), (9, 17), (18, 26))


def _pub_counts(board):
    """统一取公开计数：本地模拟器 BoardView 走 visible_counts()；真服 _Turn 走 pub_counts。"""
    f = getattr(board, "visible_counts", None)
    if callable(f):
        try:
            v = f()
            if isinstance(v, list) and len(v) == 34:
                return v
        except Exception:  # noqa: BLE001
            pass
    p = getattr(board, "pub_counts", None)
    return p if isinstance(p, list) and len(p) == 34 else [0] * 34


class SmartPolicy(Policy):
    name = "smart"
    hu_on_win = True
    claims = True
    gangs = True
    # P3b：自家回合杠时机 / 副露走 value_claim / value_gang；discard 侧保护“捏着的杠张”
    hold_quad = True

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
        pub = _pub_counts(board)
        hold = protected_tiles(hand, melds) if getattr(self, "hold_quad", True) else set()
        t = _pick_discard(ids, melds, pub, hold)
        if t is None:
            return {"action": "discard", "tile": hand[-1]}
        return {"action": "discard", "tile": ids2codes([t])[0]}

    def decide_claim(self, ctx):
        """P3b 副露决策：value_claim（永不明杠 → 先碰；保守 chi）。"""
        return value_claim(ctx)

    def decide_gang(self, ctx):
        """P3b 杠时机：value_gang（暗杠分情况 / 补杠等窗口）。"""
        return value_gang(ctx)


class SmartPolicyControl(SmartPolicy):
    """P3b A/B 对照臂：smart 弃牌 + 旧口径 碰/明杠/杠（无吃、明杠遇即杠）。

    弃牌与 SmartPolicy 完全一致，仅 claim/gang 走旧口径——bench 里用它隔离
    「副露决策 + 杠时机」本身的收益（compare 同弃牌的 SmartPolicy）。
    """

    name = "smartctl"
    hold_quad = False              # 旧口径即时杠，无需弃牌侧保护杠张

    def decide_claim(self, ctx):
        from hzbot.strategy.claim import legacy_claim

        return legacy_claim(ctx)

    def decide_gang(self, ctx):
        from hzbot.strategy.claim import legacy_gang

        return legacy_gang(ctx)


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


def _pick_discard(ids, melds, pub, hold=None):
    """返回要打出的牌 id（含刚摸的 14-3M 张手牌）。永不出财神。

    hold：本轮不可打的牌 id 集（如“捏第 4 张等补杠/暗杠”）；若无其它可打再解禁。
    """
    m = len(melds)
    held = set(hold or ())
    cands = [t for t in sorted(set(ids)) if t != BAI and t not in held]
    if not cands:                       # 只剩保护张/财神 → 解除保护兜底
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
