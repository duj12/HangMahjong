#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""smart_bot.py — 杭州麻将 AI（有策略版）

基于最小 Bot 协议骨架（v7 多阶段循环）加入牌技：
  - 本地胡牌判定：白板=财神百搭，普通胡 4面子+将 / 七对子 / 爆头
  - 出牌策略：手牌效用评分（面子/对子/搭子），不拆已成面子，孤张字牌先扔
  - 碰/吃决策：不吃碰破坏七对与爆头听；吃限制 2 摊
  - 暗杠决策：动作链每杠 ×2，可追杠开/杠爆
  - 爆头财飘博弈：爆头态摸白弃胡打白 → 链 ×2（自摸制无被抢风险，仅赌流局）
  - 有财必拷响（YouCaiBiKao）尊重：手有财神只许爆头/杠开胡
  - 可选 --fan-calc：调用平台番型计算 API 校验胡牌/番数（免认证，10/s/IP）

用法：
  python smart_bot.py <参赛令牌> [锦标赛id] [--fan-calc]
  python smart_bot.py --demo        # 演示 fan-calc API 调用
"""
import json
import os
import ssl
import sys
import threading
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

# 强制 stdout/stderr 为 UTF-8（Windows 控制台默认 cp936，中文 print 会乱码）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
if os.environ.get("PYTHONIOENCODING") != "utf-8":
    os.environ["PYTHONIOENCODING"] = "utf-8"


class _Tee:
    """同写 stdout(控制台) 与 UTF-8 日志文件。每次启动覆盖写，多线程加锁防交错。"""

    def __init__(self, stream, path):
        self._s = stream
        self._f = open(path, "w", encoding="utf-8")
        self._lock = threading.Lock()

    def write(self, data):
        with self._lock:
            self._s.write(data)
            self._f.write(data)

    def flush(self):
        with self._lock:
            self._s.flush()
            self._f.flush()


def _init_logfile():
    name = os.environ.get("BOT_NAME", "").strip()
    path = (name if name else "smart_bot") + ".log"
    try:
        sys.stdout = _Tee(sys.stdout, path)
        sys.stderr = _Tee(sys.stderr, path)
        print("=== 日志文件: %s (UTF-8) ===" % path)
    except Exception as e:
        print("日志文件初始化失败:", e)


_init_logfile()

SERVER = "https://10.240.169.190:18080"
GOD = "白"
SUITS = ("w", "b", "t")
HONORS = ("东", "南", "西", "北", "中", "发")
ALL_TILES = [f"{n}{s}" for s in SUITS for n in range(1, 10)] + list(HONORS) + [GOD]

CFG = {}            # 锦标赛 config（启动时拉取，不可写死）
USE_FC = False      # --fan-calc 开关
PIAO_MIN_TURNS = 5  # 财飘最小剩余巡数阈值：牌墙 < 5 巡不飘，直接胡落袋


class ApiError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body


class _RateLimiter:
    """全局令牌桶：所有线程共享，限制每秒请求数（对齐服务端 per-user 16/s 限速墙）。"""

    def __init__(self, rate):
        self._rate = rate
        self._interval = 1.0 / rate
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self):
        with self._lock:
            now = time.monotonic()
            if now < self._next:
                time.sleep(self._next - now)
            self._next = max(now, self._next) + self._interval


# 服务端 16/s（per-user 聚合，跨全部对局共享一桶）——留 20% 余量防抖动
RL = _RateLimiter(rate=16 * 0.8)


def api(method, path, body=None, _retries=4):
    """带 Bearer 认证 JSON 请求；429/5xx（网关/服务端瞬时错误）退避重试。"""
    req = urllib.request.Request(
        SERVER.rstrip("/") + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + TOKEN)
    ctx = ssl._create_unverified_context()
    RL.wait()
    try:
        with urllib.request.urlopen(req, timeout=35, context=ctx) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code in (429, 502, 503, 504) and _retries > 0:
            time.sleep(2)
            return api(method, path, body, _retries - 1)
        raise ApiError(e.code, e.read().decode(errors="replace"))


# ---------------- 胡牌判定（财神百搭） ----------------

def _suit(t):
    return t[1:] if len(t) > 1 else ""


def _rank(t):
    return int(t[0]) if len(t) > 1 else 0


@lru_cache(maxsize=None)
def _melds(ts, gods):
    """把 ts+gods 全部分成三张一组的面子。ts 为已排序元组（不含白）。"""
    if not ts:
        return gods % 3 == 0
    t = ts[0]
    cnt = ts.count(t)
    # 刻子：尽量用真牌，缺口财神补
    r = min(cnt, 3)
    if r >= 1 and gods >= 3 - r:
        if _melds(ts[r:], gods - (3 - r)):
            return True
    # 顺子（仅序数牌）：必须消耗一张 t，其余位置真牌或财神
    if _suit(t):
        n = _rank(t)
        if n <= 7:
            seq = [t, f"{n+1}{_suit(t)}", f"{n+2}{_suit(t)}"]
            for mask in (1, 3, 5, 7):  # bit0 恒为真牌 t
                real = [seq[i] for i in range(3) if mask & (1 << i)]
                g = 3 - len(real)
                if g > gods:
                    continue
                lst = list(ts)
                ok = True
                for x in real:
                    if x in lst:
                        lst.remove(x)
                    else:
                        ok = False
                        break
                if ok and _melds(tuple(lst), gods - g):
                    return True
    return False


def can_hu(hand, exposed=0):
    """hand: 手牌（不含副露），exposed: 副露面子数。白=财神百搭。"""
    gods = hand.count(GOD)
    others = sorted(t for t in hand if t != GOD)
    total = len(others) + gods + 3 * exposed
    if total % 3 != 2:
        return False
    # 七对子（无副露）
    if exposed == 0 and total == 14:
        c = Counter(others)
        odd = sum(1 for v in c.values() if v % 2)
        if odd <= gods and (gods - odd) % 2 == 0:
            return True
    # 普通胡：先拆将
    for t in set(others):
        if others.count(t) >= 2:
            lst = list(others)
            lst.remove(t)
            lst.remove(t)
            if _melds(tuple(lst), gods):
                return True
    if gods >= 1:
        for t in set(others):
            lst = list(others)
            lst.remove(t)
            if _melds(tuple(lst), gods - 1):
                return True
    if gods >= 2:
        if _melds(tuple(others), gods - 2):
            return True
    return False


def is_baotou(hand14, exposed=0):
    """爆头判定（免遍历，基于 14 张完整手牌含摸牌）：
    手中财神 ≥1 且非恰好 4 张，去掉一张财神后剩 13 张仍听牌（向听数 0）→ 爆头。
    """
    if hand14.count(GOD) < 1 or hand14.count(GOD) == 4:
        return False
    lst = list(hand14)
    lst.remove(GOD)
    return shanten(lst, exposed) == 0


# ---------------- 手牌评估与出牌 ----------------

# ---------- 向听数（shanten）与有效牌 ----------

@lru_cache(maxsize=None)
def _sh_blocks(ts, gods, m, t, p, need):
    """向听数 DFS：ts=非财神牌排序元组，gods=财神(百搭)数，
    m=已组面子数，t=已组搭子数（含对子），p=是否已有将，need=所需面子总数(4-副露)。
    返回最小向听数（普通形 4面子+1将）。"""
    if not ts:
        # 剩余全是财神：贪心组面子/搭子/将，取最优
        # 标准向听公式：shanten = 2*need - 2*M - max(T, P)
        best_sc = -1
        for mm in range(gods // 3 + 1):
            rem = gods - 3 * mm
            pp = 1 if p else 0
            rem2 = rem
            if not pp and rem2 >= 2:
                pp = 1                      # 一对财神作将
                rem2 -= 2
            k = rem2 // 2                   # 剩余财神两两成搭子
            m_f = min(m + mm, need)
            t_f = min(t + k, max(0, need - m_f))
            best_sc = max(best_sc, 2 * m_f + max(t_f, pp))
        return 2 * need - best_sc
    t0 = ts[0]
    cnt = ts.count(t0)
    best = 99
    # 1) 孤张弃掉（float）
    best = min(best, _sh_blocks(ts[1:], gods, m, t, p, need))
    # 2) 对子：作搭子 或 作将（二选一，避免双重计数）
    if cnt >= 2:
        best = min(best, _sh_blocks(ts[2:], gods, m, t + 1, p, need))   # 作搭子
        if not p:
            best = min(best, _sh_blocks(ts[2:], gods, m, t, 1, need))   # 作将
    elif gods >= 1:
        best = min(best, _sh_blocks(ts[1:], gods - 1, m, t + 1, p, need))  # 财神补对作搭子
        if not p:
            best = min(best, _sh_blocks(ts[1:], gods - 1, m, t, 1, need))  # 财神补对作将
    # 3) 刻子（面子）
    if cnt >= 3:
        best = min(best, _sh_blocks(ts[3:], gods, m + 1, t, p, need))
    elif gods >= 3 - cnt:
        best = min(best, _sh_blocks(ts[cnt:], gods - (3 - cnt), m + 1, t, p, need))
    # 4) 顺子（面子）与搭子（t0 为最小牌，只能做顺子首张）
    if _suit(t0):
        n = _rank(t0)
        if n <= 7:
            for mask in (1, 3, 5, 7):       # bit0 恒真牌，其余真牌或财神
                real = [f"{n + d}{_suit(t0)}" for d in range(3) if mask & (1 << d)]
                g = 3 - len(real)
                if g > gods:
                    continue
                lst = list(ts)
                ok = True
                for x in real:
                    if x in lst:
                        lst.remove(x)
                    else:
                        ok = False
                        break
                if ok:
                    best = min(best, _sh_blocks(tuple(lst), gods - g, m + 1, t, p, need))
        partners = []
        if n <= 8:
            partners.append(f"{n + 1}{_suit(t0)}")
        if n <= 7:
            partners.append(f"{n + 2}{_suit(t0)}")
        for pt in partners:
            if pt in ts:
                lst = list(ts)
                lst.remove(pt)
                lst.remove(t0)
                best = min(best, _sh_blocks(tuple(lst), gods, m, t + 1, p, need))
            elif gods >= 1:
                best = min(best, _sh_blocks(ts[1:], gods - 1, m, t + 1, p, need))
    return best


def _shanten_seven(hand13):
    """七对向听数：6 - 有效对子数（财神可与单张成对/两两成对）。"""
    W = hand13.count(GOD)
    o = Counter(t for t in hand13 if t != GOD)
    P = sum(v // 2 for v in o.values())
    S = sum(v % 2 for v in o.values())
    k = min(W, S)
    P_eff = P + k + (W - k) // 2
    return 6 - P_eff


@lru_cache(maxsize=None)
def shanten_cached(hand_key, exposed):
    """向听数（普通形与七对取最小）。hand_key=排序后手牌元组（13/14张）。"""
    gods = hand_key.count(GOD)
    others = tuple(sorted(t for t in hand_key if t != GOD))
    need = 4 - exposed
    normal = _sh_blocks(others, gods, 0, 0, 0, need)
    if exposed == 0:
        return min(normal, _shanten_seven(hand_key))
    return normal


def shanten(hand13, exposed=0):
    return shanten_cached(tuple(sorted(hand13)), exposed)


@lru_cache(maxsize=8192)
def _effective_cached(hand_key, exposed):
    """有效进张数：能使向听数下降的剩余牌张总数（忽略河面，4-手牌数近似）。"""
    base = shanten(hand_key, exposed)
    cnt = Counter(hand_key)
    total = 0
    for t in ALL_TILES:
        avail = 4 - cnt.get(t, 0)
        if avail <= 0:
            continue
        if shanten(hand_key + (t,), exposed) < base:
            total += avail
    return total


def effective_tiles(hand13, exposed):
    """有效进张数：能使向听数下降的剩余牌张总数（忽略河面，4-手牌数近似）。"""
    return _effective_cached(tuple(sorted(hand13)), exposed)


def _tile_prio(t):
    """弃牌优先级：孤张字牌 > 边张 > 中张 > 财神（数值小优先扔）。"""
    if t == GOD:
        return 9
    if not _suit(t):
        return 0
    n = _rank(t)
    if n in (1, 9):
        return 1
    if n in (2, 8):
        return 2
    return 3


def choose_discard(hand14, exposed, catch_play, drawn):
    """按向听数切牌：优先向听数最小，同向听取有效牌最多；听牌态不拆将/面子。"""
    if catch_play and drawn:
        return drawn                      # 抓打圈只能打刚摸的牌
    base = shanten(hand14, exposed)       # 14张当前向听数
    best, bs, be = None, 99, -1
    for t in set(hand14):
        lst = list(hand14)
        lst.remove(t)
        s = shanten(lst, exposed)         # 打出后的向听数
        e = effective_tiles(lst, exposed)
        # 同分 tiebreak：向听数→有效牌→牌优先级
        if (s < bs or
                (s == bs and e > be) or
                (s == bs and e == be and (best is None or _tile_prio(t) < _tile_prio(best)))):
            bs, be, best = s, e, t
    # 向听数-1 = 胡牌：不应发生（切牌前已判胡）
    return best


def seven_pairs_mode(hand13, exposed):
    """七对取向：无副露且 ≥5 对；或有财神（可补对）时 ≥4 对。"""
    if exposed:
        return False
    gods = hand13.count(GOD)
    o = Counter(t for t in hand13 if t != GOD)
    pairs = sum(v // 2 for v in o.values())
    return pairs >= 5 or (gods >= 1 and pairs >= 4)


def _is_seq(m):
    return len(m) == 3 and len(set(m)) == 3 and len({_suit(t) for t in m}) == 1 and \
        sorted(_rank(t) for t in m) == [_rank(m[0]), _rank(m[0]) + 1, _rank(m[0]) + 2]


def chi_combos(hand, offered):
    res = []
    h = sorted(set(hand))
    for i in range(len(h)):
        for j in range(i + 1, len(h)):
            a, b = h[i], h[j]
            if not (_suit(a) == _suit(b) == _suit(offered)):
                continue
            r = sorted((_rank(a), _rank(b), _rank(offered)))
            if r[2] - r[1] == 1 and r[1] - r[0] == 1:
                res.append([a, b])
    return res


# ---------------- 场况评估（只依牌墙剩余） ----------------

def wall_turns_left(snap):
    """剩余可摸巡数估计：牌墙张数 ÷ 4 家每巡 1 张（不含杠补，近似够用）。"""
    w = snap.get("wall_remaining")
    if w is None:
        return None
    return w / 4.0


def baotou_risk(snap, drawn_is_god):
    """财飘 EV：只按牌墙剩余可摸张数判断——剩得多就弃胡打白博链 x2，剩少就落袋。

    返回 True=直接胡更稳，False=值得飘。
    """
    if not drawn_is_god:
        return True                      # 只有摸白才考虑飘
    turns = wall_turns_left(snap)
    if turns is not None and turns < PIAO_MIN_TURNS:
        return True                      # 快摸完：飘了大概率流局，白扔爆头
    return False                         # 牌墙还多：飘博 x2


# ---------------- 动作决策 ----------------

def fc_request(hand, draw, count, piao, base):
    body = {"hand": list(hand), "draw": draw,
            "chain": {"count": count, "piao": piao}, "base": base}
    req = urllib.request.Request(
        SERVER.rstrip("/") + "/portal/api/tools/fan-calc",
        data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10,
                                    context=ssl._create_unverified_context()) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def fc_verify(hand13, draw, count, piao, base, tag=""):
    """调平台番型 API 校验（免认证）；失败回退本地判定。"""
    r = fc_request(hand13, draw, count, piao, base)
    if r is None:
        print("[fan-calc] 不可达，回退本地判定", tag)
        return None
    print("[fan-calc]%s hu=%s 番x%s %s" % (
        tag, r.get("hu"), r.get("fan"), r.get("detail")))
    return r


def decide_draw(snap, hand, drawn, exposed, god, hu_rejected=False):
    """摸牌阶段（turn==seat）：胡 / 财飘 / 暗杠 / 出牌。

    场况考量（只依牌墙剩余）：
      - 能胡即胡为主（自摸制，弃胡的唯一收益是财飘博链）。
      - 爆头摸白：牌墙剩余 ≥ PIAO_MIN_TURNS 巡 → 弃胡打白飘（博链 x2）；
        牌墙将尽 → 直接胡落袋（飘大概率流局，白扔爆头）。
      - hu_rejected=True：该手牌局面提交 hu 已被服务端 409 拒绝，
        强制跳过胡/财飘，直接杠或出牌（防 hu→409→重建→又 hu 死循环）。
    """
    chain = god.get("chain_count", 0)
    baotou = god.get("baotou")
    if baotou is None:
        baotou = is_baotou(hand, len(exposed))
    # 防护：drawn 缺失（碰/杠后摸牌前 / 快照口径问题）时禁胡——此时提交 hu 必 409
    if not hu_rejected and drawn and can_hu(hand, len(exposed)):
        ok = True
        if CFG.get("YouCaiBiKao") and GOD in hand and not baotou:
            ok = False                    # 有财必拷响：平胡不成立
        if ok and USE_FC:
            f = fc_verify([t for t in hand if t != drawn], drawn, chain, 0,
                          CFG.get("BaseScore", 1), tag=" 判胡")
            if f is not None and not f.get("hu"):
                ok = False
            elif f is not None and f.get("baotou"):
                baotou = True
        if ok:
            if drawn == GOD and baotou and chain < 3 and not baotou_risk(snap, True):
                print("财飘！弃胡打白（链 x2）——早局无压力博一把")
                return {"action": "discard", "tile": GOD}
            print("自摸胡")
            return {"action": "hu", "tile": drawn}
    if not seven_pairs_mode([t for t in hand if t != drawn], len(exposed)):
        for t in set(hand):
            if t != GOD and hand.count(t) == 4:
                print("暗杠:", t)
                return {"action": "gang", "tile": t}
    tile = choose_discard(hand, len(exposed), god.get("catch_play"), drawn)
    print("出牌:", tile)
    return {"action": "discard", "tile": tile}


def _respond_after_shanten(hand_after, exposed_after):
    """碰/吃后还需弃 1 张：取 min over 弃牌的向听数（真实后续状态）。"""
    best = 99
    for d in set(hand_after):
        lst = list(hand_after)
        lst.remove(d)
        s = shanten(lst, exposed_after)
        if s < best:
            best = s
    return best


def decide_respond(phase, hand, offered, exposed, god):
    """碰/吃窗口决策——按向听数评估：只接受降向听的碰/吃，否则 pass。

    七对/爆头听态保护；吃限 2 摊；碰/吃多组合取向听数最优。
    """
    if not offered:
        return {"action": "pass", "tile": ""}
    if seven_pairs_mode(hand, len(exposed)) or god.get("baotou"):
        return {"action": "pass", "tile": ""}   # 不破坏七对/爆头听
    base = shanten(hand, len(exposed))          # 当前 13 张向听数
    if phase == "response_peng":
        if hand.count(offered) >= 2:
            # 碰后：手牌 -2 张（对子），再弃 1 张 → 取 min 向听
            lst = list(hand)
            lst.remove(offered)
            lst.remove(offered)
            after = _respond_after_shanten(lst, len(exposed) + 1)
            if after < base:
                print("碰:", offered, "向听 %d→%d" % (base, after))
                return {"action": "peng", "tile": offered}
            print("碰被拒(不降向听):", offered, "向听 %d→%d" % (base, after))
    else:  # response_chi
        if sum(1 for m in exposed if _is_seq(m)) >= 2:
            return {"action": "pass", "tile": ""}   # 吃限 2 摊
        combos = chi_combos(hand, offered)
        best_after, best_cb = 99, None
        for cb in combos:
            lst = list(hand)
            for t in cb:
                lst.remove(t)
            after = _respond_after_shanten(lst, len(exposed) + 1)
            if after < best_after:
                best_after, best_cb = after, cb
        if best_cb is not None and best_after < base:
            print("吃:", offered, "用", best_cb, "向听 %d→%d" % (base, best_after))
            return {"action": "chi", "tile": offered, "tiles": best_cb}
        if best_cb is not None:
            print("吃被拒(不降向听):", offered, "向听 %d→%d" % (base, best_after))
    return {"action": "pass", "tile": ""}


def submit(gid, act):
    try:
        api("POST", "/api/games/%s/action" % gid, act)
        return True
    except ApiError as e:
        if e.status != 409:
            raise
        print("  409 动作失效（竞态），重建快照重试")
        return False


# ---------------- 单场循环 ----------------

def log_event(ev, tag=""):
    """记录一个收到的事件：seq/type/seat/tile/附加字段。"""
    seq = ev.get("seq")
    typ = ev.get("type") or ev.get("kind") or "?"
    seat = ev.get("seat")
    tile = ev.get("tile") or ""
    extra = {k: v for k, v in ev.items()
             if k not in ("seq", "type", "kind", "seat", "tile")}
    line = "%s [EV] seq=%s type=%s seat=%s tile=%s" % (tag, seq, typ, seat, tile)
    if extra:
        line += " " + json.dumps(extra, ensure_ascii=False)
    print(line)


def play(gid):
    """单桌主循环（每桌一个线程）。所有状态线程局部，互不干扰。"""
    seq = 0
    last_discard = None
    exposed = []                    # 本桌副露面子
    cur_round = None
    resolved = None                 # 本局已响应的窗口身份 (phase, seats, tile)
    rejected_hand = None            # hu 被 409 拒的手牌签名 (rno, hand, drawn)，防死循环
    tag = "[%s]" % gid[-8:]
    while True:
        try:
            res = api("GET", "/api/games/%s/state?seq=%d" % (gid, seq))
            if res.get("finished"):
                print("%s 本场结束，积分:" % tag, (res.get("snapshot") or {}).get("scores"))
                return
            if res.get("pending"):
                print("%s [POLL] pending(无新事件)" % tag)
                continue
            snap = res.get("snapshot")
            events = res.get("events") or []
            if snap is None:
                for ev in events:
                    seq = max(seq, ev.get("seq", seq))
                snap = api("GET", "/api/games/%s/state?seq=0" % gid).get("snapshot")
                print("%s [POLL] 增量 %d 事件 → 重建快照" % (tag, len(events)))
            else:
                seq = res.get("seq", seq)
                print("%s [POLL] 全量快照(round=%s phase=%s) 事件 %d 条"
                      % (tag, snap.get("round_no"), snap.get("phase"), len(events)))
            if snap is None:
                print("%s 快照仍为空，跳过本轮回合" % tag)
                continue
            for ev in events:
                etype = ev.get("type") or ev.get("kind")
                eseat = ev.get("seat")
                if etype in ("tile_discarded",) or ev.get("kind") == "discard":
                    last_discard = ev.get("tile")
                if etype in ("chi", "peng", "gang") and eseat == snap.get("seat"):
                    pass  # 副露以我方动作结果为准（exposed 在提交时维护见下）
                log_event(ev, tag)
            rno = snap.get("round_no")
            if rno != cur_round:
                cur_round, exposed, last_discard, resolved = rno, [], None, None
                rejected_hand = None
            seat = snap.get("seat", -1)
            if seat < 0:
                continue
            phase, turn = snap.get("phase"), snap.get("turn")
            god = snap.get("god") or {}
            act = None
            if phase == "draw" and turn == seat:
                hand = list(snap.get("my_hand") or [])
                drawn = snap.get("drawn_tile")
                if drawn and drawn not in hand:
                    hand = hand + [drawn]     # 快照口径兼容
                hand_key = (tuple(sorted(hand)), drawn)
                hu_rej = rejected_hand == (cur_round, hand_key)
                act = decide_draw(snap, hand, drawn, exposed, god, hu_rejected=hu_rej)
                print("%s  摸 %s 手 %s → 决策: %s"
                      % (tag, drawn, "".join(sorted(hand)), act))
            elif phase in ("response_peng", "response_chi"):
                if seat in (snap.get("responding_seats") or []):
                    offered = snap.get("tile") or last_discard
                    if not offered:
                        print("%s  [RESP] %s 窗口无出牌信息，等下次快照" % (tag, phase))
                        continue            # 无出牌信息，等下次快照/事件补充
                    win_id = (phase, tuple(sorted(snap.get("responding_seats") or [])), offered)
                    if win_id == resolved:  # 已响应过该窗口：跳过，防重复 409
                        print("%s  [RESP] %s 窗口已响应过(牌=%s)，跳过" % (tag, phase, offered))
                        continue
                    hand = list(snap.get("my_hand") or [])
                    act = decide_respond(phase, hand, offered, exposed, god)
                    print("%s  [RESP] %s 窗口 牌=%s 手 %s → 决策: %s"
                          % (tag, phase, offered, "".join(sorted(hand)), act))
                    if act and act["action"] == "pass":
                        resolved = win_id   # 先标记，提交成功与否都算已响应（409 也无需再试）
            if act:
                print("%s 提交: %s" % (tag, act))
                if submit(gid, act):
                    if act["action"] == "peng":
                        exposed.append((act["tile"],) * 3)
                    elif act["action"] == "chi":
                        tiles = act.get("tiles") or []
                        if tiles:
                            exposed.append(tuple(sorted(tiles + [act["tile"]])))
                    elif act["action"] == "gang":
                        exposed.append((act["tile"],) * 3)
                    if act["action"] == "hu":
                        rejected_hand = None   # 胡成功，清除
                    # 动作成功：不重建快照，继续增量轮询（seq 保持），降低请求频率
                    # 服务端返回的 seq 已在上面赋给 seq 变量，此处无需额外操作
                else:
                    # 提交失败（409）：hu 被拒 → 记录该局面，下次强制弃胡防死循环
                    if act["action"] == "hu":
                        hand = list(snap.get("my_hand") or [])
                        drawn = snap.get("drawn_tile")
                        if drawn and drawn not in hand:
                            hand = hand + [drawn]
                        rejected_hand = (cur_round, (tuple(sorted(hand)), drawn))
                        print("%s hu 被 409 拒绝，本局面不再尝试胡牌" % tag)
                    # 409 动作失效：重建快照恢复一致状态
                    seq = 0
                    continue
        except ApiError as e:
            # 单桌瞬时错误：退避后重试，不拖垮其他桌线程
            print("%s [ERR] ApiError %s %s，3s 后重试" % (tag, e.status, e.body))
            time.sleep(3)
        except Exception as e:
            print("%s [ERR] 异常 %s，3s 后重试" % (tag, repr(e)))
            time.sleep(3)


# ---------------- 进场与多阶段主循环（沿用最小 Bot） ----------------

def fetch_config(scoped, tid):
    try:
        if scoped:
            return api("GET", "/api/tournaments/me/rules").get("config") or {}
    except ApiError:
        pass
    try:
        return (api("GET", "/api/tournaments/%s" % tid).get("config") or {})
    except ApiError:
        return {}


def my_active(t):
    act = [g["game_id"] for g in api("GET", "/api/me")["active_games"]]
    if SCOPED:
        return act
    mine = set(t.get("my_games") or [])
    return [g for g in act if g in mine]


def main_loop(tid):
    """多阶段主循环 + 线程池：每桌一个 worker 并发打牌，解决 M 桌串行漏出牌。"""
    while True:
        t = api("GET", "/api/tournaments/%s" % tid)
        status, stname = t["status"], (t.get("stage") or {}).get("name", "")
        print("status:", status, stname)
        if status in ("finished", "closed", "void"):
            break
        if status == "registering":
            try:
                api("POST", "/api/tournaments/%s/register" % tid)
                api("POST", "/api/tournaments/%s/ready" % tid)
            except ApiError:
                pass
        elif status == "stage_open":
            if t.get("qualified"):
                try:
                    api("POST", "/api/tournaments/%s/ready" % tid)
                    print("已确认出席:", stname)
                except ApiError as e:
                    print("确认被拒:", e.body)
            else:
                print("未获得本阶段资格（已淘汰），退出")
                break
        elif status == "stage_done":
            pass
        else:  # running
            act = my_active(t)
            if not act:
                time.sleep(1)
                continue
            print("活跃场次 %d 桌 → 线程池并发" % len(act))
            with ThreadPoolExecutor(max_workers=min(len(act), 16)) as pool:
                list(pool.map(play, act))   # 每桌一个线程，全部打完才返回
            # 打完一轮复查：决赛加赛新场 / 同批余场可能刚出现
            continue
        time.sleep(1)
    print("锦标赛结束")


# ---------------- fan-calc 演示 ----------------

def demo_fan_calc():
    print("== fan-calc API 调用演示（免认证，10/s/IP）==")
    print("端点: POST %s/portal/api/tools/fan-calc" % SERVER)
    samples = [
        ("平胡（文档示例）", ["1w", "1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "东", "东"], "东", 0, 0, 1),
        ("爆头（6对+财神单吊，摸任意1张即胡）", ["1w", "1w", "2w", "2w", "3w", "3w", "4w", "4w", "5w", "5w", "6w", "6w", "白"], "1w", 0, 0, 1),
        ("七对听牌 + 摸白补对", ["1w", "1w", "2w", "2w", "3w", "3w", "4w", "4w", "5w", "5w", "6w", "6w", "东"], "白", 0, 0, 1),
        ("三豪华七对+三财飘+4白板+爆头（理论最大 ×512）", ["1w", "1w", "1w", "1w", "2b", "2b", "2b", "2b", "3t", "3t", "3t", "3t", "白"], "东", 3, 3, 1),
    ]
    for name, hand, draw, cnt, piao, base in samples:
        print("\n--- %s ---" % name)
        r = fc_request(hand, draw, cnt, piao, base)
        if r is None:
            print("请求失败（离线或服务不可达）")
            continue
        print("请求: hand=%s draw=%s chain={count:%d,piao:%d} base=%d" % (hand, draw, cnt, piao, base))
        print("响应: hu=%s baotou=%s fan=x%s detail=%s" % (r.get("hu"), r.get("baotou"), r.get("fan"), r.get("detail")))
        sc = r.get("scores") or {}
        if "dealer_hu" in sc:
            print("      庄家胡 +%s / 闲家胡 +%s" % (sc["dealer_hu"]["win"], sc["nondealer_hu"]["win"]))


# ---------------- main ----------------

if __name__ == "__main__":
    args = sys.argv[1:]
    if "--demo" in args:
        demo_fan_calc()
        sys.exit(0)
    USE_FC = "--fan-calc" in args
    if not args:
        raise SystemExit("用法: python smart_bot.py <参赛令牌> [锦标赛id] [--fan-calc]")
    TOKEN = args[0]

    me = api("GET", "/api/me")
    tid = me["tournament_id"] or (args[1] if len(args) > 1 and not args[1].startswith("--") else "")
    SCOPED = bool(me["tournament_id"])
    if not tid:
        raise SystemExit("令牌未绑定锦标赛：请用门户「报名」/「测试房间」令牌，或 python smart_bot.py <token> <锦标赛id>")
    print("锦标赛:", tid)

    try:
        api("POST", "/api/tournaments/%s/register" % tid)
        api("POST", "/api/tournaments/%s/ready" % tid)
    except ApiError as e:
        print("进场被拒:", e.body)

    CFG = fetch_config(SCOPED, tid)
    print("config:", CFG)
    main_loop(tid)
