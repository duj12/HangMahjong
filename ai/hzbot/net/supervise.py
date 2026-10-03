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
import os
import time

from hzbot.net.http import ApiError

log = logging.getLogger("hzbot.supervise")

# 瞬时故障（连接层/网关）——**不按逻辑错误判死**。
# 依据 2026-09-14 整夜轮：09:21 一次 HTTP 502 突发把房 `a_6ec63610e4c6` 的 b0~b9
# **十桌全部判死**；10:18 一次约 2.5 分钟的断网（`HTTP 0 NETWORK`）又判死 2 桌。
# 而 502/断网都是**瞬时的、外部的**，用「逻辑错误」的放弃策略处理是错的 ——
# 网络恢复后那些桌也不会接回来，本局剩下的手数全被服务端代打（对手白赢分）。
# 全夜 12 桌因此报废，占该夜局数的 ~3%。
_TRANSIENT = frozenset({0, 502, 503, 504})   # 0 = 连接层错误（见 net/http.ApiError）
_RETRY_BASE = float(os.environ.get("HZ_RETRY_BASE", "1.0"))
_RETRY_CAP = float(os.environ.get("HZ_RETRY_CAP", "8.0"))
# 开局 10 桌**错峰启动**间隔（秒）。为什么需要：真服探针（2026-10-03 房 a_ccf3d2cfa7f7）
# 显示瓶颈全在**令牌桶排队**（`GET_conc` 恒 0，`GET_bucket` 开局 p90 1.1s / p99 2.1s），
# 因为 10 桌在同一个瞬间各自拉一次全量快照（`seq=0`，最贵的一发）+ 建 SSE 连接，
# 而桶容量只有 1（`TOTAL_BURST`）。排队让"开局第一手"的摄入闭环拉到 ~2.1s，
# 3s 出牌窗被吃掉 → 服务端代打（两轮各 1 次，都落在某桌第一手）。
# 0 = 关（回旧行为）。
_START_STAGGER = float(os.environ.get("HZ_TABLE_STAGGER", "0"))   # 默认关（2026-10-03：未验证出收益，先回到基线变量集）


async def supervise_tables(spawn, gids, *, role: str, fails: dict[str, int],
                           max_fails: int = 5, heartbeat: float = 60.0,
                           poll_secs: float = 15.0,
                           max_transient_fails: int = 240) -> tuple[set[str], set[str]]:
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
    retry_at: dict[str, float] = {}       # gid → 下次重连时刻（瞬时故障的退避）

    def _spawn(gid: str):
        tk, pl = spawn(gid)
        live[tk] = (gid, pl)
        return tk

    def _respawn_after(gid: str, delay: float):
        """延迟 delay 秒后重连。瞬时故障必须**有退避**：502 是秒回的，无退避地狂重试
        会变成请求放大（把整个会话的 429 打爆），反而拖垮其它桌的窗口。"""
        if delay <= 0:
            pending.add(_spawn(gid))
        else:
            retry_at[gid] = time.monotonic() + delay

    done: set[str] = set()
    abandoned: set[str] = set()
    # ★ 错峰启动：**每桌之间**隔 `HZ_TABLE_STAGGER` 秒再起下一桌
    #（10 桌 → 最后一桌晚 (10−1)×0.15 ≈ 1.35s；⚠️ 别写成 `sleep(stagger*i)` 累加，
    #  那会让最后一桌等到 Σi×0.15 ≈ 6.8s）。
    # 收益是"每桌的首发快照都不用在桶里排队"，代价只是最后一桌晚 ~1.3s 进入——而房间是
    # 我们入席后才开打的，这点延迟不影响服务端计时（每一局自己的时钟不变）。
    pending: set = set()
    for _i, _g in enumerate(sorted(gids)):
        if _START_STAGGER and _i:
            await asyncio.sleep(_START_STAGGER)
        pending.add(_spawn(_g))
    while pending or retry_at:
        now = time.monotonic()                       # 到点的退避重连
        for _g in [g for g, t in retry_at.items() if t <= now]:
            del retry_at[_g]
            pending.add(_spawn(_g))
        if not pending:
            await asyncio.sleep(min(poll_secs, max(0.02, min(retry_at.values()) - time.monotonic())))
            continue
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
            transient = isinstance(exc, ApiError) and exc.status in _TRANSIENT
            if transient and fails[gid] < max_transient_fails:
                # 瞬时故障：退避（1→2→4→8s 封顶）后继续重连，**不判死**。
                # 一次 2.5 分钟断网过去会在第 5 次就烧完上限、把桌永久报废 —— 现在会一直
                # 重连到网络恢复（恢复后一次 ~1s 的快照重同步就能接着打）。
                delay = min(_RETRY_BASE * (2 ** (fails[gid] - 1)), _RETRY_CAP)
                log.warning("[%s] %s 瞬时故障(HTTP %s) → %.1fs 后重连（第 %d 次）: %r",
                            role, gid, exc.status, delay, fails[gid], exc)
                _respawn_after(gid, delay)
            elif fails[gid] >= max_fails:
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
