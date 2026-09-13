"""把 smart3 的弃牌决策翻译成人能读的牌形语言（诊断用，不参与决策）。

用法（在 ai/ 下）：
    python -m hzbot.tools.shape_analyze "1w3w7w3b4b6b7b8b8b1t3t7t9t9t" [期望切张]

输出：
  1. 手牌按花色分组
  2. 每个花色组里**存在的牌形**（查 `engine/shape_dict`）
  3. 现在代码切什么、每个候选会**破坏哪些牌形**
"""
from __future__ import annotations

import sys

from hzbot.engine import shape_dict as D
from hzbot.engine.tiles import BAI, counts, ids2codes, parse
from hzbot.strategy.smart import _pick_discard_v3

SUITS = ((0, "万"), (9, "筒"), (18, "条"))


def _groups(ids):
    """按花色分组；字牌单独一组（词典 §0.8：字牌不套顺子结构）。"""
    out = []
    for base, name in SUITS:
        g = [t - base + 1 for t in ids if base <= t < base + 9]
        if g:
            out.append((name, sorted(g)))
    honor = [t for t in ids if t >= 27 and t != BAI]
    if honor:
        out.append(("字", sorted(honor)))
    return out


def shapes_in(digits, base_id, max_size=5):
    """在一个花色组里找出所有**已收录的牌形**（连续数字窗口 → 查词典）。

    窗口取 [lo, hi]，收集手里落在该区间的牌；多重集恰好命中词典键就算存在。
    """
    found = []
    for lo, hi, win in _windows(digits, max_size):
        s = D.lookup(win)
        if s is not None:
            key = (s.digits, s.type_code)
            if key not in [(x[0].digits, x[0].type_code) for x in found]:
                found.append((s, tuple(d + base_id - 1 for d in win)))
    found.sort(key=lambda x: (-x[0].size, x[0].digits))
    return found


def _windows(digits, max_size=5):
    """同一多重集只产出一次（不同的 [lo,hi] 会给出同一个窗口，如 [5,8] 与 [6,8]）。"""
    seen = set()
    for lo in range(1, 10):
        for hi in range(lo + 1, min(9, lo + max_size - 1) + 1):
            win = tuple(d for d in digits if lo <= d <= hi)
            if 2 <= len(win) <= max_size and win not in seen:
                seen.add(win)
                yield lo, hi, win


def gaps_in(digits, base_id, max_size=5):
    """**词典没收录、但结构上确实是复合形**的窗口 —— 覆盖缺口清单。

    判定「是复合形」：用现有切分读它，真搭子（面子/对子/搭子）≥ 2。
    """
    from hzbot.engine import blocks

    out = []
    for lo, hi, win in _windows(digits, max_size):
        if len(win) < 3 or D.lookup(win) is not None:
            continue
        ids = [d + base_id - 1 for d in win]
        dec = blocks.decompose(ids)
        if blocks.proper_count(dec) >= 2:
            out.append((win, blocks.format_blocks(dec)))
    return out


def analyze(hand_codes, expect=None):
    ids = parse(hand_codes)
    print(f"手牌  {' '.join(ids2codes(ids))}\n")

    print("花色分组与牌形：")
    gaps_all = []
    for name, digits in _groups(ids):
        base = next(b for b, n in SUITS if n == name) if name != "字" else 27
        hits = shapes_in(digits, base)
        shown = "  ".join(f"{s.text}({s.name}/{s.grade})" for s, _ in hits) or "—"
        print(f"  {name} {' '.join(map(str, digits)):<14} {shown}")
        for win, dec in gaps_in(digits, base):
            gaps_all.append((name, win, dec))
    if gaps_all:
        print("\n  ⚠ 词典覆盖缺口（结构上是复合形，但未命名）：")
        for name, win, dec in gaps_all:
            print(f"    {name} {''.join(map(str, win))}   现切分：{dec}")

    got = _pick_discard_v3(ids, [], [0] * 34)
    got_c = ids2codes([got])[0]
    print(f"\n现在代码切 {got_c}" + (f"    期望 {expect}" if expect else "")
          + ("   ✅" if expect and got_c == expect else ("   ❌" if expect else "")))

    print("\n各候选破坏的牌形：")

    def key_set(ds, base):
        return {(s.digits, s.type_code) for s, _ in shapes_in(ds, base)}

    for t in sorted(set(ids)):
        if t == BAI:
            continue
        after = list(ids)
        after.remove(t)
        base = (t // 9) * 9 if t < 27 else 27
        gname = next((n for b, n in SUITS if b == base), "字")
        before_d = [d for n, dd in _groups(ids) if n == gname for d in dd]
        after_d = [d for n, dd in _groups(after) if n == gname for d in dd]
        lost = key_set(before_d, base) - key_set(after_d, base)
        code = ids2codes([t])[0]
        mark = "  ←现在" if t == got else ""
        lost_txt = ", ".join(f"{''.join(map(str, dg))}/{cd}" for dg, cd in sorted(lost)) or "（无）"
        print(f"  切 {code:<3} 破坏 {lost_txt}{mark}")


if __name__ == "__main__":
    analyze(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
