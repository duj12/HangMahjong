#!/usr/bin/env python3
"""把多份 `hzbot.eval.bench` 连庄输出**等权合并**成一份（"配对/几何均衡"估计）。

为什么需要：单臂 100 桌的场级 CI 有 ±14 分宽（场间方差大）；把**座位几何/相对次序不同**
的臂合起来（而不是把同一臂重复跑）才既加样本又不带偏。

怎么恢复方差：bench 的主表打印 `均分/场 μ` 与 `场级95%CI`，故
    sd_场 = CI半宽 · √场数 / 1.96
不用 `m_delta_sq`（未打印）。合并：
    μ* = Σ mᵢμᵢ / Σmᵢ
    var* = Σ[ mᵢ·varᵢ + mᵢ(μᵢ−μ*)² ] / Σmᵢ      ← 含臂间均值差（等权臂才正确）
    CI* = 1.96·√(var*/Σmᵢ)

率类指标按原始计数加权合并（胡率 Σhu/Σn、爆头率 Σ爆头/Σhu、均番 Σfan·hu/Σhu、
庄均分 Σ庄均分·庄局/Σ庄局）。

用法：
    python tools/pool_bench.py arm1.txt arm2.txt [...]      # 打印合并表
"""
from __future__ import annotations

import math
import pathlib
import re
import sys

_MAIN = re.compile(
    r"^(\S+)\s+(-?\d+)\s+(-?\d+\.\d+)\s+(-?\d+\.\d+) ~ (-?\d+\.\d+)\s+"
    r"(\d+)\s+([\d.]+)%\s+(\d+)\s+(\d+)\s+([\d.]+)%\s+(\d+)\s+(-?\d+\.\d+)")
_KIND = re.compile(
    r"^(\S+)\s+(\d+)│\s*([\d.]+)%\s+(\d+)\s+(\d+)\s+(\d+)│\s*([\d.]+)%\s+"
    r"(\d+)\s+([\d.]+)%\s+(\d+)│\s*([\d.]+)\s+([\d.]+)%\s+([\d.]+)%\s+([\d.]+)%")
_HDR = re.compile(r"连庄整场 bench：(\d+) 场 × (\d+) 局")


def parse(text: str) -> tuple[int, dict]:
    hdr = _HDR.search(text)
    if not hdr:
        raise SystemExit("不是连庄 bench 输出（找不到表头）")
    matches = int(hdr.group(1))
    rows: dict[str, dict] = {}
    for line in text.splitlines():
        line = line.strip()
        m = _MAIN.match(line)
        if m:
            rows.setdefault(m.group(1), {}).update(
                mean=float(m.group(3)), ci=float(m.group(5)) - float(m.group(3)),
                n=int(m.group(6)), hu_pct=float(m.group(7)), baotou=int(m.group(8)),
                dealer_rounds=int(m.group(9)), dealer_hu_pct=float(m.group(10)),
                dealer_mean=float(m.group(12)))
            continue
        k = _KIND.match(line)
        if k:
            rows.setdefault(k.group(1), {}).update(
                hu=int(k.group(2)), seven_pct=float(k.group(3)),
                lux1=int(k.group(4)), lux2=int(k.group(5)), lux3=int(k.group(6)),
                baotou_pct=float(k.group(7)), gang_win=int(k.group(8)),
                drift_pct=float(k.group(9)), four_white=int(k.group(10)),
                fan=float(k.group(11)), fan4_pct=float(k.group(12)),
                fan8_pct=float(k.group(13)), fan16_pct=float(k.group(14)))
    return matches, rows


def pooled(paths: list[pathlib.Path]) -> list[dict]:
    arms = [parse(p.read_text(encoding="utf-8")) for p in paths]
    names = list(arms[0][1])
    out = []
    for nm in names:
        m_tot = sum(a[0] for a in arms)
        # 场级：均值 + 方差（由 CI 反推 sd = CI·√m/1.96）
        mu = sum(a[0] * a[1][nm]["mean"] for a in arms) / m_tot
        var = sum(a[0] * ((a[1][nm]["ci"] * math.sqrt(a[0]) / 1.96) ** 2
                          + (a[1][nm]["mean"] - mu) ** 2) for a in arms) / m_tot
        ci = 1.96 * math.sqrt(var / m_tot)
        n = sum(a[1][nm]["n"] for a in arms)
        hu = sum(a[1][nm]["hu"] for a in arms)
        baotou = sum(a[1][nm]["baotou"] for a in arms)
        fan = sum(a[1][nm]["fan"] * a[1][nm]["hu"] for a in arms)
        dr = sum(a[1][nm]["dealer_rounds"] for a in arms)
        dp = sum(a[1][nm]["dealer_mean"] * a[1][nm]["dealer_rounds"] for a in arms)
        out.append(dict(
            name=nm, total=sum(a[0] * a[1][nm]["mean"] for a in arms), mean=mu,
            ci=ci, matches=m_tot, n=n,
            hu_pct=hu / max(n, 1) * 100, baotou_pct=baotou / max(hu, 1) * 100,
            fan=fan / max(hu, 1), dealer_rounds=dr,
            dealer_hu_pct=sum(a[1][nm]["dealer_hu_pct"] * a[1][nm]["dealer_rounds"]
                              for a in arms) / max(dr, 1),
            dealer_mean=dp / max(dr, 1),
            seven_pct=sum(a[1][nm]["seven_pct"] * a[1][nm]["hu"] for a in arms) / max(hu, 1),
            fan4_pct=sum(a[1][nm]["fan4_pct"] * a[1][nm]["hu"] for a in arms) / max(hu, 1),
            drift_pct=sum(a[1][nm]["drift_pct"] * a[1][nm]["hu"] for a in arms) / max(hu, 1)))
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 2
    rows = pooled([pathlib.Path(a) for a in argv])
    print(f"== 合并 {len(argv)} 臂 ==")
    print(f"{'策略':<10}{'总分':>9}{'均分/场':>10}{'CI(场级95%)':>20}{'场数':>6}"
          f"{'席局':>7}{'胡率':>8}{'爆头率':>8}{'均番':>7}{'庄均分/局':>10}")
    for r in rows:
        ci_txt = f"{r['mean'] - r['ci']:.2f} ~ {r['mean'] + r['ci']:.2f}"
        print(f"{r['name']:<10}{r['total']:>9.0f}{r['mean']:>10.2f}"
              f"{ci_txt:>20}"
              f"{r['matches']:>6}{r['n']:>7}{r['hu_pct']:>7.1f}%"
              f"{r['baotou_pct']:>7.1f}%{r['fan']:>7.2f}"
              f"{r['dealer_mean']:>10.2f}")
    print()
    print(f"{'策略':<10}{'七对%':>7}{'≥4番%':>8}{'飘%':>7}{'庄胡率':>8}")
    for r in rows:
        print(f"{r['name']:<10}{r['seven_pct']:>6.1f}%{r['fan4_pct']:>7.1f}%"
              f"{r['drift_pct']:>6.1f}%{r['dealer_hu_pct']:>7.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
