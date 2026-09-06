"""smart4 回退等价（纯，hzbot env 跑）+ 模型可选测试（@skipUnless mortal 可用）。"""
from __future__ import annotations

import unittest

from hzbot.engine.tiles import ids2codes, parse
from hzbot.mortal import available, encode, model_paths, subst
from hzbot.strategy.smart import SmartV3Policy, SmartV4Policy, SmartV4PolicyNet


def _board(hand_codes, trace=None, initial=None):
    class _B:
        def __init__(self):
            self.phase = "draw"
            self.turn = 0
            self.seat = 0
            self.dealer = 0
            self.round_no = 0
            self.my_hand = list(hand_codes)
            self.drawn_tile = None
            self.catch_play = False
            self.my_melds = []
            self.mjai_trace = trace
            self.mjai_initial = initial

        def is_my_turn(self):
            return True

        def visible_counts(self):
            return [0] * 34

    return _B()


_HANDS = {
    "mixed": ["1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
              "1b", "2b", "3b", "4b", "5b"],               # 非听态、多候选
    "honors": ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
               "5b", "5b", "中", "发", "东"],               # 含孤张字
}


class Smart4FallbackTest(unittest.TestCase):
    """无 torch/无 trace 时 smart4 == smart3（回归钉；也保证纯 hzbot env 行为一致）。"""

    def test_fallback_equals_smart3_no_trace(self):
        for hand in _HANDS.values():
            a = SmartV4Policy().decide(_board(hand))
            b = SmartV3Policy().decide(_board(hand))
            self.assertEqual(a, b, hand)
        a = SmartV4PolicyNet().decide(_board(_HANDS["mixed"]))
        b = SmartV3Policy().decide(_board(_HANDS["mixed"]))
        self.assertEqual(a, b)

    def test_fallback_with_trace_but_no_model(self):
        # 有 trace 但当前环境无 torch/riichi → 仍回退 smart3（不断言 mortal 结果）
        tr = [("draw", 0, parse(["9b"])[0])]
        init = _HANDS["mixed"][:13]
        a = SmartV4Policy().decide(_board(_HANDS["mixed"], trace=tr, initial=init))
        b = SmartV3Policy().decide(_board(_HANDS["mixed"]))
        self.assertEqual(a, b)

    def test_never_joker(self):
        h = _HANDS["mixed"][:13] + ["白"]
        a = SmartV4Policy().decide(_board(h))
        self.assertNotEqual(parse([a["tile"]])[0], 33)


class MortalModelOptionalTest(unittest.TestCase):
    """模型侧冒烟：仅在 torch+riichi 都可用时跑（hzbot env 自动跳过）。"""

    def _checkpoint(self, variant):
        return model_paths()[variant]

    @unittest.skipUnless(available(), "mortal env 未装 torch/riichi")
    def test_both_engines_load(self):
        from hzbot.mortal.engine import get_engine  # 懒：torch/numpy 只在模型侧

        for variant in ("v4", "policy"):
            eng = get_engine(self._checkpoint(variant), variant=variant)
            self.assertEqual(eng.version, 4)
            self.assertIsNotNone(eng.head)

    @unittest.skipUnless(available(), "mortal env 未装 torch/riichi")
    def test_inline_rank_in_pool(self):
        from hzbot.mortal.adviser import MortalAdviser  # 懒：torch/numpy 只在模型侧

        hand = _HANDS["mixed"][:13]
        drawn = parse(["5b"])[0]
        conc = parse(hand) + [drawn]
        concrete, _ = subst.concretize_hand(conc, [], [0] * 34)
        events = encode.build_mjai_events(seat=0, dealer=0, round_no=0,
                                          initial_self=hand,
                                          records=[("draw", 0, drawn)],
                                          concrete_ids=concrete)
        pool = [parse([c])[0] for c in ("5b", "1w", "1b", "8w")]
        adv = MortalAdviser(model_path=self._checkpoint("v4"), variant="v4",
                            mode="inline")
        top, meta = adv.rank(events, seat=0, pool=pool)
        self.assertIn(top, pool, meta)


if __name__ == "__main__":
    unittest.main()
