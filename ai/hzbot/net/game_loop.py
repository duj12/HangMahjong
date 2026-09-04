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

from hzbot.engine.hu import win_from_state
from hzbot.engine.tiles import parse
from hzbot.net.state import Board

log = logging.getLogger("hzbot.game")

_BAI_CODE = "白"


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
                    log.info("[%s] %s 结束，积分 %s", self.cfg.role, self.gid, self.end_scores)
                    self.policy.on_game_end(self.gid, {"scores": self.end_scores})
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
            if etype == "tile_drawn":
                if seat == self.seat and tile:
                    self.hand.append(tile)
                    self.last_drawn = tile
                    self._pending_draw = True
            elif etype == "tile_discarded":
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
            elif etype in ("chi", "peng", "gang") and seat == self.seat:
                self._book_meld(ev)
        # 结算本批的行动义务
        if self._need_discard:
            self._need_discard = False
            await self._decide(_Turn(self.hand, None, False, self.melds))
        elif self._pending_draw and self.last_drawn:
            self._pending_draw = False
            await self._decide(_Turn(self.hand, self.last_drawn, self.catch_discarder >= 0, self.melds))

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
        n = self.hand.count(tile)
        if n >= 3 and len(self.melds) < 4:
            action = {"action": "gang", "tile": tile}
        elif n >= 2 and len(self.melds) < 4:
            action = {"action": "peng", "tile": tile}
        else:
            return
        self._claimed.add(key)
        ok = await self._submit(action)
        if ok:
            log.info("[%s] %s claim %s", self.cfg.role, self.gid, action)
        else:
            self._needs_resync = True  # 碰被拒 → 本地手牌可能漂移，安排重同步

    # ---- 决策 ----
    async def _decide(self, turn: _Turn, _retried: bool = False, _force_discard: bool = False):
        action = self._plan_action(turn, _force_discard)
        if action is None:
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
            # hu/gang 被 409（口径/墙尾禁杠等）→ 回退为直接出牌，避免重复提交
            force = action["action"] in ("hu", "gang")
            await self._decide(_Turn(list(b.my_hand), b.drawn_tile, catch, b.my_melds or []),
                               _retried=True, _force_discard=force)

    def _find_gang(self, turn: _Turn) -> str | None:
        """自家回合可杠的牌（暗杠>补杠）；抓打圈内只许暗杠。"""
        if not getattr(self.policy, "gangs", False):
            return None
        from collections import Counter

        c = Counter(turn.my_hand)
        # 暗杠：手里 4 张（财神不能杠）
        for tile, n in c.items():
            if tile != _BAI_CODE and n >= 4:
                return tile
        if not turn.catch_play:
            # 补杠：已有 碰 X 且刚摸/持有第 4 张 X
            for md in turn.melds:
                if md.get("kind") == "peng":
                    x = (md.get("tiles") or [None])[0]
                    if x and x != _BAI_CODE and c.get(x, 0) >= 1:
                        return x
        return None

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
