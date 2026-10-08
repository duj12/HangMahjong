"""R8 A/B 判据：比较两臂的 known_fetch 分位窗分布 + 失败/429/代打口径。

⚠️ **窗宽是 50**（`_PROBE_WINDOW["known_fetch"]=50`），所以窗内 `p99` 的索引是
`int(50*0.99)=49` = **窗内最大值**。因此"窗间中位 p99"其实是**窗最大值的中位数**，
不是真正的 p99 —— 这点必须在结论里说清楚，否则会把"最大值中位"当成"99 分位"。
"""
from __future__ import annotations

import re
import statistics as st
import sys
from collections import Counter

WIN = re.compile(r"\[probe\]\s+(\S+)\s+(\S+)\s+known_fetch\(ms\)\s+n=(\d+)\s+"
                 r"p50=(-?[\d.]+)\s+p90=(-?[\d.]+)\s+p99=(-?[\d.]+)\s+max=(-?[\d.]+)")


def mannwhitney(a: list[float], b: list[float]) -> tuple[float, float]:
    """双侧 Mann-Whitney U（正态近似 + 连续性校正）。返回 (U, p)。"""
    n1, n2 = len(a), len(b)
    if n1 < 5 or n2 < 5:
        return float("nan"), float("nan")
    allv = sorted(a + b)
    # 平均秩（处理并列）
    rank = {}
    i = 0
    while i < len(allv):
        j = i
        while j + 1 < len(allv) and allv[j + 1] == allv[i]:
            j += 1
        r = (i + j) / 2 + 1
        for k in range(i, j + 1):
            rank[allv[k]] = r
        i = j + 1
    r1 = sum(rank[x] for x in a)
    u1 = r1 - n1 * (n1 + 1) / 2
    u = min(u1, n1 * n2 - u1)
    mu = n1 * n2 / 2
    sd = (n1 * n2 * (n1 + n2 + 1) / 12) ** 0.5
    z = (abs(u - mu) - 0.5) / sd
    p = 2 * 0.5 * (1 - _erf(z / 2 ** 0.5))
    return u, p


def _erf(x: float) -> float:
    import math
    return math.erf(x)


def grab(path: str):
    wins, fails, kinds = [], [], Counter()
    txt = open(path, encoding="utf-8", errors="replace").read()
    for m in WIN.finditer(txt):
        wins.append(dict(n=int(m.group(3)), p50=float(m.group(4)), p90=float(m.group(5)),
                         p99=float(m.group(6)), mx=float(m.group(7)), gid=m.group(2)))
    ing = re.findall(r"摄入端拉取 (\d+) 次，其中\*\*已知有新闻\*\* (\d+) 次", txt)
    last = {}
    for m in re.finditer(r"短拉失败 ×(\d+)（分类 \{([^}]*)\}）", txt):
        pass
    for m in re.finditer(r"\[net-health\] (\S+) 短拉失败 ×(\d+)（分类 \{([^}]*)\}）", txt):
        last[m.group(1)] = (int(m.group(2)), m.group(3))
    tot = Counter()
    for _g, (_n, d) in last.items():
        for k, v in re.findall(r"'(\w+)': (\d+)", d):
            tot[k] += int(v)
    km = re.findall(r"短拉失败收官：合计 (\d+)，其中\*\*已知有新闻\*\* (\d+)", txt)
    r429 = re.findall(r"429=(\d+)", txt)
    dk = re.findall(r"\[daika\]|代打", txt)
    return dict(wins=wins, ing=ing, tot=tot, km=km,
                r429=int(r429[-1]) if r429 else 0)


def show(tag: str, d: dict) -> None:
    w = d["wins"]
    p = sum(x["n"] for x in w)
    k = sum(int(a) for a, b in d["ing"])
    kn = sum(int(b) for a, b in d["ing"])
    print(f"\n===== {tag} =====")
    print(f"known_fetch 窗={len(w)} 样本={p}")
    for f in ("p50", "p90", "mx"):
        v = sorted(x[f] for x in w)
        print(f"  窗间中位 {f:<3} = {st.median(v):8.0f}   "
              f"窗间 p25/p75 = {v[len(v)//4]:.0f} / {v[3*len(v)//4]:.0f}")
    print(f"摄入拉取={k}  已知有新闻={kn} ({100*kn/max(1,k):.1f}%)")
    fm = sum(int(a) for a, b in d["km"])
    fmk = sum(int(b) for a, b in d["km"])
    print(f"短拉失败收官合计={fm}  其中已知有新闻={fmk}"
          f" ({100*fmk/max(1,fm):.1f}%)   按桌末值分类={dict(d['tot'])}")
    print(f"429（末次 tick 累计）={d['r429']}")
    return


def main() -> int:
    a, b = grab(sys.argv[1]), grab(sys.argv[2])
    show("A' 开关关（对照）", a)
    show("B' 开关开（处理）", b)
    print("\n===== 叠加/显著性 =====")
    for f in ("p50", "p90", "mx"):
        va = [x[f] for x in a["wins"]]
        vb = [x[f] for x in b["wins"]]
        _u, p = mannwhitney(va, vb)
        da, db = st.median(va), st.median(vb)
        print(f"  {f:<3}: 中位 {da:8.0f} → {db:8.0f}  ({db-da:+.0f})   "
              f"Mann-Whitney p={p:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
