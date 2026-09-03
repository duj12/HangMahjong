"""hz —— MVP 主策略：判胡即胡；出牌用保财神的启发式；暂不吃碰杠（M3 后迭代加入）。

规则要点（影响决策）：
- 只自摸可胡：仅当「本座摸牌后（drawn_tile 非空）且 14 张结构成胡」才提交 hu。
- 抓打圈（god.catch_play）：只能打刚摸的牌（含主动出白后的那圈）。
- 弃胡/财飘/杠链 = 高阶赌博，MVP 不做（宁可稳胡）。
"""
from __future__ import annotations

from hzbot.engine.hu import win_from_state
from hzbot.engine.tiles import ids2codes, parse
from hzbot.strategy.base import Policy
from hzbot.strategy.discard import pick_discard


class HzPolicy(Policy):
    name = "hz"
    claims = True   # 他人出牌吃/碰/明杠
    gangs = True    # 自家回合暗杠/补杠（加速+杠上花链）

    def decide(self, board):
        if board.is_my_turn():
            hand_ids = parse(board.my_hand)
            if board.drawn_tile is not None and len(hand_ids) == 14:
                if win_from_state(hand_ids, board.my_melds):
                    return {"action": "hu", "tile": board.drawn_tile}
            if board.catch_play and board.drawn_tile:
                return {"action": "discard", "tile": board.drawn_tile}
            if hand_ids:
                d = pick_discard(hand_ids)
                return {"action": "discard", "tile": ids2codes([d])[0]}
            return None
        # 碰/吃/明杠窗口：MVP 不 claim（窗口固定走满，服务端自动推进）
        return None
