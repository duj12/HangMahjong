#!/usr/bin/env python3
"""把「某选手 vs 基准策略」的逐手分歧，按三类拆成三份 markdown 子文档。

    python tools/opponent_diff_docs.py --name 玄武-2346 --policy smart8 \
        --out-dir logs/xuanwu [--rooms <逗号分隔>] [--max-shanten 1] [--examples 12]

三类（用户 2026-10-03 口径）：
  1. `1_claim.md`  **副露选择**：要/不要、吃/碰/杠的选择、**同一副露但切张不同**
     （后者必须补「切后进张数」，用**副露之后**的手牌算），
     **外加「附：杠」小节** —— 玄武有刻子（≥3 张）却只碰不杠的全部窗口（用户 2026-10-05）。
  2. `2_hu.md` **判胡/弃胡**：单独一份，便于盯「他胡·我们弃胡」这个危险方向。
  3. `3_discard.md` **摸牌后切牌**：只收拢到 `--max-shanten`（默认 1）向听之内。

复用 `tools/replay_compare` 的加载 / 回放 / 比较 / 渲染，不重写一遍牌谱解析。
每类给「汇总表 + 代表例（上限 `--examples`，**超出的会显式写出来**）+ 结论」。
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import hashlib
import io
import json
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from hzbot.engine.eval_hand import shanten, ukeire          # noqa: E402
from hzbot.engine.tiles import parse                        # noqa: E402
from tools import replay_compare as rc                      # noqa: E402

# 2026-10-02 那一批 22 房 / 220 局（旧报告 `xuanwu-2346.smart8.1shanten.txt` 的同一批）
DEFAULT_ROOMS = (
    "a_0188fa30ef04,a_1603b5c17475,a_1e73456cdb35,a_2117008b5e35,a_230dc5599ded,"
    "a_24b1b4159b5d,a_2a741100135e,a_2b89273b4d89,a_35f49d3d6286,a_4884d7ad14d5,"
    "a_570dd0891021,a_8482dbfb100b,a_889c4011fe31,a_8adfb244247a,a_96f5897a65cc,"
    "a_9f74f94d374d,a_a7a0a90bb63f,a_bb1dfd5ee0f2,a_bf3dd01a1290,a_ca20828722cf,"
    "a_e7e9b1503082,a_efa67e6ce973")


def _pub_of(rec):
    pub = [0] * 34
    for o in rec["others"]:
        for md in o["melds"]:
            for t in (md.get("tiles") or []):
                pub[rc.IDX[t]] += 1
        for t in o["pond"]:
            pub[rc.IDX[t]] += 1
    return pub


def _eff(hand_ids, melds, pub, pick) -> tuple | None:
    """弃 `pick` 后的 (向听, 进张数)；听牌态 = 和了张存量，未听 = 降向听的进张存量。"""
    if pick is None:
        return None
    ids = list(hand_ids)
    try:
        ids.remove(parse([pick])[0])
    except ValueError:
        return None
    if len(ids) != 13 - 3 * len(melds):
        return None
    sh = shanten(ids, melds).best
    u = ukeire(ids, melds, visible=list(pub))
    if sh == 0:
        return sh, sum(v["weight"] for v in u.values() if v["kind"] == "win")
    return sh, sum(v["weight"] for v in u.values() if v["kind"] in ("win", "advance"))


def _post_claim_state(rec, consumes):
    """副露成立后的 (暗牌 ids, 副露) —— 工具的 `rec["hand"]` 是**吃碰之前**的手，别直接用。"""
    tile = rec.get("tile")
    if tile is None or not consumes:
        return None, None
    melds = list(rec.get("melds") or [])
    hand = list(rec.get("hand") or [])
    for c in consumes:
        if c in hand:
            hand.remove(c)
    # ⚠️ **不要把被吃碰的那张塞回暗牌** —— 它进的是副露，不在手里。
    # 塞回去会让暗牌数变成 12−3M（应为 11−3M），`_eff` 的张数校验 (13−3·M') 对不上
    # → 恒返回 None（2026-10-03 踩过：切后进张整段没打印出来）。
    kind = (rec.get("claim") or {}).get("action") or "claim"
    melds.append({"kind": kind, "tiles": [tile] + list(consumes)})
    return parse(hand), melds


def _claim_efficiency(rec, act, pick, pub):
    """副露后弃 `pick` 的 (向听, 进张数) —— 用**副露之后**的手牌/副露。"""
    consumes = (act or {}).get("consumes") if isinstance(act, dict) else None
    if not consumes:
        consumes = (rec.get("claim") or {}).get("consumes")
    if not consumes and rec.get("tile"):
        # ⚠️ 平台只对**吃**下发付张（`tiles`）；碰/明杠的付张是隐含的 ——
        # 不补就会让「切后进张」在这些例子上整条缺失（2026-10-03 实测 12 例里缺 2 例）。
        kind = ((act or {}).get("action") if isinstance(act, dict) else None) \
            or (rec.get("claim") or {}).get("action")
        consumes = ([rec["tile"]] * 2 if kind in ("peng", "碰")
                    else [rec["tile"]] * 3 if kind in ("gang", "杠") else None)
    hand, melds = _post_claim_state(rec, consumes)
    if hand is None:
        return None
    return _eff(hand, melds, pub, pick)


def _render(rec, v3_act, v3_pick, pub, extra: str = "", same: bool = False) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc.report(rec, v3_act, v3_pick, pub, False, same, base="smart8")
        if extra:
            print(extra)
    return buf.getvalue()


def _table(rows: list[tuple], head: tuple) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for r in rows:
        out.append("| " + " | ".join(str(x) for x in r) + " |")
    return "\n".join(out)


# ---------------------------------------------------------------- 决策缓存
# 全量跑一次 = 16,380 个决策点 × ~40ms ≈ 11 分钟的**策略求值**（瓶颈），而其中绝大部分
# 在「只改渲染/分类」时是**纯重复计算**。这里把 `v3_decide` 的结果按
# **(策略代码指纹, 决策点指纹)** 落盘 —— 代码没变就直接读缓存，改文档 25 分钟 → 秒级。
#   `HZ_DIFF_CACHE=0` 关闭（消融/调试上怀疑缓存时用）。
# ⚠️ 只对**确定性策略**安全。smart8 的弃牌链末端是 `max(band, key=...)` + 确定性打分，
#    无随机；若将来接带随机流的策略（如 v5 的平手随机），用前先确认或直接关缓存。
_CACHE_DIR = pathlib.Path("logs/_scratch/_decide_cache")
_CACHE: dict = {}
_CACHE_FILE: pathlib.Path | None = None
_DIRTY = 0


def _code_fp() -> str:
    """**代码指纹**：把整条决策链路的源码一起哈希（`hzbot/**` + 两个工具）。

    宁可多失效（改个注释也重算），**不可复用错的结果** —— 一旦漏掉某个影响决策的文件，
    缓存会悄悄给出过期答案，那比慢 25 分钟糟得多。

    ⚠️ **不含本工具自己**：渲染/分桶改动不影响 `v3_decide` 的输出，不该让缓存失效；
    决策链路的真源是 `hzbot/**` + `replay_compare`。
    """
    h = hashlib.sha1()
    root = pathlib.Path(__file__).resolve().parents[1]           # ai/
    for pat in ("hzbot/**/*.py", "tools/replay_compare.py"):
        for p in sorted(root.glob(pat)):
            h.update(p.name.encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def _rec_fp(rec) -> str:
    """**决策点指纹** = 整个 `rec` 的规范化 JSON。

    它含 `others`（四家的副露/河/暗牌），而 `visible` 正是从那里推出来的 ——
    所以覆盖了决策真正读到的全部输入（手牌/副露/墙/庄闲/抓打圈/链…）。
    """
    return hashlib.sha1(json.dumps(rec, sort_keys=True, ensure_ascii=False,
                                   default=str).encode()).hexdigest()


def _cache_load():
    global _CACHE_FILE
    if os.environ.get("HZ_DIFF_CACHE", "1") == "0":
        return
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _CACHE_FILE = _CACHE_DIR / f"{_code_fp()}.json"
    if _CACHE_FILE.exists():
        try:
            _CACHE.update(json.loads(_CACHE_FILE.read_text()))
        except Exception:                                        # noqa: BLE001
            _CACHE.clear(); _CACHE_FILE = None                   # 坏了就当没有
    print(f"决策缓存：{len(_CACHE)} 条命中可用"
          f"（{_CACHE_FILE.name if _CACHE_FILE else '已关闭'}）")


def _cache_save():
    if _CACHE_FILE is None:
        return
    try:
        _CACHE_FILE.write_text(json.dumps(_CACHE, ensure_ascii=False))
    except Exception:                                            # noqa: BLE001
        pass


def _decide(rec, policy):
    """`replay_compare.v3_decide` 的**带缓存版** —— 返回值与它逐字节相同。"""
    global _DIRTY
    if _CACHE_FILE is None:
        return rc.v3_decide(rec, policy)
    # ⚠️ 键里**必须带策略名** —— 否则换 `--policy` 会读到上一个策略的决策（真 bug）。
    k = f"{getattr(policy, 'name', '?')}:{_rec_fp(rec)}"
    hit = _CACHE.get(k)
    if hit is not None:
        return hit[0], hit[1]
    v = rc.v3_decide(rec, policy)
    _CACHE[k] = [v[0], v[1]]
    _DIRTY += 1
    if _DIRTY % 2000 == 0:                       # 跑一半崩了也别全丢
        _cache_save()
    return v



# ---------------------------------------------------------------- 判胡点补料

def _melds_of(rec, i) -> int:
    """座 i 的副露**副数**（补杠不算新一副，与 `HuCtx.opp_melds` 同口径）。"""
    if i == rec["seat"]:
        return len(rec["melds"])
    return len(rec["others"][i]["melds"])


def _meld_counts(rec) -> list:
    return [_melds_of(rec, i) for i in range(4)]


def _is_decline_hu(rec) -> bool:
    """玄武**摸后可胡、但实际选择打牌**（= 弃胡）。"""
    return (rec.get("kind") == "draw" and rec.get("win")
            and not rec.get("actual_action") and rec["actual_discard"] is not None)


def _is_real_hu(rec) -> bool:
    """玄武**实际胡了**这一手。"""
    return (rec.get("kind") == "draw" and rec.get("win")
            and not rec.get("actual_action") and rec["actual_discard"] is None)


def _hu_extra(rec, policy) -> str:
    """判胡点补料（用户 2026-10-04 要求）：摸到哪张 / 摸前是否已爆头 /
    smart8 做这个胡·弃胡**依据哪条闸门** / 玄武**在这桌当时的积分**。"""
    from hzbot.strategy.ev import hu_decision_ex
    ctx = rc.hu_ctx_of(rec)
    dec, reason = hu_decision_ex(ctx, pick=getattr(policy, "_hu_pick", None),
                                 k1_veto=getattr(policy, "_k1_veto", None))
    # ⚠️ `hu_decision_ex` 返回的是 "hu" / {"action":"pass"}，而 `_fmt_act` 只认
    # "胡"/"弃胡"（传裸 "hu" 会 `AttributeError: 'str' has no 'get'`）—— 这里按
    # `v3_decide` 的同款映射转一道再比，只比**动作类别**（弃张差异不在这条线上）。
    dec_kind = "胡" if dec == "hu" else "弃胡"
    v3_act, _p = _decide(rec, policy)
    same = rc._fmt_act(v3_act, rec) == dec_kind
    out = [f"  　摸到 {rec.get('drawn') or '—'}"
           f" · 摸前已爆头 {'是' if ctx.pending_baotou else '否'}"
           f" · 墙余 {ctx.wall_remaining}（**活墙 {ctx.wall_remaining - ctx.tail}**"
           f" = 墙余 − 牌底 {ctx.tail}）· 链 {ctx.chain} · 手里白 {ctx.white_count}",
           f"  　smart8 依据 : {reason}"
           + ("" if same else "  ⚠（复算与上面动作不一致，以动作行为准）")]
    sb = rec.get("scores_before")
    if sb:
        out.append(f"  　玄武积分 {sb[rec['seat']]:+d}（本局开打前的累计）· 四家 "
                   + " ".join(f"座{i}{sb[i]:+d}" for i in range(4)))
    return "\n".join(out)


def _hu_score_buckets(recs) -> tuple:
    """① 玄武**实际**判胡/弃胡时，他在本桌的积分分档 → 弃胡率（只看真实动作）。"""
    b = collections.defaultdict(lambda: [0, 0])          # 积分档 → [胡, 弃胡]
    for rec in recs:
        if not (rec.get("kind") == "draw" and rec.get("win")) or rec.get("actual_action"):
            continue
        sb = rec.get("scores_before")
        if not sb:
            continue
        s = sb[rec["seat"]]
        key = "负分" if s < 0 else ("0 分" if s == 0 else "正分")
        b[key][1 if _is_decline_hu(rec) else 0] += 1
    rows = []
    for key in ("负分", "0 分", "正分"):
        if key not in b:
            continue
        hu, dis = b[key]
        n = hu + dis
        rows.append((key, n, hu, dis, f"{100 * dis / n:.0f}%"))
    return rows, b


def _hu_timing_pairs(recs) -> list:
    """② 玄武**先弃胡**、之后**又一次选择胡**的那些对（同一桌内按事件序找下一手胡）。"""
    per_game = collections.OrderedDict()
    for rec in recs:
        per_game.setdefault(rec["game"], []).append(rec)
    pairs = []
    for gid, rs in per_game.items():
        for i, rec in enumerate(rs):
            if not _is_decline_hu(rec):
                continue
            for j in range(i + 1, len(rs)):
                if _is_real_hu(rs[j]):
                    pairs.append((rec, rs[j], rs[i + 1:j]))
                    break
    return pairs



def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="opponent_diff_docs",
                                 description="把选手 vs 基准的分歧拆成三份 markdown 子文档")
    ap.add_argument("--name", required=True)
    ap.add_argument("--policy", default="smart8", choices=sorted(rc.BASE_POLICIES))
    ap.add_argument("--rooms", default=DEFAULT_ROOMS)
    ap.add_argument("--logs", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--max-shanten", type=int, default=1,
                    help="第 3 份文档（摸牌后切牌）只收拢到该向听之内（默认 1）")
    ap.add_argument("--examples", type=int, default=12, help="每类最多贴几例代表")
    ap.add_argument("--out-dir", default="logs/xuanwu")
    ap.add_argument("--hands", action="store_true", help="代表例里附四家暗牌")
    args = ap.parse_args(argv)

    rooms = [r.strip() for r in args.rooms.split(",") if r.strip()] or \
        rc.collect_rooms(pattern=args.logs)
    if not rooms:
        print("没有房间 id 可扫")
        return 1
    _cache_load()
    print(f"扫 {len(rooms)} 个房间，找 「{args.name}」（基准 {args.policy}）…")
    plan = []
    for room in rooms:
        for batch, _gid in rc.iter_games(room):
            plan.append((room, batch))
    print(f"共 {len(plan)} 局待回放")

    policy = rc.BASE_POLICIES[args.policy]()
    recs = []
    hit = 0
    for room, batch in plan:
        if args.limit and hit >= args.limit:
            break
        d = rc.load_game(room, batch)
        if not d:
            continue
        names = [s.get("name") or s.get("user_id") for s in (d.get("seats") or [])]
        if args.name not in names:
            continue
        seat = names.index(args.name)
        byround = {}
        for b in d.get("blocks", []):
            byround.setdefault(b.get("round_no"), []).append(b)
        rmeta = {r["round_no"]: r for r in d.get("rounds", [])}
        # 积分：平台 `rounds[].scores` 是**逐局增量**（四家求和恒 0），不是累计分 ——
        # 要「玄武在这桌打这一局时的积分」得自己求前缀和（用户 2026-10-04 要求）。
        cum = [0, 0, 0, 0]
        for rn, blocks in sorted(byround.items()):
            meta = {**rmeta.get(rn, {}), "round_no": rn, "scores_before": list(cum)}
            if len(blocks[0].get("start_hands") or []) >= 4:
                for rec in rc.replay_round(blocks, meta, seat,
                                           d.get("room_id", room), d.get("game_id", batch)):
                    rec["name"] = args.name
                    rec["dealer"] = meta.get("dealer", -1)
                    recs.append(rec)
            sc = rmeta.get(rn, {}).get("scores") or [0, 0, 0, 0]
            cum = [a + b for a, b in zip(cum, sc)]
        hit += 1
    print(f"命中 {hit} 局 / {len(recs)} 个决策点")

    # 分类 + 收敛
    buckets = {"claim": [], "hu_gang": [], "discard": []}
    n_scope_drop = 0
    for rec in recs:
        pub = _pub_of(rec)
        v3_act, v3_pick = _decide(rec, policy)
        act_act = rc._actual_act(rec)
        base = rc._base_kind(v3_act, rec)
        kind = rec["kind"]
        # ⚠️ `rec["kind"]` 只有 draw/claim/pass —— **判胡点与杠都在 draw 里**，
        # 必须按 `_base_kind()`（= 基准这一步实际选的动作）分流，否则判胡会被
        # 当成「摸牌后切牌」、还会被向听门收掉（2026-10-03 踩过：判胡 0 例）。
        if kind in ("claim", "pass"):
            cls = "claim"
        elif base in ("hu", "gang"):
            cls = "hu_gang"
        else:
            cls = "discard"
            if not rc._in_decision_scope(rec, args.max_shanten):
                n_scope_drop += 1
                continue
        if cls == "claim":
            same = (v3_act is None) if kind == "pass" else (
                rc._fmt_act(v3_act, rec) == rc._fmt_act(act_act, rec)
                and v3_pick == rec["actual_discard"])
        else:
            same = (rc._fmt_act(v3_act, rec) == rc._fmt_act(act_act, rec)
                    and v3_pick == rec["actual_discard"])
        if not same:
            buckets[cls].append((rec, v3_act, v3_pick, act_act, pub))

    out = pathlib.Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    print(f"分歧：副露 {len(buckets['claim'])} / 胡杠 {len(buckets['hu_gang'])} / "
          f"摸牌后切牌 {len(buckets['discard'])}（因向听 >{args.max_shanten} 收敛掉 {n_scope_drop}）")

    try:
        repo = pathlib.Path(__file__).resolve().parents[2]
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True,
                                cwd=repo).stdout.strip() or "?"
        # ⚠️ 跑批用的是**工作区**代码，HEAD 只代表「最近一次提交」——
        # 有未提交改动时必须标出来，否则文档头会谎称"= 线上实战同一份代码"（2026-10-04 踩过：
        # 文档写 commit dc642d3，实际跑的是那份 + 未提交的 ev.py/smart.py 改动）。
        # 只看**代码**路径：正在生成的 docs 自己就是脏的，看全仓会让戳**恒**带
        # 「＋工作区未提交改动」（2026-10-04 踩到：代码早已提交，只因文档自身未提交而误标）。
        dirty = subprocess.run(["git", "status", "--porcelain", "--",
                                "ai/hzbot", "ai/tools"],
                               capture_output=True, text=True, cwd=repo).stdout.strip()
        commit += "（**＋工作区未提交改动**）" if dirty else ""
    except Exception:                                        # noqa: BLE001
        commit = "?"
    head = f"""<!-- 由 `tools/opponent_diff_docs.py` 生成，勿手改 -->
# {{title}}

> 生成命令：`python tools/opponent_diff_docs.py --name {args.name} --policy {args.policy} \\
>   --max-shanten {args.max_shanten} --examples {args.examples}`
> 数据源：{len(rooms)} 房 / {hit} 局（**`--rooms` 指定的那一批**；默认是 2026-10-02 的
>   22 房 / 220 局，与 `xuanwu-2346.smart8.1shanten.txt` 同一批）·
> 决策点 {len(recs)} · 基准 `{args.policy}` = **commit {commit}**（= 线上实战同一份代码）
>
> **进张口径**：一律 `ukeire(..., visible=已现)` 的**存量加权** ——
> `weight = 4 − 已现 − 自持`（"自持"含暗牌 + **全部副露**，见 `eval_hand.ukeire` 2026-10-01 修正）。
> 即张数**已扣掉河里与副露里现过的牌**；每个例子下面还会给出候选张各自的**已现数**，
> 便于判断"进张少是不是因为那张已经现完了"。
{{extra}}
"""
    # ---- 文档 1：副露 ----
    claim = buckets["claim"]
    sub = collections.Counter()
    for rec, v3_act, v3_pick, act_act, pub in claim:
        if rec["kind"] == "pass":
            sub["我们想副露·他过了"] += 1
        elif rec["kind"] == "claim" and v3_act is None:
            sub["他要了副露·我们没要"] += 1
        else:
            bl = rc._fmt_act(v3_act, rec) if v3_act else "过"
            al = rc._fmt_act(act_act, rec)
            if bl.split(" ")[0] == al.split(" ")[0]:
                sub["同一副露·切张不同"] += 1
            else:
                sub["副露姿势不同（吃/碰/杠）"] += 1
    lines = [head.format(title=f"{args.name} vs smart8：① 副露选择差异",
                         extra=f"\n> 口径：副露窗口的全部决策（{len(claim) + 0} 处分歧）。\n"
                               "> **副露后的切张**用「副露之后」的手牌补算了**切后进张数**"
                               "（工具自带的 `_efficiency` 在副露记录上用吃前手牌，口径不对）。\n")]
    lines.append("## 汇总\n")
    lines.append(_table([(k, v) for k, v in sub.most_common()], ("子类", "分歧数")))
    by_kind = collections.Counter(
        ("吃" if "吃" in rc._fmt_act(a, r) else "碰" if "碰" in rc._fmt_act(a, r) else "杠")
        for r, _a, _p, a, _pub in claim if a)
    lines.append(f"\n（涉及的副露类型：{dict(by_kind)}）\n")
    for name in sub:
        picked = [x for x in claim if _claim_sub(x) == name][:args.examples]
        total = sum(1 for x in claim if _claim_sub(x) == name)
        lines.append(f"\n## {name}（{total} 例，展示 {len(picked)}）\n")
        if total > len(picked):
            lines.append(f"> ⚠️ 仅展示前 {len(picked)}/{total} 例，其余同类略。\n")
        for rec, v3_act, v3_pick, act_act, pub in picked:
            extra = ""
            if name == "同一副露·切张不同":
                a = _claim_efficiency(rec, v3_act, v3_pick, pub)
                b = _claim_efficiency(rec, act_act, rec.get("actual_discard"), pub)
                if a and b:
                    tag = "平" if a == b else ("smart8 更好" if (a[0], -a[1]) < (b[0], -b[1])
                                              else "对方更好")
                    seen = []
                    for who, tk in (("smart8", v3_pick), ("对方", rec.get("actual_discard"))):
                        if tk:
                            i = parse([tk])[0]
                            seen.append(f"{tk} 已现{pub[i]}")
                    extra = (f"  　切后进张（存量加权·已扣已现）: smart8 向听{a[0]} 进张{a[1]} | "
                             f"对方 向听{b[0]} 进张{b[1]} → {tag}"
                             f"\n  　候选张已现数 : {' / '.join(seen)}")
            lines.append(_render(rec, v3_act, v3_pick, pub, extra))

    # ---- 文档 1 附：杠 ·「有刻子却只碰不杠」----
    # 口径（用户 2026-10-05）：**玄武手里已有 ≥3 张被提出张**（= 已满足明杠条件），
    # 而他那一手**只碰、没杠** —— 这类窗口**全额列出**（不只分歧），
    # 供「留杠（暗刻 + 第 4 张走碰留杠）/ 杠时机」两条口径校准。
    # ⚠️ 为什么单列：明杠是**一次性动作**（面子立即成型、牌就没了），而「碰下来留着
    # 第 4 张走 k1 爆头」是另一条路 —— 两者只有在这种局面上分岔。
    only_peng = []
    for rec in recs:
        if rec["kind"] != "claim":
            continue
        if (rec.get("actual_action") or {}).get("action") != "peng":
            continue                                # 只看「实际碰了」
        tile = rec.get("tile")
        if not tile or list(rec["hand"]).count(tile) < 3:
            continue                                # 手里不到 3 张 → 本来就不能明杠
        only_peng.append(rec)
    lines.append("\n## 附：杠\n")
    lines.append("### A. 玄武有刻子（≥3 张）却**只碰不杠**\n")
    rows = []
    for rec in only_peng:
        v3_act, v3_pick = _decide(rec, policy)
        pub = _pub_of(rec)
        ours = rc._fmt_act(v3_act, rec) if v3_act is not None else "过"
        # ⚠️ `_fmt_act` 返回**带牌名**的串（"碰 2b"），不能直接和 "碰" 比 ——
        #    必须只比动作类别（与 `_claim_sub` 同款写法）。第一版就是这么栽的：
        #    43/43 全被判成分歧、且渲染全标 ❌。
        div = ours.split(" ")[0] != "碰"
        rows.append((rec, v3_act, v3_pick, pub, div))
    nd = sum(1 for r in rows if r[4])
    lines.append(f"共 **{len(rows)}** 处：玄武手里有 3 张及以上被提出张、够明杠，却只碰。"
                 f"其中**我们没跟着碰**（= 分歧）**{nd}** 处。\n")
    for rec, v3_act, v3_pick, pub, div in rows[:args.examples]:
        lines.append(_render(rec, v3_act, v3_pick, pub, "", same=not div))
    if len(rows) > args.examples:
        lines.append(f"\n> ⚠️ 仅展示前 {args.examples}/{len(rows)} 处，其余同类略。\n")

    # B. 反方向：**我们杠 · 玄武没杠**。
    # 这类原来在 `2_hu_gang.md` 的「杠（我们与他不同）」子类里；杠挪到本附录后
    # 必须显式承载，否则它们**两份文档都不收**（2026-10-05 实测漏 3 处）。
    gang_diff = [x for x in buckets["hu_gang"] if rc._base_kind(x[1], x[0]) == "gang"]
    lines.append(f"\n### B. 我们**杠** · 玄武没杠（{len(gang_diff)} 处）\n")
    if not gang_diff:
        lines.append("（本批无）\n")
    for rec, v3_act, v3_pick, act_act, pub in gang_diff[:args.examples]:
        lines.append(_render(rec, v3_act, v3_pick, pub))
    if len(gang_diff) > args.examples:
        lines.append(f"\n> ⚠️ 仅展示前 {args.examples}/{len(gang_diff)} 处，其余同类略。\n")
    (out / "1_claim.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---- 文档 2：判胡（杠已挪到 `1_claim.md` 的「附：杠」小节）----
    hg_hu = [x for x in buckets["hu_gang"] if rc._base_kind(x[1], x[0]) == "hu"]
    sub2 = collections.Counter()
    for rec, v3_act, v3_pick, act_act, pub in hg_hu:
        ours = rc._fmt_act(v3_act, rec)
        theirs = rc._fmt_act(act_act, rec)
        if ours == "胡" and theirs != "胡":
            sub2["我们胡·他弃胡"] += 1
        elif theirs == "胡" and ours != "胡":
            sub2["他胡·我们弃胡 ⚠"] += 1
        else:
            sub2["双方都弃胡·切张不同"] += 1
    lines = [head.format(title=f"{args.name} vs smart8：② 判胡差异",
                         extra="\n> ⚠️ 「他胡·我们弃胡」是**危险方向**（丢番/丢胡），优先看。\n"
                               "> **杠**的差异在 [1_claim.md](1_claim.md) 的「附：杠」小节。\n")]
    lines.append("## 汇总\n")
    lines.append(_table([(k, v) for k, v in sub2.most_common()], ("子类", "分歧数")))
    for name in sub2:
        pick_all = [x for x in hg_hu if _hu_sub(x) == name]
        total, picked = len(pick_all), pick_all[:args.examples]
        lines.append(f"\n## {name}（{total} 例，展示 {len(picked)}）\n")
        if total > len(picked):
            lines.append(f"> ⚠️ 仅展示前 {len(picked)}/{total} 例，其余同类略。\n")
        for rec, v3_act, v3_pick, act_act, pub in picked:
            lines.append(_render(rec, v3_act, v3_pick, pub, _hu_extra(rec, policy)))
    lines += _hu_timing_lines(recs, args.name, args.examples)
    (out / "2_hu.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---- 文档 3：摸牌后切牌（<=max_shanten 向听）----
    disc = buckets["discard"]
    sub3 = collections.Counter()
    for rec, v3_act, v3_pick, act_act, pub in disc:
        a = rc._efficiency(rec["hand"], rec["melds"], pub, v3_pick)
        b = rc._efficiency(rec["hand"], rec["melds"], pub, rec.get("actual_discard"))
        if a and b:
            sub3["平（牌效相同）" if a == b else
                 ("smart8 更好" if (a[0], -a[1]) < (b[0], -b[1]) else "对方更好")] += 1
        else:
            sub3["无法比较"] += 1
    lines = [head.format(title=f"{args.name} vs smart8：③ 摸牌后切牌差异（≤ "
                               f"{args.max_shanten} 向听）",
                         extra=f"\n> 口径：只收拢**弃后向听 ≤ {args.max_shanten}** 的摸牌后弃牌；"
                               f"向听过深的 {n_scope_drop} 处已略。\n")]
    lines.append("## 汇总\n")
    lines.append(_table([(k, v) for k, v in sub3.most_common()], ("子类", "分歧数")))
    for name in sub3:
        picked = [x for x in disc if _disc_sub(x, rc) == name][:args.examples]
        total = sum(1 for x in disc if _disc_sub(x, rc) == name)
        lines.append(f"\n## {name}（{total} 例，展示 {len(picked)}）\n")
        if total > len(picked):
            lines.append(f"> ⚠️ 仅展示前 {len(picked)}/{total} 例，其余同类略。\n")
        for rec, v3_act, v3_pick, act_act, pub in picked:
            lines.append(_render(rec, v3_act, v3_pick, pub))
    (out / "3_discard.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    _cache_save()
    print(f"已写出 {out}/1_claim.md · 2_hu.md · 3_discard.md")
    return 0


def _hu_timing_lines(recs, name, examples) -> list:
    """`2_hu.md` 的两节附录（用户 2026-10-04 提的两个问题）：

    ① 判胡/弃胡时**他在这桌的积分** —— 是不是负分就更倾向弃胡等大的？
    ② 他**先弃胡**之后再一次选胡的时机 —— 跟**别人副露**有没有关系？
    """
    out = ["\n## 附①：判胡/弃胡时，玄武在这桌的积分（负分是否更爱弃胡做大的？）\n"]
    rows, _b = _hu_score_buckets(recs)
    if rows:
        out.append(_table(rows, ("本桌当时积分", "可胡次数", "直接胡", "弃胡", "弃胡率")))
        out.append("\n> 口径：只取**玄武真实动作**（`win` 且他没杠），不看是否与我们分歧；"
                   "积分 = 平台 `rounds[].scores` 的**逐局前缀和**（= 本局开打前的累计）。\n")
    else:
        out.append("（这批牌谱没有积分字段，跳过）\n")

    out.append(f"\n## 附②：{name} 先弃胡 → 之后**再一次选择胡**的时机（跟别人副露有关吗？）\n")
    pairs = _hu_timing_pairs(recs)
    if not pairs:
        out.append("（没有「先弃胡、后胡」的对子）\n")
        return out

    rows2, had, added_n = [], 0, 0
    for dec, win, between in pairs:
        m0, m1 = _meld_counts(dec), _meld_counts(win)
        opp0 = [x for i, x in enumerate(m0) if i != dec["seat"]]
        opp1 = [x for i, x in enumerate(m1) if i != win["seat"]]
        added = sum(max(0, b - a) for a, b in zip(opp0, opp1))
        had += max(opp0, default=0) > 0
        added_n += added > 0
        s0 = (dec.get("scores_before") or [0] * 4)[dec["seat"]]
        rows2.append((f"{dec['game'][-6:]}·{dec['round']}→{win['round']}局",
                      dec.get("drawn") or "—", win.get("drawn") or "—",
                      f"{dec['wall']}→{win['wall']}", len(between),
                      f"[{'/'.join(map(str, opp0))}]→[{'/'.join(map(str, opp1))}]",
                      f"+{added}", f"{s0:+d}"))
    out.append(f"共 **{len(pairs)}** 对「弃胡 → 再胡」。\n")
    out.append(_table(rows2[:examples],
                      ("桌·局", "弃胡摸到", "再胡摸到", "墙余(→)", "中间自家决策",
                       "别人副露(其余三家)", "期间新增", "弃胡时积分")))
    if len(pairs) > examples:
        out.append(f"\n> ⚠️ 仅展示前 {examples}/{len(pairs)} 对，其余同类略。\n")
    out.append(f"- 弃胡那一刻**别人已有副露**的：**{had}/{len(pairs)}**"
               f"（{100 * had / len(pairs):.0f}%）")
    out.append(f"- 弃胡 → 再胡**之间别人又添了副露**的：**{added_n}/{len(pairs)}**"
               f"（{100 * added_n / len(pairs):.0f}%）")
    out.append("\n> 「中间自家决策」= 两点之间他自己还做了多少次决策（少 = 很快又摸回来了）。"
               "「别人副露」按座序列出三家副露**副数**（补杠不计新增）。"
               "「墙余」是事件流口径的墙余量，**真实活墙 = 墙余 − 20（牌底死牌）**。\n")
    return out


def _claim_sub(x):
    rec, v3_act, _p, act_act, _pub = x
    if rec["kind"] == "pass":
        return "我们想副露·他过了"
    if v3_act is None:
        return "他要了副露·我们没要"
    bl = rc._fmt_act(v3_act, rec)
    al = rc._fmt_act(act_act, rec) if act_act else "过"
    return "同一副露·切张不同" if bl.split(" ")[0] == al.split(" ")[0] \
        else "副露姿势不同（吃/碰/杠）"


def _hu_sub(x):
    rec, v3_act, _p, act_act, _pub = x
    ours, theirs = rc._fmt_act(v3_act, rec), rc._fmt_act(act_act, rec)
    if ours == "胡" and theirs != "胡":
        return "我们胡·他弃胡"
    if theirs == "胡" and ours != "胡":
        return "他胡·我们弃胡 ⚠"
    return "双方都弃胡·切张不同"


def _disc_sub(x, mod):
    rec, _v3_act, v3_pick, _a, pub = x
    a = mod._efficiency(rec["hand"], rec["melds"], pub, v3_pick)
    b = mod._efficiency(rec["hand"], rec["melds"], pub, rec.get("actual_discard"))
    if not (a and b):
        return "无法比较"
    if a == b:
        return "平（牌效相同）"
    return "smart8 更好" if (a[0], -a[1]) < (b[0], -b[1]) else "对方更好"


if __name__ == "__main__":
    raise SystemExit(main())
