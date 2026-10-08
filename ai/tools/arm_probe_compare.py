"""从跑批日志里抽 `[probe]` 分位窗口，跨桌聚合（R8 判据仪器用）。

`tools/audit_run.py` 只认 `[http-probe]`（网络段分桶），**不认** `[probe]` 这一族
（`poll_rt` / `apply` / `poll_gap` / `known_fetch`）。而 R8 的判据恰恰是
`known_fetch` = 「notify 水位越过我们 → 内容真到手」的全长（含中间所有失败与退避）。

每行形如：
  [probe] token <gid> known_fetch(ms) n=200 p50=0 p90=1146 p99=2496 max=3341
`_probe_add` 每攒满 200 条打一行并清空，所以一行 = 一个 200 样本的窗；
**最后一个不满 200 的尾巴不会打**（这是已知的仪器截断，不是漏数据）。

聚合口径：对每个分位取**窗间中位**（避免某一桌的极端窗主导），并给出窗数与样本量。
"""
from __future__ import annotations

import re
import statistics as st
import sys
from collections import defaultdict

LINE = re.compile(
    r"\[probe\]\s+(\S+)\s+(\S+)\s+(\w+)\(ms\)\s+n=(\d+)\s+"
    r"p50=(-?[\d.]+)\s+p90=(-?[\d.]+)\s+p99=(-?[\d.]+)\s+max=(-?[\d.]+)")


def collect(path: str) -> dict[str, dict[str, list]]:
    out: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = LINE.search(line)
            if not m:
                continue
            _role, gid, key, n, p50, p90, p99, mx = m.groups()
            d = out[key]
            d["n"].append(int(n))
            d["p50"].append(float(p50))
            d["p90"].append(float(p90))
            d["p99"].append(float(p99))
            d["max"].append(float(mx))
            d["gids"].append(gid)
    return out


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    for path in sys.argv[1:]:
        print(f"\n=== {path} ===")
        data = collect(path)
        if not data:
            print("  （没有 [probe] 窗口行）")
        for key in sorted(data):
            d = data[key]
            cells = []
            for tag in ("p50", "p90", "p99"):
                cells.append(f"{tag}={st.median(d[tag]):.0f}")
            print(f"  {key:<12} 窗数={len(d['n']):<4} 样本={sum(d['n']):<7} "
                  f"窗间中位 " + " ".join(cells) + f"  最大批max={max(d['max']):.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
