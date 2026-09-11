"""smart1（原 hz）—— v1/MVP 主策略：判胡即胡；出牌用保财神的启发式（非向听感知）。

改名：hz → smart1（与 smart2/smart3/smart4 同族命名）；`HzPolicy` 保留为兼容别名。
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
from hzbot.strategy.seven import pick_discard_seven, seven_committed, seven_guard_on


class Smart1Policy(Policy):
    name = "smart1"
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
                # 承诺做七对（门清且形态到阈值）→ 用护对子的七对出牌，否则普通启发式
                meld = bool(getattr(board, "melds", None)) or bool(getattr(board, "my_melds", None))
                if not meld and seven_guard_on() and seven_committed(hand_ids):
                    d = pick_discard_seven(hand_ids)
                else:
                    d = pick_discard(hand_ids)
                return {"action": "discard", "tile": ids2codes([d])[0]}
            return None
        # 碰/吃/明杠窗口：MVP 不 claim（窗口固定走满，服务端自动推进）
        return None


# 兼容别名：旧代码/历史 import HzPolicy 仍可用
HzPolicy = Smart1Policy
