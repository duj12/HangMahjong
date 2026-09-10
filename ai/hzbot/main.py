"""命令行入口。

用法示例（在 ai/ 下，conda 环境 hzbot）：
  python -m hzbot.main tournament --token <TOKEN> --role 青龙 --policy baseline
  python -m hzbot.main selfplay --policy baseline --rounds 3
  python -m hzbot.main selfplay --policies 青龙=hz,白虎=baseline,朱雀=baseline,玄武=random --rounds 5

令牌来源：--token（单令牌）或 tokens.json（selfplay，默认 ai/tokens.json）。
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from hzbot.config import PlayerConfig, load_tokens
from hzbot.net.http import Client
from hzbot.net.lifecycle import TERMINAL, TournamentBot
from hzbot.strategy.base import BaselinePolicy, Policy, RandomPolicy, TsumogiriPolicy
from hzbot.strategy.hz import HzPolicy
from hzbot.strategy.smart import SmartPolicy, SmartV3Policy

POLICIES: dict[str, type[Policy]] = {
    "baseline": BaselinePolicy,
    "random": RandomPolicy,
    "tsumogiri": TsumogiriPolicy,   # 摸切占位（诊断用：单 smart 账号隔离实验）
    # 策略族统一命名：smart1(原 hz) / smart2(原 smart) / smart3 / smart4(+mortal)
    "smart1": HzPolicy,
    "smart2": SmartPolicy,
    "smart3": SmartV3Policy,
    # 旧名兼容别名
    "hz": HzPolicy,
    "smart": SmartPolicy,
    # smart4 / smart4p（mortal 弃牌顾问）走 _build_policy 惰性 import——需要 torch/riichi
}

log = logging.getLogger("hzbot.main")


def _build_policy(name: str) -> Policy:
    if name in ("smart4", "smart4p"):
        from hzbot.strategy.smart import SmartV4Policy, SmartV4PolicyNet  # 惰性

        return (SmartV4PolicyNet if name == "smart4p" else SmartV4Policy)()
    if name not in POLICIES:
        raise SystemExit(f"未知策略: {name}（可选 {list(POLICIES) + ['smart4', 'smart4p']}）")
    pol = POLICIES[name]()
    # 线上真服 chi 载荷未对拍前，可用 HZ_NO_CHI=1 临时关掉 smart2/smart3 的吃（避免每吃 409）。
    if name in ("smart", "smart2", "smart3") and os.environ.get("HZ_NO_CHI"):
        pol.enable_chi = False
    return pol


def _logger(debug: bool):
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)-5s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # httpx 默认把每个请求打 INFO，噪音太大 → 只留 WARNING
    for noisy in ("httpx", "httpcore", "hpack"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class TestRoomLoop(TournamentBot):
    """测试房增强：跑完整轮次后自动再 ready 开下一轮。

    stop_after_rounds 以「房间轮次」计数（一轮 = 该轮 M 场并行打完、status 回 finished），
    不是单局数——M 场是同一轮并行发起的。None = 照基类直到终态退出。
    """

    def __init__(self, cfg, client, policy, stop_after_rounds: int | None):
        super().__init__(cfg, client, policy)
        self.rounds_done = 0
        self.stop_after_rounds = stop_after_rounds
        self._in_round = False  # 是否刚经历过 running（用来给「本轮由我打完」计数）

    async def _harvest_running(self):
        """并发打当前所有活跃场（一轮 M 桌并行）。"""
        act = await self._active_games()
        new = [g for g in act if g not in self._done_games]
        if not new:
            return
        log.info("[%s] 本轮活跃场 %d 张", self.cfg.role, len(new))
        for gid in new:
            self._done_games.add(gid)

        from hzbot.net.game_loop import GamePlayer

        async def _one(gid):
            # 单桌守护：异常退出就重连续打同一 game，绝不中途撒手让席位被服务端代打。
            for attempt in range(5):
                try:
                    # 每桌独立 policy 实例：决策(可能含 mortal 咨询)可在线程并发，互不共享状态
                    pol = type(self.policy)()
                    await GamePlayer(self.client, gid, pol, self.cfg).run()
                    return
                except Exception as e:  # noqa: BLE001 —— 单桌异常不拖垮其它桌
                    log.warning("[%s] %s 单桌异常(第 %d 次) %r，2s 后重连续打",
                                self.cfg.role, gid, attempt + 1, e)
                    await asyncio.sleep(2.0)
            log.error("[%s] %s 单桌重连 5 次仍失败，放弃该桌", self.cfg.role, gid)

        await asyncio.gather(*(_one(g) for g in new))

    async def run(self):
        if not self.stop_after_rounds:
            return await super().run()
        while True:
            await self._maybe_bootstrap()
            t = await self._tournament()
            status = t["status"]
            kind = (self.cfg.rules or {}).get("config", {}).get("Kind", "")
            log.info("[%s] status=%s 轮次=%d/%s", self.cfg.role, status,
                     self.rounds_done, self.stop_after_rounds)
            if status == "running":
                self._in_round = True
                await self._harvest_running()
            elif status == "finished":
                # 我参与的这一轮若刚打完则计数；room 一开始就 finished（历史遗留）不计数
                if self._in_round:
                    self.rounds_done += 1
                    self._in_round = False
                    self._done_games.clear()
                    log.info("[%s] 第 %d 轮完成", self.cfg.role, self.rounds_done)
                    if self.rounds_done >= self.stop_after_rounds:
                        log.info("[%s] 已达目标轮次，退出", self.cfg.role)
                        return
                if kind == "test":
                    await self._register_and_ready(t)  # 4 令牌再各 ready 开下一轮
                    await asyncio.sleep(1.0)
                else:
                    log.info("[%s] 锦标赛终态 %s，退出", self.cfg.role, status)
                    return
            elif status in TERMINAL:
                log.info("[%s] 锦标赛终态 %s，退出", self.cfg.role, status)
                return
            elif status == "registering":
                await self._register_and_ready(t)
                # 别死循环打 register/ready POST（多人未齐前每轮一次即够，空转等推进）
                await asyncio.sleep(1.0)
            elif status == "stage_open":
                if t.get("qualified"):
                    await self._try_ready(t, "资格确认")
            else:  # stage_done / finished(未经历 running)：等推进
                await asyncio.sleep(1.0)

    async def _maybe_bootstrap(self):
        if not self.cfg.tournament_id:
            await self._bootstrap()


async def _run_one(cfg: PlayerConfig, policy: Policy, stop_after_rounds: int | None):
    client = Client(cfg.server, cfg.token)
    bot = TestRoomLoop(cfg, client, policy, stop_after_rounds)
    try:
        await bot.run()
    finally:
        await client.close()
    log.info("[%s] 战绩 stats=%s", cfg.role, policy.stats)
    return cfg.role, bot.rounds_done


async def _cmd_tournament(args):
    cfg = PlayerConfig(args.token, args.role)
    await _run_one(cfg, _build_policy(args.policy), None)


async def _cmd_selfplay(args):
    tokens = load_tokens(args.tokens)
    if not tokens:
        raise SystemExit(f"{args.tokens} 里没有有效令牌")
    policy_map = dict(p.split("=", 1) for p in (args.policies or []) if "=" in p)
    roles = args.roles or list(tokens.keys())
    tasks = []
    for role in roles:
        if role not in tokens:
            raise SystemExit(f"tokens.json 里没有角色 {role}")
        pol_name = policy_map.get(role, args.policy)
        tasks.append(_run_one(PlayerConfig(tokens[role], role), _build_policy(pol_name),
                              args.rounds))
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            log.error("某角色异常退出: %r", r)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hzbot", description="杭州麻将对战平台 AI")
    ap.add_argument("--debug", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_t = sub.add_parser("tournament", help="单个令牌跑完整锦标赛（多阶段）")
    p_t.add_argument("--token", required=True)
    p_t.add_argument("--role", default="bot")
    p_t.add_argument("--policy", default="baseline")
    p_t.set_defaults(func=_cmd_tournament)

    p_s = sub.add_parser("selfplay", help="tokens.json 里多个令牌在测试房对练")
    p_s.add_argument("--tokens", default="tokens.json")
    p_s.add_argument("--policy", default="baseline", help="所有角色的默认策略")
    p_s.add_argument("--policies", nargs="*", default=[], help="role=policy 覆盖")
    p_s.add_argument("--roles", nargs="*", default=[], help="只跑这些角色（默认全部）")
    p_s.add_argument("--rounds", type=int, default=1, help="每个令牌完成的局数（测试房自动开下一轮）")
    p_s.set_defaults(func=_cmd_selfplay)

    args = ap.parse_args(argv)
    _logger(args.debug)
    asyncio.run(args.func(args))


if __name__ == "__main__":
    main()
