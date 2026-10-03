"""策略接口与无牌技基线策略（M1 连通性验证 / 基准对手）。

Action 约定（与 POST /api/games/{id}/action 一致）：
  {"action": "discard"|"chi"|"peng"|"gang"|"hu"|"pass", "tile": "...", ...}
"""
from __future__ import annotations

import os
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 仅类型提示，避免循环导入
    from hzbot.net.state import Board


@dataclass(frozen=True)
class HuCtx:
    """判胡点（本座刚摸/杠后补摸成 14-3M 胡）的决策上下文。

    供 ``Policy.decide_hu`` 判"现在就胡 vs 弃胡追番（打白/转形）"。
    conc14：摸后暗牌 id（14-3M，含刚摸那张）；melds：副露 dict 列表；
    pending_baotou：摸牌前是否为"摸任意即胡"（= 本胡是否爆头）；
    visible：34 已亮出计数；wall_remaining / tail：墙余量（轮次/风险粗估）。
    """

    conc14: tuple                      # 14-3M 暗牌 id（含白）
    melds: tuple
    pending_baotou: bool = False
    visible: tuple = ()
    wall_remaining: int = 0
    tail: int = 0
    catch_play: bool = False           # 本座是否处于“别家飘财/打白后的抓打圈”里（被圈者）
    drawn_white: bool = False          # 本次摸到的牌是否为白（财神）
    is_dealer: bool = False            # 本局本座是否为庄（庄胡×8，不赌 k1 投机追爆头）
    # 其余三家的副露副数（不含本座；顺序无所谓，只用来看"最多的一家"）。
    # 补杠不算新的一副（它是把已有的碰升格）。空 = 未知 → `max_opp_melds` 取 0（不拦）。
    # 用途：v5 §4 的 k1 追爆头门 —— 有人三副露及以上就别投机了（见 strategy/smart.py）。
    opp_melds: tuple = ()
    # 本座**累计飘数**（判胡点弃胡打白 / 普通打白，只要切后仍"摸任意即胡"就记一次）。
    # 用途：smart7 移植臂要把它喂给他的 `piao`（= 平台 `god.piao`）。
    # 默认 0 → 旧策略（未填该字段）行为逐字节不变。
    drift: int = 0
    # **未断动作链**（= 平台 `god.chain_count`）：飘与杠各 +1，打出任何非飘非杠的牌清零。
    # ``decide_hu`` 用它做链保护：已有链时不允许「弃胡摸切非白」把 ×2^链 抹掉。
    # 默认 0 → 未接线（旧策略/离线桩）行为不变。
    chain: int = 0
    # 刚摸那张的 id（`conc14` 里未必在末位，故显式带）；用于 pb 分支「摸切打哪张」。
    # 默认 None → 回落 `conc14[-1]`。
    drawn: int | None = None

    @property
    def max_opp_melds(self) -> int:
        """其余三家里最多的副露副数（未知 = 0）。"""
        return max(self.opp_melds) if self.opp_melds else 0

    @property
    def white_count(self) -> int:
        from hzbot.engine.tiles import BAI

        return sum(1 for x in self.conc14 if x == BAI)


class Policy:
    """一张桌/一个令牌的策略。decide 须快（出牌窗口 3s，目标 <300ms）。"""

    name = "base"
    # 摸牌后若本地引擎判胡：True=主动提交 hu；False=不胡（基准用，验证用）
    hu_on_win = True
    # 他人出牌时是否主动吃/碰/明杠
    claims = False
    # 自家回合摸到可杠（暗杠/补杠）是否执行
    gangs = False
    # 胡牌统计（按服务端 round_ended detail 记；多桌共享同一 policy 实例累计）
    stats = {"hu": 0, "seven": 0, "baotou": 0, "rounds_played": 0}

    def decide(self, board: "Board") -> dict | None:
        """给定权威快照，返回要提交的动作；无动作权 / 已处理过则 None。"""
        raise NotImplementedError

    def decide_hu(self, ctx: HuCtx):
        """判胡点询问：14-3M 已成胡时返回 "hu"（胡）或 {"action":"pass", "discard": tile_id}。

        pass = 弃胡追番：引擎不判胡，并把 discard 指定的牌打出（smart 打白追财飘时
        记一次"飘"动作、胡牌总番×2，见 docs/STRATEGY §0 动作链）。默认恒 "hu"——
        旧策略/hz/baseline/random 行为逐字节不变。带 EV 追番门的是 SmartV3Policy。
        """
        return "hu"

    def decide_claim(self, ctx) -> dict | None:
        """他人出牌窗口（可 碰/明杠/吃/过）：返回 claim 动作或 None。

        由引擎在副露窗口调用；默认 = 旧口径（碰/明杠，不吃），hz/baseline/random 沿用。
        """
        from hzbot.strategy.claim import legacy_claim

        return legacy_claim(ctx)

    def decide_gang(self, ctx) -> dict | None:
        """自家回合（摸后）杠决策：返回 {"kind": gang_an|gang_bu, "tile": code} 或 None。

        由引擎在自家杠链调用；默认 = 旧口径（暗杠>补杠，取引擎序首候选）。
        """
        from hzbot.strategy.claim import legacy_gang

        return legacy_gang(ctx)

    # 可选回调（由 game_loop 调用）
    def on_game_start(self, gid: str, cfg) -> None:  # pragma: no cover
        pass

    def on_game_end(self, gid: str, info: dict | None) -> None:  # pragma: no cover
        pass


class BaselinePolicy(Policy):
    """复制最小 Bot 的无策略行为：出牌打手牌第一张（抓打圈打刚摸的），窗口一律过。

    已知可胡也不会主动胡（依赖服务端出牌超时自动胡兜底）——仅供链路验证/基准。
    """

    name = "baseline"
    hu_on_win = False

    def decide(self, board: "Board") -> dict | None:
        if board.is_my_turn():
            if board.catch_play and board.drawn_tile:
                return {"action": "discard", "tile": board.drawn_tile}
            hand = board.my_hand
            if hand:
                return {"action": "discard", "tile": hand[0]}
            return None  # 无手牌异常态：等超时兜底
        if board.in_window():
            return {"action": "pass", "tile": ""}
        return None


class TsumogiriPolicy(Policy):
    """极简摸切：刚摸就打（抓打圈同理）、不吃/碰/杠/胡，决策近零。

    网络行为诊断用：给“其余席位”填一个不做任何牌技决策、动作最少的占位 bot，
    用来隔离观测单个真实 smart 账号 10 并发的表现。
    """

    name = "tsumogiri"
    hu_on_win = False

    def decide(self, board: "Board") -> dict | None:
        if board.drawn_tile:                     # 摸切：摸啥打啥
            return {"action": "discard", "tile": board.drawn_tile}
        hand = list(board.my_hand or [])
        if hand:                                  # 无摸（庄开/副露后）：打最后一张
            return {"action": "discard", "tile": hand[-1]}
        return None


class RandomPolicy(Policy):
    """基准：出牌随机挑一张（catch_play 只能打刚摸的），窗口过。"""

    name = "random"
    hu_on_win = False

    def decide(self, board: "Board") -> dict | None:
        if board.is_my_turn():
            if board.catch_play and board.drawn_tile:
                return {"action": "discard", "tile": board.drawn_tile}
            hand = board.my_hand
            if hand:
                return {"action": "discard", "tile": random.choice(hand)}
            return None
        if board.in_window():
            return {"action": "pass", "tile": ""}
        return None
