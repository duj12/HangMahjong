"""单场主循环 v4：SSE 驱动摄入 + 分通道动作提交（官方 M=10 配额）。

要点：
- 每桌一条 /notify SSE 作为摄入信号，收到后短拉 seq 增量；长轮询只做低频兜底。
  SSE 不占 HTTP 配额，10 桌不会因为长轮询互相排队。
- Client 为动作 POST 保留独立并发槽；动作不受 state 请求排队影响。
- 本地维护自己的暗牌/副露/抓打圈；只在相关事件（自家摸牌/他人出牌可claim/
  自家副露后）决策，不再为决策拉全量快照；快照只在局界/落后时重同步。
- 吃/碰/明杠：本地判定可claim后——碰/明杠 首选 **SSE/notify 直读快照、response_peng 窗内即提交**
  （`_peek_claim_peng_gang`，不依赖会被 429 拖慢的事件摄入，防 1s 碰窗 miss），事件路径作兜底且按
  `(round_no, tile)` 去重；吃仍等 response_chi（`_window_check`）。判 claim 一律走共享 `decide_claim`
  （与 sim 同函数，不各自实现）。抓打圈内不claim。`HZ_SSE_CLAIM=0` 关 SSE 碰/杠窗路径。
- 本地记账：自己的 peng/chi 事件扣暗牌 + 记副露，随后须出牌；gang 事件后等
  补摸（tile_drawn）再决策。drift 隐患由每次快照重同步兜底。

事件语义（权威，均按事件驱动本地状态）：
  tile_drawn(我)      手牌 append；本座行动(胡/出牌)
  tile_discarded(我)  手牌 remove（含服务端超时代打）
  tile_discarded(他人) 可能开吃/碰/明杠窗口 → 本座可claim；白被打出→抓打圈
  chi/peng/gang(我)    副露记账 + 扣暗牌；peng/chi 后须出牌，gang 后等补摸
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import sys
import time
from collections import Counter

from hzbot.engine.hu import win_from_state
from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.net.http import ApiError
from hzbot.net.state import Board

log = logging.getLogger("hzbot.game")

_BAI_CODE = "白"
_ALL_CODES = ids2codes(range(34))   # 34 种牌的码表（visible 数组化用）
# 心跳全量对齐：仅“长时间无任何摄入”时才做一次（兜底客户端中途接入/漏批）。
# 0.8s 拍 × 该值 ≈ 空转多久对齐一次；热局几乎不会触发（一直在收事件）。
IDLE_RESYNC_MISSES = int(os.environ.get("HZ_IDLE_RESYNC_MISSES", "20"))


class GameOverSignal(Exception):
    pass


class _Turn:
    """本地行动上下文（对齐 Board 可行动相位）。"""

    def __init__(self, hand_codes: list[str], drawn_tile: str | None, catch_play: bool,
                 melds: list[dict] | None = None):
        self.my_hand = hand_codes
        self.drawn_tile = drawn_tile
        self.catch_play = catch_play
        self.melds = melds or []
        self.phase = "draw"

    def is_my_turn(self):
        return True

    def in_window(self):
        return False

    def can_act(self):
        return True

    @property
    def my_melds(self):
        return self.melds

    @property
    def responding_seats(self):
        return []


class GamePlayer:
    def __init__(self, client, gid: str, policy, cfg):
        self.client = client
        self.gid = gid
        self.policy = policy
        self.cfg = cfg
        self.cursor = 0
        self.seat = -1
        self.round_no = -1
        self.hand: list[str] = []        # 本地暗牌（码）
        self.melds: list[dict] = []      # 本地副露 {kind,tiles}
        self.last_drawn: str | None = None
        self.catch_discarder = -1        # 抓打圈发起者；-1=无
        self._claimed: set[tuple] = set()
        self._need_discard = False
        self._pending_draw = False
        self._needs_resync = False   # 碰/动作被 409 → 下一轮前快照重同步本地手牌
        self._pub: Counter = Counter()   # 已亮出的牌（各家打出+副露），用于“绝张”判断
        self.end_scores: list[int] | None = None
        # ---- smart4(mortal) net 自视角记录流（只增不改；拿不准就降级 smart3）----
        self._tr: list = []              # record 序列（见 hzbot.mortal.encode）
        self._tr_ok = False              # 本轮能否安全重构（局初干净同步且无中途重同步）
        self._dealer = -1                # 本局庄位（Board.dealer）
        self._initial13: list[str] = []  # 本座局初 13 张（13 张时才能重构；14 张的庄不重构）
        self._last_disc_actor = -1       # 最近一次 tile_discarded 的出牌者（副露 target 用）
        self._last_disc_tile = ""
        self._last_self_draw: str | None = None   # 本座最近一次摸的牌（摸切判定）
        self._await_self_discard = False  # 我方刚提交过弃牌？用于探测“服务端代打”
        self._wall_rem = 0                # 最近快照的墙余量（判胡 EV/追爆头用）
        self._baotou = False              # 最近快照是否爆头听（pending_baotou 近似）
        self._reset_kyoku = False         # round_ended 后需在下一快照重建本局 trace（一桌多局）
        self._pending_since = None        # 我方摸牌待行动时刻（探测代打/超时）
        self._plan_start = None           # 决策线程开始时刻
        self._plan_ms = 0.0               # 最近一次决策耗时(ms)
        self._last_act = None             # 最近一次成功提交的动作（代打现场用）
        self._want_chi = None             # 想吃但等 response_chi：{tile,key,deadline,passed_peng}
        self._window_busy = False         # 窗口快照判定 single-flight
        self._last_wc = 0.0               # 最近一次吃窗查快照时刻（SSE 高频帧节流）
        self._wake_seq = 0                # 最近 SSE notify seq（调试用）
        # SSE 窗直 claim（碰/明杠）：事件摄入常被 429 拖 >1s 而 miss 1s 碰窗 —— notify 时直接
        # 瞄快照、response_peng 窗内立刻提交（transport-only，决策仍走共享 decide_claim）。
        self._sse_claim = os.environ.get("HZ_SSE_CLAIM") == "1"   # 默认关：全量 seq0 peek 太烧 GET/令牌桶
        # SSE-notify 驱动摄入（默认开）：不挂 10 条长轮询（服务端掐的是并发在飞 >~8），
        # 改为“notify 唤醒 / 1.5s 兜底 → 短 GET 拉增量”，并发≈0、延迟≈一次短请求。
        # 10 桌都用 SSE 信号；没有通知时低频兜底，避免 10 条长轮询长期占满状态槽。
        self._sse_ingest = os.environ.get("HZ_SSE_INGEST", "1") != "0"
        self._wake_ing = asyncio.Event()  # notify 帧置位，唤醒主循环立刻短拉
        self._ingest_q: asyncio.Queue = asyncio.Queue()
        self._ingest_task: asyncio.Task | None = None
        self._ingest_busy = False
        self._poll_misses = 0
        self._claimed_tile = (-1, "")     # 本局已 claim 过的 (round_no, tile)——防事件迟到重复碰
        self._last_pcw = 0.0              # 最近一次 SSE 碰/杠窗查快照时刻（节流）

    # ---- 基础 ----
    def _jitter(self) -> float:
        """长轮询重挂的错峰：按桌 hash 定起始相位(每桌不同) + 每轮小幅抖动——把 10 桌的
        同拍突发摊平，避免撞 per-user 限频(429) 造成摄入空窗漏窗。"""
        base = (hash(self.gid) % 100) / 100.0 * 0.30   # 各桌固定相位 0~0.30s
        return base + random.uniform(0.0, 0.08)

    async def _poll(self, seq: int):
        return await self.client.get(f"/api/games/{self.gid}/state?seq={seq}", timeout=45.0)

    async def _poll_short(self, seq: int):
        """短超时拉增量（不挂长轮询）：无新事件→超时→返回 None（当作无事，稍后再拉）。

        这样 10 桌不再各挂一条长轮询（并发 10 > 服务端 ~8 上限 → 429）；改由 SSE notify 唤醒
        后立刻短拉，既避免并发超限，又保持“有事件即刻摄入”。
        """
        try:
            return await self.client.get(
                f"/api/games/{self.gid}/state?seq={seq}",
                timeout=0.75,
                deadline=time.monotonic() + 0.75,
            )
        except ApiError as e:
            if e.status in (0, 408, 429):     # 超时/排队过期/429 → 本轮无数据
                return None
            raise

    async def _full_snapshot(self) -> Board:
        res = await self.client.get(f"/api/games/{self.gid}/state?seq=0", timeout=20.0)
        self.cursor = res.get("seq", self.cursor)
        return Board(res.get("snapshot") or {})

    async def _peek_snapshot(self) -> Board:
        """只读快照：不推进轮询 cursor。辅助查窗等探针专用——推进 cursor 会把
        “自己摸牌”等新事件吞掉（事件 seq ≤ 快照 seq 后不再增量投递 → 代打）。"""
        res = await self.client.get(f"/api/games/{self.gid}/state?seq=0", timeout=20.0)
        return Board(res.get("snapshot") or {})

    async def _decide_snapshot_turn(self, b: Board) -> bool:
        """快照揭示“轮到我出牌/庄家开牌”却未走 tile_drawn 事件 → 补一次决策。

        吞牌场景：中途 seq=0 快照把 cursor 跳到最新后，自己的摸牌事件不会再增量投递，
        若不加此兜底就永远不发起出牌、3s 后服务端代打。守卫：仅 draw 相位、手≥13、
        且不在等我方弃牌回执(_await_self_discard)时触发，避免重复提交。
        """
        if not (self.seat >= 0 and b.phase == "draw" and b.turn == self.seat):
            return False
        if self._await_self_discard:
            return False
        hand = list(b.my_hand) if b.my_hand else list(self.hand)
        if len(hand) < 13:
            return False
        catch = bool((b.god or {}).get("catch_play"))
        log.info("[%s] %s 快照揭示轮到我(摸牌被吞) → 补决策 手=%d drawn=%s",
                 self.cfg.role, self.gid, len(self.hand), b.drawn_tile)
        await self._decide(_Turn(list(self.hand), b.drawn_tile or None, catch, self.melds))
        return True

    async def _ingest_worker(self):
        """顺序处理已收到的批次；网络主循环不再等待决策/动作完成。"""
        while True:
            res, received_at = await self._ingest_q.get()
            self._ingest_busy = True
            try:
                lag = time.monotonic() - received_at
                if lag > 1.0:
                    log.warning("[%s] %s 事件批次排队 %.0fms(>1s)",
                                self.cfg.role, self.gid, lag * 1000.0)
                try:
                    if self._needs_resync:
                        self._needs_resync = False
                        b = await self._full_snapshot()
                        self._sync(b)
                        await self._decide_snapshot_turn(b)
                    if res.get("snapshot"):
                        self.cursor = res.get("seq", self.cursor)
                        b = Board(res["snapshot"])
                        self._sync(b)
                        await self._decide_snapshot_turn(b)
                    else:
                        await self._apply_events(res.get("events") or [])
                        # 事件里若置了 _needs_resync（碰被拒 / round_ended），只在本批处理完
                        # 合并成一次全量重同步——避免与上方重同步二次拉快照、或跨局时清两遍 trace。
                        if self._needs_resync:
                            self._needs_resync = False
                            b = await self._full_snapshot()
                            self._sync(b)
                            await self._decide_snapshot_turn(b)
                except GameOverSignal:
                    raise
                except Exception:  # noqa: BLE001 单批异常不应杀死整桌任务
                    log.exception("[%s] %s 事件批次处理失败", self.cfg.role, self.gid)
            finally:
                self._ingest_busy = False
                self._ingest_q.task_done()

    # ---- 主循环（事件即回）----
    async def run(self):
        self.policy.on_game_start(self.gid, self.cfg)
        log.info("[%s] 进入比赛 %s", self.cfg.role, self.gid)
        board = await self._full_snapshot()
        self._sync(board)
        await self._decide_snapshot_turn(board)   # 初始：若已是我的回合（含庄家开牌）即决策
        notify_task = asyncio.create_task(self._notify_loop())
        self._ingest_task = asyncio.create_task(self._ingest_worker())
        closed_at = None   # 上批真实内容的处理起点（测“处理→决策→再武装”的摄入闭环时长）
        try:
            while True:
                if self._ingest_task.done():
                    self._ingest_task.result()
                if self._ingest_busy or not self._ingest_q.empty():
                    # 单桌只保留一个待处理批次；worker 落盘期间继续抓取只会堆积旧事件。
                    await asyncio.sleep(0.02)
                    continue
                if closed_at is not None:
                    closed_ms = (time.monotonic() - closed_at) * 1000.0
                    if closed_ms > 1200:
                        # 摄入闭环过长=长轮询重新武装偏晚，新事件会积压到窗口外（服务端代打高危）
                        log.warning("[%s] %s 摄入闭环 %.0fms(>1.2s)——长轮询重武装偏晚，新事件易积压超窗",
                                    self.cfg.role, self.gid, closed_ms)
                    closed_at = None
                # 摄入：SSE notify 驱动——等 notify 唤醒或 0.8s 兜底，再短拉 seq 增量。
                # 兜底不宜长：SSE 断开时摄入会退化成“每兜底周期一次”，若周期 >1s 会整段丢碰窗；
                # 0.8s 保证 SSE 死也最多丢一个窗，且 10 桌错峰后 ≈10/s 仍在安全线内。
                res = None
                if self._sse_ingest:
                    # 出牌兜底：本座已摸牌、但 ~0.9s 仍未提交出牌（事件摄入没跟上，
                    # 出去打只剩 ~2s 窗）→ 立刻拉全量快照按权威手牌补决策，别干等下一拍被代打。
                    # 用 _force_discard：即使 _await_self_discard 也别重复决策，只看“还没提交”。
                    if (not self._await_self_discard and not self._need_discard
                            and self._pending_since is not None
                            and time.monotonic() - self._pending_since > 0.9):
                        self._pending_since = None   # 只兜一次，避免每次循环都拉
                        try:
                            b = await self._full_snapshot()
                            self._sync(b)
                            if not await self._decide_snapshot_turn(b):
                                log.info("[%s] %s 出牌超时兜底：无待出牌，继续",
                                         self.cfg.role, self.gid)
                        except Exception:  # noqa: BLE001
                            log.exception("[%s] %s 出牌超时兜底失败", self.cfg.role, self.gid)
                        continue
                    try:
                        await asyncio.wait_for(self._wake_ing.wait(), timeout=0.8)
                    except asyncio.TimeoutError:
                        pass
                    self._wake_ing.clear()
                    res = await self._poll_short(self.cursor)
                    if res is None:
                        # 无事件（正常：没人动）。**不再**“连续 2 次就全量重同步”——那会把 10 桌的
                        # 全量 GET 打成常态、占满 state 槽、反而拖慢摄入 → 摸牌被吞 → 出牌代打。
                        # 只在“长时间无摄入”时做一次低频心跳对齐（兜底客户端中途接入/漏批）。
                        self._poll_misses += 1
                        if self._poll_misses >= IDLE_RESYNC_MISSES:
                            self._poll_misses = 0
                            log.info("[%s] %s 长时间无摄入(%d 拍) → 心跳全量对齐",
                                     self.cfg.role, self.gid, IDLE_RESYNC_MISSES)
                            self._needs_resync = True
                            await self._ingest_q.put(({"events": []}, time.monotonic()))
                        continue
                    self._poll_misses = 0
                else:
                    await asyncio.sleep(self._jitter())   # 旧长轮询路径：错峰防同拍突发
                    try:
                        res = await self._poll(self.cursor)
                    except ApiError as e:
                        if e.status == 429:
                            log.warning("[%s] %s 轮询 429 退避耗尽，%.1fs 后重试",
                                        self.cfg.role, self.gid, 1.5)
                            await asyncio.sleep(1.5)
                            continue
                        raise
                snap = res.get("snapshot") or {}
                if res.get("finished") or snap.get("phase") == "finished":
                    await self._ingest_q.join()
                    if self._ingest_task.done():
                        self._ingest_task.result()
                    self.end_scores = snap.get("scores")
                    net = self.end_scores[self.seat] if (self.end_scores
                                                         and 0 <= self.seat < len(self.end_scores)) else None
                    log.info("[%s] %s 终局 seat=%d 我净=%s 积分=%s",
                             self.cfg.role, self.gid, self.seat, net, self.end_scores)
                    self.policy.on_game_end(self.gid, {"scores": self.end_scores,
                                                       "net": net})
                    notify_task.cancel()
                    return
                if res.get("pending"):
                    # 空等(≤30s 无新事件)回来：随机退避再武装——多桌的“~30s 空等到期”若同秒回满
                    # 长轮询会戳穿每用户限频桶触发连锁 429 → 摄入被拖超窗；错峰即消。
                    await asyncio.sleep(random.uniform(0.15, 0.9))
                    continue
                closed_at = time.monotonic()
                await self._ingest_q.put((res, time.monotonic()))
        except GameOverSignal:
            notify_task.cancel()
            self.policy.on_game_end(self.gid, {"scores": self.end_scores})
            return
        finally:
            if self._ingest_task is not None and not self._ingest_task.done():
                self._ingest_task.cancel()

    # ---- 快照同步（唯一真相）----
    def _local_hand_sig(self) -> tuple:
        return tuple(sorted(str(x) for x in self.hand)), len(self.melds)

    def _audit_hand(self, wanted: int, ctx: str):
        """手牌张数不变量审计：`len(hand)` 必须 ∈ {13-3M, 14-3M}（未摸/已摸两态）。

        本地记账一旦错一张，牌效全废且**静默**——这里把每次偏离都打出来（含最近事件、public 计数），
        让"错误的流向"可见，而不是被 _sync 静默覆盖掉。只告警，不改行为。
        """
        m = len(self.melds)
        lo, hi = 13 - 3 * m, 14 - 3 * m
        if len(self.hand) in (lo, hi):
            return
        log.warning("[%s] %s 【记账审计·%s】手牌张数异常：实际 %d，期望 %d 或 %d "
                    "(副露 %d 摊: %s) 手=%s",
                    self.cfg.role, self.gid, ctx, len(self.hand), lo, hi, m,
                    ";".join(f"{x.get('kind')}:{''.join(x.get('tiles') or [])}" for x in self.melds) or "-",
                    "".join(ids2codes(sorted(parse(self.hand)))))

    def _sync(self, board: Board) -> bool:
        if board.seat >= 0:
            self.seat = board.seat
        new_round = board.round_no != self.round_no
        begin = new_round or self._reset_kyoku   # 真服一桌多局：round_ended 后下一局也要重建 trace
        self._reset_kyoku = False
        self.round_no = board.round_no
        before_sig = self._local_hand_sig()
        self.melds = board.my_melds or []
        self.hand = list(board.my_hand)
        # 漂移留痕：权威手牌与本地记账不一致 → 先记差异明细，再对齐（不静默吞掉证据）。
        after_sig = self._local_hand_sig()
        if before_sig[0] and not begin and before_sig != after_sig:
            lose = [t for t in before_sig[0] if t not in after_sig[0]]
            gain = [t for t in after_sig[0] if t not in before_sig[0]]
            log.warning("[%s] %s 【记账审计·快照对齐】本地记账与权威不一致 → 按权威收敛："
                        "本地少 %s / 多 %s（本地m=%d→权威m=%d）phase=%s turn=%s",
                        self.cfg.role, self.gid,
                        "".join(ids2codes(sorted(parse(lose)))) or "-",
                        "".join(ids2codes(sorted(parse(gain)))) or "-",
                        before_sig[1], after_sig[1], board.phase, board.turn)
        expected = 13 - 3 * len(self.melds)
        if len(self.hand) == expected + 1:
            # 只有“当前轮到我摸牌后”才保留 14 张；响应窗口/他家回合收到
            # 14 张说明客户端中途接入或漏了自己的弃牌事件，先按权威快照收敛。
            if not (board.phase == "draw" and board.turn == self.seat):
                # 不再盲丢 hand[-1]：优先丢服务端标注的 drawn_tile；拿不到就留痕（可能是别人的牌/漏事件）。
                if board.drawn_tile in self.hand:
                    self.hand.remove(board.drawn_tile)
                else:
                    drop = self.hand[-1]
                    log.warning("[%s] %s 【记账审计·14张收敛】无 drawn_tile，按 hand[-1] 丢 %s，"
                                "手=%s（疑似漏了自己/他家的弃牌事件）",
                                self.cfg.role, self.gid, drop,
                                "".join(ids2codes(sorted(parse(self.hand)))))
                    self.hand.remove(drop)
        self._audit_hand(expected, "快照对齐")
        self.last_drawn = board.drawn_tile or None
        self._pending_draw = False
        self._need_discard = False
        if begin:
            self.catch_discarder = -1
            self._claimed.clear()
            self._claimed_tile = (-1, "")
            self._pub.clear()
            # 局初干净快照才启用 mortal 记录流：无副露且暗牌 13 张（庄家 14 张的“首摸”不在事件
            # 流里，无法自洽重构 → 不启用，该局 smart4 自动 = smart3）。
            self._dealer = board.dealer if board.dealer >= 0 else self.seat
            self._last_disc_actor = -1
            self._last_disc_tile = ""
            self._last_self_draw = None
            if not (board.my_melds or []) and len(self.hand) == 13:
                self._initial13 = list(self.hand)
                self._tr = []
                self._tr_ok = True
            else:
                self._initial13 = []
                self._tr = []
                self._tr_ok = False
            log.debug("[%s] %s 第 %s 局，暗 %d 副露 %d (mortal_trace_ok=%s)",
                      self.cfg.role, self.gid, board.round_no, len(self.hand),
                      len(self.melds), self._tr_ok)
            if os.environ.get("HZ_MORTAL_DEBUG"):
                sys.stderr.write(
                    f"[mortal-net] {self.cfg.role} {self.gid} r{board.round_no} "
                    f"new_round dealer={self._dealer} hand={len(self.hand)} "
                    f"melds={len(self.melds)} tr_ok={self._tr_ok}\n")
                sys.stderr.flush()
        else:
            # 中途快照对齐（吃窗口重试/hu 复核/409）不一定代表漂移：仅当本地记账与权威手牌
            # 不一致（真漂移）才停用 trace，避免“一吃一碰就整局 no-trace”误杀 mortal 咨询。
            same = (sorted(str(x) for x in self.hand)
                    == sorted(str(x) for x in (board.my_hand or []))
                    and len(self.melds) == len(board.my_melds or []))
            if not same:
                self._tr_ok = False
        self._wall_rem = int(board.wall_remaining or 0)
        self._baotou = bool(board.baotou)
        return begin

    def _is_dealer_turn(self, board: Board) -> bool:
        return (board.phase == "draw" and board.turn == self.seat
                and self.seat >= 0 and len(self.hand) >= 13)

    # ---- 事件 ----
    def _remove_one(self, tile: str):
        try:
            self.hand.remove(tile)
        except ValueError:
            pass

    # ---- smart4(mortal) 自视角记录 ----
    def _rec_draw_self(self, tile: str):
        if self._tr_ok:
            self._tr.append(("draw", self.seat, parse([tile])[0]))

    def _rec_discard(self, seat: int, tile: str, tsumogiri: bool):
        if self._tr_ok:
            self._tr.append(("discard", seat, parse([tile])[0], bool(tsumogiri)))

    def _rec_meld_ev(self, ev):
        """把副露广播（自己/他家）录进记录流；target=最近一张同牌出牌者。"""
        if not self._tr_ok:
            return
        seat = ev.get("seat", -1)
        etype, tile = ev.get("type"), ev.get("tile")
        data = ev.get("data") or {}
        if not tile:
            return
        if etype == "peng":
            self._tr.append(("peng", seat, self._last_disc_actor, parse([tile])[0]))
        elif etype == "chi":
            consumed = [x for x in (data.get("tiles") or []) if x != tile]
            self._tr.append(("chi", seat, self._last_disc_actor, parse([tile])[0],
                             tuple(parse(consumed))))
        elif etype == "gang":
            kind = data.get("kind", "ming")
            tid = parse([tile])[0]
            if kind == "an":
                self._tr.append(("gang_an", seat, tid))
            elif kind == "bu":
                self._tr.append(("gang_bu", seat, tid))
            else:  # ming
                self._tr.append(("gang_ming", seat, self._last_disc_actor, tid))
        if seat == self.seat:
            self._last_self_draw = None      # 副露后出牌非“摸切”

    async def _apply_events(self, evs):
        self._pending_draw = False
        self._need_discard = False
        for ev in evs:
            self.cursor = max(self.cursor, ev.get("seq", 0))
            etype, seat = ev.get("type"), ev.get("seat", -1)
            tile = ev.get("tile")
            if seat < 0:
                if etype == "game_ended":
                    self.end_scores = (ev.get("data") or {}).get("scores")
                    raise GameOverSignal()
                continue
            if etype == "round_ended":
                data = ev.get("data") or {}
                # 一桌多局：本局结束 → 清本地记账；新局手牌由下一次快照（局界）重建。
                # 不抬 _needs_resync：worker 对本批尾部已会做一次对齐，重复只会多一次全量 GET。
                self._reset_kyoku = True
                self._tr = []
                self._tr_ok = False
                self.hand = []
                self.melds = []
                self.catch_discarder = -1
                self._claimed.clear()
                self._pub.clear()
                self.last_drawn = None
                if data.get("draw") is False and data.get("winner") == self.seat:
                    det = [str(x) for x in (data.get("detail") or [])]
                    st = self.policy.stats
                    st["hu"] += 1
                    if any("七对" in x for x in det):
                        st["seven"] += 1
                    if any("爆头" in x for x in det):
                        st["baotou"] += 1
                    log.info("[%s] %s 我胡 detail=%s", self.cfg.role, self.gid, det)
            elif etype == "tile_drawn":
                if seat == self.seat and tile:
                    # 本地算爆头听（摸前）：不依赖服务端 god.baotou（真服偶发没置 True → 摸真牌被追爆头误拒）
                    if tile != _BAI_CODE:
                        from hzbot.engine.eval_hand import win_any_draw  # noqa: PLC0415
                        self._baotou = win_any_draw(parse(self.hand), self.melds)
                    self.hand.append(tile)
                    self.last_drawn = tile
                    self._last_self_draw = tile
                    self._pending_draw = True
                    self._pending_since = time.monotonic()   # 本轮摸牌待行动起点
                    self._rec_draw_self(tile)
            elif etype == "tile_discarded":
                if tile:
                    self._pub[tile] += 1  # 这张已亮出
                if seat == self.seat and not self._await_self_discard:
                    # 没提交过弃牌却被服务端“打出”我们的牌 → 代打（响应超时）。打现场：
                    now = time.monotonic()
                    wait_ms = int((now - self._pending_since) * 1000) if self._pending_since else -1
                    plan_ms = self._plan_ms
                    in_plan = (self._plan_start is not None)
                    hand_now = "".join(ids2codes(sorted(parse(self.hand))))
                    # 近似“该胡没胡”：若代打张补回本地手即成胡（本地可胡但没来得及提交）
                    pre = list(self.hand) + ([tile] if tile else [])
                    would_hu = win_from_state(parse(pre), self.melds)
                    log.warning("[%s] %s 疑似服务端代打：我方未提交却被打出 %s "
                                "(距摸牌 %.0fms; 决策耗时 %.0fms; 决策线程在跑=%s; last=%s; "
                                "手=%s; 若含代打张可胡=%s)",
                                self.cfg.role, self.gid, tile,
                                wait_ms if wait_ms >= 0 else float("nan"),
                                plan_ms, in_plan,
                                getattr(self, "_last_act", None), hand_now, would_hu)
                    self._pending_since = None
                    self._plan_start = None
                if seat == self.seat:
                    self._pending_since = None
                    self._await_self_discard = False
                tsumogiri = (seat == self.seat and tile and tile == self._last_self_draw)
                self._rec_discard(seat, tile, tsumogiri)
                self._last_disc_actor = seat
                self._last_disc_tile = tile or ""
                if tile == _BAI_CODE:
                    self.catch_discarder = seat
                elif self.catch_discarder == seat:
                    self.catch_discarder = -1  # 白打出者再出牌 → 抓打圈结束
                if seat == self.seat:
                    if tile:
                        self._remove_one(tile)
                    self._pending_draw = False
                    self._need_discard = False
                    self._last_self_draw = None
                else:
                    # 他人出牌：考虑吃/碰/明杠
                    await self._try_claim(ev)
            elif etype in ("chi", "peng", "gang"):
                self._rec_meld_ev(ev)
                self._reveal_meld(ev)   # 各家副露都会亮牌（影响绝张判断）
                if seat == self.seat:
                    self._book_meld(ev)
        # 结算本批的行动义务
        if self._need_discard:
            self._need_discard = False
            await self._decide(_Turn(self.hand, None, False, self.melds))
        elif self._pending_draw and self.last_drawn:
            self._pending_draw = False
            await self._decide(_Turn(self.hand, self.last_drawn, self.catch_discarder >= 0, self.melds))

    def _reveal_meld(self, ev):
        """各家副露都会亮牌：更新已亮出计数（供“绝张/还有剩余”判断）。"""
        etype, tile = ev.get("type"), ev.get("tile")
        data = ev.get("data") or {}
        if etype == "peng" and tile:
            self._pub[tile] += 2          # 河牌已计，这里补手里亮出的 2 张
        elif etype == "chi":
            for x in data.get("tiles") or []:
                if x != tile:
                    self._pub[x] += 1
        elif etype == "gang":
            kind = data.get("kind", "ming")
            add = {"an": 4, "ming": 3, "bu": 1}.get(kind, 3)
            if tile:
                self._pub[tile] += add

    # ---- 护七对 / 绝张 判定（碰决策用）----
    def _left_unseen(self, tile: str) -> int:
        """该牌尚不可见的张数（墙内+他家手里）；<=0 = 绝张。"""
        return 4 - self._pub[tile] - self.hand.count(tile)

    def _hand_counts(self) -> Counter:
        return Counter(parse(self.hand))

    def _has_completed_meld(self, c: Counter) -> bool:
        """手中是否已有“成型面子”（自然顺子/刻子；不含以白补的）。"""
        for k, v in c.items():
            if k != BAI and v >= 3:      # 自然刻子（含字）
                return True
        for lo, hi in ((0, 8), (9, 17), (18, 26)):   # 自然顺子
            for i in range(lo, hi - 1):
                if c[i] and c[i + 1] and c[i + 2]:
                    return True
        return False

    def _has_good_shape(self, c: Counter) -> bool:
        """余牌是否存在“好型”：已成型顺子或两面搭子（能靠普通胡推进）。"""
        if self._has_completed_meld(c):
            return True
        for lo, hi in ((0, 8), (9, 17), (18, 26)):
            # 两面搭子：两个连续（23~78；两端各有延伸空间才算两面）
            for i in range(lo + 1, hi - 1):
                if c[i] and c[i + 1]:
                    return True
        return False

    def _seven_protect(self) -> bool:
        """护七对：门清且处于好七对形态（与 strategy/seven.seven_committed 同口径）。"""
        if self.melds:
            return False  # 已副露 → 不可能七对
        from hzbot.strategy.seven import seven_committed

        return seven_committed(parse(self.hand))

    def _trip_no_white(self) -> bool:
        c = self._hand_counts()
        trips = any(v >= 3 for k, v in c.items() if k != BAI)
        return trips and c.get(BAI, 0) == 0

    def _peng_allowed(self, tile: str) -> bool:
        """护七对规则下的碰许可。"""
        if self._left_unseen(tile) <= 0:
            return False  # 绝张不碰（留补杠/四归一可能）
        if self._seven_protect():
            # 好七对形态默认不碰；例外：有刻子且无白板 → 转普通胡才碰
            return self._trip_no_white()
        return True

    def _book_meld(self, ev):
        """本地记账自己的副露事件（权威）——手/副露变更走共享实现（engine.state），
        sim/net 同一份，避免“补杠漏删 peng”这类两套实现漂移。"""
        from hzbot.engine import state as _state  # noqa: PLC0415

        etype, tile = ev.get("type"), ev.get("tile")
        data = ev.get("data") or {}
        tiles = data.get("tiles") or []
        if etype == "peng":
            if tile:
                _state.apply_peng(self.hand, self.melds, tile)
            self._need_discard = True
        elif etype == "chi":
            used = [t for t in tiles if t != tile]  # 河牌不来自手
            _state.apply_chi(self.hand, self.melds, tile, used,
                             run_tiles=tiles or [tile])
            self._need_discard = True
        elif etype == "gang":
            kind = data.get("kind", "ming")
            if tile:
                _state.apply_gang(self.hand, self.melds, tile, kind)
            # 杠后服务端补摸 tile_drawn → 不在此处出牌
            self._need_discard = False
        else:
            log.warning("[%s] %s 未识别副露事件 %s", self.cfg.role, self.gid, ev)

    # ---- 吃碰杠决策（他人出牌）----
    def _visible34(self) -> list[int]:
        """把 code 键的 _pub 计数转成 34 维（claim/gang 决策 ctx 用）。"""
        return [self._pub[c] for c in _ALL_CODES]

    def _claim_ctx(self, ev, tile_code):
        """副露窗口决策 ctx（口径=sim/game，策略统一 consume）。"""
        from hzbot.strategy.claim import ClaimCtx

        return ClaimCtx(
            conc=tuple(self.hand), melds=tuple(self.melds),
            tile=parse([tile_code])[0], visible=tuple(self._visible34()),
            wall_remaining=1, tail=0,            # net 不细算墙深：禁杠交给服务端 409
            catch_play=self.catch_discarder >= 0,
            up_player=((ev.get("seat", -1) + 1) % 4 == self.seat),
            chi_count=sum(1 for md in self.melds if md.get("kind") == "chi"),
        )

    def _gang_ctx(self, turn: _Turn, cands):
        from hzbot.strategy.claim import GangCtx

        return GangCtx(
            conc=tuple(turn.my_hand), melds=tuple(turn.melds),
            visible=tuple(self._visible34()),
            wall_remaining=1, tail=0,
            catch_play=turn.catch_play, candidates=tuple(cands),
        )

    async def _try_claim(self, ev):
        if not getattr(self.policy, "claims", False):
            return
        if len(self.hand) != 13 - 3 * len(self.melds):
            # 14 张是自家摸牌后的出牌态，不能进入吃碰决策；先重同步。
            self._needs_resync = True
            return
        seat = ev.get("seat", -1)
        tile = ev.get("tile")
        if seat == self.seat or not tile:
            return
        if tile == _BAI_CODE:
            return  # 财神不能被吃碰杠
        if self.catch_discarder >= 0:
            return  # 抓打圈内其余玩家不能吃碰明杠
        key = (self.round_no, ev.get("seq", 0))
        if key in self._claimed:
            return
        if len(self.melds) >= 4:
            return
        ctx = self._claim_ctx(ev, tile)
        act = self.policy.decide_claim(ctx)     # 决策委托策略（默认=旧口径 碰/明杠）
        if not act:
            return
        a = act["action"]
        if a == "chi":
            if not ctx.up_player:
                return                          # 只有上家弃牌可吃（服务端同样强制）
            consumes = list(act.get("consumes") or [])
            # 服务端契约（portal.html §API）：action=chi 时顶层 "tiles" = 从手牌付出的两张；
            # 河牌不必列出（由 tile 给出）；缺省不传由服务端取第一组可行顺子。
            action = {"action": "chi", "tile": tile, "tiles": consumes}
            # 吃窗口在碰/杠窗口之后才由服务端开启；事件即回会过早 → 轮询等 response_chi
            # 且本座在 responding_seats 才提交；窗口关/被别人碰走即放弃（不再 409）。
            log.info("[%s] %s want-chi ev_seat=%s myseat=%s up=%s tile=%s consumes=%s "
                     "手=%s 副露=%s",
                     self.cfg.role, self.gid, seat, self.seat, ctx.up_player,
                     tile, consumes,
                     "".join(ids2codes(sorted(parse(self.hand)))),
                     ";".join(f"{m.get('kind')}:{''.join(m.get('tiles') or [])}"
                              for m in self.melds) or "-")
            self._claimed.add(key)
            # 等 SSE 唤醒 + response_chi 再提交（吃窗在碰窗后开启；见 _notify_loop/_try_take_chi）
            self._want_chi = {"tile": tile, "key": key, "deadline": time.monotonic() + 2.0,
                              "passed_peng": False}
            return
        elif a == "gang_ming":
            action = {"action": "gang", "tile": tile}
        else:  # peng
            action = {"action": "peng", "tile": tile}
        if (self._claimed_tile[0] == self.round_no and self._claimed_tile[1] == tile):
            return                     # SSE 窗已 claim 过这张 → 事件批迟到，别重复碰/杠
        self._claimed.add(key)
        ok = await self._submit(action, deadline=time.monotonic() + 0.85)
        if ok:
            self._claimed_tile = (self.round_no, tile)
            log.info("[%s] %s claim %s", self.cfg.role, self.gid, action)
        else:
            self._needs_resync = True  # 碰被拒 → 本地手牌可能漂移，安排重同步

    # ---- SSE notify + 窗口事件驱动：吃等 response_chi 才提交，不再主动轮询找窗 ----
    async def _notify_loop(self):
        """订阅 /api/games/{id}/notify：每次状态变更收到 seq 即醒来检查响应窗口。

        SSE 断开无害：短暂等待后自动重连；主轮询仍负责收事件兜底。
        """
        while True:
            try:
                async for frame in self.client.sse_frames(f"/api/games/{self.gid}/notify"):
                    if isinstance(frame, dict):
                        self._wake_seq = frame.get("seq", self._wake_seq)
                    self._wake_ing.set()          # 唤醒主循环：立刻短拉增量（SSE 驱动摄入）
                    if self._want_chi is not None:
                        await self._window_check()
                    elif self._sse_claim:
                        await self._peek_claim_peng_gang()   # 碰/明杠：SSE 直读快照窗内即提交
            except Exception:  # noqa: BLE001 SSE 断开/网络抖动：退避后重连
                await asyncio.sleep(1.0)

    async def _window_check(self):
        """有“想吃”待定时，拉一次**只读**快照判窗：response_chi→提交；response_peng→先 pass。

        只由 SSE/notify 任务调用（②）：吃窗=可选动作，绝不占用主循环摄入/出牌窗口；
        用 `_peek_snapshot`（不推进 cursor）→ 不会吞掉“自己摸牌”事件。
        """
        if self._window_busy or self._want_chi is None:
            return
        now = time.monotonic()
        if now - self._last_wc < 0.12:      # 节流：SSE 高频帧不逐个拉快照（压 429/占用）
            return
        self._window_busy = True
        try:
            want = self._want_chi
            if time.monotonic() > want["deadline"]:
                self._want_chi = None
                return
            self._last_wc = now
            try:
                b = await self._peek_snapshot()
            except Exception:  # noqa: BLE001
                return
            phase = getattr(b, "phase", None)
            resp = list(getattr(b, "responding_seats", None) or [])
            bdisc = getattr(b, "last_discard", None)
            if phase == "response_peng":
                if self.seat in resp and not want["passed_peng"]:
                    want["passed_peng"] = True
                    await self._submit({"action": "pass", "tile": ""}, deadline=want["deadline"])
                return                               # 碰窗走满后 SSE 再唤醒
            if phase == "response_chi" and self.seat in resp:
                if bdisc != want["tile"]:
                    self._want_chi = None            # 不是目标张/已被占 → 放弃
                    return
                # 不 self._sync(b)：只读快照别与主循环事件记账竞态；吃成后由 chi 事件
                # 走 _book_meld 更新本地手并触发弃牌（cursor 未动 → 事件照常投递）
                from hzbot.strategy.claim import chi_consumes  # noqa: PLC0415
                hand = list(b.my_hand or [])
                cons = [c for c in (want.get("consumes") or []) if c in hand]
                if len(cons) != 2:
                    opts = chi_consumes(want["tile"], hand)
                    cons = list(opts[0]) if opts else []
                if len(cons) != 2:
                    self._want_chi = None
                    return
                payload = {"action": "chi", "tile": want["tile"], "tiles": cons}
                for _ in range(2):
                    if await self._submit(payload, deadline=want["deadline"]):
                        self._want_chi = None
                        log.info("[%s] %s claim %s", self.cfg.role, self.gid, payload)
                        return
                    await asyncio.sleep(0.05)
                self._want_chi = None
                self._needs_resync = True
                return
            if phase not in ("response_peng", "response_chi"):
                self._want_chi = None                # 已进 draw/别家碰走 → 放弃
        finally:
            self._window_busy = False

    async def _peek_claim_peng_gang(self):
        """SSE/notify 唤醒时直读快照，response_peng 窗内立刻提交 碰/明杠 —— 防“事件摄入滞后 miss 碰杠”。

        事件摄入靠轮询 GET/state，会被 429/长轮询重武装拖 >1s（而碰窗=1s），于是“决策对了但提交
        已过窗 → 409”（如复盘第 14 局碰 9w）。SSE /notify 是独立长连接不吃该限频；这里在 notify 到
        时瞄一次快照，若正处于 response_peng、本座是应答者、last_discard 可碰/明杠 → 立即提交。
        **只动 transport**：判碰/杠仍走共享 `policy.decide_claim`（与事件路径同函数 → sim/net 一致）。
        """
        if self._window_busy or not getattr(self.policy, "claims", False):
            return
        if self._pending_draw or self._need_discard:
            return                             # 本座正出牌/决策：不是应答时机，别抢
        now = time.monotonic()
        if now - self._last_pcw < 0.12:        # 节流：SSE 高频帧不逐个拉快照（压 429）
            return
        self._last_pcw = now
        self._window_busy = True
        try:
            try:
                b = await self._peek_snapshot()
            except Exception:  # noqa: BLE001
                return
            if b.phase != "response_peng" or self.seat not in (b.responding_seats or []):
                return
            if (self._claimed_tile[0] == self.round_no
                    and self._claimed_tile[1] == (b.last_discard or "")):
                return                             # 本局这张已 claim 过（事件路径或本路径）
            tile = b.last_discard or ""
            if not tile or tile == _BAI_CODE:
                return
            if len(b.my_melds or []) >= 4 or bool((b.god or {}).get("catch_play")):
                return
            from hzbot.strategy.claim import ClaimCtx  # noqa: PLC0415

            ctx = ClaimCtx(
                conc=tuple(b.my_hand or []), melds=tuple(b.my_melds or []),
                tile=parse([tile])[0], visible=tuple(self._visible34()),
                wall_remaining=1, tail=0, catch_play=False,
                up_player=True, chi_count=0)       # 碰/明杠不看 up/chi_count
            act = self.policy.decide_claim(ctx)
            a = act.get("action") if act else None
            if a == "peng":
                payload = {"action": "peng", "tile": tile}
            elif a == "gang_ming":
                payload = {"action": "gang", "tile": tile}
            else:
                return                             # 只要碰/明杠；吃/过留给各自路径
            if (self._claimed_tile[0] == self.round_no
                    and self._claimed_tile[1] == tile):
                return
            if await self._submit(payload, deadline=time.monotonic() + 0.85):
                self._claimed_tile = (self.round_no, tile)
                log.info("[%s] %s SSE窗 claim %s", self.cfg.role, self.gid, payload)
            else:
                self._needs_resync = True          # 409：仍晚/被抢 → 交重同步兜底
        finally:
            self._window_busy = False

    # ---- 决策 ----
    def _decide_hu_decline(self):
        """问 decide_hu（V3/V4 财飘+追爆头）：返回要弃的牌码（拒胡）或 None（照常胡）。

        用权威复核后的本地手（self.hand 含刚摸）/副露/baotou/墙余量近似构造 HuCtx。
        """
        fn = getattr(self.policy, "decide_hu", None)
        if fn is None:
            return None
        from hzbot.strategy.base import HuCtx

        try:
            ctx = HuCtx(conc14=tuple(parse(self.hand)),
                        melds=tuple(dict(m) for m in self.melds),
                        pending_baotou=self._baotou,
                        visible=tuple(self._visible34()),
                        wall_remaining=self._wall_rem, tail=0,
                        catch_play=(self.catch_discarder >= 0
                                    and self.catch_discarder != self.seat),
                        drawn_white=(self.last_drawn == _BAI_CODE),
                        is_dealer=(self._dealer == self.seat))
            r = fn(ctx)
        except Exception:  # noqa: BLE001 拒胡异常一律兜底照胡
            return None
        if isinstance(r, dict) and r.get("action") == "pass":
            d = r.get("discard")
            if isinstance(d, int):
                d = ids2codes([d])[0]
            if d in self.hand:
                return d
        return None

    async def _decide(self, turn: _Turn, _retried: bool = False, _force_discard: bool = False):
        if not hasattr(turn, "pub_counts"):
            turn.pub_counts = list(self._pub)   # 供 smart 等策略读公开计数
        # smart4(mortal)：挂上自视角记录流/局初手牌/庄位（其余策略不读，无开销）
        turn.seat = self.seat
        turn.dealer = self._dealer
        turn.round_no = self.round_no
        if getattr(self.policy, "needs_trace", False):
            turn.mjai_trace = tuple(self._tr) if self._tr_ok else None
            turn.mjai_initial = list(self._initial13) if self._tr_ok else None
        # 出牌决策(可能含 mortal 咨询等阻塞同步逻辑)放线程执行：本桌等待不冻结主循环/其它桌。
        # 探针计时（_plan_start/_plan_ms 此前从未写入，是死字段——这里真正打点）：
        self._plan_start = time.monotonic()
        try:
            action = await asyncio.to_thread(self._plan_action, turn, _force_discard)
        finally:
            self._plan_ms = (time.monotonic() - self._plan_start) * 1000.0
            self._plan_start = None
        if action is None:
            return
        if action.get("action") in ("discard", "hu", "gang"):
            vis = self._visible34()
            pub = ",".join(f"{ids2codes([i])[0]}:{n}" for i, n in enumerate(vis) if n)
            log.info("[diag] %s %s 决策=%s 手=%s 副露=%s 可见={%s} 决策耗时%.0fms",
                     self.cfg.role, self.gid,
                     action, "".join(ids2codes(sorted(parse(turn.my_hand)))),
                     ";".join(f"{m.get('kind')}:{''.join(m.get('tiles') or [])}"
                              for m in turn.melds) or "-", pub, self._plan_ms)
        if action["action"] == "hu":
            # P2：不再每次预拉全量快照复核（那是 1 条 GET，其 429 退避会把“摸到即胡张”拖超窗被代打、
            # 错过胡）。假胡交给服务端 409 → 下方“快照重同步 + 权威重判补交”兜底。
            decline = await asyncio.to_thread(self._decide_hu_decline)
            if decline:
                # 拒胡追爆头/财飘：改弃那张（仍在窗口内），放弃本次胡
                log.info("[%s] %s 拒胡(decide_hu) → 弃 %s", self.cfg.role, self.gid, decline)
                if await self._submit({"action": "discard", "tile": decline}):
                    return
                # 拒胡的弃张也被 409 → 快照兜底按权威手出牌，不反悔回头胡
                b = await self._full_snapshot()
                self._sync(b)
                if b.phase == "draw" and b.turn == self.seat and self.seat >= 0:
                    catch = bool((b.god or {}).get("catch_play"))
                    await self._decide(_Turn(list(b.my_hand), b.drawn_tile, catch,
                                             b.my_melds or []), _retried=True,
                                       _force_discard=True)
                return
        if await self._submit(action):
            return
        if _retried:
            return
        b = await self._full_snapshot()  # 409：快照重同步一次
        was_new = self._sync(b)
        if was_new:
            if self._is_dealer_turn(b):
                await self._decide(_Turn(self.hand, None, False, self.melds), _retried=True)
            return
        if b.phase == "draw" and b.turn == self.seat and self.seat >= 0:
            catch = bool((b.god or {}).get("catch_play"))
            if action["action"] == "hu":
                # hu 被 409（本地漂移/判胡口径差）：权威手真可胡 → 补交一次避免漏胡
                bh = list(b.my_hand or [])
                if b.drawn_tile in bh and win_from_state(parse(bh), b.my_melds or []):
                    log.warning("[%s] %s hu 409 但权威手成胡 → 补交", self.cfg.role, self.gid)
                    if await self._submit({"action": "hu", "tile": b.drawn_tile}):
                        return
                log.warning("[%s] %s hu 409 权威手非胡 → 按权威手出牌", self.cfg.role, self.gid)
            # hu/gang 被 409（口径/墙尾禁杠等）→ 回退为直接出牌，避免重复提交
            force = action["action"] in ("hu", "gang")
            await self._decide(_Turn(list(b.my_hand), b.drawn_tile, catch, b.my_melds or []),
                               _retried=True, _force_discard=force)

    def _find_gang(self, turn: _Turn) -> str | None:
        """自家回合可杠的牌（暗杠>补杠）；抓打圈内只许暗杠。

        决策委托 policy.decide_gang（默认=旧口径取候选首项；Smart=杠时机）。
        """
        if not getattr(self.policy, "gangs", False):
            return None
        c = Counter(turn.my_hand)
        cands: list[tuple[str, str]] = []
        for tile, n in c.items():                 # 暗杠：手里 4 张（财神不能杠）
            if tile != _BAI_CODE and n >= 4:
                cands.append(("gang_an", tile))
        if not turn.catch_play:                   # 补杠：已有 碰 X 且持第 4 张 X
            for md in turn.melds:
                if md.get("kind") == "peng":
                    x = (md.get("tiles") or [None])[0]
                    if x and x != _BAI_CODE and c.get(x, 0) >= 1:
                        cands.append(("gang_bu", x))
        if not cands:
            return None
        act = self.policy.decide_gang(self._gang_ctx(turn, cands))
        if not act or (act.get("kind"), act.get("tile")) not in cands:
            return None
        return act["tile"]

    def _plan_action(self, turn: _Turn, _force_discard: bool = False) -> dict | None:
        hand_ids = parse(turn.my_hand)
        if not _force_discard:
            # 杠爆先杠：有补杠/暗杠且抽掉后仍任意即胡(补摸必胡=杠上花+爆头) → 先杠，胜于直接胡/拒胡追爆头
            if (turn.drawn_tile is not None and getattr(self.policy, "gangs", False)):
                from hzbot.strategy.ev import find_gang_baotou  # noqa: PLC0415

                g = find_gang_baotou(turn.my_hand, turn.melds, allow_bu=not turn.catch_play)
                if g and (g[0] == "gang_an" or not turn.catch_play):
                    return {"action": "gang", "tile": g[1]}
            # 摸白补成胡是允许的自摸胡（胡张可为白）→ 照常判胡
            if (turn.drawn_tile is not None and getattr(self.policy, "hu_on_win", True)):
                if win_from_state(hand_ids, turn.melds):
                    return {"action": "hu", "tile": turn.drawn_tile}
            if turn.drawn_tile is not None:
                g = self._find_gang(turn)
                if g:
                    return {"action": "gang", "tile": g}
        if turn.catch_play and turn.drawn_tile:
            return {"action": "discard", "tile": turn.drawn_tile}
        if not hand_ids:
            return None
        act = self.policy.decide(turn)
        if act and act.get("action") == "discard":
            tile = act.get("tile")
            if tile not in turn.my_hand:
                tile = turn.my_hand[-1]
            return {"action": "discard", "tile": tile}
        return None

    async def _submit(self, action: dict, *, deadline: float | None = None) -> bool:
        if deadline is None:
            # 副露窗为 1s；自摸出牌/胡为 3s。给网络排队留出明确上限。
            budget = 0.85 if action.get("action") in ("peng", "chi", "pass") else 2.5
            deadline = time.monotonic() + budget
        try:
            resp = await self.client.post(f"/api/games/{self.gid}/action", action,
                                          deadline=deadline)
            if action.get("action") == "discard":
                if self._pending_since is not None:
                    _dt = (time.monotonic() - self._pending_since) * 1000.0
                    if _dt > 1000:
                        log.warning("[%s] %s 弃牌提交距摸牌 %.0fms(>1s)——决策/复核吃掉大部分出牌窗口",
                                    self.cfg.role, self.gid, _dt)
                self._await_self_discard = True   # 我方弃牌已提交，等对应 tile_discarded 事件
                self._pending_since = None        # 已行动，不再计入待行动时长
                self._last_act = f"discard:{action.get('tile')}"
            if action.get("action") == "hu":
                log.warning("[%s] %s hu 提交响应: %s", self.cfg.role, self.gid,
                            str(resp)[:200])
            log.info("[%s] %s 提交 %s", self.cfg.role, self.gid, action)
            return True
        except ApiError as e:
            if e.status == 409:
                log.warning("[%s] %s 动作 %s → 409 %s", self.cfg.role, self.gid, action, e.code)
                return False
            if e.status == 429:
                # 429 退避耗尽：当作“没提交上”，交上层重同步/重试；绝不抛死打断整场会话
                log.warning("[%s] %s 动作 %s → 429 退避耗尽（视为未提交）", self.cfg.role, self.gid, action)
                return False
            if e.status == 408 and e.code == "CLIENT_DEADLINE_EXCEEDED":
                log.warning("[%s] %s 动作 %s 本地 deadline 到期（不再迟到提交）",
                            self.cfg.role, self.gid, action)
                return False
            log.error("[%s] %s 提交 %s 失败: %s", self.cfg.role, self.gid, action, e)
            raise
