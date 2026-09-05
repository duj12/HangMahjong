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
    # 是否允许吃(chi)。离线/排位默认 True；线上真服 chi 载荷未对拍时置 False，
    # 避免每吃必 409+重同步的系统性 handicap（见 main._build_policy 的 HZ_NO_CHI）。
    enable_chi = True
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
        """P3b 副露决策：value_claim（永不明杠 → 先碰；保守 chi）。enable_chi=False 不吃。"""
        act = value_claim(ctx)
        if act and act.get("action") == "chi" and not getattr(self, "enable_chi", True):
            return None
        return act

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


def _advance_sum(after_ids, melds, pub) -> int:
    """非听态弃后手的“有效进张数”：摸 t 后能降向听的剩余张数之和。

    即“最大化进张 / 5-block 取向”的计算化（同向听时保留摸牌多者）。只数 advance
    （best>=1 无 win 张），不做 partition 判听 → 依赖 shanten 的 _wild_min 缓存，快。
    """
    own = counts(after_ids)
    base = shanten(after_ids, melds).best
    if base <= 0:
        return 0
    want = 13 - 3 * len(melds)
    tot = 0
    for t in range(34):
        w = 4 - pub[t] - own[t]
        if w <= 0:
            continue
        h = after_ids + [t]                       # 14-3M
        bv = 8
        for d in set(h):
            if d == BAI:
                continue
            a = list(h)
            a.remove(d)
            if len(a) != want:
                continue
            s = shanten(a, melds).best
            if s < bv:
                bv = s
        if bv < base:
            tot += w
    return tot


def _struct_score(ids) -> int:
    """同向听时的次级排序（保留价值）。用于非听态 tie-break。

    排序取向 = 保留“将来能成型的牌”：孤张字牌(最该先切) < 一九孤张 < 中张孤张
    < 有邻牌的中张(两面潜力)；成对/成刻的字牌才有高价值。
    """
    c = counts(ids)
    sc = 0
    for i, n in enumerate(c):
        if n == 0 or i == BAI:
            continue
        if is_honor(i):
            sc += 60 * n * n if n >= 2 else 3      # 字牌单张近废→先切
            continue
        if n >= 2:
            sc += 24 * n * n
            continue
        s = suit_of(i)
        pot = 0
        for d in (-2, -1, 1, 2):
            j = i + d
            if 0 <= j < 34 and suit_of(j) == s:
                pot += c[j]
        base = 6 if i % 9 in (0, 8) else 14         # 一九孤张价值低、中张单张高
        sc += base + 8 * pot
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
    # 非听态同向听：优先保留“有效进张最多”的手（5-block/进张取向）。
    # 门控：候选 ≤6 且弃后无财神才做进张计数（该计数较重）；否则回退结构分。
    clean = [kv for kv in keep if BAI not in kv[1]]
    if len(keep) <= 6 and len(clean) == len(keep):
        return max(clean, key=lambda kv: (_advance_sum(kv[1], melds, pub),
                                          _struct_score(kv[1])))[0]
    return max(keep, key=lambda kv: _struct_score(kv[1]))[0]
