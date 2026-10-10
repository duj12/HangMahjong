#!/usr/bin/env python
"""按轮把「净分」归因到健康（代打/沉默）与弃胡，并统计听牌次数 / 弃胡收益。

背景（2026-10-10）：自由对战连续几轮净分为负（r17 第 10~12 轮 = -79 / -112 / -81），
要回答的问题是「是链路健康率拖的，还是弃胡策略丢的」。本脚本把一条 `run.log`
拆成**按轮**的一张表：

    轮 | 净分 | 我胡次数/番 | 弃胡次数/放掉番 | 代打 | 出牌决策 | 听牌手数 | 听牌率

口径（都可复现，逐条写清，别的地方引用请连口径一起引）：

* **轮** = 一次 10 桌会话（房）。room id 在 gid 里（`a_<room>_r1_b<B>_t0`），`_r1`
  恒为 1（那是**赛事轮号**，不是小局号，小局号只在 `疑似服务端代打` 行的括号里），
  所以按 room **首现顺序**编号，与 `第 N 轮结束 … 本轮净分=` 对齐。
* **听牌手数** = 出牌决策里「打完这张后 13-3M 暗牌已成听」的手数（引擎 `tenpai_waits`）。
  分母 = 该轮**全部**出牌决策（`[diag] 决策={'action': 'discard' …}`）。杠后补牌
  （`gang` 决策）不计入分母 —— 它的手长不是 14-3M，不属同一口径。
* **弃胡放掉番** = `[hu-probe] … → 弃胡N` 那手**若照胡**能拿的番（`compute_fan_tally`，
  爆头/动作链/七对/4 白按行内的 `pb` / `chain` 计）。**是番不是分**：赔付倍率还要
  乘庄闲因子（庄 ×8 三家 / 闲 ×8+1+1），日志里没有该手当时的庄位，所以只在
  汇总处按「期望倍率」给一个分数量级，别当精确分。
* **代打** = `疑似服务端代打` 行（我方未提交、牌却被服务端打出）。它是**唯一**
  一条「我们没动作」的证据，故健康侧就看它与 `单桌沉默`。
* **我胡番** 取 `[token] … 我胡 fan=N`（服务端 `round_ended` 确认的番），不做本地重算 ——
  这条与 `[hu-probe] … 服务端确认 ✅（fan=N）` 是同一次事件的两个视角。

用法::

    python ai/tools/round_attrib.py ai/logs/free_prod_1010_r17_verify/run.log
    python ai/tools/round_attrib.py <run.log> --md out.md
"""
from __future__ import annotations

import argparse
import collections
import re
import sys
from pathlib import Path

# 完整的桌子 id（room + 批 + 桌）：**小局时间线必须以它为键** —— 只取 room 会把同一房
# 10 张桌的局号混成一个（实测 91 次弃胡里有 5 次被并到"局8"，纯属串台）。
GID_FULL = r"(a_[0-9a-f]{12}(?:_r[0-9a-f]*)?_b\d+_t\d+)"
ROOM = re.compile(r"\b(a_[0-9a-f]{12})(?:_r[0-9a-f]*)?_b\d+_t\d+\b")
ROUND_END = re.compile(r"第 (\d+) 轮结束 .* 本轮净分=(-?\d+)")
# `[diag] … 决策={'action': 'discard', 'tile': '西'} 手=1w2w… 副露=- 可见={} …`
DIAG = re.compile(
    r"\[diag\]\s+\S+\s+" + GID_FULL + r"\s+"
    r"seq=-?\d+\s+决策=(?P<act>\{[^}]*\})\s+手=(?P<hand>\S+)\s+副露=(?P<melds>\S+)"
)
TILE = re.compile(r"'tile':\s*'([^']*)'")
ACTION = re.compile(r"'action':\s*'([^']*)'")
# `[hu-probe] token gid 座2 pb=True chain=0 白=2 live=46(墙=82 tail=20) 摸=3w 副露=2 consumed=15 手=… → 弃胡10`
HU_DECIDE = re.compile(
    r"\[hu-probe\]\s+\S+\s+" + GID_FULL + r"\s+"
    r"座-?\d+\s+pb=(?P<pb>True|False)\s+chain=(?P<chain>-?\d+)\s+白=\d+\s+"
    r"live=-?\d+\(墙=-?\d+\s+tail=\d+\)\s+摸=(?P<draw>\S+)\s+副露=(?P<m>\d+)\s+"
    r"consumed=\d+\s+手=(?P<hand>\S+)\s+→\s+(?P<dec>\S+)"
)
MY_HU = re.compile(r"\[token\]\s+" + GID_FULL + r"\s+我胡 fan=(\d+)")
HU_SUBMIT = re.compile(r"\[hu-probe\]\s+" + GID_FULL + r"\s+r\d+ hu 已提交")
HU_CONFIRM = re.compile(r"\[hu-probe\]\s+" + GID_FULL + r"\s+r\d+ hu 对账：服务端确认")
HU_FALSE = re.compile(r"\[hu-probe\]\s+" + GID_FULL + r"\s+r\d+ \*\*hu 假阳\*\*")
DAIDA = re.compile(r"疑似服务端代打：我方未提交却被打出")
CLAIM = re.compile(
    r"\[claim-probe\]\s+\S+\s+" + GID_FULL + r"\s+"
    r"(?:chi|peng|gang_ming|gang_an|gang_add)\s+\S+\s+.*?\bok=(True|False)"
)
KYOKU = re.compile(
    r"\[token\]\s+" + GID_FULL + r"\s+=====\s+第\s+(\d+)\s+局开始"
)


def _room_of(gid: str) -> str:
    m = ROOM.search(gid)
    return m.group(1) if m else gid


def _hms(line: str) -> int:
    """行首 `HH:MM:SS` → 当天秒数（跨零点会回绕，本脚本的 run 都在白天，够用）。"""
    try:
        h, m, s = line[:8].split(":")
        return int(h) * 3600 + int(m) * 60 + int(s)
    except (ValueError, IndexError):
        return -1


def _melds_from_field(field: str) -> list[dict]:
    """`副露=-` / `peng:7b7b7b;chi:7t8t` → melds 列表（只用组数，引擎不读 tiles）。"""
    if field in ("-", "", None):
        return []
    return [{"kind": part.split(":")[0], "tiles": []} for part in field.split(";") if part]


def analyse(path: Path):
    from hzbot.engine.eval_hand import tenpai_waits
    from hzbot.engine.scoring import FanFactors, compute_fan_tally
    from hzbot.engine.tiles import parse

    order: list[str] = []                      # room 首现顺序 → 轮号
    net: dict[int, int] = {}
    per = collections.defaultdict(lambda: collections.Counter())
    hu_fan: dict[int, list[int]] = collections.defaultdict(list)
    decay_fan: dict[int, list[int]] = collections.defaultdict(list)
    # 弃胡收益用的**逐小局**时间线：gid → 当前局号；以及 (gid, 局号, 秒, 番) 事件表
    kyoku_now: dict[str, int] = {}
    was_tenpai: dict[tuple[str, int], bool] = {}
    declines: list[tuple[str, int, int, int]] = []   # (gid, 局号, 秒, 放掉番)
    my_hus: list[tuple[str, int, int, int]] = []     # (gid, 局号, 秒, 到手番)
    rounds_end = 0

    def rnd(room: str) -> int:
        if room not in order:
            order.append(room)
        return order.index(room) + 1

    for line in path.open(encoding="utf-8", errors="replace"):
        _sec = _hms(line)
        m = KYOKU.search(line)
        if m:
            kyoku_now[m.group(1)] = int(m.group(2))
            per[rnd(_room_of(m.group(1)))]["kyoku"] += 1
            continue
        m = ROUND_END.search(line)
        if m:
            rounds_end += 1
            net[int(m.group(1))] = int(m.group(2))
        m = DIAG.search(line)
        if m:
            r = rnd(_room_of(m.group(1)))
            c = per[r]
            c["decisions"] += 1
            act = ACTION.search(m.group("act"))
            if not act or act.group(1) != "discard":
                continue
            c["discards"] += 1
            hand = parse(m.group("hand"))
            tile = TILE.search(m.group("act"))
            if tile:
                for t in parse(tile.group(1)):
                    if t in hand:
                        hand.remove(t)
                        break
            melds = _melds_from_field(m.group("melds"))
            if len(hand) != 13 - 3 * len(melds):
                c["hand_off_inv"] += 1
                continue
            try:
                tp = bool(tenpai_waits(hand, melds))
                if tp:
                    c["tenpai_turns"] += 1
                key = (m.group(1), kyoku_now.get(m.group(1), -1))
                if tp and not was_tenpai.get(key, False):
                    c["tenpai_enter"] += 1
                was_tenpai[key] = tp
            except ValueError:
                c["hand_off_inv"] += 1
            continue
        m = HU_DECIDE.search(line)
        if m:
            r = rnd(_room_of(m.group(1)))
            c = per[r]
            dec = m.group("dec")
            c["hu_probe"] += 1
            if dec == "hu":
                c["probe_hu"] += 1
                continue
            c["decline"] += 1
            try:
                tal = compute_fan_tally(
                    parse(m.group("hand")),
                    [{"kind": "", "tiles": []}] * int(m.group("m")),
                    seat_baotou=(m.group("pb") == "True"),
                    seat_chain=int(m.group("chain")),
                    seat_is_dealer=False,
                    factors=FanFactors(),
                )
                decay_fan[r].append(tal.fan)
                declines.append((m.group(1), kyoku_now.get(m.group(1), -1), _sec, tal.fan))
            except Exception:  # noqa: BLE001 只影响这一手的番，不拖垮统计
                pass
            continue
        m = MY_HU.search(line)
        if m:
            r = rnd(_room_of(m.group(1)))
            per[r]["my_hu"] += 1
            _f = int(m.group(2))
            hu_fan[r].append(_f)
            my_hus.append((m.group(1), kyoku_now.get(m.group(1), -1), _sec, _f))
            continue
        for rx, key in ((HU_SUBMIT, "hu_submit"), (HU_CONFIRM, "hu_confirm"),
                        (HU_FALSE, "hu_false")):
            m = rx.search(line)
            if m:
                per[rnd(_room_of(m.group(1)))][key] += 1
                break
        if DAIDA.search(line):
            m = ROOM.search(line)
            if m:
                per[rnd(m.group(1))]["daida"] += 1
            continue
        m = CLAIM.search(line)
        if m:
            c = per[rnd(_room_of(m.group(1)))]
            c["claim_ok" if m.group(2) == "True" else "claim_bad"] += 1
    return order, net, per, hu_fan, decay_fan, rounds_end, declines, my_hus


def _pearson(xs, ys) -> float:
    n = len(xs)
    if n < 3:
        return float("nan")
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = sum((x - mx) ** 2 for x in xs) ** 0.5
    dy = sum((y - my) ** 2 for y in ys) ** 0.5
    return num / (dx * dy) if dx and dy else float("nan")


METRICS = (
    ("hufan", "我胡番", "我们胡得越多 → 净分越高（正常）"),
    ("hu", "我胡次数", "同上"),
    ("decfan", "弃胡放掉番", "若弃胡是元凶，应显著为负"),
    ("dec", "弃胡次数", "同上"),
    ("daida", "代打次数", "若健康是元凶，应显著为负"),
    ("cbad", "副露失败数（枪口径）", "副露丢窗口 → 少副露 → 应偏负"),
    ("tenpai", "听牌手数", "听得多说明牌效正常；听得多还输 = 别人的运气"),
)


def _rows(order, net, per, hu_fan, decay_fan) -> list[dict]:
    out = []
    for i, room in enumerate(order, 1):
        c, hf, df = per[i], hu_fan.get(i, []), decay_fan.get(i, [])
        out.append({"i": i, "room": room, "net": net.get(i), "hu": c["my_hu"],
                    "hufan": sum(hf), "dec": c["decline"], "decfan": sum(df),
                    "daida": c["daida"], "cbad": c["claim_bad"],
                    "cl": c["claim_ok"] + c["claim_bad"], "tenpai": c["tenpai_turns"]})
    return out


def _rows_of(res) -> list[dict]:
    return _rows(res[0], res[1], res[2], res[3], res[4])


def _pooled_section(pooled: list[dict]) -> str:
    done = [r for r in pooled if r["net"] is not None]
    L = ["# 多轮池化相关（跨 run，仅已结束的轮）\n",
         "\n共 %d 轮。\n" % len(done),
         "\n| 与净分的 Pearson r | 值 | 读法 |", "|---|---|---|"]
    for key, name, note in METRICS:
        L.append("| %s | %+.2f | %s |" % (
            name, _pearson([r["net"] for r in done], [r[key] for r in done]), note))
    L.append("\n> 95%% 噪声带约 ±%.2f。\n" % (2 / max(len(done) - 3, 1) ** 0.5))
    return "\n".join(L)


def render(path: Path, order, net, per, hu_fan, decay_fan, rounds_end,
           declines, my_hus) -> str:
    L: list[str] = []
    L.append("# 按轮归因：净分 vs 健康 vs 弃胡\n")
    L.append("源：`%s`（共 %d 个房 = %d 轮）\n" % (path, len(order), rounds_end))
    L.append("\n| 轮 | 小局 | 净分 | 我胡 次数/番 | 弃胡 次数/放掉番 | 代打 | 副露失败(枪) | 出牌决策 | 听牌手数/进听 | 听牌率 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    t = collections.Counter()
    rows: list[dict] = []
    for i, room in enumerate(order, 1):
        c = per[i]
        hf, df = hu_fan.get(i, []), decay_fan.get(i, [])
        rate = (100.0 * c["tenpai_turns"] / c["discards"]) if c["discards"] else 0.0
        cl = c["claim_ok"] + c["claim_bad"]
        L.append("| %d | %d | %s | %d / %d | %d / %d | %d | %d/%d | %d | %d/%d | %.0f%% |" % (
            i, c["kyoku"], net.get(i, "…"), c["my_hu"], sum(hf),
            c["decline"], sum(df), c["daida"], c["claim_bad"], cl, c["discards"],
            c["tenpai_turns"], c["tenpai_enter"], rate))
        rows.append({"i": i, "net": net.get(i), "hu": c["my_hu"], "hufan": sum(hf),
                     "dec": c["decline"], "decfan": sum(df), "daida": c["daida"],
                     "cbad": c["claim_bad"], "cl": cl,
                     "tenpai": c["tenpai_turns"]})
        for k in ("my_hu", "decline", "daida", "discards", "tenpai_turns",
                  "tenpai_enter", "kyoku", "hand_off_inv"):
            t[k] += c[k]
        t["claim_ok"] += c["claim_ok"]
        t["claim_bad"] += c["claim_bad"]
        t["hu_fan"] += sum(hf)
        t["decline_fan"] += sum(df)
        t["hu_submit"] += c["hu_submit"]
        t["hu_confirm"] += c["hu_confirm"]
        t["hu_false"] += c["hu_false"]
    cl = t["claim_ok"] + t["claim_bad"]
    L.append("\n**合计**：小局 %d；我胡 %d 次 / %d 番（%.0f%% 的小局）；"
             "弃胡 %d 次 / 放掉 %d 番；"
             "代打 %d 次；出牌决策 %d；听牌 %d 手（%.1f%%，%.1f 手/局）、进听 %d 次（%.2f 次/局）；"
             "副露失败 %d/%d（%.1f%%）；hu 提交 %d / 确认 %d / 假阳 %d；手长越界 %d。" % (
                 t["kyoku"], t["my_hu"], t["hu_fan"],
                 100.0 * t["my_hu"] / t["kyoku"] if t["kyoku"] else 0.0,
                 t["decline"], t["decline_fan"], t["daida"],
                 t["discards"], t["tenpai_turns"],
                 (100.0 * t["tenpai_turns"] / t["discards"]) if t["discards"] else 0.0,
                 t["tenpai_turns"] / t["kyoku"] if t["kyoku"] else 0.0,
                 t["tenpai_enter"], t["tenpai_enter"] / t["kyoku"] if t["kyoku"] else 0.0,
                 t["claim_bad"], cl, (100.0 * t["claim_bad"] / cl) if cl else 0.0,
                 t["hu_submit"], t["hu_confirm"], t["hu_false"], t["hand_off_inv"]))
    done = [r for r in rows if r["net"] is not None]
    L.append("\n## 净分与各量的相关（仅计入已结束的 %d 轮）\n" % len(done))
    L.append("\n| 与净分的 Pearson r | 值 | 读法 |")
    L.append("|---|---|---|")
    for key, name, note in METRICS:
        L.append("| %s | %+.2f | %s |" % (
            name, _pearson([r["net"] for r in done], [r[key] for r in done]), note))
    L.append("\n> n=%d，r 的 95%% 噪声带约 ±%.2f —— 别把 0.3 这种量级读成结论。\n"
             % (len(done), 2 / max(len(done) - 3, 1) ** 0.5))
    L.extend(_decline_section(declines, my_hus))
    return "\n".join(L) + "\n"


def _decline_section(declines, my_hus) -> list[str]:
    """弃胡收益：**同一小局内**「弃胡放掉的番」 vs 「随后真胡回的番」。

    为什么必须锁「同一小局」：弃胡的赌注就是「这一局下一张/下一巡能摸回更大的」——
    若把下一小局的胡也算进来，等于把「我们反正会胡」当成弃胡的功劳（前一轮分析
    报的「90% 弃胡后同轮又胡回」就是被这个口径放大的：同**轮**不是同**局**）。
    小局边界取 `===== 第 N 局开始 =====`（每桌每局一行）。

    ⚠️ **按 (桌, 小局) 归组，不按次**：同一小局里可能连弃 2~3 次（实测最多 3 次），
    而它只可能换来**一次**胡。按次记会把那一次胡的番重复记 2~3 遍（前一轮的 +156
    番就是这么来的）。
    """
    L: list[str] = []
    L.append("\n## 弃胡收益（按【桌×小局】归组：放掉的番 vs 随后胡回的番）\n")
    hu_by: dict[tuple[str, int], int] = {}
    for gid, k, sec, fan in my_hus:
        hu_by[(gid, k)] = fan          # 同一小局只会胡一次
    groups: dict[tuple[str, int], list[tuple[int, int]]] = {}
    for gid, k, sec, fan in declines:
        groups.setdefault((gid, k), []).append((sec, fan))
    same_win = miss = n = 0
    forgone = got = 0
    look: list[str] = []
    for (gid, k), evs in sorted(groups.items(), key=lambda kv: min(s for s, _ in kv[1])):
        drop = sum(f for _, f in evs)
        n += len(evs)
        forgone += drop
        got_f = hu_by.get((gid, k))
        if got_f is None:
            miss += 1
            look.append("| %s | 局%d | %d 次/%d 番 | — | 没胡回（别家先胡/流局） |"
                        % (gid[-6:], k, len(evs), drop))
        else:
            same_win += 1
            got += got_f
            look.append("| %s | 局%d | %d 次/%d 番 | %d | %+d |"
                        % (gid[-6:], k, len(evs), drop, got_f, got_f - drop))
    ng = len(groups)
    L.append("\n| 判据 | 值 |")
    L.append("|---|---|")
    L.append("| 弃胡总次数 / 涉及小局 | %d / %d |" % (n, ng))
    L.append("| 其中**同一小局内又胡回** | %d / %d 局（%.0f%%） |" % (
        same_win, ng, 100.0 * same_win / ng if ng else 0.0))
    L.append("| 同局没胡回 | %d / %d 局（%.0f%%） |" % (
        miss, ng, 100.0 * miss / ng if ng else 0.0))
    L.append("| 放掉合计番 | %d（均 %.2f） |" % (forgone, forgone / n if n else 0.0))
    L.append("| 胡回合计番 | %d（均 %.2f） |" % (got, got / same_win if same_win else 0.0))
    L.append("| **净番（胡回 − 放掉）** | **%+d**（均 %+.2f/次、%+.2f/局） |" % (
        got - forgone, (got - forgone) / n if n else 0.0,
        (got - forgone) / ng if ng else 0.0))
    L.append("\n> 「胡回」只数**同局**。注意这条**不是完整 EV**：它没扣「同局没胡回」"
             "那几手本可立刻到手的赔付差（我们放弃的胡若成立，别家也少拿一份）。"
             "番 → 分的换算还要乘庄闲因子（庄 ×8 三家 = 24、闲 ×10），"
             "日志里没有该手当时的庄位，取期望倍率 **≈13.5** 只给量级："
             "净 **%+d 番 ≈ %+d 分 / 整条 run（%d 桌出现过弃胡）**。\n" % (
                 got - forgone, round((got - forgone) * 13.5),
                 len({g for g, _ in groups})))
    L.append("\n<details><summary>逐【桌×小局】明细</summary>\n")
    L.append("\n| 桌 | 局 | 弃胡 | 胡回番 | 差 |")
    L.append("|---|---|---|---|---|")
    L.extend(look)
    L.append("\n</details>\n")
    return L


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="按轮归因：净分 vs 健康 vs 弃胡")
    ap.add_argument("log", type=Path, nargs="+")
    ap.add_argument("--md", type=Path, default=None)
    a = ap.parse_args(argv)
    parts = []
    pooled: list[dict] = []
    for p in a.log:
        res = analyse(p)
        parts.append(render(p, *res))
        pooled.extend(_rows_of(res))
    text = "\n\n---\n\n".join(parts)
    if len(a.log) > 1:
        text += "\n\n---\n\n" + _pooled_section(pooled)
    if a.md:
        a.md.write_text(text, encoding="utf-8")
        print("已写出", a.md)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
