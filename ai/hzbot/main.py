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
from hzbot.strategy.smart import (SmartPolicy, SmartV3Policy, SmartV5NoDrift,
                                  SmartV5NoK1, SmartV5NoSevenDiscard,
                                  SmartV5NoSevenLock, SmartV5NoTanki, SmartV5Policy,
                                  SmartV6No1, SmartV6No2, SmartV6No3, SmartV6No4,
                                  SmartV6No5, SmartV6No6, SmartV6No7, SmartV6No8,
                                  SmartV6No9, SmartV6Policy, SmartV8BandFarAll,
                                  SmartV8BandFarNear, SmartV8GoodShape,
                                  SmartV8GoodShapeLate, SmartV8GoodShapeNear,
                                  SmartV8GoodShapeNoBand,
                                  SmartV8NoKeepPairTenpai,
                                  SmartV8NoKeepPair, SmartV8NoRatio, SmartV8Policy)

POLICIES: dict[str, type[Policy]] = {
    "baseline": BaselinePolicy,
    "random": RandomPolicy,
    "tsumogiri": TsumogiriPolicy,   # 摸切占位（诊断用：单 smart 账号隔离实验）
    # 策略族统一命名：smart1(原 hz) / smart2(原 smart) / smart3 / smart4(+mortal)
    "smart1": HzPolicy,
    "smart2": SmartPolicy,
    "smart3": SmartV3Policy,
    # smart5（v3 + 5 条 v5 策略）与其消融臂；无 torch 依赖，可直接注册
    "smart5": SmartV5Policy,
    "smart5n7": SmartV5NoSevenLock,     # 关 §1 七对保护
    "smart5d7": SmartV5NoSevenDiscard,  # 关 §2 七对存量弃牌
    "smart5tk": SmartV5NoTanki,         # 关 §3 听牌单骑转化
    "smart5k1": SmartV5NoK1,            # 关 §4 k1 分档门
    "smart5df": SmartV5NoDrift,         # 关 §5 爆头听飘财副露
    # smart6（v3 + 九条 Astra-0 复盘结论，每条一个独立开关）与其消融臂
    "smart6": SmartV6Policy,
    "smart6n1": SmartV6No1,             # 关 §1 非听牌同级副露
    "smart6n2": SmartV6No2,             # 关 §2 吃法跨吃法比较
    "smart6n3": SmartV6No3,             # 关 §3 对子权重
    "smart6n4": SmartV6No4,             # 关 §4 早旬暗刻留手
    "smart6n5": SmartV6No5,             # 关 §5 刻子加价
    "smart6n6": SmartV6No6,             # 关 §6 碰门
    "smart6n7": SmartV6No7,             # 关 §7 七对/豪七
    "smart6n8": SmartV6No8,             # 关 §8 自持关联张
    "smart6n9": SmartV6No9,             # 关 §9 早旬弃胡
    # smart8（v6 的副露/杠/判胡 + 全新弃牌**主键链**；ΔE=HZ_V8_BAND）
    # 设计/诊断/真服实测见 ai/docs/DISCARD_CHAIN.md
    "smart8": SmartV8Policy,
    "smart8np": SmartV8NoKeepPair,      # 关 §18/E2 保对二择（消融臂）
    "smart8bf": SmartV8BandFarAll,      # 开 E1 非听牌放宽 ΔE 带（**已被语料否决**，仅对照）
    "smart8nr": SmartV8NoRatio,         # 关 E3 听牌损听口换爆头（消融臂）
    "smart8nt": SmartV8NoKeepPairTenpai,  # 关「听牌态保对二择」（默认已开，消融臂）
    "smart8gs": SmartV8GoodShape,       # 开「进张损失≤2 时按两面进张排序」（H4 课题对照臂）
    "smart8gl": SmartV8GoodShapeLate,   # 同上，但形状键挪到 cut_loss **之后**（更弱）
    "smart8gs1": SmartV8GoodShapeNear,  # 同上，但只在 best==1 生效（更窄）
    "smart8bn": SmartV8BandFarNear,     # 只在 best==1 扩带、**不给形状键**（对照臂）
    "smart8g0": SmartV8GoodShapeNoBand,  # 只开形状键、**不动带**（隔离形状键本身）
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
    # 注意：策略开关（HZ_NO_CHI / HZ_NO_CHASE / HZ_NO_BAOTOU）**都是类级读 env**，
    # 不要在这里改成实例属性 —— 每桌重建用 `type(policy)()`，实例级设置会被丢掉。
    return POLICIES[name]()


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
        from hzbot.net.supervise import supervise_tables

        def _spawn(gid):
            # 每桌独立 policy 实例：决策(可能含 mortal 咨询)可在线程并发，互不共享状态
            pl = GamePlayer(self.client, gid, type(self.policy)(), self.cfg)
            return asyncio.create_task(pl.run()), pl

        # 逐桌监督（与锦标赛/自由对战共用一份）：异常立即重连 + 心跳兜底，不再只是 try/except 吞掉
        _fin, _aband = await supervise_tables(_spawn, new, role=self.cfg.role,
                                             fails=self._fails)
        if _aband:
            log.warning("[%s] %d 桌重试用尽被放弃：%s", self.cfg.role, len(_aband),
                        sorted(_aband))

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
