"""锦标赛级主循环（多阶段协议 v7+，测试房与正式锦标赛同一套）。

status 是唯一进度真相：registering → running → stage_done → stage_open → running
→ …（决赛轮）→ finished；任时可 closed/void。running 内收割活跃场，决赛并列会
自动冒出加赛新 game_id（活跃场列表动态发现即可照常打）。
"""
from __future__ import annotations

import asyncio
import logging
import os

from hzbot.config import KNOWN_GUIDE_VERSION, PlayerConfig
from hzbot.net.game_loop import GamePlayer
from hzbot.net.http import ApiError
from hzbot.net.supervise import supervise_tables
from hzbot.strategy.base import Policy

log = logging.getLogger("hzbot.lifecycle")

TERMINAL = {"finished", "closed", "void"}


def _transient_api_error(e: ApiError) -> bool:
    """指南 v35：404 与 TOURNAMENT_NOT_FOUND **共用状态码**，判型必须看 body 的 `code` ——
    `TOURNAMENT_GONE` 是「房暂时不可达」（应重试），`TOURNAMENT_NOT_FOUND` 才是「房不存在」（应放弃）。
    5xx / 429 同样算暂时性。

    为什么必须在主循环里吞掉：`run_comp.sh` 把非 0 退出当崩溃、要等 8s 才重启 —— 开赛分桌那一瞬
    只要撞上一次瞬断，bot 就正好离线（2026-10-08 实测：15:43 前后服务端数次 TOURNAMENT_GONE，
    bot 8s 一崩、刷满 traceback）。"""
    if e.status == 404:
        return e.code != "TOURNAMENT_NOT_FOUND"
    return e.status >= 500 or e.status == 429


# 服务端**配置/资格类**硬错（403）—— 重试解决不了，但**更不能抛**：抛出去 = 进程退出 =
# `run_comp.sh` 8s 重启 = 十桌全断线重连 + 日志刷满 traceback（`TOURNAMENT_GONE` 那次就是这么
# 烧掉开赛三分钟的）。这类要的是**长退避 + 可执行的日志**，不是高频重试。
# 两条都出自指南 v35 的 BREAKING 清单，与 `TOURNAMENT_GONE` 并列 —— 同样「必须看 body 的 code 判型」：
#   · `FEATURE_DISABLED`        —— 管理页「设置」把自由匹配/测试房关了，**管理员可能再打开**；
#   · `PORTAL_BINDING_REQUIRED` —— 令牌不是门户绑定的，**要人换令牌**才可能恢复。
HARD_ERROR_HINT = {
    "FEATURE_DISABLED": "管理页「设置」关掉了自由匹配/测试房 —— 等管理员打开才可能恢复",
    "PORTAL_BINDING_REQUIRED": "令牌不是门户绑定的 —— 需要从门户重新取令牌，重试不会自己好",
}
# 长退避秒数。默认 300s：既不空转刷栈，又留了「管理员改回来」的恢复窗口。
HARD_BACKOFF = float(os.environ.get("HZ_HARD_ERR_BACKOFF", "300"))


def _hard_api_error(e: ApiError) -> bool:
    return e.status == 403 and e.code in HARD_ERROR_HINT


class ApiExit(Exception):
    """锦标赛终态（finished/closed/void）或确认淘汰。"""


class TournamentBot:
    def __init__(self, cfg: PlayerConfig, client, policy: Policy):
        self.cfg = cfg
        self.client = client
        self.policy = policy
        self._done_games: set[str] = set()
        self._fails: dict[str, int] = {}   # 单桌异常重试计数（supervise_tables 用）

    async def _retry_or_raise(self, e: ApiError, what: str) -> None:
        """把一次 `ApiError` 分三档 —— 抛出去 = 进程退出 = `run_comp.sh` 8s 重启 = 十桌全断线，
        所以只有**真没法继续**的情况才允许走到 `raise`：

          * **瞬断**（`_transient_api_error`）→ 2s 重试，静默恢复；
          * **硬错**（403 且 code 在 `HARD_ERROR_HINT`）→ **长退避 + 可执行日志**，
            不刷栈、不空转，也不放弃（管理员可能改回来 / 令牌可能被换上）；
          * **其它** → 照抛（真没法继续的事，让人看见）。

        ⚠️ 第三档必须写 `raise e` 而**不是裸 `raise`**：裸 `raise` 重抛的是**当前帧**的
        "正在处理的异常"，而这里是**另一个协程帧**（调用点虽在 `except` 里，但异常态不随
        `await` 传进来）⇒ 实测会变成 `RuntimeError: No active exception to reraise`，
        把真正的错因（400/401 之类）盖掉。单测 `RetryOrRaiseTest` 就是钉这个的。
        """
        if _hard_api_error(e):
            log.error("[%s] %s 被服务端拒绝（%s）：%s。%.0fs 后再探一次 —— 期间不进任何对局",
                      self.cfg.role, what, e, HARD_ERROR_HINT.get(e.code, ""), HARD_BACKOFF)
            await asyncio.sleep(HARD_BACKOFF)
            return
        if not _transient_api_error(e):
            raise e
        log.warning("[%s] %s 暂时不可达（%s），2s 后重试", self.cfg.role, what, e)
        await asyncio.sleep(2.0)

    async def run(self):
        await self._check_guide_version()
        # ⚠️ 令牌**尚未绑定赛事**时不要抛异常退出：`run_comp.sh` 把非 0 退出当崩溃、每 8s 重启
        # 一次（日志刷满 traceback），而真正的绑定往往发生在**开赛前**——官方流程是"易网提交 →
        # 主办方导入名单 → 赛前领令牌"，所以提前用 cron 起 bot 时 `tournament_id` 很可能还是空的。
        # 这里改成**原地等待 + 明确日志**：一旦绑上就自动继续进场，不会空转退出、也不会刷栈。
        while True:
            try:
                await self._bootstrap()
                break
            except ApiExit as e:
                log.warning("[%s] %s —— 30s 后重试（等赛事把令牌绑上；期间不进任何对局）",
                            self.cfg.role, e)
                await asyncio.sleep(30)
        while True:
            try:
                t = await self._tournament()
            except ApiError as e:
                await self._retry_or_raise(e, "赛事状态")
                continue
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
        # 每个 running 阶段都是**新的一批 gid**（含阶段段标识），上一阶段的重试计数对它无意义
        # —— 不清就会跨场次一直累积。清在这里 = 每阶段重新给每桌 max_fails 次机会。
        self._fails.clear()
        while True:
            try:
                act = await self._active_games()
            except ApiError as e:
                # 打到一半的瞬断不能掀掉整局：这里抛出去 = 进程退出 = 10 桌全断线重连。
                await self._retry_or_raise(e, "活跃场列表")
                continue
            new = [g for g in act if g not in self._done_games]
            if not new:
                return
            log.info("[%s] 活跃场: %s", self.cfg.role, new)

            def _spawn(gid):
                # **每桌独立 policy 实例**：SmartV3Policy 带每桌状态（_forced_discard 等），
                # 10 桌共用一份会被别的桌串改（测试房早就是每桌新建，这里原来没有）。
                pl = GamePlayer(self.client, gid, type(self.policy)(), self.cfg)
                return asyncio.create_task(pl.run()), pl

            done, aband = await supervise_tables(_spawn, new, role=self.cfg.role,
                                                fails=self._fails)
            if aband:
                log.warning("[%s] %d 桌重试用尽被放弃：%s", self.cfg.role, len(aband),
                            sorted(aband))
            for gid in new:
                self._done_games.add(gid)
            if done:
                log.debug("[%s] 正常结束 %d 张", self.cfg.role, len(done))
            await asyncio.sleep(0.3)  # 给结算/加赛新场留一拍
