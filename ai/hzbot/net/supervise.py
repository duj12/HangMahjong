"""逐桌任务监督（三个在线模式共用）——某桌一结束就**立刻**处理，不等其余桌。

**为什么必须这样**：`asyncio.gather(..., return_exceptions=True)` 要等**所有**桌结束才暴露
异常。中途死掉的那桌在本会话余下的时间里完全静默 —— 我们不提交、服务端只能每手 timeout
代打，表现为**"一直摸切"**。实测 2026-09-12 房 `a_7ddc43630682` 的 b1 桌：17:33:32 最后一次
成功弃牌后连 HTTP 请求都没有了，5 分钟后（会话结束体检时）才发现；同一会话里 `_submit` 对
5xx 仍 `raise` 是打死它的直接原因（已在 game_loop 修掉）。

本模块把"逐桌监督 + 异常立即重连 + 心跳兜底"收敛成一份，锦标赛/测试房/自由对战共用，
避免像 `5c75a0a` 那样只修好一处、另一处照旧。
"""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger("hzbot.supervise")


async def supervise_tables(spawn, gids, *, role: str, fails: dict[str, int],
                           max_fails: int = 5, heartbeat: float = 60.0,
                           poll_secs: float = 15.0) -> tuple[set[str], set[str]]:
    """并发跑 ``gids`` 的每张桌，并**逐桌监督**。

    ``spawn(gid) -> (task, player)``：由调用方决定怎么建（policy 实例等）；``player`` 只用于
    心跳读 ``_last_seen``。

    返回 ``(finished, abandoned)``：
    - ``finished``：正常打完（终局返回）的 gid；
    - ``abandoned``：异常重试用尽、**已放弃**的 gid。
    两者都表示"这桌不用再管了"，但含义不同 —— 调用方别把它们一起当"打完了"统计
    （旧版把两者混在一个集合里，调用方打印"已打 N 场"时会把**放弃的桌**也算进去）。

    每 ``poll_secs`` 扫一次心跳：某桌超过 ``heartbeat`` 秒没让主循环转一圈
    （``GamePlayer._last_seen``）就告警 —— 这是"活着但僵死"这种未知死法的兜底。
    """
    live: dict[asyncio.Task, tuple] = {}

    def _spawn(gid: str):
        tk, pl = spawn(gid)
        live[tk] = (gid, pl)
        return tk

    done: set[str] = set()
    abandoned: set[str] = set()
    pending = {_spawn(g) for g in gids}
    while pending:
        fin, pending = await asyncio.wait(pending, timeout=poll_secs,
                                          return_when=asyncio.FIRST_COMPLETED)
        for tk in fin:
            gid, _pl = live.pop(tk)
            if tk.cancelled():
                # `Task.exception()` 对**被取消**的 task 会 raise CancelledError —— 不守卫的话
                # 监督器自己会被打挂（当前仓库没人取消桌级 task，但外层取消/将来新增取消都可能）。
                log.warning("[%s] %s 桌任务被取消（不再重连）", role, gid)
                abandoned.add(gid)
                continue
            exc = tk.exception()
            if exc is None:
                done.add(gid)                     # 正常打完（终局返回）
                continue
            fails[gid] = fails.get(gid, 0) + 1
            if fails[gid] >= max_fails:
                abandoned.add(gid)                # 重试用尽 → 放弃本桌，别空转
                log.error("[%s] %s 连续 %d 次异常，放弃本桌: %r", role, gid, fails[gid], exc)
            else:
                log.error("[%s] %s 单桌异常退出 → 立即重连（第 %d/%d 次）: %r",
                          role, gid, fails[gid], max_fails, exc)
                pending.add(_spawn(gid))
        for tk in list(pending):                  # 心跳：活着但僵死 → 取消并重连
            if tk not in live:
                continue
            gid, pl = live[tk]
            gap = time.monotonic() - getattr(pl, "_last_seen", 0)
            if gap <= heartbeat:
                continue
            # **只告警是不够的**：僵死的桌会一直卡到本局结束，期间服务端每手 3s 超时代打
            # —— 正是监督层要防的「一直摸切」，可旧写法只 `log.warning` + 重置计时器。
            # 实测 2026-09-13 通宵轮：`a_959df2718951_r1_b4_t0` 连告警 7 次（15:02→15:11，
            # 每 60~74s 一次）、期间代打 4 次，一直卡到本局打完才自己缓过来。
            # 现在与「任务抛异常」走同一条自愈路径：计一次 fails → 取消 → 重连。
            fails[gid] = fails.get(gid, 0) + 1
            pending.discard(tk)
            live.pop(tk, None)
            tk.cancel()
            if fails[gid] >= max_fails:
                abandoned.add(gid)
                log.error("[%s] %s 心跳僵死 %.0fs 且重试用尽（%d/%d）→ 放弃本桌",
                          role, gid, gap, fails[gid], max_fails)
            else:
                log.warning("[%s] %s 心跳僵死 %.0fs（任务未结束）→ 取消并重连（%d/%d）",
                            role, gid, gap, fails[gid], max_fails)
                pending.add(_spawn(gid))
    return done, abandoned
