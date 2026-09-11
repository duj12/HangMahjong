"""搭子/块(block)启发式分解 —— 判断“手里有几组、哪组最弱”。

最终 = 4 面子 + 将 ≈ 5 个块。把一手暗牌（配合已副露）近似拆成：
  face  ：已成面子（刻/顺，含副露 melds）
  pair  ：对子（将候选）
  wait  ：两搭（两面/嵌/边，差 1 张成面子）
  single：孤张（差 2 张，最弱）

启发式（同一手可能有多种拆法），只用于“比较弃张/识别最弱块”，不参与判胡。
"""
from __future__ import annotations

from collections import Counter

from hzbot.engine.tiles import BAI

_SUITS = ((0, 8), (9, 17), (18, 26))


def decompose(conc_ids, melds=None):
    c = Counter(x for x in conc_ids if x != BAI)
    face = [dict(m) for m in (melds or [])]
    # 1) 已成面子：刻优先，再顺（启发式）
    for k, v in list(c.items()):
        while c[k] >= 3:
            c[k] -= 3
            face.append({"kind": "trip", "tiles": [k] * 3})
    for lo, hi in _SUITS:
        for i in range(lo, hi - 1):
            while c[i] > 0 and c[i + 1] > 0 and c[i + 2] > 0:
                for x in (i, i + 1, i + 2):
                    c[x] -= 1
                face.append({"kind": "run", "tiles": [i, i + 1, i + 2]})
    # 2) 对子
    pair = []
    for k, v in list(c.items()):
        if v >= 2:
            c[k] -= 2
            pair.append([k, k])
    # 3) 余牌组搭子(间隔1~2) / 孤张
    left = list(c.elements())                     # 含字牌
    wait = []
    used = [False] * len(left)
    for lo, hi in _SUITS:
        idx = [a for a, x in enumerate(left) if lo <= x <= hi]
        for a in idx:
            if used[a]:
                continue
            best = None
            for b in idx:
                if used[b] or b == a:
                    continue
                d = left[b] - left[a]
                if 1 <= d <= 2:                    # 差1=两面/边? 差2=嵌
                    best = b
                    break
            if best is not None:
                used[a] = used[best] = True
                wait.append(sorted((left[a], left[best])))
    single = sorted(left[a] for a, u in enumerate(used) if not u)
    return {"face": face, "pair": pair, "wait": wait, "single": single}


def summary(conc_ids, melds=None):
    d = decompose(conc_ids, melds)
    return {
        "face": len(d["face"]), "pair": len(d["pair"]),
        "wait": len(d["wait"]), "single": len(d["single"]),
        "detail": {
            "face": [_m(x) for x in d["face"]],
            "pair": [_j(x) for x in d["pair"]],
            "wait": [_j(x) for x in d["wait"]],
            "single": [_j([x]) for x in d["single"]],
        },
    }


def _code(i):
    from hzbot.engine.tiles import ids2codes
    return ids2codes([i])[0]


def _m(x):
    return f"{x['kind']}:{_j(x['tiles'])}"


def _j(ids):
    return "".join(_code(i) for i in ids)
