"""net「已亮出牌」计数（2026-10-03）：必须与真值一致，不能因丢事件而少算。

真服实测（房 a_17fb89e68911 / a_5fdfeea2b728）：`_pub` 是**事件累加**，游标跳号时事件会丢
（指南「游标纪律」），丢了不会自己回来 —— 一轮里 **96% 的决策点 `visible` 与真值不符**
（净少算，样本显示少的正是**我们自己打出的牌**），直接影响 `left(t)=4−visible−own`
→ 绝张/听口/进张判断偏差 → 与离线对拍出现假分歧。
修法：① 每次快照按 `melds`（恒有）+ `discards`（若有）重建；② 自家弃牌提交成功即记账、
回声到达只消账，因此回声被吞也不会少算。
"""
from __future__ import annotations

import unittest
from collections import Counter

from hzbot.net.game_loop import GamePlayer
from hzbot.net.state import Board


class _Stub:
    _pub: Counter
    _pub_pond: Counter
    _pub_meld: Counter
    _pub_self_booked: Counter
    _pub_discards_field = None
    cfg = type("C", (), {"role": "t"})()
    gid = "g"


def _stub() -> _Stub:
    s = _Stub()
    s._pub = Counter()
    s._pub_pond = Counter()
    s._pub_meld = Counter()
    s._pub_self_booked = Counter()
    return s


def _snap(**kw) -> Board:
    base = {"seat": 0, "phase": "draw", "turn": 0, "round_no": 1, "wall_remaining": 80,
            "my_hand": [], "melds": [[], [], [], []],
            "discards": {"0": [], "1": [], "2": [], "3": []}}
    base.update(kw)
    return Board(base)


class RebuildPubTest(unittest.TestCase):
    def test_rebuild_from_snapshot_ponds_and_melds(self):
        s = _stub()
        b = _snap(melds=[[], [{"kind": "peng", "tiles": ["1t"] * 3}], [], []],
                  # 服务端 JSON 的 map 键是**字符串**座位号（这里刻意用真实形态）
                  discards={"0": ["东"], "1": [], "2": ["东", "中"], "3": ["9b"]})
        GamePlayer._rebuild_pub(s, b)
        vis = {c: s._pub[c] for c in s._pub if s._pub[c]}
        self.assertEqual(vis, {"东": 2, "中": 1, "9b": 1, "1t": 3})
        self.assertTrue(s._pub_discards_field)

    def test_discards_as_list_of_lists_also_supported(self):
        s = _stub()
        b = _snap(melds=[[], [], [], []],
                  discards=[["东"], [], ["东"], []])
        GamePlayer._rebuild_pub(s, b)
        self.assertEqual(s._pub["东"], 2)

    def test_rebuild_without_discards_field_keeps_pond_incremental(self):
        s = _stub()
        s._pub_pond["东"] += 1
        s._pub = s._pub_pond + s._pub_meld
        b = _snap(melds=[[{"kind": "chi", "tiles": ["1b", "2b", "3b"]}], [], [], []])
        b.raw.pop("discards")
        GamePlayer._rebuild_pub(s, b)
        vis = {c: s._pub[c] for c in s._pub if s._pub[c]}
        self.assertEqual(vis, {"东": 1, "1b": 1, "2b": 1, "3b": 1})
        self.assertFalse(s._pub_discards_field)

    def test_rebuild_replaces_stale_meld_counts(self):
        s = _stub()
        b = _snap(melds=[[{"kind": "peng", "tiles": ["南"] * 3}], [], [], []])
        GamePlayer._rebuild_pub(s, b)
        GamePlayer._rebuild_pub(s, b)
        self.assertEqual(s._pub["南"], 3)


class SelfDiscardBookingTest(unittest.TestCase):
    def test_own_discard_counted_once_when_echo_lost(self):
        s = _stub()
        GamePlayer._pub_add_self_discard(s, "北")
        self.assertEqual(s._pub["北"], 1)
        self.assertEqual(s._pub_pond["北"], 1)
        self.assertEqual(s._pub_self_booked["北"], 1)

    def test_own_discard_echo_does_not_double_count(self):
        s = _stub()
        GamePlayer._pub_add_self_discard(s, "北")
        self.assertTrue(GamePlayer._pub_consume_self_discard(s, "北"))
        self.assertEqual(s._pub["北"], 1)
        self.assertNotIn("北", s._pub_self_booked)
        self.assertFalse(GamePlayer._pub_consume_self_discard(s, "北"))

    def test_other_seat_discard_not_consumed_as_own(self):
        s = _stub()
        self.assertFalse(GamePlayer._pub_consume_self_discard(s, "北"))


if __name__ == "__main__":
    unittest.main()
