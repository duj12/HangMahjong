#!/usr/bin/env python3
"""把**真服（net）**的实际决策与**本地策略**在同一份输入上逐手对账。

    python tools/net_align.py --log logs/free_smart8_1002_2259/run.log

数据源＝真服 `[diag]` 行（带 `手/副露/可见/fd`）—— **完全绕开离线重放的状态重建**，
所以它量的是「同一输入下 net 与本地策略是否一致」，不是「重放像不像」。

三类**不算分歧**（只给提醒）：
1. **服务端代打**：日志里有「疑似服务端代打」/「开局第一手被代打」的手（超时摸切）
2. **`fd` 残留**：`decide_claim` 预置的 `_forced_discard` 没被消费掉，下一手盲打了它
   —— 离线复现是全新实例（`fd=None`），必然不同，不是策略分叉
3. **副露后的弃张**：那一手由 `_decide_claim` 的 `_forced_discard` 决定，不走普通弃牌
   （本工具对副露手单独分组，默认不计入"门清分歧"）

⚠️ `[diag]` 的两个字段有坑（2026-10-02 踩过）：`手=` 是 **sorted** 过的、副露用 **`;`** 分隔
（不是逗号）。按逗号切会把多副露的手解析成垃圾。
"""
from __future__ import annotations

import argparse
import os
import re
import sys

AI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, AI)
sys.path.insert(0, os.path.join(AI, "tools"))

from hzbot.engine.tiles import code2id, ids2codes, parse          # noqa: E402
from hzbot.strategy.smart import SmartV8Policy                    # noqa: E402
from replay_compare import _Board                                 # noqa: E402

_DIAG = re.compile(
    r"\[diag\] \S+ (\S+) 决策=(\{'action': '(\w+)'(?:, 'tile': '(.+?)')?.*?\}) "
    r"手=(\S+) 副露=(\S+) 可见=(\{[^}]*\})(?: fd=(\S+))?")
_VIS = re.compile(r"([^\s,{}:]+):(\d+)")
_DAIDA = re.compile(r"疑似服务端代打：我方未提交却被打出 (\S+)|开局第一手被代打")


def melds_of(s: str) -> list[dict]:
    """`chi:2b3b;peng:9b9b9b` → 副露 dict 列表（**分号**分隔，字牌 1 字）。"""
    out = []
    if s in ("-", ""):
        return out
    for tok in s.split(";"):
        tok = tok.strip()
        if ":" not in tok:
            continue
        k, t = tok.split(":", 1)
        tiles, i = [], 0
        while i < len(t):
            if t[i].isdigit() and i + 1 < len(t) and t[i + 1] in "wbt":
                tiles.append(t[i:i + 2])
                i += 2
            else:
                tiles.append(t[i])
                i += 1
        out.append({"kind": k.strip(), "tiles": tiles})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True)
    a = ap.parse_args()
    txt = open(a.log, errors="ignore").read()
    n_daida = len(_DAIDA.findall(txt))
    P = SmartV8Policy()
    stat = {"总": 0, "代打": 0, "异常": 0, "fd残留": 0}
    bad_men, bad_mel, bad_fl, ok = [], [], [], 0
    for line in txt.split("\n"):
        m = _DIAG.search(line)
        if not m:
            continue
        gid, action, tile, hand, mel_s, vis_s, fd = (
            m.group(1), m.group(3), m.group(4), m.group(5), m.group(6), m.group(7),
            m.group(8))
        if action != "discard":
            continue
        stat["总"] += 1
        melds = melds_of(mel_s)
        pub = [0] * 34
        for k2, cnt in _VIS.findall(vis_s):
            pub[code2id(k2)] = int(cnt)
        ids = parse(hand)
        if len(ids) != 14 - 3 * len(melds):
            stat["异常"] += 1
            continue
        try:
            r = SmartV8Policy().decide(
                _Board(list(ids2codes(sorted(ids))), melds, pub, False, None, -1, -1))
            got = r["tile"] if r else None
        except Exception as e:                                     # noqa: BLE001
            stat["异常"] += 1
            continue
        if got == tile:
            ok += 1
            continue
        row = (gid, hand, mel_s if mel_s != "-" else "", tile, got, fd, len(melds))
        if fd and fd != "None":
            stat["fd残留"] += 1
            bad_fl.append(row)
        elif melds:
            bad_mel.append(row)         # 副露后：那一手由 _forced_discard 定，另算
        else:
            bad_men.append(row)         # 门清：走普通弃牌，**这才是真分歧**

    print(f"日志 {a.log}")
    print(f"  [diag] 弃牌决策点 {stat['总']}；本日志代打标记 {n_daida} 条；解析/异常 {stat['异常']}")
    print(f"  一致 {ok}；**不一致 {stat['总']-ok-stat['异常']}**")
    print(f"    其中 fd 残留（不算分歧）{stat['fd残留']}")
    print(f"    ⚠️ 代打相关的手请对照上面 {n_daida} 条标记排除（超时摸切不算分歧）")
    print(f"\n  **门清（真分歧，{len(bad_men)} 手）**：")
    for gid, h, mm, want, got, fd, nm in bad_men[:16]:
        print(f"    手 {h}  真服 {want} / 本地 {got}")
    print(f"\n  副露后（由 _forced_discard 定，{len(bad_mel)} 手）—— 默认不算分歧")
    for gid, h, mm, want, got, fd, nm in bad_mel[:4]:
        print(f"    副露 {mm:<18} 真服 {want} / 本地 {got}")


main()
