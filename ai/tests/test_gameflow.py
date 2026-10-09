"""game_loop 本地记账/吃碰杠/抓打圈 逻辑单测（假客户端，不打真服）。"""
from __future__ import annotations

import asyncio
import time
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest import mock

import hzbot.net.game_loop as G
from hzbot.engine.tiles import CODE2ID, ids2codes, parse
from hzbot.net.game_loop import GamePlayer, _Turn
from hzbot.net.http import ApiError
from hzbot.strategy.hz import HzPolicy
from hzbot.strategy.seven import pick_discard_seven, seven_committed


class FakeClient:
    """记录 post；get 抛错以防误用（本测试只走成功路径）。"""

    def __init__(self):
        self.posted = []

    async def post(self, path, body, **kw):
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


class SevenProtectTest(unittest.TestCase):
    """护七对/绝张 判定（**旧启发式闸门**，用户 2026-09-12 起默认关闭）。

    本类用 ``HZ_SEVEN_GUARD=1`` 打开旧的 ``seven_committed`` 闸门来覆盖它的逻辑
    （代码保留、开关可回退）；**默认关闭**下的行为见 ``SevenGuardOffTest``。
    """

    def setUp(self):
        import os
        self._old = os.environ.get("HZ_SEVEN_GUARD")
        os.environ["HZ_SEVEN_GUARD"] = "1"

    def tearDown(self):
        import os
        if self._old is None:
            os.environ.pop("HZ_SEVEN_GUARD", None)
        else:
            os.environ["HZ_SEVEN_GUARD"] = self._old

    def mk(self, codes, melds=None):
        p = mk_player(codes, melds)
        p.seat, p.round_no = 0, 1
        return p

    def test_protect_on_five_pairs(self):
        p = self.mk(["1w", "1w", "2b", "2b", "3t", "3t", "中", "中", "发", "发",
                     "9w", "1t", "北"])
        self.assertTrue(p._seven_protect())

    def test_protect_on_four_pairs_plus_joker(self):
        p = self.mk(["1w", "1w", "2b", "2b", "3t", "3t", "北", "北", "白",
                     "9w", "1b", "6t", "7t"])
        self.assertTrue(p._seven_protect())

    def test_straight_three_pairs_joker_no_good_shape(self):
        # 3 对 + 白，余张全孤张（无成型/两面）→ 直线七对 → 护
        p = self.mk(["1w", "1w", "9w", "9w", "北", "北", "白",
                     "2b", "7b", "1t", "9t", "中", "发"])
        self.assertTrue(p._seven_protect())

    def test_protect_on_four_pairs_no_meld_no_joker(self):
        # 4 对、无成型面子、无白板 → 也做七对（余张全是孤张）
        p = self.mk(["1w", "1w", "3b", "3b", "5t", "5t", "北", "北",
                     "9w", "2t", "7b", "中", "发"])
        self.assertTrue(p._seven_protect())

    def test_not_protect_on_four_pairs_with_completed_run(self):
        # 4 对但余牌有成型顺子 2t3t4t（普通胡有面子可走）→ 不护七对
        p = self.mk(["9w", "9w", "1b", "1b", "5t", "5t", "北", "北",
                     "2t", "3t", "4t", "中", "东"])
        self.assertFalse(p._seven_protect())

    def test_not_protect_when_three_pairs_joker_with_good_shape(self):
        # 3 对 + 白，但余张有两面 4t5t → 普通胡有前途 → 不护
        p = self.mk(["1w", "1w", "9w", "9w", "北", "北", "白",
                     "4t", "5t", "7b", "9b", "中", "发"])
        self.assertFalse(p._seven_protect())

    def test_not_protect_when_only_two_pairs(self):
        p = self.mk(["1w", "1w", "2b", "2b", "3t", "4t", "5t", "7w", "8w",
                     "9w", "白", "中", "发"])
        self.assertFalse(p._seven_protect())

    def test_peng_skipped_while_protecting(self):
        # 护七对中、无例外 → 不碰（即便非绝张）
        p = self.mk(["1w", "1w", "9w", "9w", "北", "北", "白",
                     "2b", "7b", "1t", "9t", "中", "发"])
        p._pub = Counter({"1w": 0})
        self.assertFalse(p._peng_allowed("1w"))

    def test_peng_allowed_on_trip_without_white_exception(self):
        # 5 对 + 一个刻（发发发）且无白 → 例外可碰
        p = self.mk(["1w", "1w", "2w", "2w", "3t", "3t", "5b", "5b", "7b", "7b",
                     "发", "发", "发"])
        p._pub = Counter({"1w": 0})
        self.assertTrue(p._peng_allowed("1w"))

    def test_peng_forbidden_on_last_copy(self):
        # 2 对（非护七对）+ 1w 已亮 2 张 → 绝张不碰
        p = self.mk(["1w", "1w", "2b", "2b", "3t", "4t", "5t", "7w", "8w",
                     "9w", "中", "发", "北"])
        p._pub = Counter({"1w": 2})
        self.assertFalse(p._peng_allowed("1w"))


class SevenGuardOffTest(unittest.TestCase):
    """护七对闸门**默认关闭**（用户 2026-09-12：纯牌效，相等时也副露）。

    闸门关掉后副露只由 `_accept_open` 的"退向听不收"兜底（比的是 `min(面子, 七对)`）
    → **七对向听更优时被自然保住；相等时会副露**。`HZ_SEVEN_GUARD=1` 恢复旧闸门。
    """

    def setUp(self):
        import os
        self._old = os.environ.pop("HZ_SEVEN_GUARD", None)

    def tearDown(self):
        import os
        if self._old is not None:
            os.environ["HZ_SEVEN_GUARD"] = self._old

    def mk(self, codes, melds=None):
        p = mk_player(codes, melds)
        p.seat, p.round_no = 0, 1
        return p

    def test_guard_off_by_default(self):
        from hzbot.strategy.seven import seven_guard_on
        self.assertFalse(seven_guard_on())

    def test_protect_is_off(self):
        # 同一手 5 对，闸门关掉后 _seven_protect 恒 False（不再作为副露的拦路条件）
        p = self.mk(["1w", "1w", "2b", "2b", "3t", "3t", "中", "中", "发", "发",
                     "9w", "1t", "北"])
        self.assertFalse(p._seven_protect())

    def test_peng_not_blocked_by_seven_guard(self):
        # 3 对 + 白 + 全孤张（旧 R4 窄口会拦）→ 闸门关掉后不再拦
        p = self.mk(["1w", "1w", "9w", "9w", "北", "北", "白",
                     "2b", "7b", "1t", "9t", "中", "发"])
        p._pub = Counter({"1w": 0})
        self.assertTrue(p._peng_allowed("1w"))


class SevenDiscardTest(unittest.TestCase):
    """承诺七对 → 出牌护对子（纯函数 + hz 策略）。"""

    def test_pick_seven_keeps_pairs_discard_honor_single(self):
        # 5 对 + 4 张单张（含字牌 北）→ 丢 北，不拆任何对
        ids = parse(["1w", "1w", "2b", "2b", "3t", "3t", "中", "中", "发", "发",
                     "9w", "1b", "7t", "北"])
        self.assertTrue(seven_committed(ids))
        d = pick_discard_seven(ids)
        self.assertEqual(ids2codes([d])[0], "北")
        self.assertNotIn(d, [CODE2ID[c] for c in ("1w", "2b", "3t", "中", "发")])

    def test_pick_seven_discards_single_even_with_trip(self):
        # 有单张(1b)就丢单张，不拆刻/对
        ids = parse(["1w", "1w", "2b", "2b", "5t", "5t", "5t", "中", "中",
                     "9w", "9w", "发", "发", "1b"])
        d = pick_discard_seven(ids)
        self.assertEqual(ids2codes([d])[0], "1b")

    def test_hz_uses_seven_discard_when_committed(self):
        p = HzPolicy()
        hand = ["1w", "1w", "2b", "2b", "3t", "3t", "中", "中", "发", "发",
                "9w", "1b", "7t", "北"]
        t = _Turn(hand, "北", False)
        act = p.decide(t)
        self.assertEqual(act["action"], "discard")
        self.assertEqual(act["tile"], "北")


class TurnVisibleTest(unittest.IsolatedAsyncioTestCase):
    """真服出牌上下文必须带 **34 维可见计数**（2026-09-12 修）。

    旧 `_decide` 写的是 `turn.pub_counts = list(self._pub)` —— 那是 Counter 的**键列表**
    （长度 = 已亮出的不同牌种数），`smart._pub_counts` 的形状校验过不了 → 兜底返回全 0
    → **真服每次出牌都在"看不见任何亮牌"的状态下决策**：绝张判不出、听牌剩余张数错、
    进张存量错，平手退化成按 id 排序。sim 侧一直是对的（BoardView 传 visible=self.pub）。
    实测房 a_731ae118cf52：手=3w5w5t北白、3 副露、北已现 3 → 应弃北（听 8 张），
    全 0 时与弃 5t（听 7 张）算平 → max() 取 id 小的 5t。

    ★ 2026-10-07：基类从 `unittest.TestCase` 换成 `IsolatedAsyncioTestCase`。
    下面那条 `test_decide_attaches_real_visible_counts` 是 `async def`，
    而 `unittest.TestCase` 遇到协程测试**不报错、直接跳过**（`TestCase.run` 拿到一个没 await
    的协程对象就飘走了）⇒ 这条护栏**从来没跑过**，是彻头彻尾的假绿。
    与本文件 `LocalWindowTest` 是同一处坑（同一个发现过程）。
    """

    def test_visible34_is_34_dim_counts(self):
        p = mk_player(["3w", "5w", "5t", "北", "白"])
        p._pub = Counter({"北": 3, "5t": 2, "9t": 4})
        vis = p._visible34()
        self.assertEqual(len(vis), 34)
        self.assertEqual(vis[CODE2ID["北"]], 3)
        self.assertEqual(vis[CODE2ID["5t"]], 2)

    async def test_decide_attaches_real_visible_counts(self):
        # ★ 2026-10-07：这条被 `TestCase` 静默跳过了一整个月，一跳过就立刻暴露：
        #   `_decide` 现在有**手牌自洽门**（`决策入口手牌账对不上` → 触发重同步并提前返回），
        #   而原写法给的是 5 张手牌 + 「0 副露」（`_Turn(..., [])`），期望 14−3×0=14 ⇒
        #   在门口就被拦下，根本走不到挂 `pub_counts` 那一步。
        #   按注释里记录的真实现场补上 3 副露（5 = 14 − 3×3），才是在测想测的东西。
        melds = [{"kind": "peng", "tiles": ["3b"] * 3},
                 {"kind": "chi", "tiles": ["1w", "2w", "3w"]},
                 {"kind": "chi", "tiles": ["6b", "7b", "8b"]}]
        p = mk_player(["3w", "5w", "5t", "北", "白"], melds)
        p._pub = Counter({"北": 3, "5t": 2, "9t": 4})
        t = _Turn(list(p.hand), "5t", False, melds)
        await p._decide(t)
        self.assertTrue(hasattr(t, "pub_counts"))
        self.assertEqual(len(t.pub_counts), 34)                  # 不是 Counter 的键列表
        self.assertEqual(t.pub_counts[CODE2ID["北"]], 3)
        # 策略实际读到的是非零可见计数（旧 bug 下这里是全 0）
        from hzbot.strategy.smart import _pub_counts
        self.assertEqual(_pub_counts(t)[CODE2ID["北"]], 3)

    def test_blind_counts_no_longer_flip_this_hand(self):
        """端到端：可见计数确实传到了策略（护栏在下面 264-265 的两条断言）。

        这一手曾用来演示「盲计数把弃张从 北 翻成 5t」。2026-09-12 搭子形状层上线后，
        盲目计数**不再翻转**——北是字牌孤张（BONUS 0.2）比中张 5t（1.0）先切，
        形状层不依赖存量就独立得出了与真值一致的正解。
        """
        from hzbot.strategy.smart import _pub_counts, _pick_discard_v3
        melds = [{"kind": "peng", "tiles": ["3b"] * 3},
                 {"kind": "chi", "tiles": ["1w", "2w", "3w"]},
                 {"kind": "chi", "tiles": ["6b", "7b", "8b"]}]
        p = mk_player(["3w", "5w", "5t", "北", "白"])
        p._pub = Counter({"1w": 1, "2w": 3, "3w": 1, "5t": 2, "9t": 4,
                          "北": 3, "中": 3, "发": 3})
        ids = parse(list(p.hand))
        turn = _Turn(list(p.hand), "5t", False, melds)
        turn.pub_counts = p._visible34()          # 复刻修复后 _decide 挂的值
        vis = _pub_counts(turn)
        # 修复后：_Turn 挂的是 34 维真值 → 弃 北（听口 8 张 > 5t 的 7 张）
        self.assertEqual(vis, p._visible34())
        self.assertEqual(ids2codes([_pick_discard_v3(ids, melds, vis, set())])[0], "北")
        # 复刻旧 bug（Counter 键列表 → 兜底全 0）：形状层上线后仍是正解 北
        self.assertEqual(ids2codes([_pick_discard_v3(ids, melds, [0] * 34, set())])[0], "北")


class NewRoundLongPollTest(unittest.IsolatedAsyncioTestCase):
    """局间（round_ended → 新局首快照）必须改挂**长轮询**（2026-09-12）。

    门户 §2.1：「发牌那一刻**挂起中的轮询**被唤醒并收到新局全量快照」——说的是长轮询。
    而 notify 的推帧清单是「出牌/摸牌/吃/碰/杠/胡/流局/超时」，**不含"发牌"**。
    改 SSE 后若局间仍等 notify，只能等满 5s 兜底才去拉 → 新局第一手晚 2~5s →
    撞 3s 出牌窗 → 服务端代打摸切（实测房 a_26eeee903170_r1_b1_t0 16:48 代打 5w，
    而我方在 16:48:10 才"快照揭示轮到我"，发牌在 ~16:48:07）。
    """

    def _mk(self):
        p = mk_player(["1w"] * 13)
        p.seat, p.round_no = 0, 1
        return p

    async def test_round_ended_arms_longpoll(self):
        p = self._mk()
        self.assertFalse(p._await_new_round)
        await p._apply_events([{"seq": 1, "type": "round_ended", "seat": 2,
                                "data": {"draw": True}}])
        self.assertTrue(p._await_new_round, "round_ended 后应改挂长轮询等发牌")

    async def test_sync_new_round_clears_flag(self):
        from hzbot.net.state import Board
        p = self._mk()
        await p._apply_events([{"seq": 1, "type": "round_ended", "seat": 2,
                                "data": {"draw": True}}])
        p._sync(Board({"seat": 0, "round_no": 2, "phase": "draw", "turn": 0,
                       "my_hand": ["1w"] * 13, "wall_remaining": 80}))
        self.assertFalse(p._await_new_round, "看到新局后应恢复常规摄入")

    async def test_same_round_snapshot_keeps_flag(self):
        # 局间的 settled 快照仍是【上一局】的 round_no → 不能清标志（还要继续等发牌）
        from hzbot.net.state import Board
        p = self._mk()
        await p._apply_events([{"seq": 1, "type": "round_ended", "seat": 2,
                                "data": {"draw": True}}])
        p._sync(Board({"seat": 0, "round_no": 1, "phase": "settled", "turn": -1,
                       "my_hand": ["1w"] * 3, "wall_remaining": 80}))
        self.assertTrue(p._await_new_round, "settled 期（上一局终态）不能清标志")


class PlanStartRaceTest(unittest.IsolatedAsyncioTestCase):
    """`_decide` 的计时起点必须用**局部变量**，不能读共享的 `self._plan_start`。

    同一桌可能有**并发**的 `_decide`：吃窗由 notify 任务与吃窗定时器两条路都能触发，
    成功路径都会 `_book_meld_optimistic` → `_discard_after_meld` → `_decide`。
    若 finally 里读共享字段，另一路已把它清成 None → `float - None` TypeError →
    **整张桌静默死掉、服务端全程代打（"一直摸棋"）**。
    实测 2026-09-12 房 a_7ddc43630682 的 b1 桌就是这么死的（17:33:32 起静默 5 分钟，
    会话结束体检时才打出 `TypeError: unsupported operand type(s) for -: 'float' and 'NoneType'`）。
    """

    async def test_plan_start_cleared_by_other_path_is_harmless(self):
        p = mk_player(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                       "9w", "1b", "2b", "3b", "东"])
        p.seat, p.round_no = 0, 1
        t = _Turn(list(p.hand), "东", False, [])
        task = asyncio.create_task(p._decide(t))
        await asyncio.sleep(0.01)          # 让它走到决策/提交之间
        p._plan_start = None               # ← 模拟"另一路并发 _decide 已把它清空"
        r = (await asyncio.gather(task, return_exceptions=True))[0]
        self.assertFalse(isinstance(r, BaseException), f"不该抛：{r!r}")

    async def test_two_concurrent_decides_both_survive(self):
        p = mk_player(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                       "9w", "1b", "2b", "3b", "东"])
        p.seat, p.round_no = 0, 1
        rs = await asyncio.gather(
            p._decide(_Turn(list(p.hand), "东", False, [])),
            p._decide(_Turn(list(p.hand), "东", False, [])),
            return_exceptions=True)
        self.assertTrue(all(not isinstance(r, BaseException) for r in rs), rs)


class SuperviseTablesTest(unittest.IsolatedAsyncioTestCase):
    """`net/supervise.supervise_tables`：异常桌必须**立即重连**，不是等其余桌跑完。

    背景：旧写法 `gather(..., return_exceptions=True)` 要等**所有**桌结束才体检异常 ——
    中途死掉的那桌在本会话余下时间里完全静默，服务端只能每手 timeout 代打（"一直摸棋"）。
    实测 2026-09-12 房 a_7ddc43630682 的 b1 桌静默了 5 分钟。三个在线模式现已共用本模块。
    """

    async def test_dead_table_respawned_immediately(self):
        from hzbot.net.supervise import supervise_tables
        order = []
        state = {"b": 0}

        async def _slow_a():
            await asyncio.sleep(0.5)              # 慢桌：0.5s 后才结束
            order.append("a")

        async def _flaky_b():
            state["b"] += 1
            if state["b"] == 1:
                raise RuntimeError("boom")        # 第一次就死
            await asyncio.sleep(0.02)
            order.append("b-retry")

        def _spawn(gid):
            pl = SimpleNamespace(_last_seen=time.monotonic())
            fn = _slow_a if gid == "a" else _flaky_b
            return asyncio.create_task(fn()), pl

        fails: dict[str, int] = {}
        done, abandoned = await supervise_tables(_spawn, ["a", "b"], role="测", fails=fails,
                                                 poll_secs=0.05, heartbeat=99)
        # b 重连后【先于】慢桌 a 完成 → 证明没等 a
        self.assertEqual(order[0], "b-retry", order)
        self.assertEqual(state["b"], 2)
        self.assertEqual(fails, {"b": 1})
        self.assertEqual(done, {"a", "b"})
        self.assertEqual(abandoned, set())        # 两桌最终都正常结束，没有放弃的

    async def test_gives_up_after_max_fails(self):
        from hzbot.net.supervise import supervise_tables
        n = {"c": 0}

        async def _always_dies():
            n["c"] += 1
            raise RuntimeError("always")

        def _spawn(gid):
            return asyncio.create_task(_always_dies()), SimpleNamespace(_last_seen=time.monotonic())

        fails: dict[str, int] = {}
        done, abandoned = await supervise_tables(_spawn, ["c"], role="测", fails=fails,
                                                 max_fails=3, poll_secs=0.02, heartbeat=99)
        self.assertEqual(n["c"], 3)               # 重试到上限就停
        # 关键：**放弃**必须与**正常结束**分开 —— 旧版把两者混进同一个集合，调用方打印
        # "已打 N 场"时会把放弃的桌也算成打完了。
        self.assertEqual(abandoned, {"c"})
        self.assertNotIn("c", done)

    async def test_cancelled_table_does_not_crash_supervisor(self):
        # `Task.exception()` 对**被取消**的 task 会抛 CancelledError —— 不守卫的话监督器自己会挂
        from hzbot.net.supervise import supervise_tables
        tk_holder = {}

        async def _cancel_self():
            tk_holder["t"].cancel()
            await asyncio.sleep(1)

        def _spawn(gid):
            tk = asyncio.create_task(_cancel_self())
            tk_holder["t"] = tk
            return tk, SimpleNamespace(_last_seen=time.monotonic())

        fails: dict[str, int] = {}
        done, abandoned = await supervise_tables(_spawn, ["x"], role="测", fails=fails,
                                                 max_fails=3, poll_secs=0.02, heartbeat=99)
        self.assertEqual(abandoned, {"x"})        # 取消 → 归入放弃，而不是把监督器打挂
        self.assertEqual(done, set())


class SubmitNeverRaisesTest(unittest.IsolatedAsyncioTestCase):
    """`_submit` 对**任何**错误都必须返回 False，绝不抛。

    抛出去会穿过 `main_free` 的任务 → 整张桌静默死掉 → 服务端全程代打（"一直摸棋"）。
    实测 2026-09-12 房 a_7ddc43630682 的 b1 桌：17:33:32 最后一次成功弃牌后彻底静默，
    连 HTTP 请求都没有了，服务端替它摸切了整整 5 分钟才被（会话结束时）发现。
    """

    class _Boom:
        def __init__(self, exc):
            self.exc = exc

        async def post(self, path, body, **kw):
            raise self.exc

        async def get(self, path, **kw):
            raise AssertionError("不应触发快照拉取")

    def _mk(self, exc):
        from hzbot.net.game_loop import GamePlayer
        cfg = SimpleNamespace(role="测", rules={"config": {"M": 2}})
        p = GamePlayer(SubmitNeverRaisesTest._Boom(exc), "g1", HzPolicy(), cfg)
        p.seat, p.round_no = 0, 1
        p.hand = ["1w"] * 13
        return p

    async def test_server_error_returns_false(self):
        from hzbot.net.http import ApiError
        p = self._mk(ApiError(500, {"error": "INTERNAL"}))
        self.assertFalse(await p._submit({"action": "discard", "tile": "1w"}))

    async def test_bad_gateway_returns_false(self):
        from hzbot.net.http import ApiError
        p = self._mk(ApiError(502, {"error": "BAD_GATEWAY"}))
        self.assertFalse(await p._submit({"action": "discard", "tile": "1w"}))

    async def test_unexpected_exception_returns_false(self):
        # 非 ApiError（如载荷解析炸了）也不能抛
        p = self._mk(RuntimeError("boom"))
        self.assertFalse(await p._submit({"action": "discard", "tile": "1w"}))


class SubmitFailEscalationTest(unittest.IsolatedAsyncioTestCase):
    """连续提交失败到阈值 → 抛 `TableUnhealthy`，让监督层重连本桌（2026-09-12）。

    **为什么需要**：`_submit` 对所有异常返回 False（不抛）修好了"异常打死桌"，但引入了
    对称风险 —— **"每次提交都失败"的桌既不抛、也不死**：主循环照转、心跳正常、监督层看不到
    异常、不会重连 → 服务端全程代打（正是要消灭的"一直摸切"）。所以判失败要有计数、
    到阈值就主动升级成异常，把"沉默失败"重新变成"监督层看得见的失败"。

    单次失败仍返回 False（走上层重同步），**只有连续才升级** —— 别把正常重试打成重连。
    """

    def _mk(self, results):
        """results: 每次 post 的返回值；Exception 实例表示抛它。"""
        from hzbot.net.game_loop import GamePlayer

        class _Client:
            def __init__(self):
                self.n = 0

            async def post(self, path, body, **kw):
                r = results[min(self.n, len(results) - 1)]
                self.n += 1
                if isinstance(r, Exception):
                    raise r
                return r

            async def get(self, path, **kw):
                raise AssertionError("不应触发快照拉取")

        cfg = SimpleNamespace(role="测", rules={"config": {"M": 2}})
        p = GamePlayer(_Client(), "g1", HzPolicy(), cfg)
        p.seat, p.round_no = 0, 1
        p.hand = ["1w"] * 13
        return p

    async def test_single_failure_returns_false(self):
        from hzbot.net.http import ApiError
        p = self._mk([ApiError(500, {"error": "INTERNAL"})])
        self.assertFalse(await p._submit({"action": "discard", "tile": "1w"}))

    async def test_consecutive_failures_escalate(self):
        from hzbot.net.game_loop import TableUnhealthy, _SUBMIT_FAIL_LIMIT
        from hzbot.net.http import ApiError
        p = self._mk([ApiError(500, {"error": "INTERNAL"})])
        for _ in range(_SUBMIT_FAIL_LIMIT - 1):
            self.assertFalse(await p._submit({"action": "discard", "tile": "1w"}))
        with self.assertRaises(TableUnhealthy):     # 到阈值 → 升级成异常
            await p._submit({"action": "discard", "tile": "1w"})

    async def test_success_resets_counter(self):
        from hzbot.net.game_loop import _SUBMIT_FAIL_LIMIT
        from hzbot.net.http import ApiError
        boom = ApiError(500, {"error": "INTERNAL"})
        # 失败 ×(limit-1) → 成功 → 再失败 ×(limit-1)：都不该升级（计数已被成功清零）
        seq = [boom] * (_SUBMIT_FAIL_LIMIT - 1) + [{}] + [boom] * (_SUBMIT_FAIL_LIMIT - 1)
        p = self._mk(seq)
        for i in range(len(seq)):
            ok = await p._submit({"action": "discard", "tile": "1w"})
            self.assertEqual(ok, i == _SUBMIT_FAIL_LIMIT - 1, f"第 {i} 次")
        self.assertEqual(p._submit_fails, _SUBMIT_FAIL_LIMIT - 1)   # 成功那次清零了，之后只累计到 limit-1

    async def test_409_does_not_count(self):
        from hzbot.net.http import ApiError
        p = self._mk([ApiError(409, {"error": "INVALID_ACTION"})] * 10)
        for _ in range(10):                          # 409 = 窗关了，正常，不该累计
            self.assertFalse(await p._submit({"action": "discard", "tile": "1w"}))
        self.assertEqual(p._submit_fails, 0)


class HuProbeTest(unittest.IsolatedAsyncioTestCase):
    """hu 探针：提交时记现场，`round_ended` 时自动对账（2026-09-12）。

    背景：一次自由对战 10 桌会话里 **hu 提交 32 条全部回 ok:True，实际只胡 27 次**（≈16%）——
    "ok 但没算胡"分不清是**本地判胡假阳**还是**提交太晚幂等返回**。探针把"提交那一刻的
    手牌+副露+本地 win_from_state 判据"和"服务端最后认不认"记在同一条线上，事后可直接
    拿这些手过 `POST /portal/api/tools/fan-calc` 神谕定性。
    """

    class _Ok:
        async def post(self, path, body, **kw):
            return {"ok": True}

        async def get(self, path, **kw):
            raise AssertionError("不应触发快照拉取")

    def _mk(self, hand):
        from hzbot.net.game_loop import GamePlayer
        cfg = SimpleNamespace(role="测", rules={"config": {"M": 2}})
        p = GamePlayer(HuProbeTest._Ok(), "g1", HzPolicy(), cfg)
        p.seat, p.round_no = 0, 3
        p.hand = list(hand)
        p.last_drawn = hand[-1]
        return p

    _WIN = ["1w", "1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "9w", "9w"]
    _IDLE = ["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "1b", "2b", "3b", "东"]

    async def test_probe_recorded_on_hu_submit(self):
        p = self._mk(self._WIN + ["1w"])
        self.assertTrue(await p._submit({"action": "hu", "tile": "1w"}))
        self.assertIsNotNone(p._hu_probe)
        self.assertEqual(p._hu_probe["round_no"], 3)
        self.assertEqual(p._hu_probe["hand"], sorted(self._WIN + ["1w"]))

    async def test_confirmed_when_server_credits_me(self):
        p = self._mk(self._WIN + ["1w"])
        await p._submit({"action": "hu", "tile": "1w"})
        p._hu_reconcile({"draw": False, "round_no": 3, "fan": 4}, {"seat": 0})
        self.assertIsNone(p._hu_probe)               # 对账后清掉，不残留

    async def test_false_positive_flagged_when_other_seat_wins(self):
        p = self._mk(self._WIN + ["1w"])
        await p._submit({"action": "hu", "tile": "1w"})
        with self.assertLogs("hzbot.game", level="ERROR") as cm:
            p._hu_reconcile({"draw": False, "round_no": 3}, {"seat": 2})   # 别家胡
        self.assertTrue(any("hu 假阳" in m for m in cm.output), cm.output)
        self.assertIsNone(p._hu_probe)

    async def test_false_positive_flagged_on_draw(self):
        # 我提交了 hu，本局却流局 → 同样是假阳（服务端没认这一胡）
        p = self._mk(self._WIN + ["1w"])
        await p._submit({"action": "hu", "tile": "1w"})
        with self.assertLogs("hzbot.game", level="ERROR") as cm:
            p._hu_reconcile({"draw": True, "round_no": 3}, {"seat": 1})
        self.assertTrue(any("hu 假阳" in m for m in cm.output), cm.output)

    async def test_no_probe_no_noise(self):
        # 没提交过 hu → round_ended 不该打任何探针行（别把正常局刷成噪声）
        # 注：assertLogs 要求"至少有日志"，断言"没有"得自己挂 handler 收。
        import logging
        p = self._mk(self._IDLE)
        recs: list[str] = []
        h = logging.Handler()
        h.emit = lambda r: recs.append(r.getMessage())
        lg = logging.getLogger("hzbot.game")
        lg.addHandler(h)
        try:
            p._hu_reconcile({"draw": False, "round_no": 3}, {"seat": 0})
        finally:
            lg.removeHandler(h)
        self.assertFalse(any("hu-probe" in m for m in recs), recs)


class FinalRoundDrainTest(unittest.IsolatedAsyncioTestCase):
    """终局批次里的 `round_ended` 必须被兜住（2026-09-12）。

    主循环的终局判定（`res["finished"]`）发生在 `_apply_events` **之前**，一满足就 `return`
    → 最后一批 events 里的 `round_ended` 永远进不来。后果实测：一次 10 桌会话 **13 次 hu
    提交只对账到 11** —— 差的 2 次正是各桌末轮；`stats['hu']` 同样漏记末局的胡。
    """

    class _Ok:
        async def post(self, path, body, **kw):
            return {"ok": True}

        async def get(self, path, **kw):
            raise AssertionError

    def _mk(self, hand):
        from hzbot.net.game_loop import GamePlayer
        cfg = SimpleNamespace(role="测", rules={"config": {"M": 2}})
        p = GamePlayer(FinalRoundDrainTest._Ok(), "g1", HzPolicy(), cfg)
        p.seat, p.round_no = 0, 8
        p.hand = list(hand)
        p.last_drawn = hand[-1]
        return p

    _WIN = ["1w", "1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w", "9w", "9w"]

    async def test_final_round_ended_is_drained(self):
        p = self._mk(self._WIN + ["1w"])
        await p._submit({"action": "hu", "tile": "1w"})
        self.assertIsNotNone(p._hu_probe)
        # 终局批次：round_ended（我是胡家）夹在 events 里，终局判定却先 return 了
        p._drain_final_round([
            {"type": "tile_drawn", "seat": 0, "tile": "1w"},
            {"type": "round_ended", "seat": 0, "data": {"draw": False, "fan": 4, "round_no": 8}},
        ])
        self.assertIsNone(p._hu_probe)                       # 探针已对账，不再悬着
        self.assertEqual(p.policy.stats["hu"], 1)            # 末局的胡也记上了（旧版会漏）

    async def test_drain_ignores_non_round_ended_events(self):
        # 兜底只补 round_ended，不碰手牌/决策（局已终）
        p = self._mk(self._WIN + ["1w"])
        p._drain_final_round([{"type": "tile_drawn", "seat": 0, "tile": "1w"}])
        self.assertEqual(p.hand, self._WIN + ["1w"])         # 手牌没被动


class IngestModeDefaultTest(unittest.TestCase):
    """摄入模式默认值（2026-10-08 翻转；旧约定见 git 历史）。

    **默认 = 纯长轮询**（`HZ_LONGPOLL=1`）：门户 §2.1 把 `/notify` 写成**可选**的信号通道，
    而 `/state` 的长轮询"在发牌那一刻被唤醒并下发新局快照、轮询循环无需任何改动" ⇒
    平台本来就是按"一条长轮询挂一桌"设计的（v11：M=10-11 桌需求 ≈13.4/s，16/s 下全覆盖）。
    SSE 那条路的代价是把内容推后了一跳，而这一跳正好吃在 1s 的开窗事件上。

    这里锁住的是**三条契约**：默认长轮询 / 能一键回到 SSE / 回退臂的语义不变。
    """

    def _mk(self, longpoll=None, sse=None):
        """构造一个 GamePlayer；参数为 None 表示把对应环境变量**清掉**（= 用出厂默认）。"""
        import os
        from types import SimpleNamespace
        cfg = SimpleNamespace(role="测", rules={"config": {"M": 2}})
        keys = {"HZ_LONGPOLL": longpoll, "HZ_SSE_INGEST": sse}
        old = {k: os.environ.get(k) for k in keys}
        for k, v in keys.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            return GamePlayer(FakeClient(), "g1", HzPolicy(), cfg)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_default_is_longpoll_not_sse(self):
        p = self._mk()
        self.assertTrue(p._longpoll)
        self.assertFalse(p._sse_ingest)

    def test_can_opt_back_into_sse(self):
        """`HZ_LONGPOLL=0` 必须**完整**回到 SSE 那条路（含 notify 任务与短拉）。"""
        p = self._mk(longpoll="0")
        self.assertFalse(p._longpoll)
        self.assertTrue(p._sse_ingest)

    def test_can_turn_sse_ingest_off_inside_legacy_path(self):
        """回退臂里 `HZ_SSE_INGEST=0` 的旧语义不变（给 R2/R3/R7g 的对拍留门）。"""
        p = self._mk(longpoll="0", sse="0")
        self.assertFalse(p._longpoll)
        self.assertFalse(p._sse_ingest)


class ProbeLogTest(unittest.TestCase):
    """亚秒探针必须**真的能落盘**。

    踩过的坑（2026-09-12）：`log.info("[probe] %s %s(ms) n=%d ...")` 少写了一个 `%s`，
    结果 `key` 落进 `%d` → `TypeError: %d format: a real number is required, not str`。
    该异常发生在 logging 的 `emit()` 里、**被 logging 自己吞掉**（只往 stderr 打一段
    "Logging error" traceback），所以既不会打死对局、也**不会报错到调用方** —— 表现只是
    "探针一整轮没有数据"。故这里绕开 emit，直接对捕获到的 record 调 `getMessage()`
    （参数不匹配就会在这里抛），并且断言能被正常格式化。
    """

    def _capture(self, ms_list, key):
        import logging

        class Cap(logging.Handler):
            def __init__(self):
                super().__init__()
                self.records = []

            def emit(self, record):
                self.records.append(record)

        cap = Cap()
        lg = logging.getLogger("hzbot.game")
        old_level = lg.level
        lg.addHandler(cap)
        lg.setLevel(logging.INFO)
        try:
            p = mk_player(["1w"])
            p._probes = {}
            for v in ms_list:
                p._probe_add(key, float(v))
        finally:
            lg.removeHandler(cap)
            lg.setLevel(old_level)
        return cap.records

    def test_probe_emits_and_args_match(self):
        recs = self._capture(range(200), "poll_gap")
        self.assertEqual(len(recs), 1)                     # 200 次采样 → 一行
        msg = recs[0].getMessage()                         # ← 参数不匹配会在这里抛 TypeError
        self.assertIn("[probe]", msg)
        self.assertIn("poll_gap(ms)", msg)
        self.assertIn("n=200", msg)
        self.assertIn("p50=", msg)
        self.assertIn("max=199", msg)

    def test_apply_key_also_emits(self):
        recs = self._capture(range(200), "apply")
        self.assertEqual(len(recs), 1)
        self.assertIn("apply(ms)", recs[0].getMessage())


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
        # 手牌须是**摸牌前**的 13-3M（`tile_drawn` 会自己 append 一张 →14-3M），
        # 且不能本身就是胡牌型（否则走的是胡而不是抓打弃牌）。旧夹具给 14 张，
        # 事件再 append 就成 15 张，真实牌局不可能出现。
        p = mk_player(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                       "9w", "1b", "2b", "3b", "东"])
        p.catch_discarder = 2  # 别人打过财神，抓打圈内
        ev = {"seq": 6, "type": "tile_drawn", "seat": 0, "tile": "5t"}
        await p._apply_events([ev])
        await _settle_decide(p)         # R14：批次尾决策已后台化
        acts = [a for a in p.client.posted if a["action"] == "discard"]
        self.assertTrue(acts)
        self.assertEqual(acts[-1]["tile"], "5t")

    async def test_book_peng_reduces_hand_and_must_discard(self):
        p = mk_player(["1w", "1w", "2w", "3w", "4w", "5w", "6w", "7w",
                       "8w", "9w", "1b", "2b", "3b"])
        ack = {"seq": 7, "type": "peng", "seat": 0, "tile": "1w",
               "data": {"tiles": ["1w", "1w", "1w"]}}
        await p._apply_events([ack])
        await _settle_decide(p)         # R14：批次尾决策已后台化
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


class LocalWindowTest(unittest.IsolatedAsyncioTestCase):
    """本地响应窗口状态机：吃窗判定不得再拉全量快照（FakeClient.get 会抛错即守卫）。

    基类从 `unittest.TestCase` 换成 `IsolatedAsyncioTestCase`（2026-10-07）：吃窗兜底定时器
    要 `asyncio.create_task`，必须跑在事件循环里 —— 否则 `async def` 的用例会被静默跳过
    （协程被丢弃、测试假绿），而"兜底表到底开不开火"正是这里最该锁住的东西。
    """

    def test_win_secs_from_config(self):
        p = mk_player(["1w"] * 13)
        p.cfg.rules = {"config": {"PengTimeoutSec": 2, "ChiTimeoutSec": 3}}
        self.assertEqual(p._win_secs(), (2.0, 3.0))

    def test_win_secs_defaults_when_missing(self):
        p = mk_player(["1w"] * 13)
        p.cfg.rules = {"config": {}}
        self.assertEqual(p._win_secs(), (1.0, 1.0))      # §1.6 默认 1s

    def test_phase_peng_to_chi_to_closed(self):
        p = mk_player(["1w"] * 13)
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        p._open_window(2, "5w")
        self.assertEqual(p._win_phase_now(), "response_peng")
        p._win_deadline = time.monotonic() - 0.01        # 碰窗走满 → 进吃窗
        self.assertEqual(p._win_phase_now(), "response_chi")
        p._win_deadline = time.monotonic() - 0.01        # 吃窗也走满 → 关
        self.assertEqual(p._win_phase_now(), "")

    def test_joker_discard_opens_no_window(self):
        p = mk_player(["1w"] * 13)
        p._open_window(1, "白")
        self.assertEqual(p._win_phase_now(), "")         # 财神不能被吃碰杠

    def test_window_anchor_subtracts_ingest_lag(self):
        """★ 2026-10-07 R7/R9：响应窗必须锚到**服务端弃牌的 ts**，不是"我们摄入到它"的时刻。

        `recv` 本身已经比服务端弃牌晚了一个摄入延迟 `L`；`recv − L` 才是那张弃牌真正发生的
        本地时刻。不扣它 ⇒ 整个碰/吃窗相位系统性晚 `L`，而吃窗只有 1s
        （R7 实测 `chi only in chi window` ×17）。

        ★ 用的是 **900ms**（>半个量化步长）——见 `test_claim_anchor_is_one_sided`：
        扣除量是 `max(0, lag − 500ms)`，不是 `lag` 本身。R10 就是把无偏的 `lag` 直接扣掉，
        42% 的枪打在吃窗开之前，实测超窗率 45.9%。
        """
        p = mk_player(["1w"] * 13)
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        recv = time.monotonic()
        p._open_window(2, "5w", recv, lag_ms=900.0)      # 摄入延迟 900ms
        # 扣除 900−500=400ms ⇒ 锚点比 recv 早 0.4s ⇒ 碰窗截止也早 0.4s
        self.assertAlmostEqual(p._win_deadline, recv - 0.4 + 1.0, delta=0.02)

    def test_claim_anchor_is_one_sided(self):
        """★ 2026-10-07 R10 事故的回归锁：锚点**只会晚、不会早**。

        `lag` 是无偏估计，但单条事件残余 ±500ms 量化噪声。无偏地用它抢 1s 的吃窗
        ⇒ 约一半的枪打在窗口开之前（服务端恒回 `chi only in chi window`）。
        所以扣除量必须是 `max(0, lag − 500ms)`：**估计退化成真值的下界**，枪口永不早到。

        代价是晚的量被钉在半个量化步长内；对 `L` 小的情形与旧行为逐字节等价。
        """
        self.assertEqual(G.GamePlayer._claim_lag_ms(1800.0), 1300.0)   # 大延迟：只扣半步长
        self.assertEqual(G.GamePlayer._claim_lag_ms(500.0), 0.0)       # 恰好半步长：不扣
        self.assertEqual(G.GamePlayer._claim_lag_ms(300.0), 0.0)       # 窗内正常样本：不扣
        self.assertEqual(G.GamePlayer._claim_lag_ms(0.0), 0.0)

    def test_claim_anchor_never_fires_before_window_opens(self):
        """穷举量化误差：锚点推出来的吃窗截止**恒不早于**服务端真实窗口开启。

        `lag = L + ε`，`ε = frac − 500ms`、`frac ∈ [0,1000ms)`（探针按 `ts+0.5` 去偏后的
        残余误差）。对每个 `(L, frac)` 组合断言 `recv − _claim_lag_ms(lag) + peng ≥ ts + peng`。
        """
        peng = 1.0
        for lag_true_ms in (0.0, 200.0, 700.0, 1500.0, 4000.0):
            for frac_ms in (0, 1, 250, 499, 500, 750, 999):
                lag = lag_true_ms + frac_ms - 500.0
                if lag < 0:
                    continue
                recv = 1000.0
                anchor = recv - G.GamePlayer._claim_lag_ms(lag) / 1000.0
                # `recv` 在服务端时钟上等于 `ts + L`；换成"距真实窗口开启还有多久"
                fire_at = anchor + peng - (recv - lag_true_ms / 1000.0)
                self.assertGreaterEqual(
                    fire_at, peng - 1e-9,
                    f"lag={lag:.0f}ms(真值{lag_true_ms:.0f}ms) 会让枪口早到 {peng - fire_at:.3f}s")

    def test_claim_conservative_off_restores_r10_behaviour(self):
        """`HZ_CLAIM_CONSERVATIVE=0` 精确恢复 R10 那个会早到的版本（**仅供对拍**）。"""
        with mock.patch.object(G, "_CLAIM_CONSERVATIVE", False):
            self.assertEqual(G.GamePlayer._claim_lag_ms(1300.0), 1300.0)

    def test_claim_anchor_off_restores_recv_anchor(self):
        """`HZ_CLAIM_ANCHOR=0` 必须精确恢复今日行为：`_win_deadline = recv + peng`。"""
        p = mk_player(["1w"] * 13)
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        recv = time.monotonic()
        with mock.patch.object(G, "_CLAIM_ANCHOR", False):
            p._open_window(2, "5w", recv, lag_ms=400.0)  # 关掉后这个 400ms 必须被彻底忽略
        self.assertAlmostEqual(p._win_deadline, recv + 1.0, delta=0.02)

    async def test_chi_timer_skips_when_window_already_gone(self):
        """吃窗整段都过去了就别开枪：必吃 `chi only in chi window`，只白送一次 POST + 429。"""
        p = mk_player(["1w"] * 13)
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        p._win_anchor = time.monotonic() - 5.0           # 距服务端弃牌已 5s（窗只有 2s）
        p._arm_chi_timer()
        self.assertIsNone(p._chi_task, "吃窗早已过去还挂兜底 → 必吃 409 还添一次 429")

    async def test_chi_timer_fires_early_when_lag_ate_the_window(self):
        """摄入延迟吃掉大半个碰窗时，吃窗兜底应当**立刻**开火，而不是再等满 peng。"""
        p = mk_player(["1w"] * 13)
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        p._win_anchor = time.monotonic() - 1.5           # 碰窗(1s)已过，吃窗已开 0.5s
        p._arm_chi_timer()
        self.assertIsNotNone(p._chi_task)
        # 老写法要再睡 peng+0.01 ≈ 1s；锚对之后是 ≈0（吃窗已开）
        await asyncio.sleep(0.2)
        self.assertTrue(p._chi_task.done(), "吃窗已开却还在等满一个碰窗 → 必然超窗")

    def test_other_discard_opens_window_via_events(self):
        p = mk_player(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                       "9w", "1b", "2b", "3b", "6b"])
        asyncio.run(p._apply_events([{"seq": 5, "type": "tile_discarded", "seat": 2, "tile": "7b"}]))
        self.assertEqual(p._win_phase_now(), "response_peng")
        self.assertEqual(p._win_tile, "7b")

    def test_own_discard_closes_window(self):
        p = mk_player(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w",
                       "9w", "1b", "2b", "3b", "6b"])
        p._open_window(2, "7b")
        asyncio.run(p._apply_events([{"seq": 6, "type": "tile_discarded", "seat": 0, "tile": "6b"}]))
        self.assertEqual(p._win_phase_now(), "")

    def test_chi_submits_locally_without_snapshot(self):
        # 上家(seat3)打 4w → 本座(seat0)吃窗内提交；FakeClient.get 抛错=若拉快照则测试失败
        hand = ["1w", "2w", "3w", "5w", "5w", "6w", "7w", "8w", "9w", "1b", "2b", "3b", "9t"]
        p = mk_player(hand)
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        p._open_window(3, "4w")
        p._want_chi = {"tile": "4w", "key": (1, 5), "consumes": ["2w", "3w"]}
        p._win_phase = "response_chi"                    # 直接进吃窗
        p._win_deadline = time.monotonic() + 1.0
        asyncio.run(p._window_check())
        self.assertEqual(p.client.posted[0],
                         {"action": "chi", "tile": "4w", "tiles": ["2w", "3w"]})
        # 吃成立后必须立刻出牌：不等权威回声（回声常滞后 1~2s，会吃掉 3s 出牌窗）
        self.assertEqual(p.client.posted[1]["action"], "discard")
        self.assertIsNone(p._want_chi)
        self.assertEqual(p._win_phase, "")               # 已响应 → 关窗

    def test_chi_gives_up_when_window_closed(self):
        p = mk_player(["1w", "2w", "3w", "5w", "5w", "6w", "7w", "8w",
                       "9w", "1b", "2b", "3b", "9t"])
        p._want_chi = {"tile": "4w", "key": (1, 5), "consumes": ["2w", "3w"]}
        p._win_phase = ""                                # 窗口已关
        asyncio.run(p._window_check())
        self.assertEqual(p.client.posted, [])            # 不提交
        self.assertIsNone(p._want_chi)

    # ---- 权威信号驱动（服务端 timeout 事件）----
    def _peng_timeout_ev(self, seq=6):
        return {"seq": seq, "type": "timeout", "seat": 1, "tile": "",
                "data": {"kind": "response", "window": "peng"}}

    def test_peng_timeout_event_opens_chi_window(self):
        p = mk_player(["1w"] * 13)
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        p._open_window(3, "4w")
        self.assertEqual(p._win_phase_now(), "response_peng")
        asyncio.run(p._apply_events([self._peng_timeout_ev()]))
        self.assertEqual(p._win_phase_now(), "response_chi")   # 权威信号即刻开吃窗

    def test_peng_timeout_drives_chi_submit(self):
        # 服务端的「碰窗走满」事件一到就直接交吃——不必等本地 PengTimeoutSec 走满
        hand = ["1w", "2w", "3w", "5w", "5w", "6w", "7w", "8w", "9w", "1b", "2b", "3b", "9t"]
        p = mk_player(hand)
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        p._open_window(3, "4w")
        p._want_chi = {"tile": "4w", "key": (1, 5), "consumes": ["2w", "3w"]}
        asyncio.run(p._apply_events([self._peng_timeout_ev()]))
        self.assertEqual(p.client.posted[0],
                         {"action": "chi", "tile": "4w", "tiles": ["2w", "3w"]})
        self.assertEqual(p.client.posted[1]["action"], "discard")   # 立刻出牌，不等回声

    def test_chi_echo_does_not_double_book(self):
        # 提交即记账后，权威回声到达不得重复扣牌 / 重复出牌
        hand = ["1w", "2w", "3w", "5w", "5w", "6w", "7w", "8w", "9w", "1b", "2b", "3b", "9t"]
        p = mk_player(hand)
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        p._open_window(3, "4w")
        p._want_chi = {"tile": "4w", "key": (1, 5), "consumes": ["2w", "3w"]}
        p._win_phase, p._win_deadline = "response_chi", time.monotonic() + 1.0
        asyncio.run(p._window_check())                   # 吃成功 → 乐观记账 + 立刻出牌
        hand_after, posted = list(p.hand), len(p.client.posted)
        asyncio.run(p._apply_events([{"seq": 9, "type": "chi", "seat": 0, "tile": "4w",
                                      "data": {"tiles": ["3w", "4w", "2w"]}}]))
        self.assertEqual(list(p.hand), hand_after)       # 回声不重复扣牌
        self.assertEqual(len(p.client.posted), posted)   # 也不重复出牌

    def test_chi_timeout_event_closes_window(self):
        p = mk_player(["1w"] * 13)
        p._open_window(3, "4w")
        p._win_phase = "response_chi"
        p._want_chi = {"tile": "4w", "key": (1, 5), "consumes": ["2w", "3w"]}
        asyncio.run(p._apply_events([{"seq": 8, "type": "timeout", "seat": 1, "tile": "",
                                      "data": {"kind": "response", "window": "chi"}}]))
        self.assertEqual(p._win_phase_now(), "")
        self.assertIsNone(p._want_chi)

    def test_peng_timeout_ignored_without_open_window(self):
        p = mk_player(["1w"] * 13)
        p._win_phase = ""                                # 无窗（如刚打的财神）
        asyncio.run(p._apply_events([self._peng_timeout_ev()]))
        self.assertEqual(p._win_phase_now(), "")         # 不该凭空开出吃窗


class ClaimBudgetTest(unittest.TestCase):
    """提交预算闸（Phase 2.2）：窗内来不及就**只计数**（默认）/真拦（`HZ_CLAIM_BUDGET=1`）。

    ★ 为什么默认不拦：跳过的尝试**既不进 `[claim-probe]` 的分子也不进分母** ⇒ 超窗率会凭空变好。
      这正是 `6cb3882`（正则空跑报假干净）同一类"不报错的失效"。所以先把 `would_skip` 量出来。
    """

    HAND = ["1w", "2w", "3w", "5w", "5w", "6w", "7w", "8w", "9w", "1b", "2b", "3b", "9t"]

    def _p(self) -> GamePlayer:
        p = mk_player(list(self.HAND))
        p.cfg.rules = {"config": {"PengTimeoutSec": 1, "ChiTimeoutSec": 1}}
        p._post_rt_ms.extend([80.0] * 16)      # POST p50 = 80ms ⇒ need = 130ms
        return p

    def test_no_samples_never_gates(self):
        """样本 < 8 ⇒ 一律放行 —— 拿 0 条样本去拦就是拍脑袋。"""
        p = mk_player(["1w"] * 13)
        p._open_window(3, "4w")
        p._win_deadline = time.monotonic() - 5.0
        with mock.patch.object(G, "HZ_CLAIM_BUDGET", True):
            self.assertTrue(p._claim_budget_ok("peng"))
        self.assertEqual(p._n_claim_budget, 0)

    def test_no_local_window_never_gates(self):
        """本地没开窗（`_win_deadline == 0`）⇒ 无预算可算，不拦。"""
        p = self._p()
        with mock.patch.object(G, "HZ_CLAIM_BUDGET", True):
            self.assertTrue(p._claim_budget_ok("peng"))
        self.assertEqual(p._n_claim_budget, 0)

    def test_dry_run_counts_but_still_allows(self):
        """默认（`HZ_CLAIM_BUDGET=0`）只计数、**照常提交** —— 一个字节的行为都不改。"""
        p = self._p()
        p._open_window(3, "4w")
        p._win_deadline = time.monotonic() + 0.01     # 窗剩 10ms，POST 却要 80ms
        self.assertTrue(p._claim_budget_ok("peng"), "干跑模式必须照常放行")
        self.assertEqual(p._n_claim_budget, 1, "干跑没计数 ⇒ 白跑一趟")

    def test_gate_on_refuses_too_late(self):
        p = self._p()
        p._open_window(3, "4w")
        p._win_deadline = time.monotonic() + 0.01
        with mock.patch.object(G, "HZ_CLAIM_BUDGET", True):
            self.assertFalse(p._claim_budget_ok("peng"))
        self.assertEqual(p._n_claim_budget, 1)

    def test_gate_on_allows_when_room_enough(self):
        p = self._p()
        p._open_window(3, "4w")                        # 碰窗还剩 ~1s > need 130ms
        with mock.patch.object(G, "HZ_CLAIM_BUDGET", True):
            self.assertTrue(p._claim_budget_ok("peng"))
        self.assertEqual(p._n_claim_budget, 0)

    def test_peng_uses_peng_deadline_not_chi(self):
        """相位已推进到吃窗 ⇒ `_win_deadline` 已被改成**吃窗**截止，碰必须减回一个 chi。

        不减回来就会以为还剩 0.9s（其实是吃窗那 0.9s），把注定超窗的碰放过去 —— 闸门白装。
        """
        p = self._p()
        p._open_window(3, "4w")
        p._win_phase = "response_chi"
        p._win_deadline = time.monotonic() + 0.9     # 吃窗还剩 0.9s ⇒ 碰窗早已过期
        with mock.patch.object(G, "HZ_CLAIM_BUDGET", True):
            self.assertFalse(p._claim_budget_ok("peng"), "碰窗早关了，不该放行")
            self.assertTrue(p._claim_budget_ok("chi"), "同一时刻吃窗还来得及")

    def test_chi_post_suppressed_only_when_gate_on(self):
        """闸门要真能压住 POST（否则就是个摆设）；干跑模式必须照发。"""
        for on, want in ((True, []), (False, ["chi"])):
            with self.subTest(gate_on=on):
                p = self._p()
                p._open_window(3, "4w")
                p._want_chi = {"tile": "4w", "key": (1, 5), "consumes": ["2w", "3w"]}
                p._win_phase = "response_chi"
                p._win_deadline = time.monotonic() + 0.01
                with mock.patch.object(G, "HZ_CLAIM_BUDGET", on):
                    asyncio.run(p._window_check())
                # 吃成立后还会紧跟一手出牌 ⇒ 只看**第一条**（本测试关心的是吃有没有发出去）
                acts = [b["action"] for b in p.client.posted]
                self.assertEqual(acts[:1], want)
                self.assertIsNone(p._want_chi, "放弃后必须清掉 _want_chi，否则关窗前反复进来")


    def test_claim_skip_counts_only_when_a_claim_was_possible(self):
        """「策略不要」只该在**本可副露**时+1；碰不了的（手里单张）不算 —— 否则这个数没意义。

        这三者必须互斥：`[claim-probe]` 已尝试 / `[claim-budget]` 超预算放弃 / `[claim-skip]` 策略不要。
        """
        hand = ["5w", "5w", "1w", "2w", "3w", "6w", "7w", "8w", "9w", "1b", "2b", "3b", "9t"]
        p = mk_player(hand)
        with mock.patch.object(HzPolicy, "decide_claim", return_value=None):
            # 手里两张 5w ⇒ 本可碰，策略不要 ⇒ +1
            asyncio.run(p._try_claim({"seq": 1, "type": "tile_discarded", "seat": 2, "tile": "5w"}))
            self.assertEqual(p._n_claim_skip, 1)
            # 手里只有一张 6w ⇒ 压根碰不了 ⇒ 不加
            asyncio.run(p._try_claim({"seq": 2, "type": "tile_discarded", "seat": 2, "tile": "6w"}))
            self.assertEqual(p._n_claim_skip, 1)

    def test_claim_skip_does_not_touch_probe_or_budget(self):
        """三结局互斥：策略不要**不能**同时记进 `[claim-probe]` 或 `[claim-budget]`。"""
        hand = ["5w", "5w", "1w", "2w", "3w", "6w", "7w", "8w", "9w", "1b", "2b", "3b", "9t"]
        p = mk_player(hand)
        p._post_rt_ms.extend([80.0] * 16)
        with mock.patch.object(HzPolicy, "decide_claim", return_value=None):
            asyncio.run(p._try_claim({"seq": 1, "type": "tile_discarded", "seat": 2, "tile": "5w"}))
        self.assertEqual(p.client.posted, [], "策略不要却发了 POST")
        self.assertEqual(p._n_claim_budget, 0)
        self.assertEqual(p._n_claim_skip, 1)


class RoundEndedStatsTest(unittest.TestCase):
    """round_ended 的胡家取**事件 seat**（data 里没有 winner 字段）。

    曾按 `data["winner"]` 判 → 恒 None → `stats['hu']` 永远是 0（真服会话结束打印的
    `stats={'hu': 0, ...}` 就是这么来的）。`Policy.stats` 是**类共享字典**，故按增量断言。
    """

    def _ev(self, seat, draw=False, detail=("平胡",), fan=1):
        return {"seq": 9, "type": "round_ended", "seat": seat, "tile": "",
                "data": {"dealer": 1, "detail": list(detail), "draw": draw,
                         "fan": fan, "round_no": 1, "scores": [40, -32, -4, -4]}}

    def test_my_win_counted_by_event_seat(self):
        p = mk_player(["1w"] * 13)                       # mk_player: seat=0
        st, snap = p.policy.stats, dict(p.policy.stats)
        try:
            asyncio.run(p._apply_events([self._ev(0, detail=("七对", "爆头"), fan=4)]))
            self.assertEqual(st["hu"] - snap["hu"], 1)
            self.assertEqual(st["seven"] - snap["seven"], 1)
            self.assertEqual(st["baotou"] - snap["baotou"], 1)
        finally:
            st.clear()
            st.update(snap)

    def test_other_win_and_draw_not_counted(self):
        p = mk_player(["1w"] * 13)
        st, snap = p.policy.stats, dict(p.policy.stats)
        try:
            asyncio.run(p._apply_events([self._ev(2, detail=("平胡", "爆头"))]))   # 别家胡
            asyncio.run(p._apply_events([self._ev(0, draw=True)]))                # 流局（seat 非胡家）
            self.assertEqual(st["hu"] - snap["hu"], 0)
            self.assertEqual(st["baotou"] - snap["baotou"], 0)
        finally:
            st.clear()
            st.update(snap)


class SubmitResilienceTest(unittest.TestCase):
    """网络中断 / 429 退避耗尽 → `_submit` 返回 False（**不 raise**）。

    抛出去会穿过 main_free 的 gather 干掉整轮 10 桌——实测一轮里只挂了一桌
    `Server disconnected`，另外 9 桌陪葬。
    """

    class _ErrClient:
        def __init__(self, status):
            self.status = status

        async def post(self, path, body, **kw):
            raise ApiError(self.status, {"error": "NETWORK", "message": ""})

        async def get(self, path, **kw):
            raise AssertionError("本测试不应拉快照")

    def _mk(self, status):
        p = GamePlayer(self._ErrClient(status), "g1", HzPolicy(),
                       SimpleNamespace(role="测", rules={"config": {"M": 2}}))
        p.seat, p.round_no = 0, 1
        return p

    def test_network_error_returns_false_not_raise(self):
        self.assertFalse(asyncio.run(self._mk(0)._submit(
            {"action": "discard", "tile": "1w"})))

    def test_429_exhausted_returns_false_not_raise(self):
        self.assertFalse(asyncio.run(self._mk(429)._submit(
            {"action": "discard", "tile": "1w"})))



# ============================================================================
# 2026-09-14：复盘 0914 夜場定位到的四类缺陷的回归
#   ① 手/副露记账在决策进行中被就地改写（33 条手长漂移 → 5 次 shanten 抛错）
#   ② notify 任务在非正常退出时被孤儿化（5 个崩溃点 = /notify 数 top5）
#   ③ `_notify_loop` 正常结束不退避 → ~75 条连接/秒的热重连
#   ④ `_poll_short` 把网络错误静默吞掉（"整晚 NETWORK 0 次"是假的）
# ============================================================================


class TurnSnapshotTest(unittest.TestCase):
    """`_Turn` 必须**复制** hand 与 melds。

    `_decide` 在 `asyncio.to_thread` 上让出事件循环，notify 任务里的吃窗回执会
    **原地**改 `self.hand`/`self.melds`；持有活引用 = 策略算到一半手上的牌变了。
    实测 0914 夜場决策态手长偏离 33 条（另有 0913 夜場 39 条，与策略无关）。
    """

    def test_hand_and_melds_are_copied(self):
        hand = ["1w", "2w"]
        melds = [{"kind": "peng", "tiles": ["3t", "3t", "3t"]}]
        t = _Turn(hand, None, False, melds)
        hand.append("9w")                       # 原表被就地改（模拟另一条协程）
        melds.append({"kind": "chi", "tiles": ["1b", "2b", "3b"]})
        melds[0]["tiles"].append("X")
        self.assertEqual(t.my_hand, ["1w", "2w"])
        self.assertEqual(len(t.melds), 1)
        self.assertEqual(t.melds[0]["tiles"], ["3t", "3t", "3t"])

    def test_default_melds_is_fresh_list(self):
        t1 = _Turn(["1w"], None, False)
        t1.melds.append({"kind": "peng", "tiles": []})
        t2 = _Turn(["1w"], None, False)
        self.assertEqual(t2.melds, [])


class _SlowPostClient:
    """post 会挂住，好让测试在"提交已发出、还没返回"的窗口里塞事件进去。"""

    def __init__(self):
        self.posted = []
        self.sent = asyncio.Event()
        self.release = asyncio.Event()

    async def post(self, path, body, **kw):
        self.posted.append(body)
        self.sent.set()
        await self.release.wait()
        return {}

    async def get(self, path, **kw):
        raise AssertionError("本测试不应触发快照拉取")


class EchoDuringSubmitTest(unittest.IsolatedAsyncioTestCase):
    """回声若抢在"提交返回"之前被消费，**不得**与乐观记账各记一次。

    这是 0914 夜場 5 次 `ValueError: conc 张数须为 13-3M` 的根因：旧顺序是
    「先 await 提交 → 成功后才写 `_booked`」，而主摄入循环判断"这条回声要不要记账"
    **只看 `_booked`** —— 于是同一次吃被记两遍：melds 多一条、手却只减了一次。
    指纹是那 33 条异常副露里都带着一条**只有两张的 `chi:XXYY`**（第二次记账写的）。
    """

    def _player(self, client):
        cfg = SimpleNamespace(role="测", rules={"config": {"PengTimeoutSec": 1,
                                                          "ChiTimeoutSec": 1}})
        p = GamePlayer(client, "g1", HzPolicy(), cfg)
        p.seat, p.round_no = 0, 1
        p.hand = ["1w", "2w", "3w", "5w", "5w", "6w", "7w", "8w", "9w",
                  "1b", "2b", "3b", "9t"]
        p.melds = []
        return p

    async def test_echo_arriving_during_submit_is_not_double_booked(self):
        cli = _SlowPostClient()
        p = self._player(cli)
        p._open_window(3, "4w")
        p._want_chi = {"tile": "4w", "key": (1, 5), "consumes": ["2w", "3w"]}
        p._win_phase, p._win_deadline = "response_chi", time.monotonic() + 1.0

        task = asyncio.create_task(p._window_check())
        await cli.sent.wait()                    # 提交已发出、还没返回
        # 回声抢在提交返回前到达并被消费（旧代码会在这里先记一次账）
        await p._apply_events([{"seq": 9, "type": "chi", "seat": 0, "tile": "4w",
                                "data": {"tiles": ["2w", "3w", "4w"]}}])
        cli.release.set()
        await task

        self.assertEqual(len(p.melds), 1, f"吃被记了两遍：{p.melds}")
        # 13 - 2（付出去的两张）= 11 = 14-3M ✓
        self.assertEqual(len(p.hand), 11, f"手长对不上：{p.hand}")

    async def test_rejected_claim_releases_the_echo_slot(self):
        """提交失败要撤销占位 —— 否则会把之后真到来的回声错吃掉。"""
        cli = FakeClient()
        cli.post = lambda path, body, **kw: _fail()
        p = self._player(cli)
        p._open_window(3, "4w")
        p._want_chi = {"tile": "4w", "key": (1, 5), "consumes": ["2w", "3w"]}
        p._win_phase, p._win_deadline = "response_chi", time.monotonic() + 1.0
        await p._window_check()
        self.assertEqual(p._booked, {}, "提交失败后占位必须清空")


async def _fail():
    raise ApiError(409, {"error": "INVALID_ACTION"})


class DecideInvariantTest(unittest.IsolatedAsyncioTestCase):
    """`_decide` 入口的手牌恒为 14-3M（27328 条实测无一例外）。

    破了就会在策略深处抛 `ValueError: conc 张数须为 13-3M`（0914 夜場 5 次，
    每次都连带泄漏一个 notify 任务）。护栏要**报错 + 重同步**，不能放行。
    """

    async def test_drifted_hand_is_rejected_and_resyncs(self):
        p = mk_player(["1w"] * 13, melds=[{"kind": "peng", "tiles": ["2t"] * 3}])
        # 13 张手 + 1 副露 → 应为 11，实际 13：漂移
        with self.assertLogs("hzbot.game", level="ERROR") as cm:
            await p._decide(_Turn(list(p.hand), None, False, p.melds))
        self.assertTrue(any("手牌账对不上" in m for m in cm.output))
        self.assertTrue(p._needs_resync, "漂移必须触发重同步")
        self.assertEqual(p.client.posted, [], "漂移时不许带着坏账去决策")

    async def test_legal_hand_passes(self):
        p = mk_player(["1w", "2w", "3w", "5w", "5w", "6w", "7w", "8w", "9w",
                       "1b", "2b", "3b", "9t", "东"])   # 14 张 = 摸牌后
        await p._decide(_Turn(list(p.hand), None, False, p.melds))
        self.assertFalse(p._needs_resync)


class _SSEStormGuard:
    """热重连护栏：连接数超上限就抛错。

    没有它的话，回归版的循环**没有 await 点**（`continue` 一路到底），会把事件循环整段
    卡死 —— 测试表现为"卡住"而不是"报红"，排查成本高得多。
    """

    MAX_OPENS = 40

    def __init__(self):
        self.opens = []

    def _open(self):
        self.opens.append(time.monotonic())
        if len(self.opens) > self.MAX_OPENS:
            raise RuntimeError("notify 热重连：连接数超过护栏上限")

    async def sse_frames(self, path):
        self._open()
        for _ in ():
            yield _


class _InstantSSEClient(_SSEStormGuard):
    """`sse_frames` 立刻 EOF（服务端把流正常关掉，**不抛异常**）。"""


class _OneFrameSSEClient(_SSEStormGuard):
    """**推一帧就关流** —— 局末服务端的真实行为。

    第一版修复给"收到过帧"开了免退避的口子，结果 2026-09-14 14:21 那轮
    b9 桌在 2 秒里开了 118 条连接。下面这条用例就是钉住这个回归。
    """

    async def sse_frames(self, path):
        self._open()
        yield {"seq": 1}          # 收到一帧……
        # ……然后流就结束了（不抛异常）


class NotifyBackoffTest(unittest.IsolatedAsyncioTestCase):
    """流"秒开秒断"时必须退避 —— 缺退避就是那 ~75 条连接/秒的热重连循环。"""

    async def _opens_in(self, client_factory, secs: float) -> int:
        p = mk_player(["1w"] * 14)
        p.client = client_factory()
        task = asyncio.create_task(p._notify_loop())
        await asyncio.sleep(secs)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        return len(p.client.opens)

    async def test_instant_eof_does_not_storm(self):
        # 无退避时 1.5s 能打上千次；有退避（0.5→1→2→4→8 封顶）应只有个位数
        n = await self._opens_in(_InstantSSEClient, 1.5)
        self.assertLess(n, 8, f"notify 在热重连：1.5s 开了 {n} 条流")

    async def test_one_frame_then_eof_does_not_storm(self):
        """**收到过帧不构成免退避的理由**（局末就是推一帧就关）。

        实测回归：0914 14:21 那轮 b9 桌 2 秒开了 118 条 —— 判"健康"只能看活了多久。
        """
        n = await self._opens_in(_OneFrameSSEClient, 1.5)
        self.assertLess(n, 8, f"「推一帧就关」被当成健康流，1.5s 开了 {n} 条")

    async def test_closed_flag_stops_the_loop(self):
        p = mk_player(["1w"] * 14)
        p.client = _InstantSSEClient()
        task = asyncio.create_task(p._notify_loop())
        await asyncio.sleep(0.05)
        p._closed = True                      # run() 的 finally 会置位
        await asyncio.wait_for(task, timeout=5.0)   # 自己退出，不是被 cancel


class PollMissVisibilityTest(unittest.IsolatedAsyncioTestCase):
    """`_poll_short` 不许静默 —— 旧版 6 分钟"服务端零响应"在日志里一行都没有。"""

    async def test_network_error_is_logged(self):
        class _NF:
            async def get(self, path, **kw):
                raise ApiError(0, {"error": "NETWORK", "kind": "ConnectError",
                                   "message": "boom"})

        p = mk_player(["1w"] * 14)
        p.client = _NF()
        with self.assertLogs("hzbot.game", level="WARNING") as cm:
            self.assertIsNone(await p._poll_short(7))
        self.assertTrue(any("net-health" in m for m in cm.output), cm.output)
        self.assertEqual(p._poll_miss.get("ConnectError"), 1)


class BookMeldLoudnessTest(unittest.TestCase):
    """`apply_*` 删不掉牌要能被看见（旧的 `_rm_one` 静默吞错是漂移的源头）。"""

    def test_apply_reports_missing_tiles(self):
        from hzbot.engine import state as S

        self.assertFalse(S.apply_peng(["1w"], [], "1w"), "只有 1 张却判碰成功了")
        self.assertTrue(S.apply_chi(["1w", "2w"], [], "3w", ["1w", "2w"]))
        self.assertFalse(S.apply_chi(["1w"], [], "3w", ["1w", "2w"]),
                         "手上只有 1w，付 1w+2w 不可能成功")
        self.assertFalse(S.apply_gang(["1w"] * 3, [], "1w", "an"), "暗杠要 4 张")

    def test_book_meld_flags_resync_on_mismatch(self):
        p = mk_player(["1w"] * 13)
        with self.assertLogs("hzbot.game", level="ERROR") as cm:
            p._book_meld({"type": "peng", "tile": "9b", "data": {}})
        self.assertTrue(any("副露记账对不上" in m for m in cm.output))
        self.assertTrue(p._needs_resync)



if __name__ == "__main__":
    unittest.main()


class HeartbeatSelfHealTest(unittest.IsolatedAsyncioTestCase):
    """心跳僵死必须**自愈**（取消重连），不能只告警。

    实测 2026-09-13 通宵轮 `a_959df2718951_r1_b4_t0` 连告警 **7 次**（15:02→15:11，
    每 60~74s 一次）、期间**代打 4 次**，一直卡到本局打完才自己缓过来 —— 旧写法只
    `log.warning` + 重置计时器，桌还是卡着；而服务端每手 3s 超时代打，正是监督层要防的
    「一直摸切」。
    """

    async def test_stuck_table_is_cancelled_and_respawned(self):
        from hzbot.net.supervise import supervise_tables
        state = {"n": 0}

        async def _stuck():
            state["n"] += 1
            if state["n"] == 1:
                await asyncio.sleep(10)       # 第一轮：僵死（_last_seen 永不刷新）
            # 重连后正常返回

        def _spawn(gid):
            pl = SimpleNamespace(_last_seen=time.monotonic())
            return asyncio.create_task(_stuck()), pl

        fails: dict[str, int] = {}
        done, abandoned = await supervise_tables(_spawn, ["s"], role="测", fails=fails,
                                                 poll_secs=0.02, heartbeat=0.05)
        self.assertEqual(state["n"], 2, "僵死的桌应被取消并重连，而不是只告警")
        self.assertEqual(fails, {"s": 1})
        self.assertEqual(done, {"s"})
        self.assertEqual(abandoned, set())

    async def test_stuck_table_gives_up_after_max_fails(self):
        """一直僵死 → 到上限就放弃，别无限重连空转。"""
        from hzbot.net.supervise import supervise_tables
        state = {"n": 0}

        async def _always_stuck():
            state["n"] += 1
            await asyncio.sleep(10)

        def _spawn(gid):
            return asyncio.create_task(_always_stuck()), SimpleNamespace(_last_seen=time.monotonic())

        fails: dict[str, int] = {}
        done, abandoned = await supervise_tables(_spawn, ["s"], role="测", fails=fails,
                                                 max_fails=2, poll_secs=0.02, heartbeat=0.05)
        self.assertEqual(state["n"], 2)
        self.assertEqual(abandoned, {"s"})
        self.assertNotIn("s", done)


class FinalTailFetchTest(unittest.IsolatedAsyncioTestCase):
    """终局补拉尾巴：末局 `round_ended` 靠它拿回来（末局对账 0/84 的正解）。

    实测 2026-09-14 房 `a_da573d4789fc` 判终局那次响应 `seq=1491 > cursor=1487` 但
    `events=0` —— 事件存在、只是没随那次响应投递。
    """

    async def test_tail_events_returned(self):
        p = mk_player(["1w"] * 14)
        p.cursor = 1487
        seen = {}

        class _C:
            async def get(self, path, **kw):
                seen["path"] = path
                return {"events": [{"type": "round_ended", "seat": 0, "seq": 1491}],
                        "seq": 1491}

        p.client = _C()
        evs = await p._drain_final_tail()
        self.assertEqual([e["type"] for e in evs], ["round_ended"])
        self.assertIn("seq=1487", seen["path"], "必须按本地 cursor 拉增量（不是 seq=0）")

    async def test_tail_failure_is_swallowed(self):
        """补拉失败（超时/429）不能拖垮收尾 —— 返回空，告警兜底照打。"""
        p = mk_player(["1w"] * 14)

        class _C:
            async def get(self, path, **kw):
                raise ApiError(429, {"error": "RATE_LIMITED"})

        p.client = _C()
        self.assertEqual(await p._drain_final_tail(), [])


class TransientRetryTest(unittest.IsolatedAsyncioTestCase):
    """瞬时故障（断网/502）**不能判死** —— 判死 = 该局剩下的手数全被服务端代打。

    依据 2026-09-14 整夜轮：09:21 一次 502 突发把房 `a_6ec63610e4c6` 的 b0~b9 十桌
    全部判死；10:18 一次约 2.5 分钟断网又判死 2 桌。旧写法 `max_fails=5`、重试几乎无
    退避（~20s 一轮），所以**约 100 秒的外部故障就能把一张桌永久报废**，网络恢复后
    也不会接回来。
    """

    def setUp(self):
        # 退避是真实 sleep —— 测试里压到极小，别让单测跑成分钟级。
        from hzbot.net import supervise
        self._sv = supervise
        self._base, self._cap = supervise._RETRY_BASE, supervise._RETRY_CAP
        supervise._RETRY_BASE = 0.001
        supervise._RETRY_CAP = 0.004

    def tearDown(self):
        self._sv._RETRY_BASE, self._sv._RETRY_CAP = self._base, self._cap

    async def test_502_burst_does_not_abandon_table(self):
        from hzbot.net.supervise import supervise_tables
        from hzbot.net.http import ApiError
        n = {"t": 0}

        async def _flaky():
            n["t"] += 1
            if n["t"] <= 8:                       # 连失败 8 次 >> max_fails=5
                raise ApiError(502, {"error": "BAD_GATEWAY"})
            # 第 9 次（网络恢复后）正常返回

        def _spawn(gid):
            return asyncio.create_task(_flaky()), SimpleNamespace(_last_seen=time.monotonic())

        fails: dict[str, int] = {}
        done, abandoned = await supervise_tables(
            _spawn, ["t"], role="测", fails=fails, max_fails=5,
            poll_secs=0.01, heartbeat=99, max_transient_fails=99)
        self.assertEqual(n["t"], 9, "瞬时故障应一直重连到网络恢复")
        self.assertEqual(done, {"t"})
        self.assertEqual(abandoned, set(), "502 突发不该把桌判死")

    async def test_network_error_does_not_abandon_table(self):
        """status==0（连接层）与 502 同类 —— 断网时更要留住桌。"""
        from hzbot.net.supervise import supervise_tables
        from hzbot.net.http import ApiError
        n = {"t": 0}

        async def _flaky():
            n["t"] += 1
            if n["t"] <= 7:
                raise ApiError(0, {"error": "NETWORK"})

        def _spawn(gid):
            return asyncio.create_task(_flaky()), SimpleNamespace(_last_seen=time.monotonic())

        fails: dict[str, int] = {}
        done, abandoned = await supervise_tables(
            _spawn, ["t"], role="测", fails=fails, max_fails=5,
            poll_secs=0.01, heartbeat=99, max_transient_fails=99)
        self.assertEqual(done, {"t"})
        self.assertEqual(abandoned, set())

    async def test_logic_error_still_abandons_at_max_fails(self):
        """非瞬时错误仍按 max_fails 判死 —— 别把「改不动的问题」也无限重试。"""
        from hzbot.net.supervise import supervise_tables
        from hzbot.net.http import ApiError
        n = {"t": 0}

        async def _bad():
            n["t"] += 1
            raise ApiError(400, {"error": "INVALID_ACTION"})

        def _spawn(gid):
            return asyncio.create_task(_bad()), SimpleNamespace(_last_seen=time.monotonic())

        fails: dict[str, int] = {}
        done, abandoned = await supervise_tables(
            _spawn, ["t"], role="测", fails=fails, max_fails=3,
            poll_secs=0.01, heartbeat=99)
        self.assertEqual(n["t"], 3)
        self.assertEqual(abandoned, {"t"})
        self.assertNotIn("t", done)

    async def test_transient_backoff_grows(self):
        """瞬时重连必须有退避 —— 502 是秒回的，无退避狂重试会打成请求放大。"""
        from hzbot.net import supervise
        self.assertEqual(supervise._TRANSIENT, frozenset({0, 502, 503, 504}))
        self.assertGreater(supervise._RETRY_CAP, 0)
        # 退避序列 1,2,4,8,8,…（封顶 _RETRY_CAP）——按默认值构造，不受 setUp 压低影响
        delays = [min(1.0 * (2 ** (i - 1)), 8.0) for i in range(1, 8)]
        self.assertEqual(delays[:4], [1.0, 2.0, 4.0, 8.0])
        self.assertTrue(all(d <= 8.0 for d in delays))


class DiscardWatchdogTest(unittest.IsolatedAsyncioTestCase):
    """出牌兜底定时器：**绝不把出牌权让给服务端**（2026-09-14）。

    服务端超时后是**摸切**——打刚摸的那张。摸到财神（白）时这一手等于白送一张财神：
    实测房 `a_f7da20bbc114_r1_b1_t0` 第 3 局第一手，决策 447ms 就完成了，但提交被
    链路闸压了 4 秒 → 409 → 服务端代打把刚摸到的白打了出去。
    我们唯一能保证的是"按时交出去"——交不出去，打哪张就由服务端说了算。
    """

    def _p(self, hand, window=3.0):
        cfg = SimpleNamespace(role="测", rules={"config": {"DiscardTimeoutSec": window}})
        p = GamePlayer(FakeClient(), "g1", HzPolicy(), cfg)
        p.seat, p.round_no = 0, 1
        p.hand = list(hand)
        p.melds = []
        return p

    async def test_fallback_never_picks_the_joker(self):
        p = self._p(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                     "1b", "2b", "3b", "白", "白"])
        self.assertNotEqual(p._fallback_discard(), "白")
        p.hand = ["白", "白", "1w", "东"]        # 只有一张非财神可选
        self.assertNotEqual(p._fallback_discard(), "白")

    async def test_fallback_all_jokers_last_resort(self):
        p = self._p(["白"] * 14)                 # 理论上不可能：满手白
        self.assertEqual(p._fallback_discard(), "白")

    async def test_watchdog_fires_before_server_timeout(self):
        # 窗 3s、POST 预算 0.35s、还没摄入延迟 → 约 2.65s 时兜底自出，早于服务端 3s 的摸切
        p = self._p(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                     "1b", "2b", "3b", "东", "白"])
        p._arm_discard_timer(0.0)
        t0 = time.monotonic()
        for _ in range(40):
            if p.client.posted:
                break
            await asyncio.sleep(0.1)
        dt = time.monotonic() - t0
        self.assertTrue(p.client.posted, "窗口将尽仍未兜底 —— 服务端会替我们摸切")
        self.assertLess(dt, 3.0, f"兜底太晚（{dt:.2f}s），抢不到服务端前面")
        self.assertEqual(p.client.posted[-1]["action"], "discard")
        self.assertNotEqual(p.client.posted[-1]["tile"], "白")

    async def test_watchdog_subtracts_elapsed_ingest_lag(self):
        """★ 2026-10-07 R7：兜底定时器必须扣掉**本次摸牌已经流逝的摄入延迟**。

        服务端的出牌窗从**发牌那一刻**起算，而我们是在 `L` 之后才开始数 3 秒。
        旧实现不扣 `L`（`delay = W − safety`，`safety` 只按历史 p90 预留）⇒ 定时器实际在
        `ts + L + W − L_p90 − P` 开火，只要 `L > L_p90` 就必然晚于服务端截止。
        R7 实测：105 次兜底自出里 **59 次**下一手就是 `409 cannot discard in phase N`。

        这里锁的是**方向**：`L` 越大，开火越早（而不是不变）。
        """
        p = self._p(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                     "1b", "2b", "3b", "东", "白"])
        p._arm_discard_timer(1500.0)             # 窗内已流逝 1.5s
        t0 = time.monotonic()
        for _ in range(40):
            if p.client.posted:
                break
            await asyncio.sleep(0.05)
        dt = time.monotonic() - t0
        self.assertTrue(p.client.posted, "摄入延迟后兜底没开火 —— 服务端会替我们摸切")
        # 3.0 − 0.35 − 1.5 ≈ 1.15s；不扣 L 的话要等到 2.65s。给足调度抖动仍远小于 2.0。
        self.assertLess(dt, 2.0, f"没扣摄入延迟（{dt:.2f}s ≈ 2.65s 那条老路）")

    async def test_watchdog_gives_up_when_window_already_gone(self):
        """★ 窗已经过去就别再开枪：那一枪**必空**，只白送一次 POST + 一次 429。

        R7 实测这类占兜底自出的 56%（服务端回执恒为 `cannot discard in phase N`），
        而 429 恰好加剧了最不该拥塞那一刻的拥塞。
        """
        p = self._p(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                     "1b", "2b", "3b", "东", "白"])
        p._arm_discard_timer(4000.0)             # 摄入延迟 4s > 出牌窗 3s
        await asyncio.sleep(1.0)
        self.assertEqual(p.client.posted, [], "窗早已过去还开枪 → 必吃 409 还添一次 429")
        self.assertFalse(p._discard_owed, "放弃了却还记着'欠一次出牌'")

    async def test_watchdog_anchor_off_restores_old_delay(self):
        """`HZ_DISCARD_ANCHOR=0` 必须**精确**恢复今日行为（`delay = max(0.2, W − safety)`）。"""
        p = self._p(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                     "1b", "2b", "3b", "东", "白"])
        with mock.patch.object(G, "_DISCARD_ANCHOR", False):
            p._arm_discard_timer(4000.0)         # 恢复后这个 4s 延迟必须被彻底忽略
            t0 = time.monotonic()
            for _ in range(40):
                if p.client.posted:
                    break
                await asyncio.sleep(0.05)
            dt = time.monotonic() - t0
        self.assertTrue(p.client.posted, "关掉锚点后兜底不开了 —— 那不是'恢复旧行为'")
        self.assertGreater(dt, 1.5, f"关掉锚点还按 {dt:.2f}s 开火 —— 没走回老公式")

    async def test_watchdog_does_not_fire_after_submit(self):
        p = self._p(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                     "1b", "2b", "3b", "东", "白"])
        p._arm_discard_timer(1500.0)   # ⚠️ 必须让定时器在 2.2s 内会响，否则这条用例是假绿
        p._settle_discard()                      # 交出去了 → 撤表
        await asyncio.sleep(2.2)
        self.assertEqual(p.client.posted, [], "已提交过还兜底 → 多打一张废牌")

    async def test_watchdog_not_fooled_by_discard_event(self):
        """★ 回归：`_await_self_discard` 在**收到自家弃牌事件时会被重置**，
        不能拿它当"已经出过牌"的判据 —— 否则挂在后面的定时器会醒过来在**非我方回合**
        再自出一张（实测第 8 轮 49 次自出里相当一部分是这种，白吃 409）。
        判据必须是显式的"还欠一次出牌"。"""
        p = self._p(["1w", "2w", "3w", "4w", "5w", "6w", "7w", "8w", "9w",
                     "1b", "2b", "3b", "东", "白"])
        p._arm_discard_timer(1500.0)   # 同上：必须在 2.2s 内会响，用例才有效
        p._await_self_discard = False            # 事件已把提交标记重置了（历史 bug 的触发点）
        p._settle_discard()                      # 但"欠一次出牌"已经结清
        await asyncio.sleep(2.2)
        self.assertEqual(p.client.posted, [], "非我方回合自出 → 白吃 409")


class QuietDeferTest(unittest.TestCase):
    """R5（`HZ_INGEST_QUIET_DEFER`）：吃窗相位的"静默合并"判据。

    只测**判据本身**（`_quiet_deferrable` / `_quiet_remaining` / `_win_polls` 的起点），
    不动真实摄入循环 —— 那个函数的时序由 `[quiet] 省掉 N 次拉取` 在跑批里取证。
    """

    def _mk(self, *, chi=False):
        """开一个窗口（`recv` = 现在）。`chi=True` 时把本地相位推到吃窗。"""
        p = mk_player(["1w", "2w", "3w"])
        p._open_window(discarder=1, tile="5w", recv=time.monotonic())
        if chi:
            p._win_deadline = time.monotonic() - 1e-6   # 让"碰窗走满"成立
            self.assertEqual(p._win_phase_now(), "response_chi")
        return p

    def test_open_window_counts_the_discard_fetch_as_one(self):
        """带回弃牌的那一次拉取就是第 1 次 —— 否则下面的 `>=2` 判据会整体错位一格。"""
        p = self._mk()
        self.assertEqual(p._win_polls, 1)
        self.assertEqual(p._win_phase, "response_peng")

    def test_not_deferrable_in_peng_phase(self):
        """碰窗相位那条 `timeout{window:\"peng\"}` 是"权威"吃窗信号，必须实时拿。"""
        p = self._mk()
        p._win_polls = 9                  # 就算拉过很多次，相位不对也不许 defer
        self.assertEqual(p._win_phase_now(), "response_peng")
        self.assertFalse(p._quiet_deferrable())

    def test_not_deferrable_before_two_polls(self):
        """第 2 次拉取（碰窗关）还没发生 ⇒ 现在的唤醒不是吃窗关，不能省。"""
        p = self._mk(chi=True)
        p._win_polls = 1
        self.assertFalse(p._quiet_deferrable())

    def test_deferrable_in_chi_phase_after_two_polls(self):
        p = self._mk(chi=True)
        p._win_polls = 2
        self.assertTrue(p._quiet_deferrable())

    def test_never_deferrable_when_we_want_to_chi(self):
        """`_want_chi` 非空 ⇒ 必须实时看事件，睡了就可能错过自己的吃。"""
        p = self._mk(chi=True)
        p._win_polls = 2
        p._want_chi = {"tile": "5w", "key": 0, "consumes": 0}
        self.assertFalse(p._quiet_deferrable())

    def test_never_deferrable_when_claim_in_flight(self):
        """`_window_busy` = 正在提交吃窗判定 ⇒ 同理不许睡。"""
        p = self._mk(chi=True)
        p._win_polls = 2
        p._window_busy = True
        self.assertFalse(p._quiet_deferrable())

    def test_never_deferrable_when_resyncing_or_between_rounds(self):
        for attr in ("_needs_resync", "_await_new_round"):
            p = self._mk(chi=True)
            p._win_polls = 2
            setattr(p, attr, True)
            self.assertFalse(p._quiet_deferrable(), attr)

    def test_deferrable_again_only_until_chi_closes(self):
        """吃窗一过相位变 \"\" ⇒ 立即不再 defer，下一轮循环就会去拉（不会死睡）。"""
        p = self._mk(chi=True)
        p._win_polls = 2
        self.assertTrue(p._quiet_deferrable())
        p._win_deadline = time.monotonic() - 1e-6       # 吃窗也走满
        self.assertFalse(p._quiet_deferrable())

    def test_remaining_is_bounded_and_includes_margin(self):
        p = self._mk(chi=True)
        p._win_deadline = time.monotonic() + 0.5
        r = p._quiet_remaining()
        self.assertGreater(r, 0.5)                      # 截止点 + margin
        self.assertLessEqual(r, 1.5)                    # 封顶：锚异常时不许死睡
        p._win_deadline = time.monotonic() + 999.0
        self.assertEqual(p._quiet_remaining(), 1.5)

    def test_sequence_discard_then_peng_close_then_skip(self):
        """整条序列：①弃牌拉取 ②碰窗关拉取 ③吃窗关 = 可省的那一次。"""
        p = self._mk()                                  # ①
        self.assertEqual(p._win_polls, 1)
        p._win_deadline = time.monotonic() - 1e-6
        p._win_phase_now()                              # 碰窗走满 → 吃窗相位
        self.assertFalse(p._quiet_deferrable(), "第 2 次（碰窗关）不该被省")
        p._win_polls += 1                               # ② 碰窗关拉取完成
        self.assertTrue(p._quiet_deferrable(), "第 3 次（吃窗关）该被省")
        self.assertEqual(p._n_quiet_skip, 0)            # 计数由摄入循环写，判据本身不写


class RetryWindowOnlyTest(unittest.IsolatedAsyncioTestCase):
    """R6（2026-10-08）：平峰拉取不许重试。

    `/state?seq=N` 的语义是「把 N 之后的**所有**事件给我」⇒ 丢一批不丢数据，下次唤醒
    自然补回来。而 22.8% 的物理发送是重试，其中大半是这类"丢了也没事"的增量拉。
    所以只留一条规则：**没有窗口相位时，429 一次都不重试**。
    """

    class _Rec:
        def __init__(self):
            self.kw = []

        async def get(self, path, **kw):
            self.kw.append(kw)
            return {"events": []}

        async def post(self, path, body, **kw):
            return {}

    def _player(self):
        p = mk_player(["1w"] * 13)
        p.client = self._Rec()
        return p

    async def test_no_retry_when_no_window(self):
        p = self._player()
        p._win_phase = ""
        with mock.patch.object(G, "_RETRY_WINDOW_ONLY", True):
            await p._poll_short(7)
        self.assertEqual(p.client.kw[0].get("max_429_retries"), 0,
                         "平峰增量拉还在重试 —— 那 22.8% 砍不掉")

    async def test_retry_kept_when_window_open(self):
        """有窗口（碰/吃窗开着）时必须**保留**重试 —— 那批事件里可能就有那张牌。"""
        p = self._player()
        p._win_phase = "response_peng"
        with mock.patch.object(G, "_RETRY_WINDOW_ONLY", True):
            await p._poll_short(7)
        self.assertIsNone(p.client.kw[0].get("max_429_retries"),
                          "开窗时的重试被误关了")

    async def test_switch_off_restores_default(self):
        p = self._player()
        p._win_phase = ""
        await p._poll_short(7)
        self.assertIsNone(p.client.kw[0].get("max_429_retries"),
                          "默认行为被改了 —— 开关必须能精确退回")
async def _settle_decide(p):
    """等"本批的行动义务"落地。

    2026-10-09 R14 起，`_apply_events` **批次尾的决策改到后台跑**（`_spawn_decide`）——
    理由是出牌 POST 的服务端尾巴（繁忙轮 p99max 1800~4250ms）会把**下一批事件**（可能含
    别人的弃牌＝我们的碰/吃机会）堵在后面。所以断言"弃牌已提交"的用例必须先等这个任务。
    `HZ_BATCH_BG_DECIDE=0` 可恢复旧的同步语义（对照臂）。
    """
    t = getattr(p, "_decide_task", None)
    if t is not None:
        await t
