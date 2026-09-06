"""单场主循环 v3：事件即回 + 本地记手牌（官方 M=10 配额下可吃碰杠）。

要点：
- 每桌一个 Task，逐事件长轮询：收到事件立即处理并再次轮询（不空窗），
  请求频率由 Client 全局节流钳制（默认 ~6.7/s，服务端 8/s），长轮询本身把
  事件按时返回；这样能在 1s 吃/碰窗口内实时响应。
- 本地维护自己的暗牌/副露/抓打圈；只在相关事件（自家摸牌/他人出牌可claim/
  自家副露后）决策，不再为决策拉全量快照；快照只在局界/落后时重同步。
- 吃/碰/明杠：他人出牌且本地判定可claim即立刻提交（服务端窗口包含本座才会
  采纳，否则 409 静默）。抓打圈内不claim。
- 本地记账：自己的 peng/chi 事件扣暗牌 + 记副露，随后须出牌；gang 事件后等
  补摸（tile_drawn）再决策。drift 隐患由每次快照重同步兜底。

事件语义（权威，均按事件驱动本地状态）：
  tile_drawn(我)      手牌 append；本座行动(胡/出牌)
  tile_discarded(我)  手牌 remove（含服务端超时代打）
  tile_discarded(他人) 可能开吃/碰/明杠窗口 → 本座可claim；白被打出→抓打圈
  chi/peng/gang(我)    副露记账 + 扣暗牌；peng/chi 后须出牌，gang 后等补摸
"""
from __future__ import annotations

import logging
from collections import Counter

from hzbot.engine.hu import win_from_state
from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.net.state import Board

log = logging.getLogger("hzbot.game")

_BAI_CODE = "白"
_ALL_CODES = ids2codes(range(34))   # 34 种牌的码表（visible 数组化用）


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

    # ---- 基础 ----
    async def _poll(self, seq: int):
        return await self.client.get(f"/api/games/{self.gid}/state?seq={seq}", timeout=45.0)

    async def _full_snapshot(self) -> Board:
        res = await self.client.get(f"/api/games/{self.gid}/state?seq=0", timeout=20.0)
        self.cursor = res.get("seq", self.cursor)
        return Board(res.get("snapshot") or {})

    # ---- 主循环（事件即回）----
    async def run(self):
        self.policy.on_game_start(self.gid, self.cfg)
        log.info("[%s] 进入比赛 %s", self.cfg.role, self.gid)
        board = await self._full_snapshot()
        self._sync(board)
        if self._is_dealer_turn(board):
            await self._decide(_Turn(self.hand, None, False, self.melds))
        try:
            while True:
                if self._needs_resync:
                    self._needs_resync = False
                    try:
                        b = await self._full_snapshot()
                        self._sync(b)
                    except Exception:  # noqa: BLE001
                        pass
                res = await self._poll(self.cursor)
                snap = res.get("snapshot") or {}
                if res.get("finished") or snap.get("phase") == "finished":
                    self.end_scores = snap.get("scores")
                    net = self.end_scores[self.seat] if (self.end_scores
                                                         and 0 <= self.seat < len(self.end_scores)) else None
                    log.info("[%s] %s 终局 seat=%d 我净=%s 积分=%s",
                             self.cfg.role, self.gid, self.seat, net, self.end_scores)
                    self.policy.on_game_end(self.gid, {"scores": self.end_scores,
                                                       "net": net})
                    return
                if res.get("pending"):
                    continue
                if res.get("snapshot"):
                    self.cursor = res.get("seq", self.cursor)
                    b = Board(res["snapshot"])
                    was_new = self._sync(b)
                    if was_new and self._is_dealer_turn(b):
                        await self._decide(_Turn(self.hand, None, False, self.melds))
                else:
                    await self._apply_events(res.get("events") or [])
        except GameOverSignal:
            self.policy.on_game_end(self.gid, {"scores": self.end_scores})
            return

    # ---- 快照同步（唯一真相）----
    def _sync(self, board: Board) -> bool:
        if board.seat >= 0:
            self.seat = board.seat
        new_round = board.round_no != self.round_no
        self.round_no = board.round_no
        self.hand = list(board.my_hand)
        self.melds = board.my_melds or []
        self.last_drawn = board.drawn_tile or None
        self._pending_draw = False
        self._need_discard = False
        if new_round:
            self.catch_discarder = -1
            self._claimed.clear()
            self._pub.clear()
            log.debug("[%s] %s 第 %s 局，暗 %d 副露 %d",
                      self.cfg.role, self.gid, board.round_no, len(self.hand), len(self.melds))
        return new_round

    def _is_dealer_turn(self, board: Board) -> bool:
        return (board.phase == "draw" and board.turn == self.seat
                and self.seat >= 0 and len(self.hand) >= 13)

    # ---- 事件 ----
    def _remove_one(self, tile: str):
        try:
            self.hand.remove(tile)
        except ValueError:
            pass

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
                    self.hand.append(tile)
                    self.last_drawn = tile
                    self._pending_draw = True
            elif etype == "tile_discarded":
                if tile:
                    self._pub[tile] += 1  # 这张已亮出
                if tile == _BAI_CODE:
                    self.catch_discarder = seat
                elif self.catch_discarder == seat:
                    self.catch_discarder = -1  # 白打出者再出牌 → 抓打圈结束
                if seat == self.seat:
                    if tile:
                        self._remove_one(tile)
                    self._pending_draw = False
                    self._need_discard = False
                else:
                    # 他人出牌：考虑吃/碰/明杠
                    await self._try_claim(ev)
            elif etype in ("chi", "peng", "gang"):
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
        """本地记账自己的副露事件（权威）。"""
        etype, tile = ev.get("type"), ev.get("tile")
        data = ev.get("data") or {}
        tiles = data.get("tiles") or []
        if etype == "peng":
            if tile:
                for _ in range(2):
                    self._remove_one(tile)
            self.melds.append({"kind": "peng", "tiles": [tile, tile, tile]})
            self._need_discard = True
        elif etype == "chi":
            used = [t for t in tiles if t != tile]  # 河牌不来自手
            for t in used:
                self._remove_one(t)
            self.melds.append({"kind": "chi", "tiles": tiles or [tile]})
            self._need_discard = True
        elif etype == "gang":
            kind = data.get("kind", "ming")
            remove_n = {"an": 4, "bu": 1, "ming": 3}.get(kind, 3)
            for _ in range(remove_n):
                if tile:
                    self._remove_one(tile)
            self.melds.append({"kind": "gang_%s" % kind, "tiles": [tile] * 4})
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
            log.info("[%s] %s want-chi ev_seat=%s myseat=%s up=%s tile=%s consumes=%s",
                     self.cfg.role, self.gid, seat, self.seat, ctx.up_player,
                     tile, consumes)
            self._claimed.add(key)
            await self._try_chi_in_window(action, key)
            return
        elif a == "gang_ming":
            action = {"action": "gang", "tile": tile}
        else:  # peng
            action = {"action": "peng", "tile": tile}
        self._claimed.add(key)
        ok = await self._submit(action)
        if ok:
            log.info("[%s] %s claim %s", self.cfg.role, self.gid, action)
        else:
            self._needs_resync = True  # 碰被拒 → 本地手牌可能漂移，安排重同步

    async def _try_chi_in_window(self, action: dict, key):
        """轮询权威快照，等服务端进入 response_chi 且本座有响应权再提交吃。

        **吃只吃上家**：response_chi 里本座在 responding_seats（服务端才开给上家）才提交。
        提交前用刚拉的权威快照 _sync 对齐本地手牌，并从权威手牌重算可吃组合——
        不再拿可能已漂移的本地手牌硬提交（否则服务端按真手牌判 409）。
        中途被碰走/窗口推进即放弃（不产生 409）。
        """
        import asyncio
        import time
        from hzbot.strategy.claim import chi_consumes

        tile = action.get("tile", "")
        deadline = time.monotonic() + 1.6
        n_poll = 0
        peng_passed = False
        seen_peng = False
        while time.monotonic() < deadline:
            n_poll += 1
            try:
                b = await self._full_snapshot()
            except Exception:  # noqa: BLE001 —— 拉快照失败按放弃处理
                return
            phase = getattr(b, "phase", None)
            resp = list(getattr(b, "responding_seats", None) or [])
            if phase == "response_peng":
                if self.seat in resp and not peng_passed:
                    peng_passed = True
                    log.info("[%s] %s chi-wait: 碰窗口我属 responding=%s，先显式 pass（不吃碰，等吃窗口）",
                             self.cfg.role, self.gid, resp)
                    await self._submit({"action": "pass", "tile": ""})
                if not seen_peng:
                    seen_peng = True
                    log.info("[%s] %s chi-wait peng phase seat=%s responding=%s tile=%s (want chi)",
                             self.cfg.role, self.gid, self.seat, resp, tile)
            if phase == "response_chi" and self.seat in resp:
                self._sync(b)                       # 对齐权威手牌，杜绝漂移手牌提交
                hand = list(b.my_hand or [])
                want = [c for c in (action.get("tiles") or []) if c in hand]
                if len(want) != 2:                  # 策略选的付张对不上权威手牌 → 重算
                    opts = chi_consumes(tile, hand)
                    if not opts:
                        log.info("[%s] %s chi-skip 权威手吃不成 tile=%s hand=%s",
                                 self.cfg.role, self.gid, tile, "".join(hand))
                        return                      # 权威手牌吃不成 → 放弃（不 409）
                    want = list(opts[0])
                payload = {"action": "chi", "tile": tile, "tiles": want}
                log.info("[%s] %s chi-attempt seat=%s responding=%s tile=%s want=%s"
                         " hand=%s melds=%d phase=%s polls=%d",
                         self.cfg.role, self.gid, self.seat, resp,
                         tile, want, "".join(hand), len(self.melds), phase, n_poll)
                ok = await self._submit(payload)
                if ok:
                    log.info("[%s] %s claim %s", self.cfg.role, self.gid, payload)
                else:
                    self._needs_resync = True
                return
            if phase not in ("response_peng", "response_chi"):
                log.info("[%s] %s chi-giveup phase=%s seat=%s responding=%s tile=%s polls=%d",
                         self.cfg.role, self.gid, phase, self.seat, resp, tile, n_poll)
                return                          # 窗口已关/已推进（含被碰走）→ 放弃
            await asyncio.sleep(0.05)

    async def _hu_verify(self):
        """提交 hu 前的权威复核：拉全量快照对齐手牌，确认"轮到我可自摸胡"且权威手成胡。

        返回：hu 动作 dict | "not_win"(我可胡时刻但权威手非胡) | "no_moment"(非我可胡时刻)。
        目的：杜绝本地事件漂移导致的假胡提交（真服 409→漏胡）；若复核后仍被拒则属判胡口径差。
        """
        try:
            b = await self._full_snapshot()
        except Exception:  # noqa: BLE001 —— 拉不到快照不冒险提交
            return "no_moment"
        self._sync(b)
        if not (b.phase == "draw" and b.turn == self.seat and b.drawn_tile):
            return "no_moment"
        hand = list(b.my_hand or [])
        if b.drawn_tile not in hand:
            return "no_moment"
        if not win_from_state(parse(hand), b.my_melds or []):
            return "not_win"
        return {"action": "hu", "tile": b.drawn_tile}

    # ---- 决策 ----
    async def _decide(self, turn: _Turn, _retried: bool = False, _force_discard: bool = False):
        if not hasattr(turn, "pub_counts"):
            turn.pub_counts = list(self._pub)   # 供 smart 等策略读公开计数
        action = self._plan_action(turn, _force_discard)
        if action is None:
            return
        if action["action"] == "hu":
            verified = await self._hu_verify()
            if isinstance(verified, dict):
                action = verified                  # 权威手确认成胡 → 提交
            elif verified == "not_win":
                log.info("[%s] %s 本地判胡但权威手非胡 → 按权威手正常决策",
                         self.cfg.role, self.gid)
                catch = bool((getattr(turn, "catch_play", False)))
                await self._decide(_Turn(list(self.hand), self.last_drawn, catch,
                                         self.melds), _retried=True)
                return
            else:
                return                             # 非我可胡时刻：等权威事件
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
            if turn.drawn_tile is not None and getattr(self.policy, "hu_on_win", True):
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

    async def _submit(self, action: dict) -> bool:
        from hzbot.net.http import ApiError

        try:
            await self.client.post(f"/api/games/{self.gid}/action", action)
            log.info("[%s] %s 提交 %s", self.cfg.role, self.gid, action)
            return True
        except ApiError as e:
            if e.status == 409:
                log.warning("[%s] %s 动作 %s → 409 %s", self.cfg.role, self.gid, action, e.code)
                return False
            log.error("[%s] %s 提交 %s 失败: %s", self.cfg.role, self.gid, action, e)
            raise
