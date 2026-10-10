#!/usr/bin/env python
"""把「我方」与一个对手 bot（默认 `玄武-2346`）拉到**同一批牌局**上比弃胡。

数据源 = `logs/_replay_cache/`（真服牌谱缓存，每文件是一桌的完整事件流）。
两边都出现在同一桌时才计入 —— 同对手池、同时段，去掉最大的混杂因子。

回答四件事：

1. **实战画像**：胡率（胡的小局 / 参与的小局）、爆头率（胡牌里 `detail` 含「爆头」）、
   番分布、每小局净分。
2. **弃胡的分桶**（用户 2026-10-10 点名要分开的两桶）：
   - **A｜弃胡后仍爆头/飘财**：摸前 13−3M 已「摸任意即胡」（`win_any_draw(pre−drawn)`）
     ⇒ 弃胡 = 摸切保住爆头，或切白进财飘（×2）。这是**主动追番**。
   - **B｜还没爆头、也没飘财机会**：pb=False ⇒ 现在弃胡还只是**往爆头方向追**
     （k0 切一张进爆头 / k1 带白追），确定性差一档。
   两桶的番价、结局、净分都分开报 —— 混在一起会把"保着已有爆头"和"赌一张"平均掉。
3. **弃胡的结局**（真值，不是估算）：同一小局内：
   - 「自己胡回」→ 拿到的那手 `fan`（真实 `round_ended`）；
   - 「被别人胡走」→ 别家 `winner`，且**本局我们的真实失分**（`rounds[].scores[seat]`）；
   - 「流局」→ `is_draw`。
4. **同局面对比**：在**玄武的判胡点**上跑我们的 `decide_hu`，报动作级分歧
   （他胡·我们弃 / 他弃·我们胡 / 双方都弃但切张不同），并按 A/B 分桶。

用法::

    PYTHONPATH=. python3 ai/tools/decline_compare.py
    PYTHONPATH=. python3 ai/tools/decline_compare.py --mine 连败之道 --theirs 玄武-2346 --limit 0
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys

AI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, AI)
sys.path.insert(0, os.path.join(AI, "tools"))

from hzbot.engine.eval_hand import win_any_draw                     # noqa: E402
from hzbot.engine.scoring import compute_fan_tally as _fan_tally    # noqa: E402
from hzbot.engine.tiles import BAI, parse                           # noqa: E402
from hu_fixture import _norm                                        # noqa: E402
from replay_compare import replay_round, v3_decide, _actual_act     # noqa: E402

CACHE = os.path.join(AI, "logs", "_replay_cache")
MINE = "连败之道"
THEIRS = "玄武-2346"


def _pb(rec) -> bool:
    """摸前 13−3M 是否已「摸任意即胡」—— 与 net 层 `_pending_baotou_now` 同公式。"""
    ids = parse(list(rec["hand"]))
    d = rec.get("drawn")
    if d is not None:
        try:
            di = parse([d])[0]
            if di in ids:
                ids.remove(di)
        except Exception:                                            # noqa: BLE001
            return False
    return win_any_draw(ids, rec.get("melds") or [])


def _piao_ok(rec) -> bool:
    """是否存在一张白：切掉之后**仍然**「摸任意即胡」（= 财飘/续飘的资格）。"""
    ids = parse(list(rec["hand"]))
    if BAI not in ids:
        return False
    ids2 = list(ids)
    ids2.remove(BAI)
    return win_any_draw(ids2, rec.get("melds") or [])


def _round_endeds(doc: dict) -> dict:
    """round_no → round_ended 事件（拿 fan / detail / winner / is_draw）。"""
    out = {}
    for blk in doc.get("blocks") or []:
        for e in blk.get("events") or []:
            if e.get("type") == "round_ended":
                out[e.get("data", {}).get("round_no")] = e
    return out


def _fan_of(rec, baotou: bool) -> int:
    """这手「照胡」能拿几番（本地算，含爆头/动作链/七对/4白）。"""
    try:
        return _fan_tally(parse(list(rec["hand"])), rec.get("melds") or [],
                          seat_baotou=baotou, seat_chain=int(rec.get("chain") or 0),
                          seat_is_dealer=False).fan
    except Exception:                                                # noqa: BLE001
        return 0


def _recs(doc: dict, seat: int, room: str, game: str):
    byround = collections.defaultdict(list)
    for b in doc.get("blocks") or []:
        byround[b.get("round_no")].append(b)
    rmeta = {r.get("round_no"): r for r in (doc.get("rounds") or [])}
    for rn, blocks in byround.items():
        if len((blocks[0].get("start_hands") or [])) < 4:
            continue
        try:
            yield rn, rmeta.get(rn, {}), replay_round(
                blocks, {**rmeta.get(rn, {}), "round_no": rn}, seat, room, game)
        except Exception:                                            # noqa: BLE001
            continue


class Stat:
    def __init__(self, name):
        self.name = name
        self.kyoku = 0
        self.wins = 0
        self.baotou = 0
        self.piao = 0
        self.fan = 0
        self.net = 0
        self.hu_pts = 0
        self.dec_pts = 0
        self.dec_decline = 0
        self.bucket = collections.Counter()          # A / B → 弃胡次数
        self.points_bucket = collections.Counter()   # A / B → 判胡点数（弃胡率的分母）
        self.b_white = collections.Counter()         # 弃胡切白 / 非白
        self.bucket_white = collections.Counter()    # (桶, 切白/非白) → 次数
        self.bucket_disc = collections.Counter()     # (桶, 摸切/切白/切其它) → 次数
        self.outcome = collections.defaultdict(collections.Counter)   # 桶 → 结局
        self.drop_fan = collections.Counter()        # 桶 → 放掉番
        self.back_fan = collections.Counter()        # 桶 → 胡回番
        self.pay_pts = collections.Counter()         # 桶 → 被别人胡走时的真实失分
        self.net_pt = collections.Counter()          # 桶 → 折算点数净账（庄闲倍率精确）


def _game_ts(doc: dict) -> float:
    """该局第一条事件的服务器时间戳（epoch 秒）。0 = 拿不到。"""
    for blk in doc.get("blocks") or []:
        for e in blk.get("events") or []:
            ts = e.get("ts")
            if ts:
                return float(ts)
    return 0.0


def scan(limit: int, mine: str, theirs: str, since: float = 0.0,
         rooms_file: str = "", mode: str = "shared", after: float = 0.0,
         before: float = 0.0, skip_policy: bool = False):
    files = sorted(f for f in os.listdir(CACHE)
                   if f.startswith(("a_", "t_")) and f.endswith(".json")
                   and not f.endswith(".games.json"))
    if since:
        import time as _t
        _cut = _t.mktime(_t.strptime(since, "%Y-%m-%d")) if isinstance(since, str) else since
        files = [f for f in files if os.path.getmtime(os.path.join(CACHE, f)) >= _cut]
    only_rooms = set()
    if rooms_file:
        only_rooms = {l.strip() for l in open(rooms_file) if l.strip()}
        files = [f for f in files if f.split("_")[0] + "_" + f.split("_")[1] in only_rooms
                 or f.rsplit("_", 1)[0] in only_rooms]
    n_done = 0
    mine_s, their_s = Stat(mine), Stat(theirs)
    dis = collections.Counter()                      # 分歧类型（在玄武的判胡点）
    dis_bucket = collections.Counter()
    dis_mine = collections.Counter()                 # 当前代码 vs 我方当时的实际动作（自己判胡点）
    # 当前策略 vs 玄武在【同一手】上的对比：交叉表 + 用该局**实际结局**折算的损益
    xtab = collections.Counter()                     # (桶, 我们动作, 他动作)
    pay_act = collections.Counter()                  # (桶, 他的动作, 我们的动作) → 他实际那支的折算分
    pay_ours = collections.Counter()                 # 同上 → 若按我们的动作打、用同一局结局折算
    fan_gap = collections.Counter()                  # 本地算番 vs 服务端番（他照胡的手）
    risk = collections.Counter()                     # (桶, "fan"/"pt") → 「他胡·我们会弃」的敞口
    from hzbot.strategy.smart import SmartV8Policy
    pol = SmartV8Policy()
    for fn in files:
        if limit and n_done >= limit:
            break
        p = os.path.join(CACHE, fn)
        try:
            doc = json.load(open(p))
        except Exception:                                            # noqa: BLE001
            continue
        if not isinstance(doc, dict) or not doc.get("blocks"):
            continue
        if after and _game_ts(doc) < after:
            continue
        if before:
            _ts = _game_ts(doc)
            if not _ts or _ts >= before:
                continue
        names = [s.get("name") or s.get("user_id") for s in (doc.get("seats") or [])]
        if mode == "shared":
            if mine not in names or theirs not in names:
                continue
            who_list = ("mine", "theirs")
        else:
            who_list = tuple(w for w, n in (("mine", mine), ("theirs", theirs)) if n in names)
            if not who_list:
                continue
        n_done += 1
        room = doc.get("room_id") or fn.split("_")[0]
        game = doc.get("game_id") or fn
        re_map = _round_endeds(doc)
        seats = {w: names.index(n) for w, n in (("mine", mine), ("theirs", theirs))
                 if n in names}
        for who in who_list:
            st, seat = (mine_s if who == "mine" else their_s), seats[who]
            for rn, meta, recs in _recs(doc, seat, room, game):
                st.kyoku += 1
                st.net += (meta.get("scores") or [0, 0, 0, 0])[seat]
                re_ev = re_map.get(rn) or {}
                data = re_ev.get("data") or {}
                _won = data.get("draw") is False and re_ev.get("seat") == seat
                # 本局「照胡」的番：他胡了就是他的番；没胡就是 0（同一小局内所有判胡点共用）
                back = int(data.get("fan") or 0) if _won else 0
                mult = 24 if meta.get("dealer") == seat else 10
                if _won:
                    st.wins += 1
                    f = int(data.get("fan") or 0)
                    st.fan += f
                    st.hu_pts += (meta.get("scores") or [0, 0, 0, 0])[seat]
                    det = [str(x) for x in (data.get("detail") or [])]
                    if any("爆头" in x for x in det):
                        st.baotou += 1
                    if any("财飘" in x for x in det):
                        st.piao += 1
                for rec in recs:
                    if rec.get("kind") != "draw" or rec.get("bad"):
                        continue
                    if not rec.get("win"):
                        continue
                    st.dec_pts += 1
                    a = _pb(rec)
                    b = "A_爆头态" if a else "B_未爆头"
                    st.points_bucket[b] += 1
                    act = _norm(_actual_act(rec))
                    _drop = _fan_of(rec, a)
                    if who == "theirs" and not skip_policy:
                        # ---- 同一手：我们的策略会怎么打，用该局实际结局折算 ----
                        try:
                            va, _ = v3_decide(rec, pol)
                            vn = _norm(va)
                        except Exception:                                # noqa: BLE001
                            vn = "?"
                        xtab[(b, vn, act)] += 1
                        if act == "胡" and _won:
                            fan_gap["本地"] += _drop
                            fan_gap["服务端"] += back
                            fan_gap["手数"] += 1
                        if act == "弃胡":
                            pay_act[(b, vn, act)] += (back - _drop) * mult
                        else:                     # 他照胡 ⇒ 实际就是拿下 drop
                            pay_act[(b, vn, act)] += _drop * mult
                        # 我们的动作若也是弃胡 ⇒ 只能用他的实际结局（无信息）；
                        # 若是照胡 ⇒ 直接拿 `drop` 且本局打住（这一格才是可定义的）。
                        pay_ours[(b, vn, act)] += (
                            _drop if vn == "胡" else (back - _drop)) * mult
                        if act == "胡" and vn == "弃胡":
                            risk[(b, "fan")] += _drop
                            risk[(b, "pt")] += _drop * mult
                    # 当前代码在我们自己的判胡点上会怎么打（vs 当时的实际动作）
                    if who == "mine":
                        try:
                            va, _p2 = v3_decide(rec, pol)
                            vn = _norm(va)
                            if vn == act:
                                dis_mine["一致"] += 1
                            elif act == "胡" and vn == "弃胡":
                                dis_mine["当时胡·现在会弃"] += 1
                            elif act == "弃胡" and vn == "胡":
                                dis_mine["当时弃·现在会胡"] += 1
                            else:
                                dis_mine["其它"] += 1
                            dis_mine["点_" + b] += 1
                            dis_mine["弃_" + b] += (1 if vn == "弃胡" else 0)
                        except Exception:                                # noqa: BLE001
                            pass
                    if act != "弃胡":
                        continue
                    st.dec_decline += 1
                    st.bucket[b] += 1
                    d = rec.get("actual_discard")
                    st.b_white["切白(飘)" if d == "白" else "摸切/非白"] += 1
                    st.bucket_white[(b, "切白(飘)" if d == "白" else "摸切/非白")] += 1
                    st.bucket_disc[(b, "摸切(=刚摸的牌)" if d == rec.get("drawn")
                                    else ("切白" if d == "白" else "切其它"))] += 1
                    # 本局庄闲倍率：庄胡 = 三家各付 → 24；闲胡 = 庄付 8 + 两闲各 1 → 10。
                    st.drop_fan[b] += _drop
                    deltas = meta.get("scores") or [0, 0, 0, 0]
                    if _won:
                        st.outcome[b]["自己胡回"] += 1
                        st.back_fan[b] += back
                        st.net_pt[b] += (back - _drop) * mult
                    elif data.get("draw"):
                        st.outcome[b]["流局"] += 1
                        st.net_pt[b] += -_drop * mult
                    else:
                        st.outcome[b]["被别人胡走"] += 1
                        st.pay_pts[b] += deltas[seat]
                        st.net_pt[b] += -_drop * mult
                    # ---- 同局面对比：只在玄武的判胡点上跑我们的策略 ----
                    if who == "theirs":
                        try:
                            va, _pick = v3_decide(rec, pol)
                            vn, tn = _norm(va), act
                        except Exception:                            # noqa: BLE001
                            continue
                        dis_bucket[(b, vn, tn)] += 1
                        if vn == tn:
                            dis["一致"] += 1
                        elif tn == "胡":
                            dis["他胡·我们弃"] += 1
                        elif vn == "胡":
                            dis["他弃·我们胡"] += 1
                        else:
                            dis["双方弃(切张不同)"] += 1
    return (mine_s, their_s, dis, dis_bucket, dis_mine, xtab, pay_act, pay_ours,
            risk, fan_gap, n_done)


def _pct(a, b):
    return f"{a}/{b} = {100.0*a/b:.1f}%" if b else f"{a}/0"


def render(mine_s, their_s, dis, dis_bucket, dis_mine, xtab, pay_act, pay_ours,
           risk, fan_gap, n_tables) -> str:
    L = ["# 弃胡对比：我方 vs 玄武-2346（同一批牌局）\n",
         "\n同桌 %d 桌。\n" % n_tables,
         "\n## 实战画像\n",
         "\n| 指标 | %s | %s |" % (mine_s.name, their_s.name), "|---|---|---|"]
    L.append("| 参与小局 | %d | %d |" % (mine_s.kyoku, their_s.kyoku))
    L.append("| 胡的小局 | %d | %d |" % (mine_s.wins, their_s.wins))
    L.append("| **胡率**（胡/小局） | **%s** | **%s** |" % (
        _pct(mine_s.wins, mine_s.kyoku), _pct(their_s.wins, their_s.kyoku)))
    L.append("| 其中**爆头** | **%s** | **%s** |" % (
        _pct(mine_s.baotou, mine_s.wins), _pct(their_s.baotou, their_s.wins)))
    L.append("| 其中财飘 | %s | %s |" % (
        _pct(mine_s.piao, mine_s.wins), _pct(their_s.piao, their_s.wins)))
    L.append("| 胡牌合计番 / 均番 | %d / %.2f | %d / %.2f |" % (
        mine_s.fan, mine_s.fan / mine_s.wins if mine_s.wins else 0,
        their_s.fan, their_s.fan / their_s.wins if their_s.wins else 0))
    L.append("| **每小局净分** | **%+.2f** | **%+.2f** |" % (
        mine_s.net / mine_s.kyoku if mine_s.kyoku else 0,
        their_s.net / their_s.kyoku if their_s.kyoku else 0))
    L.append("\n## 弃胡：判胡点、分桶、结局\n")
    L.append("\n| 指标 | %s | %s |" % (mine_s.name, their_s.name))
    L.append("|---|---|---|")
    L.append("| 判胡点（能胡的摸牌） | %d | %d |" % (mine_s.dec_pts, their_s.dec_pts))
    L.append("| 其中弃胡 | %d（%s） | %d（%s） |" % (
        mine_s.dec_decline, _pct(mine_s.dec_decline, mine_s.dec_pts).split("= ")[-1],
        their_s.dec_decline, _pct(their_s.dec_decline, their_s.dec_pts).split("= ")[-1]))
    for b, nm in (("A_爆头态", "A 弃胡后仍爆头/飘财"), ("B_未爆头", "B 还没爆头/无飘财机会")):
        L.append("| ├ **%s**：判胡点 / 弃胡 | **%d → %d（%s）** | **%d → %d（%s）** |" % (
            nm,
            mine_s.points_bucket[b], mine_s.bucket[b],
            _pct(mine_s.bucket[b], mine_s.points_bucket[b]).split("= ")[-1],
            their_s.points_bucket[b], their_s.bucket[b],
            _pct(their_s.bucket[b], their_s.points_bucket[b]).split("= ")[-1]))
        L.append("| 　├ 摸切 / 切白 / 切其它 | %d / %d / %d | %d / %d / %d |" % (
            mine_s.bucket_disc[(b, "摸切(=刚摸的牌)")], mine_s.bucket_disc[(b, "切白")],
            mine_s.bucket_disc[(b, "切其它")],
            their_s.bucket_disc[(b, "摸切(=刚摸的牌)")], their_s.bucket_disc[(b, "切白")],
            their_s.bucket_disc[(b, "切其它")]))
    L.append("| 　└ 弃胡切白(进财飘) / 摸切 | %d / %d | %d / %d |" % (
        mine_s.b_white["切白(飘)"], mine_s.b_white["摸切/非白"],
        their_s.b_white["切白(飘)"], their_s.b_white["摸切/非白"]))
    for b in ("A_爆头态", "B_未爆头"):
        L.append("\n**桶 %s**\n" % b)
        L.append("\n| 结局 | %s | %s |" % (mine_s.name, their_s.name))
        L.append("|---|---|---|")
        keys = ["自己胡回", "被别人胡走", "流局"]
        for k in keys:
            L.append("| %s | %d | %d |" % (k, mine_s.outcome[b][k], their_s.outcome[b][k]))
        L.append("| 放掉番 | %d | %d |" % (mine_s.drop_fan[b], their_s.drop_fan[b]))
        L.append("| 胡回番 | %d | %d |" % (mine_s.back_fan[b], their_s.back_fan[b]))
        L.append("| **番净账（胡回−放掉）** | **%+d** | **%+d** |" % (
            mine_s.back_fan[b] - mine_s.drop_fan[b],
            their_s.back_fan[b] - their_s.drop_fan[b]))
        L.append("| **折算分净账**（番×庄24/闲10） | **%+d** | **%+d** |" % (
            mine_s.net_pt[b], their_s.net_pt[b]))
        L.append("| 被别家胡走时的真实失分 | %+d | %+d |" % (
            mine_s.pay_pts[b], their_s.pay_pts[b]))
    L.append("\n## 同局面：在玄武的判胡点上跑我们当前的 decide_hu\n")
    tot = sum(dis.values())
    L.append("\n共 %d 个点（= 玄武的判胡点中我们策略也判成可胡/可弃的那些）。\n" % tot)
    L.append("\n| 分歧类型 | 次数 | 占比 |")
    L.append("|---|---|---|")
    for k in ("一致", "他弃·我们胡", "他胡·我们弃", "双方弃(切张不同)"):
        L.append("| %s | %d | %.1f%% |" % (k, dis[k], 100.0 * dis[k] / tot if tot else 0))
    L.append("\n| 桶 | 一致 | 他弃·我们胡 | 他胡·我们弃 |")
    L.append("|---|---|---|---|")
    for b in ("A_爆头态", "B_未爆头"):
        same = dis_bucket[(b, "胡", "胡")] + dis_bucket[(b, "弃胡", "弃胡")]
        a = dis_bucket[(b, "弃胡", "胡")]
        c = dis_bucket[(b, "胡", "弃胡")]
        L.append("| %s | %d | %d | %d |" % (b, same, a, c))
    L.append("\n## 当前代码 vs 我方**当时**的实际打法（同一批自己判胡点）\n")
    tot_m = sum(v for k, v in dis_mine.items() if k in
                ("一致", "当时胡·现在会弃", "当时弃·现在会胡", "其它"))
    L.append("\n| 判据 | 值 |")
    L.append("|---|---|")
    L.append("| 自己判胡点 | %d |" % tot_m)
    L.append("| 一致 | %d（%.1f%%） |" % (
        dis_mine["一致"], 100.0 * dis_mine["一致"] / tot_m if tot_m else 0))
    L.append("| 当时胡·现在会弃 | %d |" % dis_mine["当时胡·现在会弃"])
    L.append("| 当时弃·现在会胡 | %d |" % dis_mine["当时弃·现在会胡"])
    L.append("\n| 桶 | 判胡点 | 当前代码会弃 | 弃胡率 |")
    L.append("|---|---|---|---|")
    for b in ("A_爆头态", "B_未爆头"):
        L.append("| %s | %d | %d | %s |" % (
            b, dis_mine["点_" + b], dis_mine["弃_" + b],
            _pct(dis_mine["弃_" + b], dis_mine["点_" + b]).split("= ")[-1]))
    # ---- 同一手：当前策略 vs 玄武 ----
    # ⚠️ **不要**报「两边各按自己的决策折算，再相减」：在「他胡·我们会弃」那格上，
    #    用他的实际结局当我们的反事实，`back − drop` 恒为 0（他赢的番 = 我们照胡的番），
    #    于是"我们多弃的 9 手"被记成**零代价**，看起来像免费。今天 20 桌那份就是这么
    #    得出"两边都是 +188、差 +0"的。只报两种**可定义**的账：
    #    ① 他弃·我们照胡 ⇒ 我们直接拿 `drop`，他实际拿 `back`（都是真值）；
    #    ② 他胡·我们会弃 ⇒ 反事实完全未知，只报**次数**与「照胡本来能拿的番」当风险敞口。
    L.append("\n## 同一手：当前策略会怎么打（在玄武的判胡点上）\n")
    L.append("\n交叉表（计数）；分母 = 玄武自己的判胡点。\n")
    L.append("\n| 桶 | 玄武的判胡点 | 他也弃·我们也弃 | 他弃·我们照胡 | 他胡·我们也照胡 | 他胡·我们会弃 |")
    L.append("|---|---|---|---|---|---|")
    tot_pts = {}
    for b in ("A_爆头态", "B_未爆头"):
        n = sum(v for k, v in xtab.items() if k[0] == b)
        dd = xtab[(b, "弃胡", "弃胡")]
        dh = xtab[(b, "胡", "弃胡")]
        hh = xtab[(b, "胡", "胡")]
        hd = xtab[(b, "弃胡", "胡")]
        tot_pts[b] = n
        L.append("| %s | %d | %d | %d | %d | %d |" % (b, n, dd, dh, hh, hd))
    L.append("\n**分歧格上的账**（只有这两种口径是可定义的；单位 = 分，`番 × 庄24/闲10`）：\n")
    L.append("\n| 桶 | 他弃·我们照胡（手） | 这些手他实际拿到 | 我们照胡会拿 | 差 |")
    L.append("|---|---|---|---|---|")
    for b in ("A_爆头态", "B_未爆头"):
        L.append("| %s | %d | %+d | %+d | %+d |" % (
            b, xtab[(b, "胡", "弃胡")], pay_act[(b, "胡", "弃胡")],
            pay_ours[(b, "胡", "弃胡")],
            pay_ours[(b, "胡", "弃胡")] - pay_act[(b, "胡", "弃胡")]))
    L.append("| **合计** | %d | **%+d** | **%+d** | **%+d** |" % (
        xtab[("A_爆头态", "胡", "弃胡")] + xtab[("B_未爆头", "胡", "弃胡")],
        pay_act[("A_爆头态", "胡", "弃胡")] + pay_act[("B_未爆头", "胡", "弃胡")],
        pay_ours[("A_爆头态", "胡", "弃胡")] + pay_ours[("B_未爆头", "胡", "弃胡")],
        pay_ours[("A_爆头态", "胡", "弃胡")] + pay_ours[("B_未爆头", "胡", "弃胡")]
        - pay_act[("A_爆头态", "胡", "弃胡")] - pay_act[("B_未爆头", "胡", "弃胡")]))
    L.append("\n| 桶 | 他胡·我们会弃（手） | 照胡本来能拿的番 | 风险敞口（分） |")
    L.append("|---|---|---|---|")
    for b in ("A_爆头态", "B_未爆头"):
        L.append("| %s | %d | %d | %d |" % (
            b, xtab[(b, "弃胡", "胡")], risk[(b, "fan")], risk[(b, "pt")]))
    L.append("| **合计** | %d | %d | %d |" % (
        xtab[("A_爆头态", "弃胡", "胡")] + xtab[("B_未爆头", "弃胡", "胡")],
        risk[("A_爆头态", "fan")] + risk[("B_未爆头", "fan")],
        risk[("A_爆头态", "pt")] + risk[("B_未爆头", "pt")]))
    if fan_gap["手数"]:
        L.append("\n> 自检：他照胡的 %d 手里，本地算番 %d vs 服务端 %d（一致率 %.2f）。\n" % (
            fan_gap["手数"], fan_gap["本地"], fan_gap["服务端"],
            fan_gap["本地"] / fan_gap["服务端"] if fan_gap["服务端"] else 0))
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="我方 vs 玄武-2346 的弃胡对比")
    ap.add_argument("--mine", default=MINE)
    ap.add_argument("--theirs", default=THEIRS)
    ap.add_argument("--limit", type=int, default=0, help="只扫前 N 桌（0=全扫）")
    ap.add_argument("--since", default="", help="只看牌谱缓存 mtime ≥ 该日期（YYYY-MM-DD）")
    ap.add_argument("--after", default="", help="只看**对局本身**开打时间 ≥ 该日期（用事件 ts）")
    ap.add_argument("--before", default="", help="只看**对局本身**开打时间 < 该日期（用事件 ts）")
    ap.add_argument("--rooms-file", default="", help="只扫这些房（一行一个，如 /tmp/rooms_r17.txt）")
    ap.add_argument("--mode", choices=("shared", "all"), default="shared",
                    help="shared=只要两人同桌；all=各自统计所有出场的桌（用于各自的战绩画像）")
    ap.add_argument("--md", default=None)
    a = ap.parse_args(argv)
    import time as _t
    _after = _t.mktime(_t.strptime(a.after, "%Y-%m-%d")) if a.after else 0.0
    _before = _t.mktime(_t.strptime(a.before, "%Y-%m-%d")) if a.before else 0.0
    res = scan(a.limit, a.mine, a.theirs, a.since, a.rooms_file, a.mode, _after, _before)
    text = render(*res)
    if a.md:
        open(a.md, "w").write(text)
        print("已写出", a.md)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
