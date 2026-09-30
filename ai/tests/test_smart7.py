"""smart7（移植臂）单测：规则口径保真 + 四个回调接线 + 短程跑局。

移植的规则/策略来自 `mahjong-refs/Hangzhou-Mahjong`（他的 `hzmj/hu.py` / `hzmj/bots.py`），
这里只验"搬过来没搬错"与"接进本仓接口没接错"，**不改他的策略口径**——因此有些断言是
在钉住他与本仓**已知不一致**的行为（见 `FourWhiteDivergenceTest`）。
"""
from __future__ import annotations

import random
import unittest

from hzbot.engine.eval_hand import win_any_draw
from hzbot.engine.tiles import parse
from hzbot.sim.game import TAIL_TILES, play_round
from hzbot.strategy import smart7 as s7
from hzbot.strategy.base import HuCtx
from hzbot.strategy.claim import ClaimCtx, GangCtx


def C(*codes) -> list:
    """牌码 → 34 长计数表（他的规则函数吃的就是它）。"""
    v = [0] * 34
    for x in parse(list(codes)):
        v[x] += 1
    return v


def I(*codes) -> tuple:
    """牌码 → id 元组（HuCtx.conc14 的口径）。"""
    return tuple(parse(list(codes)))


# ---------------------------------------------------------------------------
# 一、规则口径保真（对应他的 hzmj/hu.py）
# ---------------------------------------------------------------------------

class RulesFidelityTest(unittest.TestCase):

    def test_missing_win_and_tenpai(self):
        # 14 张成胡：123w456w789w 111b 22b
        win = C('1w', '2w', '3w', '4w', '5w', '6w', '7w', '8w', '9w',
                '1b', '1b', '1b', '2b', '2b')
        self.assertEqual(s7.missing(win, 0), 0)
        self.assertEqual(s7.shanten(win, 0), -1)
        # 13 张听牌（缺 2b/5b）
        tenpai = C('1w', '2w', '3w', '4w', '5w', '6w', '7w', '8w', '9w',
                   '1b', '1b', '2b', '3b')
        self.assertEqual(s7.missing(tenpai, 0), 1)
        self.assertEqual(s7.shanten(tenpai, 0), 0)

    def test_hand_size(self):
        self.assertEqual(s7.hand_size(0), 13)
        self.assertEqual(s7.hand_size(0, drawn=True), 14)
        self.assertEqual(s7.hand_size(2, drawn=True), 8)

    def test_qidui_missing(self):
        # 6 对 + 1 单张 → 缺 1（摸成第 7 对即胡）
        self.assertEqual(s7.qidui_missing(
            C('1w', '1w', '2w', '2w', '3w', '3w',
              '4b', '4b', '5b', '5b', '6b', '6b', '7t'), 0), 1)
        # 有副露 → 七对分支作废
        self.assertEqual(s7.qidui_missing(C('1w', '1w'), 1), s7._INF)

    def test_missing_takes_min_of_standard_and_qidui(self):
        h = C('1w', '1w', '2w', '2w', '3w', '3w',
              '4b', '4b', '5b', '5b', '6b', '6b', '7t')
        self.assertEqual(s7.missing(h, 0),
                         min(s7.standard_missing(h, 0), s7.qidui_missing(h, 0)))

    def test_baotou_true_on_three_white(self):
        # 123456789w + 白白白 + 5b：摸任意即胡
        self.assertTrue(s7.is_baotou(
            C('1w', '2w', '3w', '4w', '5w', '6w', '7w', '8w', '9w',
              '白', '白', '白', '5b'), 0))

    def test_useful_tiles_drops_missing(self):
        # 123456789w 1b1b2b3b：1b/4b 成 11b+123b / 11b+234b，白当将的补张
        tenpai = C('1w', '2w', '3w', '4w', '5w', '6w', '7w', '8w', '9w',
                   '1b', '1b', '2b', '3b')
        u = s7.useful_tiles(tenpai, 0)
        for code in ('1b', '4b', '白'):
            self.assertIn(parse([code])[0], u)
        self.assertNotIn(parse(['9t'])[0], u)          # 无关张不得算进张


class FourWhiteDivergenceTest(unittest.TestCase):
    """钉住他与平台/本仓的**已知口径分歧**（照搬保留，不修）。"""

    HAND = ('1w', '2w', '3w', '4w', '5w', '6w', '7w', '8w', '9w',
            '白', '白', '白', '白')

    def test_his_is_baotou_rejects_four_white(self):
        self.assertFalse(s7.is_baotou(C(*self.HAND), 0))

    def test_our_engine_calls_four_white_baotou(self):
        self.assertTrue(win_any_draw(I(*self.HAND), []))

    def test_note_divergence_is_intentional(self):
        """两边对同一手给出相反判定 —— 这是移植的**预期**结果（文件头已记）。"""
        self.assertNotEqual(s7.is_baotou(C(*self.HAND), 0),
                            win_any_draw(I(*self.HAND), []))


# ---------------------------------------------------------------------------
# 二、四个回调
# ---------------------------------------------------------------------------

_BAOTOU13 = ('1w', '2w', '3w', '4w', '5w', '6w', '7w', '8w', '9w',
             '白', '白', '白', '5b')


def _hu_ctx(conc, *, pending_baotou, wall=60, drift=0):
    return HuCtx(conc14=conc, melds=(), pending_baotou=pending_baotou,
                 visible=(0,) * 34, wall_remaining=wall, tail=TAIL_TILES,
                 drawn_white=False, drift=drift)


class DecideHuTest(unittest.TestCase):

    def test_piao_when_baotou_holding_white(self):
        """爆头态 + 手上有财神 → 弃胡打白（他的核心 alpha，链 ×2）。"""
        p = s7.SmartV7Policy()
        conc = I(*_BAOTOU13, '5b')          # 14 张：3 顺 + 白白白 + 55b（已胡）
        self.assertEqual(p.decide_hu(_hu_ctx(conc, pending_baotou=True)),
                         {"action": "pass", "discard": "白"})

    def test_baotou_switch_when_win_but_not_baotou(self):
        """可胡但非爆头，且打 5b 即成爆头 → 弃胡改听爆头。"""
        p = s7.SmartV7Policy()
        conc = I(*_BAOTOU13, '5b')
        self.assertEqual(p.decide_hu(_hu_ctx(conc, pending_baotou=False)),
                         {"action": "pass", "discard": "5b"})

    def test_plain_hu_when_no_better_line(self):
        """普通胡、打哪张都成不了爆头 → 直接胡。"""
        p = s7.SmartV7Policy()
        conc = I('1w', '2w', '3w', '4w', '5w', '6w', '7w', '8w', '9w',
                 '1b', '1b', '1b', '2b', '2b')
        self.assertEqual(p.decide_hu(_hu_ctx(conc, pending_baotou=False)), "hu")

    def test_empty_hand_is_treated_as_hu(self):
        p = s7.SmartV7Policy()
        self.assertEqual(p.decide_hu(_hu_ctx((), pending_baotou=False)), "hu")


class DecideClaimTest(unittest.TestCase):

    # 碰能降缺口（基础缺口 3 → 碰后 2）的一手 + 被提出张 5b
    PENG_HAND = ('1w', '3w', '3w', '3w', '7w', '1b', '5b', '5b',
                 '8b', '8b', '4t', '5t', '6t')

    # 吃能降缺口（基础 4 → 吃后 3）：被提出张 4b，付 3b+5b
    CHI_HAND = ('1w', '2w', '8w', '9w', '3b', '5b', '5b', '9b',
                '2t', '7t', '8t', '9t', '9t')

    def _ctx(self, hand, tile, *, up_player=False, chi_count=0, wall=60):
        return ClaimCtx(conc=hand, melds=(), tile=parse([tile])[0],
                        visible=(0,) * 34, wall_remaining=wall, tail=TAIL_TILES,
                        catch_play=False, up_player=up_player,
                        chi_count=chi_count, is_dealer=False)

    def test_peng_when_it_reduces_missing(self):
        p = s7.SmartV7Policy()
        self.assertEqual(p.decide_claim(self._ctx(self.PENG_HAND, '5b')),
                         {"action": "peng", "tile": "5b"})

    def test_chi_only_from_upstream(self):
        """主机 `_resolve_claims` 会问全部三家，上家限制必须由策略把守。"""
        p = s7.SmartV7Policy()
        ctx = self._ctx(self.CHI_HAND, '4b', up_player=False)
        s7.reset_smart7_diag()
        self.assertIsNone(p.decide_claim(ctx))
        self.assertEqual(s7.smart7_diag()["chi_gated"], 1)

    def test_chi_when_upstream_and_improves(self):
        p = s7.SmartV7Policy()
        act = p.decide_claim(self._ctx(self.CHI_HAND, '4b', up_player=True))
        self.assertEqual(act, {"action": "chi", "tile": "4b",
                               "consumes": ["3b", "5b"]})

    def test_chi_capped_at_two_melds(self):
        """吃 ≤ 2 摊（他的 `chi_options`）—— 第 3 摊必须吃不出来。"""
        p = s7.SmartV7Policy()
        self.assertIsNone(
            p.decide_claim(self._ctx(self.CHI_HAND, '4b', up_player=True,
                                     chi_count=s7.MAX_CHI_PER_PLAYER)))

    def test_white_tile_is_never_claimed(self):
        p = s7.SmartV7Policy()
        self.assertIsNone(p.decide_claim(self._ctx(self.PENG_HAND, '白')))

    def test_against_host_candidate_list_is_respected(self):
        """他的动作不在主机候选里时不得凭空产出（主机合法表是权威）。"""
        p = s7.SmartV7Policy()
        act = p.decide_claim(self._ctx(self.PENG_HAND, '5b'))
        self.assertIn(act["action"], ("peng", "gang_ming", None))


class DecideGangTest(unittest.TestCase):
    # 已可胡 + 有暗杠 7t + 杠后仍听 → 他的 `_gang_before_hu` 会选"先杠博杠开"
    GANG_HAND = ('1b', '1b', '1b', '4b', '5b', '6b',
                 '5t', '6t', '7t', '7t', '7t', '7t', '中', '中')

    def _ctx(self, conc, candidates, wall=60):
        return GangCtx(conc=conc, melds=(), visible=(0,) * 34,
                       wall_remaining=wall, tail=TAIL_TILES,
                       catch_play=False, candidates=tuple(candidates))

    def test_hu_point_gang_hint_is_claimed(self):
        """判胡点他选了"先暗杠博杠开"（返回 pass 且不留弃张）→ `decide_gang` 必须认领。"""
        p = s7.SmartV7Policy()
        conc = I(*self.GANG_HAND)
        self.assertEqual(p.decide_hu(_hu_ctx(conc, pending_baotou=False)),
                         {"action": "pass"})
        self.assertEqual(p.decide_gang(self._ctx(conc, [("gang_an", "7t")])),
                         {"kind": "gang_an", "tile": "7t"})

    def test_hint_is_single_use(self):
        """hint 必须一次性：认领后立刻失效（Policy 实例跨 16 局存活，泄漏会打到下一局）。"""
        p = s7.SmartV7Policy()
        conc = I(*self.GANG_HAND)
        p.decide_hu(_hu_ctx(conc, pending_baotou=False))
        ctx = self._ctx(conc, [("gang_an", "7t")])
        self.assertEqual(p.decide_gang(ctx), {"kind": "gang_an", "tile": "7t"})
        self.assertIsNone(p._hint)                    # 已被吃掉

    def test_hint_dropped_when_host_disagrees(self):
        """他的暗杠不在主机候选里（主机不认这一杠）→ 不得凭空产出。"""
        p = s7.SmartV7Policy()
        conc = I(*self.GANG_HAND)
        p.decide_hu(_hu_ctx(conc, pending_baotou=False))
        act = p.decide_gang(self._ctx(conc, [("gang_bu", "9b")]))
        self.assertTrue(act is None or act.get("tile") == "9b")
        self.assertIsNone(p._hint)

    def test_hand_without_gang_is_not_invented(self):
        p = s7.SmartV7Policy()
        conc = I(*_BAOTOU13, '5b')
        act = p.decide_gang(self._ctx(conc, [("gang_bu", "9b")]))
        self.assertTrue(act is None or act.get("tile") == "9b")


class DecideDiscardTest(unittest.TestCase):
    """弃牌走他的 `best_discard`（用鸭子 board，照 tests/test_smart.py 的写法）。"""

    class _B:
        def __init__(self, hand, seat=0):
            self.seat = seat
            self.my_hand = list(hand)
            self.my_melds = []
            self.drawn_tile = None
            self.catch_play = False
            self.wall_remaining = 60
            self.phase = "draw"
            self.turn = seat
            self.dealer = 0

        def discards_of(self, s):
            return []

        def melds_of(self, s):
            return []

    def test_discard_is_in_hand_and_keeps_the_god(self):
        p = s7.SmartV7Policy()
        hand = ['1w', '2w', '3w', '4w', '5w', '6w', '7w', '8w', '9w',
                '1b', '1b', '1b', '2b', '白']
        act = p.decide(self._B(hand))
        self.assertEqual(act["action"], "discard")
        self.assertIn(act["tile"], hand)
        # 财神在破平时必须被优先保留（他的 `god_penalty`）
        self.assertNotEqual(act["tile"], "白")

    def test_never_raises_on_odd_board(self):
        p = s7.SmartV7Policy()
        self.assertIsNone(p.decide(self._B([])))       # 空手：不抛异常、给 None 让主机兜底


class IntegrationTest(unittest.TestCase):

    def test_full_round_runs_and_scoring_is_zero_sum(self):
        random.seed(3)
        rng = random.Random(3)
        pols = [s7.SmartV7Policy() for _ in range(4)]
        res = play_round(rng, pols, dealer=0)
        self.assertEqual(sum(res.delta), 0)
        self.assertEqual(s7.smart7_diag()["exc"], 0)

    def test_four_smart7_table_has_no_decision_exceptions(self):
        s7.reset_smart7_diag()
        for seed in range(4):
            random.seed(seed)
            rng = random.Random(seed)
            play_round(rng, [s7.SmartV7Policy() for _ in range(4)], dealer=seed % 4)
        d = s7.smart7_diag()
        self.assertEqual(d["exc"], 0)
        self.assertEqual(d["no_hu"], 0)     # 喂的是主机权威 baotou，判胡应完全一致

    def test_his_rule_model_matches_host_win_check_on_won_hands(self):
        """他的 `is_baotou` 为真 ⇒ 主机的 `win_any_draw` 也必须为真（单向一致）。

        反方向**故意不成立**：4 白那手他判否、平台判是（见 FourWhiteDivergenceTest）。
        """
        from hzbot.engine.eval_hand import win_any_draw as host_any

        checked = 0
        for seed in range(40):
            rng = random.Random(1000 + seed)
            # 构造法（已验证恒为爆头）：3 组随机顺子 + 白白白 + 任意一张
            hand = []
            for _ in range(3):
                suit = rng.choice(('w', 'b', 't'))
                lo = rng.randrange(1, 8)
                hand += [f"{lo}{suit}", f"{lo + 1}{suit}", f"{lo + 2}{suit}"]
            hand += ['白', '白', '白', f"{rng.randrange(1, 10)}{rng.choice('wbt')}"]
            c = C(*sorted(hand))
            if s7.is_baotou(c, 0):
                checked += 1
                self.assertTrue(host_any(I(*hand), []), hand)
        self.assertGreater(checked, 30)      # 采样到足够多爆头手，断言才有意义


if __name__ == "__main__":
    unittest.main()
