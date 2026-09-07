"""回归：白板可补“顺子最小张”（hu 假阴性修复）。

历史 bug：_finish 只从已存在的真牌起锚组顺子(i,i+1,i+2)，从不把白当顺子的 低位张 →
  - 真 8w9w + 白(当7w) 成 789w 这类胡被漏判；
  - 带白手的听口被低估（如 67b 两面 + 白=7w 时，摸 5b/8b 都该胡却判不胡），
    导致 v2/v3 在平手里把“两面”误当“坎张”打掉（例：4w4w8w9w 234b 67b9b 678t 白 → 打 9b 才对）。
"""
from __future__ import annotations

import unittest

from hzbot.engine.eval_hand import shanten, tenpai_waits
from hzbot.engine.hu import partition_ids
from hzbot.engine.tiles import ids2codes, parse
from hzbot.strategy.smart import _pick_discard_v2, _pick_discard_v3


class HuJokerLowRunTest(unittest.TestCase):
    """白当顺子低位张的胡判定（之前假阴性）。"""

    def test_white_as_low_of_run(self):
        # 44w 8w9w 234b 67b 678t 白；白=7w 补 789w
        hand13 = parse("4w4w8w9w2b3b4b6b7b6t7t8t白")
        for dr in ("5b", "8b", "7w"):
            self.assertTrue(partition_ids(hand13 + [parse([dr])[0]], 4, 1),
                            f"摸{dr} 应胡（白补 789w 低位）")

    def test_picker_keeps_two_sided_not_kanchan(self):
        # 4w4w 8w9w 234b 6b7b9b 678t 白：该打 9b 保 67b 两面（摸 9b 后别打 6b 换坎张）
        ids = parse("4w4w8w9w2b3b4b6b7b9b6t7t8t白")
        for fn in (_pick_discard_v2, _pick_discard_v3):
            self.assertEqual(ids2codes([fn(ids, [], [0] * 34)])[0], "9b")

    def test_waits_include_real_two_sided(self):
        # 打 9b 后：67b 两面 + 白=7w → 听口含 5b/8b（修复前只有 7w）
        after = [x for x in parse("4w4w8w9w2b3b4b6b7b9b6t7t8t白") if x != parse(["9b"])[0]]
        waits = set(tenpai_waits(after, []))
        for t in ("5b", "8b", "7w"):
            self.assertIn(parse([t])[0], waits)


if __name__ == "__main__":
    unittest.main()
