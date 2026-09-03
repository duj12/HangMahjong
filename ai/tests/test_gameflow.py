"""game_loop 本地记账/吃碰杠/抓打圈 逻辑单测（假客户端，不打真服）。"""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from hzbot.net.game_loop import GamePlayer, _Turn
from hzbot.strategy.hz import HzPolicy


class FakeClient:
    """记录 post；get 抛错以防误用（本测试只走成功路径）。"""

    def __init__(self):
        self.posted = []

    async def post(self, path, body):
        self.posted.append(body)
        return {}

    async def get(self, path, **kw):
        raise AssertionError("本测试不应触发快照拉取")


def mk_player(hand_codes, melds=None):
    cfg = SimpleNamespace(role="测", rules={"config": {"M": 2}})
    p = GamePlayer(FakeClient(), "g1", HzPolicy(), cfg)
    p.seat = 0
    p.round_no = 1
    p.hand = list(hand_codes)
    p.melds = list(melds or [])
    return p


class GangPlanTest(unittest.TestCase):
    def test_plan_an_gang_when_four_of_kind(self):
        hand = ["1w", "1w", "1w", "1w", "2w", "3w", "4w", "5w", "6w",
                "7w", "8w", "9w", "1b", "中"]
        p = mk_player(hand)
        t = _Turn(hand, "中", False, [])
        self.assertEqual(p._plan_action(t), {"action": "gang", "tile": "1w"})

    def test_plan_bu_gang_after_peng(self):
        melds = [{"kind": "peng", "tiles": ["5b", "5b", "5b"]}]
        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                "5b", "1t", "2t", "3t", "东"]
        p = mk_player(hand, melds)
        t = _Turn(hand, "东", False, melds)
        self.assertEqual(p._plan_action(t), {"action": "gang", "tile": "5b"})

    def test_catch_only_an_gang(self):
        melds = [{"kind": "peng", "tiles": ["5b", "5b", "5b"]}]
        hand = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                "5b", "1t", "2t", "3t", "东"]
        p = mk_player(hand, melds)
        t = _Turn(hand, "东", True, melds)   # 抓打圈：不许补杠
        self.assertNotEqual(p._plan_action(t), {"action": "gang", "tile": "5b"})


class MeldFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_peng_claim_then_discard(self):
        # 暗牌里有 1w 对 + 其它；他人打出 1w → 我们 claim peng
        hand = ["1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                "9w", "1b", "2b", "3b"]
        p = mk_player(hand)
        ev = {"seq": 5, "type": "tile_discarded", "seat": 2, "tile": "1w"}
        await p._apply_events([ev])
        # 应 claim peng
        peng = [a for a in p.client.posted if a["action"] == "peng"]
        self.assertEqual(len(peng), 1, p.client.posted)

    async def test_catch_play_forces_drawn_discard(self):
        # 抓打圈内本座摸牌 → 只能打刚摸的
        p = mk_player(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                       "9w", "1b", "2b", "3b", "白", "5t"])
        p.catch_discarder = 2  # 别人打过财神，抓打圈内
        ev = {"seq": 6, "type": "tile_drawn", "seat": 0, "tile": "5t"}
        await p._apply_events([ev])
        acts = [a for a in p.client.posted if a["action"] == "discard"]
        self.assertTrue(acts)
        self.assertEqual(acts[-1]["tile"], "5t")

    async def test_book_peng_reduces_hand_and_must_discard(self):
        p = mk_player(["1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w",
                       "8w", "9w", "1b", "2b", "3b"])
        ack = {"seq": 7, "type": "peng", "seat": 0, "tile": "1w",
               "data": {"tiles": ["1w", "1w", "1w"]}}
        await p._apply_events([ack])
        self.assertEqual(p.hand.count("1w"), 0)          # 两张 1w 被扣
        self.assertEqual(len(p.melds), 1)
        self.assertTrue(any(a["action"] == "discard" for a in p.client.posted))

    async def test_catch_clears_when_whitediscarder_discards(self):
        p = mk_player(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                       "9w", "1b", "2b", "3b", "白"])
        p2 = mk_player(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                        "9w", "1b", "2b", "3b", "6b"])
        await p2._apply_events([{"seq": 1, "type": "tile_discarded", "seat": 2, "tile": "白"}])
        self.assertGreaterEqual(p2.catch_discarder, 0)   # 白打出 → 抓打圈
        await p2._apply_events([{"seq": 2, "type": "tile_drawn", "seat": 3, "tile": "5b"}])
        self.assertGreaterEqual(p2.catch_discarder, 0)   # 其它人重摸不清（白打出者还没再出牌）
        await p2._apply_events([{"seq": 3, "type": "tile_discarded", "seat": 2, "tile": "5w"}])
        self.assertEqual(p2.catch_discarder, -1)         # 白打出者本人再出牌 → 抓打圈结束


if __name__ == "__main__":
    unittest.main()
