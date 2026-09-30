#!/usr/bin/env python3
"""4 方对拍：把 6 种**环序**各自的 bench 输出拼成矩阵 + 顺序均衡平均。

（配套 `tools/pool_bench.py`：任意几臂等权合并。两者都只读 bench 的文本输出，不重跑。）

为什么是 6 种环序：`bench` 的轮换 `names[(k+m)%4]` 对 4 个不同策略会遍历 4 种**绝对座位**排列，
但**保持相对次序（循环序）不变** —— 而吃只吃上家，所以"谁是谁上家"这一维在单臂里是固定的。
4 个不同项的不同循环序恰好 (4-1)! = 6 种；把 6 种等权合并才是顺序均衡的比较。

文件名约定：`bench_4way_ord_<xyz>_100x16.txt`，`xyz` = v3 之后其余三家的排列
（567 = [smart3,smart5,smart6,smart7]，765 = [smart3,smart7,smart6,smart5]，余同）。

用法：
    python tools/order_matrix.py logs/_scratch/bench_4way_ord_*_100x16.txt
"""
from __future__ import annotations

import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from pool_bench import parse, pooled  # noqa: E402


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    paths = [pathlib.Path(a) for a in argv]
    if len(paths) < 2:
        print(__doc__)
        return 2
    arms = [(p, *parse(p.read_text(encoding="utf-8"))) for p in paths]
    names = list(arms[0][2])                       # 保序（= 第 1 臂的 --seats 顺序）
    order_of = {p.stem.split("ord_")[-1].split("_")[0]: (p, rows) for p, _, rows in arms}

    print("== 每臂每策略：均分/场（CI 不含 0 标 *）==")
    hdr = "策略".ljust(9) + "".join(f"{tag:>14}" for tag in order_of)
    print(hdr + f"{'摆幅':>9}")
    for nm in names:
        cells, means = [], []
        for tag, (p, rows) in order_of.items():
            r = rows[nm]
            lo, hi = r["mean"] - r["ci"], r["mean"] + r["ci"]
            star = "*" if lo > 0 or hi < 0 else " "
            cells.append(f"{r['mean']:>+8.2f}{star}    ")
            means.append(r["mean"])
        print(f"{nm:<9}" + "".join(cells) + f"{max(means) - min(means):>9.2f}")
    print("（* = 该臂 CI(场级95%) 不含 0；摆幅 = 跨 6 种环序的极差 = **顺序效应**的大小）")

    print()
    print(f"== 顺序均衡（{len(paths)} 臂等权合并）==")
    rows = pooled(paths)
    print(f"{'策略':<10}{'均分/场':>10}{'CI(场级95%)':>20}{'场数':>6}{'席局':>7}"
          f"{'胡率':>8}{'爆头率':>8}{'均番':>7}{'庄均分/局':>10}")
    for r in rows:
        ci_txt = f"{r['mean'] - r['ci']:.2f} ~ {r['mean'] + r['ci']:.2f}"
        print(f"{r['name']:<10}{r['mean']:>10.2f}{ci_txt:>20}{r['matches']:>6}"
              f"{r['n']:>7}{r['hu_pct']:>7.1f}%{r['baotou_pct']:>7.1f}%"
              f"{r['fan']:>7.2f}{r['dealer_mean']:>10.2f}")
    print()
    print(f"{'策略':<10}{'七对%':>7}{'≥4番%':>8}{'飘%':>7}{'庄胡率':>8}")
    for r in rows:
        print(f"{r['name']:<10}{r['seven_pct']:>6.1f}%{r['fan4_pct']:>7.1f}%"
              f"{r['drift_pct']:>6.1f}%{r['dealer_hu_pct']:>7.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
