"""自由对战（自动匹配 kind=auto）——`/api/match` 入席 + 复用现有 net/GamePlayer 打完。

与锦标赛/测试房不同：自由对战**不是**报名某个锦标赛，而是用**全局 token**（`POST /api/users`
注册所得，`/api/me` 的 tournament_id 为空串）调 `POST /api/match` 入席；满 4 人即开
**M=10 场并发 × 每场 Rounds=8 局**，打完 settle→finished（~60s 宽限）自动关停。想再打重跑本脚本。

用法（conda env hzbot，在 ai/ 下）：
    python -m hzbot.main_free --token <全局token> --policy smart3
    python -m hzbot.main_free --tokens tokens_free.json --policy smart3   # tokens 里可多个全局 token
    HZ_SERVER=https://10.240.169.190:18080 python -m hzbot.main_free --token ... --policy smart3

入席后可用同一全局 token 跑任意次会话（每次新调 /api/match 即新房）；令牌放 tokens_free.json
（已 gitignore）。
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from hzbot.config import PlayerConfig, load_tokens
from hzbot.net.http import ApiError, Client
from hzbot.net.game_loop import GamePlayer
from hzbot.strategy.base import Policy

log = logging.getLogger("hzbot.free")


def _build_policy(name: str) -> Policy:
    from hzbot.main import _build_policy as _bp  # 复用主入口的策略注册
    return _bp(name)


async def _free_session(cfg: PlayerConfig, policy: Policy):
    """一次自由对战会话：/api/match 入席 → 轮询 my_games → 打完所有活跃场。"""
    client = Client(cfg.server, cfg.token)
    try:
        # 全局 token 校验（tournament_id 应为空串）
        me = await client.get("/api/me")
        if me.get("tournament_id"):
            raise SystemExit(f"[{cfg.role}] 这是报名令牌(绑定 {me['tournament_id']})，自由对战需全局 token")
        # 入席（缺省 body = 不限上限，最省事；body 显式上限 < 服务默认 M=10/R 需 ≥ 默认）
        try:
            rid = await _match(client, cfg.role)
        except ApiError as e:
            raise SystemExit(f"[{cfg.role}] /api/match 失败 {e.status} {e.code}: {e.body}")
        cfg.tournament_id = rid
        log.info("[%s] 自由对战入席 room=%s", cfg.role, rid)
        await _dump_config(client, cfg, rid)

        done: set[str] = set()
        fails: dict[str, int] = {}      # 单桌失败计数（限次放弃，避免死桌空转）
        idle = 0
        while True:
            t = await client.get(f"/api/tournaments/{rid}")
            status = t.get("status")
            gids = _my_games(t)
            new = [g for g in gids if g not in done]
            if status in ("finished", "closed", "void"):
                log.info("[%s] 会话结束 status=%s，已打 %d 场", cfg.role, status, len(done))
                return
            if status == "running" and new:
                idle = 0
                log.info("[%s] 本会话 %d 场并发开打", cfg.role, len(new))
                players = [GamePlayer(client, g, _fresh(policy), cfg) for g in new]
                # 单桌异常**不拖垮其余桌**：原先直接 gather（无 return_exceptions），一桌网络抖动
                # → 整轮 10 桌随 gather 一起死（实测会话只挂一桌 Server disconnected，9 桌陪葬，
                # 且服务端随后不可达，18 轮全部空转烧完）。
                # 失败桌**不记入 done** → 下一轮循环发现它仍在 my_games 里 → 自动重连重跑。
                results = await asyncio.gather(*(p.run() for p in players),
                                               return_exceptions=True)
                for gid, r in zip(new, results):
                    if isinstance(r, BaseException):
                        fails[gid] = fails.get(gid, 0) + 1
                        if fails[gid] >= 5:
                            done.add(gid)        # 重试 5 次仍失败 → 放弃本桌，别空转
                            log.error("[%s] %s 连续 %d 次异常，放弃本桌: %r",
                                      cfg.role, gid, fails[gid], r)
                        else:
                            log.error("[%s] %s 单桌异常退出（其余桌继续，稍后自动重连): %r",
                                      cfg.role, gid, r)
                    else:
                        done.add(gid)
            else:
                idle += 1
                if idle % 15 == 0:
                    log.info("[%s] 等待中 status=%s（等满 4 人开局 / 等结算）", cfg.role, status)
            await asyncio.sleep(2.0)
    finally:
        await client.close()


def _fresh(policy: Policy) -> Policy:
    """每场独立策略实例（与 main._harvest_running 同口径，避免多场共享状态）。"""
    return type(policy)()


def _my_games(t: dict) -> list[str]:
    out = []
    for g in (t.get("my_games") or []):
        gid = g.get("game_id") if isinstance(g, dict) else g
        if gid:
            out.append(gid)
    return out


async def _match(client: Client, role: str) -> str:
    """POST /api/match 入席；等待期幂等返回同房，故失败可短重试。"""
    last = None
    for _ in range(10):
        try:
            r = await client.post("/api/match")
            rid = r.get("room_id")
            if rid:
                log.info("[%s] match → room=%s config=%s round=%s",
                         role, rid, r.get("config"), r.get("round_no"))
                return rid
        except ApiError as e:
            last = e
            if e.status in (409,) and e.code in ("MATCH_BUSY", "MATCH_LIMIT_REACHED"):
                log.info("[%s] match 暂不可入席 %s，%.0fs 后重试", role, e.code, 6.0)
            elif e.status == 404 and e.code == "NO_ROOM_AVAILABLE":
                raise
            else:
                log.warning("[%s] match 异常 %s %s，重试", role, e.status, e.code)
        await asyncio.sleep(6.0)
    raise last or ApiError(0, {"error": "MATCH_FAILED"})


async def _dump_config(client: Client, cfg: PlayerConfig, rid: str):
    try:
        t = await client.get(f"/api/tournaments/{rid}")
        cfg.rules = {"config": t.get("config")}
        log.info("[%s] 房配置 %s", cfg.role, t.get("config"))
    except Exception as e:  # noqa: BLE001
        log.warning("[%s] 拉房配置失败: %s", cfg.role, e)


async def _run_one(cfg: PlayerConfig, policy: Policy):
    """跑一轮会话；异常（网络中断/服务端不可达等）**自动重开会话**，指数退避封顶 120s。

    会话正常结束（status=finished/closed/void）才返回。SystemExit（令牌/入席等永久性
    问题）不重试，直接上抛。
    """
    backoff = 10.0
    while True:
        try:
            await _free_session(cfg, policy)
            break
        except Exception as e:  # noqa: BLE001 网络/服务端异常 → 重开会话，不让整轮白跑
            log.warning("[%s] 会话异常（%s: %r），%.0fs 后自动重开会话",
                        cfg.role, type(e).__name__, e, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 120.0)
    log.info("[%s] 战绩 stats=%s", cfg.role, policy.stats)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hzbot-free", description="杭州麻将 自由对战(自动匹配) bot")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--token", help="单个全局 token")
    ap.add_argument("--tokens", default="tokens_free.json", help="全局 token 文件（role→token）")
    ap.add_argument("--policy", default="smart3")
    ap.add_argument("--policies", nargs="*", default=[], help="role=policy 覆盖")
    ap.add_argument("--role", default="bot")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)-5s %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stdout)
    policy_map = dict(p.split("=", 1) for p in (args.policies or []) if "=" in p)
    if args.token:
        pairs = [(args.role, args.token)]
    else:
        toks = load_tokens(args.tokens)
        pairs = list(toks.items())
    if not pairs:
        raise SystemExit("没有可用全局 token（--token 或 tokens_free.json）")

    async def _all():
        tasks = [_run_one(PlayerConfig(tok, role), _build_policy(policy_map.get(role, args.policy)))
                 for role, tok in pairs]
        res = await asyncio.gather(*tasks, return_exceptions=True)
        for r in res:
            if isinstance(r, BaseException):
                log.error("会话异常退出: %r", r)

    asyncio.run(_all())


if __name__ == "__main__":
    main()
