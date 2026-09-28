"""回放手牌格式回归：重复字牌必须保留张数。"""
from __future__ import annotations

import unittest

from tools.replay_compare import fmt_tiles


class ReplayFmtTilesTest(unittest.TestCase):
    def test_duplicate_honors_are_not_collapsed(self):
        self.assertEqual(
            fmt_tiles(["北", "白", "3w", "北", "白"]),
            "3w北北白白",
        )

    def test_honor_order_and_whites_are_stable(self):
        self.assertEqual(
            fmt_tiles(["白", "西", "东", "北", "发", "南", "中", "白"]),
            "东南西北中发白白",
        )


if __name__ == "__main__":
    unittest.main()
