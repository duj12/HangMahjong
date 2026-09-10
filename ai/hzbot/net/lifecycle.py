"""锦标赛级主循环（多阶段协议 v7+，测试房与正式锦标赛同一套）。

status 是唯一进度真相：registering → running → stage_done → stage_open → running
→ …（决赛轮）→ finished；任时可 closed/void。running 内收割活跃场，决赛并列会
自动冒出加赛新 game_id（活跃场列表动态发现即可照常打）。
"""
from __future__ import annotations

import asyncio
import logging

from hzbot.config import KNOWN_GUIDE_VERSION, PlayerConfig
from hzbot.net.game_loop import GamePlayer
from hzbot.strategy.base import Policy

log = logging.getLogger("hzbot.lifecycle")

TERMINAL = {"finished", "closed", "void"}


class ApiExit(Exception):
    """锦标赛终态（finished/closed/void）或确认淘汰。"""


class TournamentBot:
    def __init__(self, cfg: PlayerConfig, client, policy: Policy):
        self.cfg = cfg
        self.client = client
        self.policy = policy
        self._done_games: set[str] = set()

    async def run(self):
        await self._check_guide_version()
        await self._bootstrap()
        while True:
            t = await self._tournament()
            status = t["status"]
            log.info("[%s] status=%s %s", self.cfg.role, status, (t.get("stage") or {}).get("name", ""))
            if status in TERMINAL:
                await self._report_final(t)
                return
            if status == "registering":
                await self._register_and_ready(t)
            elif status == "stage_open":
                if t.get("qualified"):
                    await self._try_ready(t, "资格确认")
                else:
                    log.info("[%s] 本阶段未获资格，退出", self.cfg.role)
                    return
            elif status == "stage_done":
                pass  # 晋级轮打完，等管理员推进（空转窗口 != 结束）
            else:  # running
                await self._harvest_running()
            await asyncio.sleep(1.0)

    # ---- 启动辅助 ----
    async def _check_guide_version(self):
        try:
            meta = await self.client.get("/portal/api/guide/version", timeout=15)
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] 指南版本自检失败: %s", self.cfg.role, e)
            return
        ver = int(meta.get("version", 0))
        if ver > KNOWN_GUIDE_VERSION:
            breaking = [c.get("summary", "") for c in meta.get("changes", [])
                        if c.get("type") == "breaking" and c.get("version", 0) > KNOWN_GUIDE_VERSION]
            log.warning("服务器指南 v%s > 本 bot 已知 v%s；BREAKING 变更：%s",
                        ver, KNOWN_GUIDE_VERSION, breaking or "无")
        log.info("指南版本 v%s (本 bot 已知 v%s)", ver, KNOWN_GUIDE_VERSION)

    async def _bootstrap(self):
        me = await self.client.get("/api/me")
        tid = me.get("tournament_id") or ""
        self.cfg.tournament_id = tid
        if not tid:
            raise ApiExit(f"[{self.cfg.role}] 令牌未绑定锦标赛")
        try:
            rules = await self.client.get("/api/tournaments/me/rules")
            self.cfg.rules = rules
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] 拉规则失败: %s", self.cfg.role, e)
        log.info("[%s] 锦标赛 %s，config=%s", self.cfg.role, tid,
                 (self.cfg.rules or {}).get("config"))

    async def _tournament(self):
        return await self.client.get(f"/api/tournaments/{self.cfg.tournament_id}")

    async def _register_and_ready(self, t):
        """阶段1报名期：报名（幂等）+ 到位（幂等）。409 竞态吞掉回主循环。"""
        tid = self.cfg.tournament_id
        for path in (f"/api/tournaments/{tid}/register", f"/api/tournaments/{tid}/ready"):
            try:
                await self.client.post(path)
            except Exception as e:  # noqa: BLE001
                log.debug("[%s] %s 被拒: %s", self.cfg.role, path, e)

    async def _try_ready(self, t, what: str):
        try:
            await self.client.post("/api/tournaments/me/ready")
            log.info("[%s] %s OK", self.cfg.role, what)
        except Exception as e:  # noqa: BLE001
            log.debug("[%s] %s 被拒: %s", self.cfg.role, what, e)

    async def _report_final(self, t):
        log.info("[%s] 锦标赛终态 %s", self.cfg.role, t.get("status"))

    # ---- running：收割活跃场 ----
    async def _active_games(self) -> list[str]:
        me = await self.client.get("/api/me")
        out = []
        for g in me.get("active_games") or []:
            if isinstance(g, dict):
                gid = g.get("game_id") or g.get("id")
            else:
                gid = g
            if gid:
                out.append(gid)
        return out

    async def _harvest_running(self):
        """打完当前所有活跃场；期间自动发现决赛加赛新场。"""
        while True:
            act = await self._active_games()
            new = [g for g in act if g not in self._done_games]
            if not new:
                return
            log.info("[%s] 活跃场: %s", self.cfg.role, new)
            await asyncio.gather(*(self._guard(g) for g in new))
            for gid in new:
                self._done_games.add(gid)
            await asyncio.sleep(0.3)  # 给结算/加赛新场留一拍

    async def _guard(self, gid: str):
        """单桌守护：异常退出的桌子拉起重连，直到该 game 真结束——绝不中途撒手让席位被代打。"""
        for attempt in range(5):
            try:
                pol = type(self.policy)()
                await GamePlayer(self.client, gid, pol, self.cfg).run()
                return
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] %s 单桌异常(第 %d 次) %r，2s 后重连续打",
                            self.cfg.role, gid, attempt + 1, e)
                await asyncio.sleep(2.0)
        log.error("[%s] %s 单桌重连 5 次仍失败，放弃该桌", self.cfg.role, gid)
