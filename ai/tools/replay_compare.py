"""把日志里遇到过的某个选手的**每一手决策**回放给 smartv3 对拍，列出分歧。

用在自由对战里碰到强手（榜上前 10 之类）之后复盘：把 TA 的每一手副露/切牌重放给
`SmartV3Policy`，把两者选择不同的手挑出来，并打印当时的**四家牌面**，便于人工判定
分歧是「牌效差」还是「路线偏好」。

数据源（全部只读）：
- 房间 id：扫 ``logs/**/*.log`` 抓（历史跑批里出现过的房间）
- 牌谱：平台赛后事件流 API，**免认证**且覆盖自由房
    GET /api/test-rooms/{room}/games                  → 局列表
    GET /api/test-rooms/{room}/games/{batch}/events   → 该局完整事件流

用法::

    python3 tools/replay_compare.py --name "Astra-0"
    python3 tools/replay_compare.py --name "Astra-0" --rooms a_f1a09dac5f6d,a_xxx
    python3 tools/replay_compare.py --name "Astra-0" --all      # 连一致的手也列
    python3 tools/replay_compare.py --name "Astra-0" --hands    # 额外显示四家暗牌
    python3 tools/replay_compare.py --name "Astra-0" --limit 40 # 最多扫多少局

⚠️ 回放口径有三处**踩过坑**，改动前先读 `_replay_round` 的注释：
庄家首打无摸牌事件 / 补杠是升格不新增一副 / 副露后的弃张出自 `decide_claim` 的强制弃张。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import ssl
import sys
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hzbot.engine.eval_hand import shanten, ukeire, win_any_draw  # noqa: E402
from hzbot.engine.hu import win_from_state  # noqa: E402
from hzbot.engine.tiles import BAI, ID2CODE, ids2codes, parse  # noqa: E402
from hzbot.strategy.base import HuCtx  # noqa: E402
from hzbot.strategy.claim import ClaimCtx, GangCtx  # noqa: E402
from hzbot.strategy.ev import find_gang_baotou  # noqa: E402
from hzbot.strategy.smart import (SmartPolicy, SmartV3Policy, SmartV5NoDrift,  # noqa: E402
                                  SmartV5NoK1, SmartV5NoSevenDiscard,
                                  SmartV5NoSevenLock, SmartV5NoTanki,
                                  SmartV5Policy, SmartV6No1, SmartV6No2,
                                  SmartV6No3, SmartV6No4, SmartV6No5, SmartV6No6,
                                  SmartV6No7, SmartV6No8, SmartV6No9,
                                  SmartV6Policy, SmartV8BandFarAll, SmartV8BandFarNear,
                                  SmartV8GoodShape, SmartV8GoodShapeLate,
                                  SmartV8GoodShapeNear, SmartV8GoodShapeNoBand,
                                  SmartV8NoKeepPairTenpai,
                                  SmartV8NoKeepPair, SmartV8NoRatio,
                                  SmartV8Policy)

# ⚠️ 事件流里的牌是**牌码字符串**（'白'），而 `BAI` 是下标 33 ——
# 混比会恒为 False（2026-10-03 发现：本文件三处 `== BAI` 都是死代码：
# 抓打圈 catch / drawn_white / chain 飘判定全都从来没生效过）。
_BAI_CODE = ID2CODE[BAI]

# 基准策略表（显式列出，不 import hzbot.main —— 它经 net.lifecycle 拖进 httpx 依赖）
BASE_POLICIES = {
    "smart2": SmartPolicy, "smart3": SmartV3Policy, "smart5": SmartV5Policy,
    "smart5n7": SmartV5NoSevenLock, "smart5d7": SmartV5NoSevenDiscard,
    "smart5tk": SmartV5NoTanki, "smart5k1": SmartV5NoK1, "smart5df": SmartV5NoDrift,
    "smart6": SmartV6Policy,
    "smart8": SmartV8Policy,
    # §18 保对二择的消融臂。**用独立的策略名而不是 `HZ_V8_KEEP_PAIR=0`**：决策缓存的键是
    # `策略名:决策点指纹`，而缓存**文件名只含代码指纹、不含 env** ⇒ 靠 env 分臂的两跑会共用
    # 同一份缓存，后跑的变体直接读到先跑的结果（见 opponent_diff_docs.py 的 `_decide`）。
    "smart8np": SmartV8NoKeepPair,
    "smart8nt": SmartV8NoKeepPairTenpai,   # 只关「听牌态」保对分支（§20.7a）
    "smart8nr": SmartV8NoRatio,            # 关 E3 听牌损听口换爆头（§20.2）
    "smart8bf": SmartV8BandFarAll,         # 开 E1（**已被语料否决**，§20.5，仅对照）
    "smart8gs": SmartV8GoodShape,          # 开「进张损失≤2 时带内按两面进张排序」（H4 课题）
    "smart8gl": SmartV8GoodShapeLate,      # 同上，形状键挪到 cut_loss 之后（弱）
    "smart8gs1": SmartV8GoodShapeNear,     # 同上，只在 best==1 生效（窄）
    "smart8g0": SmartV8GoodShapeNoBand,    # 只开形状键、不动带（隔离形状键本身）
    "smart8bn": SmartV8BandFarNear,        # 只在 best==1 扩带、不给形状键
    "smart6n1": SmartV6No1, "smart6n2": SmartV6No2, "smart6n3": SmartV6No3,
    "smart6n4": SmartV6No4, "smart6n5": SmartV6No5, "smart6n6": SmartV6No6,
    "smart6n7": SmartV6No7, "smart6n8": SmartV6No8, "smart6n9": SmartV6No9,
}

SERVER = os.environ.get("HZ_SERVER", "https://10.240.169.190:18080")
AI_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(AI_DIR, "logs")
CACHE_DIR = os.path.join(LOG_DIR, "_replay_cache")

ORDER = ids2codes(range(34))
IDX = {c: i for i, c in enumerate(ORDER)}
ROOM_RE = re.compile(r"\b([at]_[0-9a-f]{12})\b")
WALL_AFTER_DEAL = 83          # 136 − 4×13
# 牌底死牌（发牌后扣死、不参与摸牌）。**引擎口径的活墙 = 墙余 − TAIL**。
# ★ 2026-10-05：提成常量 —— 此前 `tail=20` 在构造 ctx 的三处**硬编码**，
#   而报告表头那句 `活墙 {rec['wall']}` **忘了减它**，于是同一个词「活墙」
#   在一条记录里出现两个数（表头 54 / 详情 34）、跨记录看还会"上下跳"
#   （不同房的墙余本来就不一样，读起来像墙变多了）。
#   现在四处共用本常量，标签与 ctx 不可能再对不上。
TAIL = 20


# ---------------------------------------------------------------- 取数

def _ssl_ctx():
    return ssl._create_unverified_context()


def _get(path: str, timeout: float = 30.0, tries: int = 4):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(SERVER + path, headers={"User-Agent": "hzboot-replay"})
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as f:
                return json.load(f)
        except Exception as e:                                  # noqa: BLE001
            last = e
            time.sleep(0.4 * (2 ** i))
    raise last


def collect_rooms(log_dir: str = LOG_DIR, pattern: str = "") -> list[str]:
    """扫历史日志抓房间 id（去重）。日志是只读的，不产生任何写请求。

    `pattern` 给定时只扫匹配的日志（相对 `log_dir` 的 glob，如 ``free_smart3_*/*.log``），
    用来把范围收窄到「最近几天」而不是全部历史。
    """
    found = set()
    pat = os.path.join(log_dir, pattern or "**/*.log")
    for p in glob.glob(pat, recursive=True):
        try:
            txt = open(p, errors="ignore").read()
        except OSError:
            continue
        found.update(ROOM_RE.findall(txt))
    return sorted(found)


def load_game(room: str, batch: int) -> dict | None:
    """取一局完整事件流（带磁盘缓存，重跑不再打网）。"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"{room}_{batch}.json")
    if os.path.exists(path):
        try:
            return json.load(open(path))
        except json.JSONDecodeError:
            pass
    try:
        d = _get(f"/api/test-rooms/{room}/games/{batch}/events")
    except Exception:                                           # noqa: BLE001
        return None
    with open(path, "w") as f:
        json.dump(d, f, ensure_ascii=False)
    return d


def iter_games(room: str):
    """该房所有**已结束**的局（room → [(batch, game_id), ...]）。带缓存。

    局列表也要打网；不缓存的话每次重跑都要重新问 300+ 个房，慢且没必要。
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"{room}.games.json")
    games = None
    if os.path.exists(path):
        try:
            games = json.load(open(path))
        except json.JSONDecodeError:
            games = None
    if games is None:
        try:
            games = _get(f"/api/test-rooms/{room}/games").get("games") or []
        except Exception:                                       # noqa: BLE001
            return []
        with open(path, "w") as f:
            json.dump(games, f, ensure_ascii=False)
    return [(g["batch"], g.get("game_id")) for g in games if g.get("status") == "finished"]


# ---------------------------------------------------------------- 回放

class _Board:
    """`SmartV3Policy.decide(board)` 的最小桩。"""

    def __init__(self, hand, melds, pub, catch, drawn, seat, dealer):
        self.my_hand = list(hand)
        self.my_melds = list(melds)
        self._pub = list(pub)
        self.catch_play = catch
        self.drawn_tile = drawn
        self.seat = seat
        self.dealer = dealer

    def is_my_turn(self):
        return True

    def visible_counts(self):
        return list(self._pub)


def _visible(pond, melds):
    """34 维已亮出计数 = 全部副露牌 + 全部河牌（不含本座暗牌）。"""
    out = [0] * 34
    for ms in melds:
        for md in ms:
            for t in (md.get("tiles") or []):
                out[IDX[t]] += 1
    for pl in pond:
        for t in pl:
            out[IDX[t]] += 1
    return out


def _apply_claim(hands, melds, pond, seat, etype, tile, data):
    """把一次副露落到盘面。⚠️ 补杠是把已有的碰**升格**、不新增一副，且第 4 张从手里出。"""
    if etype == "peng":
        for _ in range(2):
            if tile in hands[seat]:
                hands[seat].remove(tile)
        melds[seat].append({"kind": "peng", "tiles": [tile] * 3})
    elif etype == "chi":
        for x in (data.get("tiles") or []):
            if x != tile and x in hands[seat]:
                hands[seat].remove(x)
        melds[seat].append({"kind": "chi", "tiles": sorted(data.get("tiles") or [])})
    else:
        kind = data.get("kind", "ming")
        if kind == "bu":
            if tile in hands[seat]:
                hands[seat].remove(tile)
            for md in melds[seat]:
                if md.get("kind") == "peng" and (md.get("tiles") or [None])[0] == tile:
                    md["kind"], md["tiles"] = "gang", [tile] * 4
                    break
            else:
                melds[seat].append({"kind": "gang", "tiles": [tile] * 4})
        else:
            for _ in range(4 if kind == "an" else 3):
                if tile in hands[seat]:
                    hands[seat].remove(tile)
            melds[seat].append({"kind": "gang", "tiles": [tile] * 4})
    for o in range(4):                      # 被吃碰走的那张从河里移除
        if o != seat and tile in pond[o]:
            pond[o].remove(tile)
            break


def replay_round(blocks, round_meta, seat, room, game_id):
    """回放一局，产出 `seat` 的**每一个决策点**（摸牌后 + 副露后）。

    三条踩过坑的口径，改之前先想清楚：
    1. **庄家起手 14 张、首打不产生 `tile_drawn`**（门户 §2.1「第 14 张开局直抽」）——
       不补这一步会整局丢掉庄家的第一手。
    2. **补杠是升格**（见 `_apply_claim`）——当新增一副会让手牌张数校验全线崩。
    3. **副露后的弃张出自 `decide_claim`**：吃/碰本身会写 `_forced_discard`（如飘财切白），
       没写的话才由下一回合的 `decide` 选。只跑 `decide` 会把这手误判成分歧。
    """
    hands = [list(h) for h in (blocks[0].get("start_hands") or [])]
    if len(hands) < 4:
        return []
    melds = [[] for _ in range(4)]
    pond = [[] for _ in range(4)]
    draws = 0
    catch = -1                              # 抓打圈：打白者座位（-1 = 无圈）
    # **未断动作链**（= 平台 `god.chain_count`，各座一份）：飘/杠 各 +1、
    # 打出其它牌清零。判胡点的「链保护」要靠它 —— 之前不重建 ⇒ chain 恒 0 ⇒
    # 复算永远走不到那条分支，看起来像"没修好"（2026-10-03 补）。
    chain = [0, 0, 0, 0]
    dealer = round_meta.get("dealer", -1)
    pending = None                          # 自家回合的一个决策点（顺序见下）
    buf = None                              # 当前「别人打出的这张牌」的响应窗口
    if dealer == seat:                      # ⚠️ 口径 1
        pending = {"kind": "draw", "drawn": None, "wall": WALL_AFTER_DEAL,
                   "seq": 0,                       # 庄家开局直抽：无事件，用 0 作哨兵
                   "pre": list(hands[seat]), "pre_melds": _snap_melds(melds[seat]),
                   "snap": _snapshot(hands, melds, pond)}
        pending.update({"win": win_from_state(parse(list(hands[seat])), melds[seat]),
                        "drawn_white": False, "opp_melds": (0, 0, 0),
                        "chain": chain[seat]})
    out = []

    evs = []
    for b in sorted(blocks, key=lambda x: x.get("seq_start", 0)):
        evs.extend(b.get("events") or [])
    evs.sort(key=lambda e: e.get("seq", 0))

    for e in evs:
        etype, s = e.get("type"), e.get("seat", -1)
        data = e.get("data") or {}
        if etype == "tile_drawn":
            _flush_pass(buf, out, room, game_id, round_meta, seat)
            buf = None
            if 0 <= s < 4:
                hands[s].append(e.get("tile"))
                draws += 1
                if s == seat:
                    catch_now = catch >= 0 and catch != seat
                    pending = {"kind": "draw", "drawn": e.get("tile"),
                               "seq": e.get("seq", -1),   # 触发决策的事件 seq（与 net `[diag]` 对齐）
                               "wall": WALL_AFTER_DEAL - draws,
                               "pre": list(hands[seat]), "pre_melds": _snap_melds(melds[seat]),
                               "snap": _snapshot(hands, melds, pond),
                               "catch": catch_now,
                               # ⚠️ 真服自家回合的顺序是 **杠爆先杠 → 判胡 → 自家杠 → 弃牌**
                               # （`game_loop._plan_action`）。只跑 decide 会漏掉前两步 ——
                               # 实测 `5555w2346789b`+碰东 那手 v3 明明该**暗杠**，旧版却报成
                               # 「该弃 5w」，凭空造出一条假分歧。
                               "gangs": _gang_cands(hands[seat], melds[seat], catch_now),
                               "win": win_from_state(parse(list(hands[seat])), melds[seat]),
                               "drawn_white": e.get("tile") == _BAI_CODE,
                               "opp_melds": tuple(len(melds[i]) for i in range(4)
                                                  if i != seat),
                               "chain": chain[seat]}
        elif etype == "tile_discarded":
            tile = e.get("tile")
            if not (0 <= s < 4):
                continue
            if s == seat and pending:
                out.append(_record(pending, room, game_id, round_meta, seat,
                                   actual_discard=tile, claim=pending.get("claim")))
                pending = None
                buf = None
            else:
                _flush_pass(buf, out, room, game_id, round_meta, seat)
                buf = None
            if tile in hands[s]:
                hands[s].remove(tile)
            pond[s].append(tile)
            # 链维护（口径 = `sim/game.py::_discard`）：白且**切后仍"摸任意即胡"** → 飘 +1；
            # 其余一切弃牌（含非爆头态打白）→ 链断清零。
            if tile == _BAI_CODE and win_any_draw(parse(list(hands[s])), melds[s]):
                chain[s] += 1
            else:
                chain[s] = 0
            if tile == _BAI_CODE:
                catch = s
            elif catch >= 0 and s != catch:
                catch = -1
            # ⚠️ 快照必须在这张牌**落进河里、抓打圈状态更新之后**取 ——
            # 副露窗口看到的就是这个局面（真服 `_pub` 也含这张）。取早了会让
            # 副露后那次 decide 的可见计数少 1，弃张选错。
            if s != seat:
                buf = {"kind": "pass", "tile": tile, "discarder": s,
                       "wall": WALL_AFTER_DEAL - draws,
                       "chi_count": sum(1 for md in melds[seat] if md.get("kind") == "chi"),
                       "catch": catch >= 0 and catch != seat,
                       "asked": set(), "claim": None,
                       "snap": _snapshot(hands, melds, pond),
                       "pre": list(hands[seat]), "pre_melds": _snap_melds(melds[seat])}
        elif etype == "round_ended":
            if pending is not None and s == seat:
                out.append(_record(pending, room, game_id, round_meta, seat,
                                   actual_discard=None, claim=None))
            pending = None
        elif etype in ("timeout", "pass"):
            # 服务器为**每个座位**都开响应窗口（peng / chi 各一次）；
            # 没要的那些只会留下 timeout/pass —— 只记实际碰吃的会漏掉一半对比。
            if s == seat and data.get("kind") == "response" and buf is not None:
                if data.get("window") in ("peng", "chi"):
                    buf["asked"].add(data["window"])
        elif etype in ("peng", "chi", "gang"):
            if not (0 <= s < 4):
                continue
            tile = e.get("tile")
            if etype == "gang" and s == seat and pending and pending.get("kind") == "draw":
                out.append(_record(pending, room, game_id, round_meta, seat,
                                   actual_discard=None,
                                   claim={"kind": data.get("kind", "ming"), "tile": tile}))
                pending = None
            if buf is not None and buf.get("tile") == tile:      # ⚠️ 口径 3：副露窗口
                if s == seat and etype in ("peng", "chi"):
                    pending = {"kind": "claim", "drawn": tile,
                               "seq": e.get("seq", -1),   # 副露事件 seq（与 net `[diag]` 对齐）
                               "wall": buf["wall"],
                               "pre": buf["pre"], "pre_melds": buf["pre_melds"],
                               "tile": tile, "discarder": buf["discarder"],
                               "chi_count": buf["chi_count"], "catch": buf["catch"],
                               "snap": buf["snap"],
                               "claim": {"action": etype,
                                         "consumes": [x for x in (data.get("tiles") or [])
                                                      if x != tile]}}
                else:
                    _flush_pass(buf, out, room, game_id, round_meta, seat)
                buf = None
            _apply_claim(hands, melds, pond, s, etype, tile, data)
            if etype == "gang":
                chain[s] += 1               # 杠 = 动作链 +1（与 sim `_do_gang` 同口径）
    _flush_pass(buf, out, room, game_id, round_meta, seat)
    return out


def _record(pending, room, game_id, round_meta, seat, actual_discard, claim):
    """把一次决策点整理成记录。`claim=None` → 这一手是摸牌后的普通弃牌。"""
    return {**pending, "room": room, "game": game_id,
            "round": round_meta.get("round_no"), "seat": seat,
            "hand": list(pending["pre"]),
            "melds": _snap_melds(pending["pre_melds"]),
            "others": pending["snap"]["others"],
            "actual_action": claim,
            "actual_discard": actual_discard,
            # 积分（由调用方把 playground 的前缀和塞进 round_meta；缺省 None = 未知）。
            # `scores_before` = **本局开打前**四家累计分；`scores` = 本局那一局的得失分
            # （平台 `rounds[].scores` 是**逐局增量**、四家求和恒 0，不是累计）。
            "scores_before": round_meta.get("scores_before"),
            "round_scores": round_meta.get("scores"),
            # 自检：暗牌 + 3×副露 必须等于 14−3M（摸牌后）或 13−3M（副露窗口、未付张）。
            # 重建漂移（庄家首打 / 补杠 / 抓打圈）都会在这里露馅。
            "bad": _count_ok(pending)}


def _flush_pass(buf, out, room, game_id, round_meta, seat):
    """窗口关掉了而目标**没要** —— 只要服务器问过它，就记一个 pass 决策点。

    没有这一步，「TA 没碰、但 v3 会碰」这类分歧永远抓不到（实测一局约 27 个窗口，
    其中真正碰吃的只有 4 个）。
    """
    if not buf or not buf.get("asked") or buf.get("claim"):
        return
    out.append(_record(buf, room, game_id, round_meta, seat,
                       actual_discard=None, claim=None))


def _count_ok(pending):
    """张数自检：摸牌后手牌该是 14−3M；副露窗口（未付张）该是 13−3M。返回 None = 正常。"""
    want = (13 if pending["kind"] in ("claim", "pass") else 14) - 3 * len(pending["pre_melds"])
    got = len(pending["pre"])
    return None if got == want else f"手牌{got}≠{want}"



# ---------------------------------------------------------------- v3 决策

def visible_of(rec) -> list:
    """34 维「已亮出」计数 = 其余三家的**副露 + 河**（不含本座、不含暗牌）。"""
    pub = [0] * 34
    for o in rec["others"]:
        for md in o["melds"]:
            for t in (md.get("tiles") or []):
                pub[IDX[t]] += 1
        for t in o["pond"]:
            pub[IDX[t]] += 1
    return pub


def hu_ctx_of(rec, pub=None):
    """判胡点的 `HuCtx` —— `v3_decide` 与对拍文档共用**同一份**，避免两处口径漂移。

    `pending_baotou` = 摸牌前那 13-3M 张是否「摸任意即胡」（= 本胡是不是爆头），
    与 `ev.hu_decision_ex` 的 pb 分支同源；`drawn` 带上刚摸那张供「摸切等飘」用。
    """
    pub = visible_of(rec) if pub is None else pub
    hand = rec["hand"]
    melds = rec["melds"]
    drawn = parse([rec["drawn"]])[0] if rec.get("drawn") else None
    before = list(parse(list(hand)))
    if drawn is not None and drawn in before:
        before.remove(drawn)
    return HuCtx(conc14=tuple(parse(list(hand))), melds=tuple(melds),
                 pending_baotou=bool(before) and win_any_draw(before, melds),
                 visible=tuple(pub), wall_remaining=rec["wall"], tail=TAIL,
                 catch_play=rec.get("catch", False),
                 drawn_white=rec.get("drawn_white", False),
                 is_dealer=(rec.get("dealer", -1) == rec["seat"]),
                 opp_melds=tuple(rec.get("opp_melds") or ()),
                 # 2026-10-03：判胡点要「刚摸那张」才能做 pb 摸切/飘进张；
                 # chain 由本文件从事件流重建（飘/杠 +1、其它弃牌清零）→
                 # 判胡链的「链保护」在复算里同样生效。
                 drawn=drawn, chain=rec.get("chain", 0))


def v3_decide(rec, policy):
    """让 smartv3 在同一状态下决策，返回 (动作, 弃张)。

    - 摸牌后 → `decide`，动作恒为「弃」（`tile == drawn` 时另标摸切）。
    - 副露后 → `decide_claim`；它若写了 `_forced_discard`（飘财切白、进爆头听等）就用它，
      否则在**吃完之后**的手上再跑一次 `decide` 取弃张（普通碰/吃走这条）。
    """
    pub = visible_of(rec)
    dealer_seat = rec.get("dealer", -1)
    is_dealer = dealer_seat == rec["seat"]

    if rec["kind"] == "draw":
        hand, melds = rec["hand"], rec["melds"]
        # ⚠️ 顺序照抄真服 `game_loop._plan_action`：杠爆先杠 → 判胡 → 自家杠 → 弃牌。
        # 少任何一步都会造出假分歧（实测：`5555w2346789b`+碰东 该**暗杠**，旧版报成弃 5w）。
        g = find_gang_baotou(hand, melds, allow_bu=not rec.get("catch"))
        if g:
            return ({"action": "gang", "kind": g[0], "tile": g[1]}, None)   # 杠爆先杠
        if rec.get("win"):
            ctx = hu_ctx_of(rec, pub)
            r = policy.decide_hu(ctx)
            if r == "hu":
                return ("胡", None)
            d = r.get("discard")
            return ({"action": "弃胡", "kind": "hu"}, ids2codes([d])[0] if d is not None else None)
        if rec.get("gangs"):
            gc = GangCtx(conc=tuple(hand), melds=tuple(melds), visible=tuple(pub),
                         wall_remaining=rec["wall"], tail=TAIL,
                         catch_play=rec.get("catch", False),
                         candidates=tuple((k, t) for k, t in rec["gangs"]))
            try:
                ga = policy.decide_gang(gc)
            except Exception:                                       # noqa: BLE001
                ga = None
            if ga and (ga.get("kind"), ga.get("tile")) in set(map(tuple, rec["gangs"])):
                return ({"action": "gang", "kind": ga["kind"], "tile": ga["tile"]}, None)
        act = policy.decide(_Board(hand, melds, pub, False, rec["drawn"], rec["seat"],
                                   dealer_seat))
        return ("弃", act["tile"] if act else None)

    discarder = rec.get("discarder", -1)
    ctx = ClaimCtx(conc=tuple(rec["pre"]), melds=tuple(rec["pre_melds"]),
                   tile=parse([rec["tile"]])[0], visible=tuple(pub),
                   wall_remaining=rec["wall"], tail=TAIL, catch_play=rec["catch"],
                   up_player=(discarder + 1) % 4 == rec["seat"],
                   chi_count=rec["chi_count"], is_dealer=is_dealer)
    policy._forced_discard = None
    try:
        act = policy.decide_claim(ctx) or None
    except Exception:                                           # noqa: BLE001
        act = None
    forced = policy._forced_discard
    policy._forced_discard = None       # ⚠️ 必须清：否则下一手 decide 会把它当预置值吃掉
    if act is None:
        return (None, None)
    if forced is None:                      # 普通碰/吃：弃张由「吃完之后」的 decide 定
        after, post_melds, post_pub = _post_claim(rec, act, pub)
        a2 = policy.decide(_Board(after, post_melds, post_pub, False, None,
                                  rec["seat"], dealer_seat))
        forced = a2["tile"] if a2 else None
    return (act, forced)


def _discard_within_shanten(rec, max_shanten):
    """摸牌后手牌是否存在一个弃张，使弃后向听 <= max_shanten。"""
    hand = parse(list(rec.get("hand") or []))
    melds = list(rec.get("melds") or [])
    want = 13 - 3 * len(melds)
    for d in sorted(set(x for x in hand if x != BAI)):
        after = list(hand)
        after.remove(d)
        if len(after) == want and shanten(after, melds).best <= max_shanten:
            return True
    return False


def _in_decision_scope(rec, max_shanten):
    """仅限制摸牌后弃牌；副露、杠、判胡全部保留。"""
    if max_shanten is None:
        return True
    if rec.get("kind") in ("claim", "pass"):
        return True
    if rec.get("kind") == "draw":
        if rec.get("win") or rec.get("gangs"):
            return True
        return _discard_within_shanten(rec, max_shanten)
    return True


def _gang_cands(hand_codes, seat_melds, catch):
    """自家回合的合法杠候选（暗杠：手里 4 张；补杠：已有碰且持第 4 张）。抓打圈内只许暗杠。

    口径同 `game_loop._find_gang`；财神不能杠。
    """
    c = Counter(hand_codes)
    cands = [("gang_an", t) for t, n in c.items() if t != "白" and n >= 4]
    if not catch:
        for md in seat_melds:
            if md.get("kind") == "peng":
                x = (md.get("tiles") or [None])[0]
                if x and x != "白" and c.get(x, 0) >= 1:
                    cands.append(("gang_bu", x))
    return cands


def _snapshot(hands, melds, pond):
    """决策那一刻的四家盘面。

    ⚠️ **必须在副露落地之前取**：拿弃牌时刻的快照会让 `pub` 把「目标自己刚碰出来的
    那一副」也算进去，可见张数虚高 —— 实测 v3 会误判成「这牌快绝了」而放弃碰。
    """
    return {"others": [{"melds": _snap_melds(melds[i]),
                        "pond": list(pond[i]),
                        "hand": list(hands[i])} for i in range(4)]}


_HONORS = ("东", "南", "西", "北", "中", "发")


def fmt_tiles(codes):
    """牌码列表 → `123w456b456789t东南北北白白`（万→筒→条→字牌→白）。

    字牌保留实际张数，不做去重，避免把两张北显示成一张。
    """
    num = {"w": [], "b": [], "t": []}
    honors, whites = [], 0
    for c in codes:
        if c == "白":
            whites += 1
        elif len(c) == 2 and c[1] in num:
            num[c[1]].append(c[0])
        else:
            honors.append(c)
    out = "".join("".join(sorted(num[k])) + k for k in ("w", "b", "t") if num[k])
    out += "".join(h for h in _HONORS for _ in range(honors.count(h)))
    return out + "白" * whites


def _snap_melds(melds):
    """深拷一份副露快照（`dict(m)` 是浅拷，共享 tiles 列表；且活列表会被后续补杠改写）。"""
    return [{"kind": md.get("kind"), "tiles": list(md.get("tiles") or [])} for md in melds]


def _post_claim(rec, act, pub):
    """按 v3 的动作算出「副露完成之后」的暗牌 / 副露 / 已亮出计数（供再跑一次 decide）。

    ⚠️ 可见计数要用**副露完成之后**的：真服 `_pub` 在别人打出时已 +1，碰再 +2（吃各 +1），
    用决策前的快照会让「刚碰出来的那一副」少算 —— 实测弃张会因此选错。
    """
    after = list(rec["pre"])
    if act.get("action") == "peng":
        paid = [rec["tile"], rec["tile"]]
    else:
        paid = list(act.get("consumes") or [])
    for t in paid:
        if t in after:
            after.remove(t)
    tiles = sorted(paid + [rec["tile"]]) if act.get("action") == "chi" else [rec["tile"]] * 3
    post_pub = list(pub)
    for t in tiles:
        if t != rec["tile"]:
            post_pub[IDX[t]] += 1               # 手里亮出来的那 1~2 张
    post_pub[IDX[rec["tile"]]] += 1 if act.get("action") == "chi" else 2
    return after, list(rec["pre_melds"]) + [{"kind": act.get("action"), "tiles": tiles}], post_pub


_GANG_LABEL = {"gang_an": "暗杠", "gang_bu": "补杠", "an": "暗杠", "bu": "补杠",
               "ming": "明杠", "gang": "杠"}


def _fmt_act(act, rec):
    if act is None:
        return "过"
    if act in ("弃", "胡", "弃胡"):
        return act
    a = act.get("action")
    if a == "gang":
        return f"{_GANG_LABEL.get(act.get('kind'), '杠')} {act.get('tile')}"
    if a == "chi":
        return f"吃 {rec['tile']} 付 {'/'.join(act.get('consumes') or [])}"
    if a == "peng":
        return f"碰 {rec['tile']}"
    if a == "gang_ming":
        return f"明杠 {rec['tile']}"
    return a or "过"


def _efficiency(hand, melds, pub, pick):
    """弃 `pick` 之后的 (向听, 进张数)。

    ⚠️ **任何向听都算**（旧版 `if sh != 0: return (sh, 0)` 是错的）：非听牌态直接填 0
    会让判据退化成「只看向听」，而候选的向听本来就一样 → **恒判「平」**。
    实测一向听以内的弃牌分歧里 2/3 是 1 向听，全被这个 bug 判成了平手。

    口径：听牌态 = 和了张存量；未听 = 降向听的进张存量（都是 `ukeire` 的权重和）。
    """
    if pick is None:
        return None
    ids = parse(list(hand))
    try:
        ids.remove(parse([pick])[0])
    except ValueError:
        return None
    if len(ids) != 13 - 3 * len(melds):
        return None
    sh = shanten(ids, melds).best
    try:
        return (sh, sum(v["weight"] for v in ukeire(ids, melds, visible=list(pub)).values()))
    except Exception:                                           # noqa: BLE001
        return (sh, None)


# ---------------------------------------------------------------- 输出

def _fmt_melds(melds):
    if not melds:
        return "-"
    return " ".join(f"{md.get('kind')}:{fmt_tiles(md.get('tiles') or [])}" for md in melds)


def _fmt_pond(pond, limit=14):
    """河牌按**打出顺序**列（不排序、不合并 —— 顺序本身就是信息）。"""
    if not pond:
        return "-"
    s = " ".join(pond[:limit])
    return s + (" …" if len(pond) > limit else "")


def _base_kind(v3_act, rec):
    """按**基准这一步实际选的动作**归类（自家回合可能落在杠/判胡/弃牌三支上）。"""
    a = v3_act.get("action") if isinstance(v3_act, dict) else v3_act
    if a == "gang":
        return "gang"
    if rec.get("win") and rec["kind"] == "draw":
        return "hu"
    return rec["kind"]


def _actual_act(rec):
    """该选手复盘里**实际做**的动作（与 v3 的返回值同构，便于直接比）。"""
    if rec["kind"] == "hu":
        return "胡" if rec["actual_discard"] is None else "弃胡"
    if rec["kind"] == "draw":
        # ⚠️ 这里必须读 `actual_action`：`_record()` 把 claim 存进的是 `actual_action`，
        # 而摸牌后的杠记录**没有** `claim` 键 —— 早先读 `rec.get("claim")` 会让
        # 「暗杠/补杠」一路落到下面 `actual_discard is None` 分支被读成「胡」，
        # 于是**双方都杠**的那些手被算成分歧（实测 `补杠 8t` 对 `补杠 8t` 报成
        # 「实际打法 : 胡」，全量对拍里 76 个杠决策点全是假分歧）。
        # 另注：明杠（吃碰窗口内杠别家弃牌）不会建 rec，该分支本就到不了 —— 已知缺口。
        if rec.get("actual_action"):              # 这一步它真杠了
            aa = rec["actual_action"]
            return {"action": "gang", "kind": aa.get("kind"),
                    "tile": aa.get("tile")}
        if rec["actual_discard"] is None:
            return "胡"
        if rec.get("win"):                        # 成胡却打了牌
            return {"action": "弃胡", "kind": "hu"}
        return "弃"
    if rec["kind"] == "claim":
        return rec.get("actual_action") or {}
    return None                              # pass：窗口开着但没要


def report(rec, v3_act, v3_pick, pub, show_hands, same, base="基准"):
    label = "摸牌后"
    if rec["kind"] == "hu":
        label = f"判胡点（摸到 {rec.get('drawn') or '起手'}）"
    elif rec["kind"] == "claim":
        label = f"副露窗口（座{rec.get('discarder')} 打 {rec['tile']}）· 实际要了"
    elif rec["kind"] == "pass":
        label = f"副露窗口（座{rec.get('discarder')} 打 {rec['tile']}）· 实际没要"
    print(f"\n── 房 {rec.get('room', '?')} · {rec['game']} · 第{rec['round']}局 · "
          f"{label} · {'一致' if same else '★分歧'} ──")
    # ★ 2026-10-05：此前这里印的是 `活墙 {rec['wall']}` —— **少减了牌底**。
    # `rec['wall']`（= `WALL_AFTER_DEAL − 摸牌数`）是**墙余**，引擎口径的活墙还要减
    # `TAIL`(20)。同一个词两种口径 ⇒ 同一条记录里「活墙」出现两个数、跨记录看还像墙变多。
    print(f"  墙余 {rec['wall']}（活墙 {rec['wall'] - TAIL}）· "
          f"{'庄家' if rec.get('dealer') == rec['seat'] else '闲家'} · "
          f"抓打圈 {'是' if rec.get('catch') else '否'}")
    print(f"  {rec['name']}(座{rec['seat']}) 暗牌[{len(rec['hand'])}] {fmt_tiles(rec['hand'])}")
    print(f"  　副露 {_fmt_melds(rec['melds'])}")
    mark = "  " if same else "❌"
    v3txt = _fmt_act(v3_act, rec) + (f" → 弃【{v3_pick}】" if v3_pick else "")
    actxt = (_fmt_act(_actual_act(rec), rec)
             + (f" → 弃【{rec['actual_discard']}】" if rec["actual_discard"] else ""))
    print(f"  {mark} {base} : {v3txt}")
    print(f"  {mark} 实际打法 : {actxt}")
    if not same:
        a = _efficiency(rec["hand"], rec["melds"], pub, v3_pick)
        b = _efficiency(rec["hand"], rec["melds"], pub, rec["actual_discard"])
        if a and b:
            tag = "平" if a == b else (f"{base} 更好"
                                      if (a[0], -a[1]) < (b[0], -b[1]) else "对方更好")
            print(f"  　牌效 : {base} 向听{a[0]} 进张{a[1]} | "
                  f"对方 向听{b[0]} 进张{b[1]} → {tag}")
    print("  四家:")
    for i, o in enumerate(rec["others"]):
        who = "◀目标" if i == rec["seat"] else "      "
        hid = f"  暗牌[{len(o['hand'])}] {fmt_tiles(o['hand'])}" if show_hands else ""
        print(f"    座{i} {who} 副露 {_fmt_melds(o['melds']):<20s} 河 {_fmt_pond(o['pond'])}{hid}")


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(prog="replay_compare",
                                 description="把日志里某选手的每一手决策回放给 smartv3 对拍")
    ap.add_argument("--name", required=True, help="目标选手的用户名（与回放里的 name 完全一致）")
    ap.add_argument("--policy", default="smart3",
                    choices=sorted(BASE_POLICIES),
                    help="基准策略（默认 smart3）。换 smart5 可看 v5 与同一选手的差异")
    ap.add_argument("--rooms", default="", help="限定房间 id，逗号分隔（默认扫全部日志）")
    ap.add_argument("--game", default="", help="只回放 game_id 含该子串的局（如 _r1_b2_）")
    ap.add_argument("--logs", default="", help="只扫匹配的日志（相对 logs/ 的 glob，"
                                              "如 'free_smart3_*/*.log'）；默认扫全部历史日志")
    ap.add_argument("--limit", type=int, default=0,
                    help="最多回放多少局**含该选手**的局（0 = 不限）")
    ap.add_argument("--jobs", type=int, default=6, help="取牌谱并发")
    ap.add_argument("--all", action="store_true", help="连一致的手也打印")
    ap.add_argument("--hands", action="store_true", help="额外显示四家暗牌（仅复盘可得）")
    ap.add_argument("--max-shanten", type=int, default=None,
                    help="摸牌后弃牌仅保留弃后向听 <= N 的决策；副露/杠/判胡不受限")
    args = ap.parse_args(argv)

    rooms = ([r.strip() for r in args.rooms.split(",") if r.strip()]
             if args.rooms else collect_rooms(pattern=args.logs))
    if not rooms:
        print(f"没在 {LOG_DIR} 下找到任何房间 id —— 日志为空？")
        return 1
    print(f"扫 {len(rooms)} 个房间，找 「{args.name}」（基准策略 {args.policy}）…")

    def fetch(room):
        return room, iter_games(room)

    plan = []
    with ThreadPoolExecutor(max_workers=args.jobs) as ex:
        for room, games in ex.map(fetch, rooms):
            for batch, _gid in games:
                plan.append((room, batch))
    print(f"共 {len(plan)} 局待回放（各房已结束的局）")

    policy = BASE_POLICIES[args.policy]()
    games_seen = games_hit = 0
    recs = []

    def work(item):
        room, batch = item
        return room, batch, load_game(room, batch)

    with ThreadPoolExecutor(max_workers=args.jobs) as ex:
        for room, batch, d in ex.map(work, plan):
            if args.limit and games_hit >= args.limit:
                break
            if not d:
                continue
            seats = d.get("seats") or []
            names = [s.get("name") or s.get("user_id") for s in seats]
            if args.name not in names:
                continue
            if args.game and args.game not in (d.get("game_id") or ""):
                continue
            seat = names.index(args.name)
            byround = {}
            for b in d.get("blocks", []):
                byround.setdefault(b.get("round_no"), []).append(b)
            rmeta = {r["round_no"]: r for r in d.get("rounds", [])}
            for rn, blocks in sorted(byround.items()):
                if len(blocks[0].get("start_hands") or []) < 4:
                    continue
                for rec in replay_round(blocks, {**rmeta.get(rn, {}), "round_no": rn},
                                        seat, d.get("room_id", room), d.get("game_id", batch)):
                    rec["name"] = args.name
                    rec["dealer"] = rmeta.get(rn, {}).get("dealer", -1)
                    recs.append(rec)
            games_hit += 1

    if args.max_shanten is not None:
        before = len(recs)
        recs = [r for r in recs if _in_decision_scope(r, args.max_shanten)]
        print(f"向听过滤：仅摸牌后弃牌限制为 <= {args.max_shanten} 向听；"
              f"副露/杠/判胡全保留（{before} → {len(recs)} 个决策点）")
    print(f"命中 {games_hit} 局，{len(recs)} 个决策点\n")
    if not recs:
        return 0

    # 重建四家盘面已随 rec 带出；这里逐手调 v3 并统计
    n_same = n_diff = n_bad = 0
    per_game = {}
    by_kind = {"draw": [0, 0], "gang": [0, 0], "claim": [0, 0], "pass": [0, 0], "hu": [0, 0]}
    for rec in recs:
        pub = [0] * 34
        for o in rec["others"]:
            for md in o["melds"]:
                for t in (md.get("tiles") or []):
                    pub[IDX[t]] += 1
            for t in o["pond"]:
                pub[IDX[t]] += 1
        if rec.get("bad"):
            n_bad += 1
        v3_act, v3_pick = v3_decide(rec, policy)
        if rec["kind"] == "hu":
            same = (_fmt_act(v3_act, rec) == _fmt_act(_actual_act(rec), rec)
                    and (v3_act == "胡" or v3_pick == rec["actual_discard"]))
        elif rec["kind"] == "pass":
            same = v3_act is None                    # 两边都不副露 = 一致
        else:
            bl, al = _fmt_act(v3_act, rec), _fmt_act(_actual_act(rec), rec)
            same = bl == al and v3_pick == rec["actual_discard"]
        g = per_game.setdefault(rec["game"], {"room": rec.get("room", "?"), "rounds": set(),
                                              "n": 0, "diff": 0, "by": {}})
        g["rounds"].add(rec["round"])
        g["n"] += 1
        g["diff"] += (not same)
        g["by"][rec["kind"]] = g["by"].get(rec["kind"], 0) + 1
        by_kind[_base_kind(v3_act, rec)][0 if same else 1] += 1
        n_same += same
        n_diff += (not same)
        if args.all or not same:
            report(rec, v3_act, v3_pick, pub, args.hands, same, base=args.policy)

    for g in per_game.values():
        g["rounds"] = len(g["rounds"])           # set → 计数（必须赶在汇总打印之前）
    print(f"\n{'='*72}")
    print("按局汇总（房 · game_id · 小局数 · 决策手数 · 分歧）")
    print(f"  {'房号':<16s}{'game_id':<26s}{'小局':>4s}{'手数':>6s}{'分歧':>6s}")
    for gid in sorted(per_game):
        g = per_game[gid]
        print(f"  {g['room']:<16s}{gid:<26s}{g['rounds']:>4d}{g['n']:>6d}{g['diff']:>6d}")
    print(f"\n  —— 命中 {len(per_game)} 局 / {sum(g['rounds'] for g in per_game.values())} 小局 / "
          f"{len({g['room'] for g in per_game.values()})} 个房间")
    print(f"\n{'='*72}")
    print(f"【基准 {args.policy}】合计 {len(recs)} 手：一致 {n_same} / 分歧 {n_diff}")
    for k, lbl in (("draw", "摸牌后弃牌"), ("gang", "自家杠"), ("claim", "副露后·实际要了"),
                   ("pass", "副露后·实际没要"), ("hu", "判胡/弃胡")):
        s, d = by_kind[k]
        print(f"  {lbl}：{s + d} 手，一致 {s} / 分歧 {d}")
    if n_bad:
        print(f"⚠️ 有 {n_bad} 手**张数自检不过** —— 回放可能漂移，结论先别信，"
              f"先查 `replay_round` 的三条口径注释。")
    print(f"（缓存 {CACHE_DIR}；重跑不再打网）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
