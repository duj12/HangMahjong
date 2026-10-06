"""smart —— 基于 eval_hand 的统一策略（P3a 弃牌 + P3b 副露/杠时机）。

弃牌（P3a）：min 向听（普通胡/七对取 min）→ 同向听的候选里比
**主键** `进张 + 1.5×对子数(弃后) − 0.5×拆形代价(按 blocks.decompose 逐块计价)`，
打平时再比 `良形受入 → 改良 → −重复 → 弃张优先级 → 靠张 → _struct_score`；
听牌态比加权听牌张 + 爆头/任意胡。完整口径见 docs/STRATEGY.md §3。

副露/杠（P3b，用户口径 2026-09-10，见 strategy/claim.py）：
- 暗刻(手 3 张)+别人打第 4 张：**听牌圈(0 向听)→直接明杠**（杠后仍听才杠，博 ×2/杠上花）；
  **未听→先碰**（收成明刻、多出那张留手当浮张留着，不退向听即可）；
- 对子(2 张)+别人打第 3 张：**远态也碰**（明刻=补杠种子，之后自摸第 4 张补杠 ×2）；绝张不碰；
- 暗杠分情况：承诺七对不杠、远死刻变现、近听非死刻捏着；
- 补杠等窗口：已听才补杠，其余捏第 4 张（由 discard 侧 protected_tiles 保证不打）；
- chi：严格推进向听(向听-1)才吃；**两面好型远态(≥2向听)不吃**，愚形(坎张/边张)远态能吃；
  听牌态(0)非爆头不吃；只上家、≤2 摊。

判胡（E）：smart3(SmartV3Policy) 走 decide_hu EV 追番门——摸牌后可胡时按
strategy/ev.py 判断是否弃胡切白进入"财飘"（每飘 ×2）；smart/smartctl/hz 恒"能胡就胡"。

接入：sim 与 net 引擎都经 decide/decide_hu/decide_claim/decide_gang 驱动。
"""
from __future__ import annotations

import os
import random
from functools import lru_cache

from hzbot.engine import blocks, shape
from hzbot.engine.eval_hand import shanten, tenpai_waits, ukeire, win_any_draw
from hzbot.engine.tiles import BAI, counts, ids2codes, is_honor, parse, suit_of
from hzbot.strategy.base import Policy
from hzbot.strategy.claim import (any_meld_reaches_baotou, drift_claim,
                                  ming_gang_claim, protected_tiles,
                                  reform_to_tanki, value_claim, value_gang)
from hzbot.strategy.ev import (K1_LIVE_HALF, K1_LIVE_THIRD, baotou_tier,
                               k1_allowed)
from hzbot.strategy.seven import seven_lock

_SUIT_EDGE = ((0, 8), (9, 17), (18, 26))


def _env_int(name: str, default: int) -> int:
    """读整型 env 覆盖（坏值回落默认，不让一个笔误掀桌）。"""
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    """读浮点型 env 覆盖（坏值回落默认）。比例/阈值类开关用。"""
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _board_is_dealer(board) -> bool:
    """board 的庄位是否为本座。

    net（`hzbot/net/state.py` 的 Board）与 sim（`hzbot/sim/board_view.py` 的 BoardView）
    两侧都暴露 ``seat`` / ``dealer``。取不到（离线直调、测试桩）→ False =
    **不豁免**，退回各自策略的旧行为。
    """
    if board is None:
        return False
    seat = getattr(board, "seat", None)
    dealer = getattr(board, "dealer", None)
    if seat is None or dealer is None:
        return False
    try:
        return int(seat) >= 0 and int(seat) == int(dealer)
    except (TypeError, ValueError):
        return False


def _pub_counts(board):
    """统一取公开计数：本地模拟器 BoardView 走 visible_counts()；真服 _Turn 走 pub_counts。"""
    f = getattr(board, "visible_counts", None)
    if callable(f):
        try:
            v = f()
            if isinstance(v, list) and len(v) == 34:
                return v
        except Exception:  # noqa: BLE001
            pass
    p = getattr(board, "pub_counts", None)
    return p if isinstance(p, list) and len(p) == 34 else [0] * 34


class SmartPolicy(Policy):
    name = "smart2"   # 原 "smart"（v2 弃牌基线）；旧名 smart 由注册别名保留
    hu_on_win = True
    claims = True
    gangs = True
    # 是否允许吃(chi)。离线/排位默认 True；`HZ_NO_CHI=1` 关闭（历史遗留的线上逃生门，
    # 现在 chi 已对拍、达成率 84%+，基本不用）。
    # **必须类级读 env**（与 enable_chase/enable_baotou_chase 同款）：每桌重建走
    # `type(policy)()` 无参构造，旧写法在 `main._build_policy` 里 `pol.enable_chi = False`
    # 是**实例级**设置 → 重建后拿回类默认 True → **HZ_NO_CHI 在锦标赛/测试房被静默忽略**。
    enable_chi = os.environ.get("HZ_NO_CHI") != "1"
    # P3b：自家回合杠时机 / 副露走 value_claim / value_gang；discard 侧保护“捏着的杠张”
    hold_quad = True
    # 弃牌版别：v2=旧版门控进张（A/B 基线，对应“smart”）；v3=去门控存量化进张（smart3）
    efficiency = "v2"
    # v3/v4 弃牌的「形状层」开关（对子权 + 拆形代价 + 形状破平项）。类级可覆盖以便消融 A/B，
    # 见 SmartV3NoShape；HZ_SHAPE_KEY=0 亦全局关闭（smart.SHAPE_KEY_ENABLED）。
    shape_key = True

    def decide(self, board):
        if not board.is_my_turn():
            return None
        if board.catch_play and board.drawn_tile:
            return {"action": "discard", "tile": board.drawn_tile}
        hand = board.my_hand
        if not hand:
            return None
        ids = parse(hand)
        melds = list(board.my_melds)
        pub = _pub_counts(board)
        hold = (protected_tiles(hand, melds, protect_all_quads=(
                    self._discard_eff() in ("v6", "v8")))
                if getattr(self, "hold_quad", True) else set())
        eff = self._discard_eff()
        fn = {"v2": _pick_discard_v2, "v3": _pick_discard_v3, "v4": _pick_discard_v4,
              "v5": _pick_discard_v5, "v6": _pick_discard_v6,
              "v8": _pick_discard_v8}[eff]
        t = fn(ids, melds, pub, hold, ctx=self._mortal_pick(board),
               shape=getattr(self, "shape_key", True), **self._discard_kwargs(board))
        if t is None:
            return {"action": "discard", "tile": hand[-1]}
        return {"action": "discard", "tile": ids2codes([t])[0]}

    def _discard_eff(self) -> str:
        """选哪套弃牌实现 —— 默认取类属性 `efficiency`。

        `SmartV6Policy` 覆盖为：所有 v6 旋钮都退回 v3 口径时给 `"v3"`。
        光把系数调回 v3 值不够 —— v6 还有几处**不受开关管**的差异
        （`rank_key=_v6_shape_key` 的硬筛、`win_key=tenpai_key`、
        `_v6_chase_discard`、`protect_all_quads`），必须整体换实现才真等价。
        """
        return getattr(self, "efficiency", "v2")

    def _discard_kwargs(self, board=None) -> dict:
        """给弃牌函数注入实例级配置（默认无）。smart5 覆盖为 ``{"v5": self, ...}``——
        让 ``_pick_discard_v5`` 能读实例上的开关、平手随机流与庄位（与 `shape_key` 同款思路）。

        ``board`` 可为 None（测试/离线直调）→ 取不到就回落默认值。
        """
        return {}

    def _mortal_pick(self, board):
        """默认无 mortal 顾问；smart4 覆盖为返回 ``(pool_tiles) -> tile|None`` 回调或 None。"""
        return None

    def decide_claim(self, ctx):
        """P3b 副露决策：value_claim（已听态成型杠张明杠；保守 chi）。enable_chi=False 不吃。"""
        act = value_claim(ctx)
        if act and act.get("action") == "chi" and not getattr(self, "enable_chi", True):
            return None
        return act

    def decide_gang(self, ctx):
        """P3b 杠时机：value_gang（暗杠分情况 / 补杠等窗口）。"""
        return value_gang(ctx)


class SmartV3Policy(SmartPolicy):
    """迭代 v3（A/B 新版）：与 SmartPolicy 同副露/杠时机，但弃牌用 v3 ——
    去门控；非听态同向听按「进张 + 对子权 − 拆形代价」排序，打平后比形状项与弃张优先级。
    E 追加：判胡点 EV 追番门（smart3 默认开，`HZ_NO_CHASE=1` 关闭，见 ev.py）。
    完整排序链见 docs/STRATEGY.md §3。
    """

    name = "smart3"
    efficiency = "v3"
    enable_chase = os.environ.get("HZ_NO_CHASE") != "1"
    # “有爆必爆”追爆头(chase_baotou)开关：HZ_NO_BAOTOU=1 或子类置 False 关闭（消融用）
    enable_baotou_chase = os.environ.get("HZ_NO_BAOTOU") != "1"
    # 副露改听（持白·听牌·吃/碰待牌→仍听朝爆头收敛）后要强制切的最窄进张张
    _forced_discard = None
    # ★ 2026-10-03：该预置值对应的**期望副露数**（= 副露前的副露数 + 1）。
    # `decide` 里校验它，副露没吃成就自动弃用 —— 见 `decide` 的说明。
    _forced_expect_melds = None

    def decide(self, board):
        code = self._forced_discard
        if code is not None:
            self._forced_discard = None
            want_melds = self._forced_expect_melds
            self._forced_expect_melds = None
            # ★ 2026-10-03：预置值**绑定「期望副露数」** —— 只有副露真的发生了才认。
            # 副露没吃成时手牌副露数不变 ⇒ 与 `want_melds` 不符 ⇒ 自动弃用，走正常弃牌。
            # （原来只校验向听的 `_forced_is_sane` 拦不住残留：实测真服 22/714 = 3%
            #   的弃牌是「上一手没吃成、预置张残留」被盲打的。）
            if (code in board.my_hand
                    and (want_melds is None
                         or len(board.my_melds or ()) == want_melds)
                    and self._forced_is_sane(board, code)):
                return {"action": "discard", "tile": code}
        return super().decide(board)

    def _forced_is_sane(self, board, code) -> bool:
        """`_forced_discard` 是「副露成功后该切哪张」的**预置值** —— 只有副露**真的成功**时才对。

        ⚠️ 引擎可能问了 claim 却**没提交**：net 侧 chi 是**延后**的（`_want_chi` + 吃窗定时器，
        窗口关 / 被别人碰走即放弃，见 `game_loop._try_claim`），而 `_forced_discard` 在
        `decide_claim` 返回时就已写进实例 → 下一回合 `decide` 会**盲打这张**。
        实测真服 `a_2d04715ac66b` b7 桌第 3 局：为「吃 7t 之后」预置的 `6b`，被用在**没吃成**
        的那手牌上 —— 拆掉 `567b` 面子、把两面听打成 1 向听。

        这里加一道**与常规弃牌同口径的向听校验**：切它必须仍取到最小向听，否则丢弃预置值、
        走正常弃牌。合法的预置值（`claim_reform` 的「切后仍听」、`reform_to_tanki` 的
        「切后单骑」）都是 0 向听、必然通过 —— 这道门只拦"位置已经变了"的残留值。
        """
        try:
            ids = parse(board.my_hand)
            melds = list(board.my_melds)
            want = 13 - 3 * len(melds)
            after = list(ids)
            after.remove(parse([code])[0])
            if len(after) != want:
                return False
            best = shanten(after, melds).best
            for t in set(ids):
                if t == BAI:
                    continue
                a = list(ids)
                a.remove(t)
                if len(a) == want and shanten(a, melds).best < best:
                    return False           # 有更优的弃法 → 预置值已过期
            return True
        except Exception:  # noqa: BLE001 校验异常 → 放弃预置值，走正常弃牌
            return False

    def decide_claim(self, ctx):
        """持白·听牌时，他人打出我的待牌 → 用 chi/peng 做成面子改听，保持听牌追爆头。

        其余情况/护七对/禁吃等仍走父类 P3b 保守口径。
        """
        base_guard_ok = True
        if not ctx.catch_play:
            ids = parse(ctx.conc)
            # 已是好七对听 → 不拆（保七对）
            if not ctx.melds:
                from hzbot.strategy.seven import seven_committed, seven_guard_on

                if seven_guard_on() and seven_committed(ids):
                    base_guard_ok = False
            if base_guard_ok:
                # 明杠优先：已听且杠后仍听 → claim 杠（=补杠口径，博 ×2 杠番+杠上补摸）。
                # 须先于 claim_reform：爆头/财飘圈对杠张不该只白碰/过，明杠后补摸必胡(杠上花)。
                mg = ming_gang_claim(ctx)
                if mg:
                    return mg
                from hzbot.strategy.claim import claim_reform

                try:
                    act, dcode = claim_reform(ctx)
                except Exception:  # noqa: BLE001 副露改听异常一律回退父类口径
                    act = dcode = None
                if act:
                    if act.get("action") == "chi" and not getattr(self, "enable_chi", True):
                        return None
                    self._forced_discard = dcode
                    self._forced_expect_melds = len(ctx.melds or ()) + 1
                    return act
        return super().decide_claim(ctx)

    def decide_hu(self, ctx):
        """判胡点：委托单一真源 `ev.hu_decision`（链 → 飘 → 白数分档 → k0/k1）。

        2026-10-03 起 v3/v5/v6/v8 **共用同一条判胡链**（此前 v6 自带的 `hu_align`
        分叉在「摸前已爆头」时会弃胡摸切非白 —— 既丢胡又按平台规则断链清零，smart8 事故源）。
        消融逃生门仍保留：
        - `HZ_NO_CHASE=1` → 恒胡（`enable_chase`）；
        - `HZ_NO_BAOTOU=1` → 只做财飘、不做 k0/k1 追爆头（`enable_baotou_chase`）；
        - v5 的 `_k1_decision` 仍可整体否决 k1（`SmartV5Policy.k1_enabled`，默认关）。
        """
        if not getattr(self, "enable_chase", True):
            return "hu"
        if getattr(ctx, "catch_play", False):
            # 别家打白进抓打圈、本座被圈：摸到能胡就护（不许无脑飘/追爆头再放飘家跑）
            return "hu"
        if not getattr(self, "enable_baotou_chase",
                       os.environ.get("HZ_NO_BAOTOU") != "1"):
            # 消融：只留财飘，关掉 k0/k1 两条追爆头路
            from hzbot.strategy.ev import EvConfig, chase

            r = chase(ctx.conc14, ctx.melds, pending_baotou=ctx.pending_baotou,
                      visible=ctx.visible, wall_remaining=ctx.wall_remaining,
                      tail=ctx.tail)
            return r or "hu"
        from hzbot.strategy.ev import hu_decision

        return hu_decision(ctx, pick=self._hu_pick, k1_veto=self._k1_veto)

    def _hu_pick(self, ctx, cands, fallback):
        """判胡点弃张选择：v3/v5 = `_most_expendable`（由 ev 缺省提供）。"""
        from hzbot.strategy.ev import _most_expendable

        return _most_expendable(cands, list(ctx.conc14))

    def _k1_veto(self, ctx) -> bool:
        """k1（非爆头「再摸一张收紧到爆头」）的**追加否决**——v3/v6/v8 = 无。

        白数/墙深/进张分档已由 `ev.hu_decision` 统一负责（2026-10-03 口径）。
        """
        return False
    # k1 的白数下限（传给 `ev.chase_baotou`）：v3 沿用旧口径 2；smart5 放宽到 1。
    _k1_min_white = 2

    def _k1_decision(self, ctx) -> bool:
        """k1（双白拆搭、再摸一把收紧到爆头听）开关。

        v3 = 旧口径：``HZ_K1=1`` **且非庄**（"庄胡 ×8 求稳不做投机"）；默认关，
        即只做"弃一张立刻成任意即胡"（k0）。``SmartV5Policy`` 覆盖为
        「白数 × 墙深 × 庄闲」分档（`ev.k1_allowed`）。
        """
        return (os.environ.get("HZ_K1") == "1"
                and not getattr(ctx, "is_dealer", False))


class SmartV3NoBaotouChase(SmartV3Policy):
    """smart3 但关闭“有爆必爆”追爆头(chase_baotou)——离线消融对照臂。

    财飘(chase)仍开；只禁 弃一张改任意即胡 那一路。sim/bench 用 `smart3nb`。
    """

    name = "smart3nb"
    enable_baotou_chase = False


class SmartV3NoShape(SmartV3Policy):
    """smart3 但关闭**弃牌形状层**（对子权 + 拆形代价 + 形状破平项）——离线消融对照臂。

    等价于 `HZ_SHAPE_KEY=0`，但可**逐座位**启用（同一进程内同一桌四家分别开/关），
    故 bench/selfplay 能直接做「形状层 on vs off」的同桌对拍。sim/bench 用 `smart3ns`。
    """

    name = "smart3ns"
    shape_key = False


def _mortal_pick_callback(board, variant: str):
    """smart4 的 ctx 回调：从 sim view 的 trace 合成 mjai 事件 → mortal 顾问池内 top1。

    任何缺失（无 trace / 模型不可用 / 事件合成或 replay 异常）→ 返回 None，调用方回退 v3。
    门控（避免喂到 libriichi 易崩的复杂态）：默认只咨询“全场尚无任何 副露/杠（纯摸切牌流）”
    的干净局面——那是立直 obs 最标准、弃牌效率顾问最适用的位置；其余状态回退 smart3。
    设 HZ_MORTAL_GATE=loose 可放开（调试/观测用）。
    """
    import sys

    dbg = os.environ.get("HZ_MORTAL_DEBUG")

    def _note(msg):
        if dbg:
            sys.stderr.write(f"[mortal-cb] {msg}\n")
            sys.stderr.flush()

    trace = getattr(board, "mjai_trace", None)
    initial = getattr(board, "mjai_initial", None)
    if not trace or initial is None:
        _note(f"skip: no trace/initial (variant={variant}) hand={getattr(board,'my_hand',None)}")
        return None
    from hzbot.mortal import available  # 惰性：纯 hzbot env 无 torch/riichi 也能 import

    if not available():
        _note("skip: mortal unavailable")
        return None
    if os.environ.get("HZ_MORTAL_GATE", "strict") != "loose":
        if any(r[0] in ("peng", "chi", "gang_an", "gang_bu", "gang_ming") for r in trace):
            _note("skip: gate(meld in trace)")
            return None
    _note(f"consult variant={variant} n_events={len(trace)} pool?")

    def pick(pool_tiles):
        try:
            from hzbot.mortal import model_paths
            from hzbot.mortal.adviser import MortalAdviser
            from hzbot.mortal.encode import build_for_view

            visible = _pub_counts(board)
            events = build_for_view(
                seat=board.seat, dealer=board.dealer, round_no=board.round_no,
                initial_self=initial, records=list(trace), my_hand=board.my_hand,
                my_melds=list(board.my_melds), visible=visible)
            adv = MortalAdviser(model_path=model_paths()[variant], variant=variant)
            top, _meta = adv.rank(events, seat=board.seat, pool=list(pool_tiles))
            return top if top is not None and top in pool_tiles else None
        except Exception:  # noqa: BLE001 顾问/合成异常一律回退 v3（不拖垮对局）
            return None

    return pick


class SmartV4Policy(SmartV3Policy):
    """smart4：继承 smart3（同副露/杠/判胡财飘 EV），非听态同向听弃牌交给 mortal 顾问。

    仅在离线 bench（hzbot-mortal env，torch+riichi 已装）且有 trace 时咨询 v4 网；
    无依赖/无 trace/出错 → 自动退化 == smart3（fallback 单测钉死）。真服 net 接线留后续。
    """

    name = "smart4"
    efficiency = "v4"
    needs_trace = True
    variant = "v4"

    def _mortal_pick(self, board):
        return _mortal_pick_callback(board, self.variant)


class SmartV4PolicyNet(SmartV4Policy):
    """smart4p：同 smart4 但咨询 policy/model_policy/mortal.pth（AWR policy 小网）。"""

    name = "smart4p"
    variant = "policy"


class SmartV5Policy(SmartV3Policy):
    """迭代 v5（用户 2026-09-14 口径）：在 v3 之上叠 5 条策略。完整口径见 §9。

    - **§1 七对保护**（副露侧）：5 对 / 4 对+白 → 碰/吃/明杠**一律不做**，
      且**不拆刻子**（刻子是豪华七对的本钱，留着等豪七/豪七爆头）。
      取消 v3 那条「有自然刻子且无白可以碰」的例外。
    - **§2 七对弃牌**：存量优先（先弃存量最少的），分档 5→4/6→3/7→2/8→1/9→字牌，
      同级同存量随机；刻子默认保留，仅「第 4 张已被打出 + 无白 + 已七对听牌」时切刻子改单骑。
    - **§3 转单骑（两侧，2026-09-16 补齐弃牌侧）**：
      **副露侧**（`reform_to_tanki`）活墙 >= 32、听牌态可碰雀头 / 吃成面子 → 拆一搭转单骑；
      **弃牌侧**（`_tanki_discard`）听牌态存在真单骑弃张且
      `_tanki_ratio × 单骑非白存量 >= 最优非白存量` 时取单骑 —— 为后手「摸白 → 爆头」
      保住 4面子+白 的结构。**两侧都只对闲家生效**（庄胡 ×8 求稳）。
    - **§4 k1 分档门**（**默认关**，2026-09-16 改）：白>=3 活墙>=32（庄闲都做）；
      白 1~2 活墙>=43（仅闲家）；**且对手没人超过 2 副露**（有人 3 副露及以上 → 自摸直接胡）。
    - **§5 爆头听飘财副露**：爆头听时若副露后切白仍任意即胡且还有摸牌机会 → 吃/碰记飘（×2）。

    与 v3 的关系：**`SmartV3Policy` 行为零变化**，v5 只做三处增补（派发表加 `"v5"`、
    `decide_hu` 的 k1 抽成 `_k1_decision` 钩子、`decide_claim` 前置两条新路径）。
    每条策略各有类级 env 逃生门（`HZ_V5_*`）——**必须类级读**：每桌重建走
    ``type(policy)()``，实例级设置会在重建后丢失（见 `SmartPolicy` 的 enable_chi 注释）。
    """

    name = "smart5"
    efficiency = "v5"
    # §1 七对保护（副露侧） / §2 七对存量弃牌（弃牌侧）
    seven_lock_enabled = os.environ.get("HZ_V5_SEVEN") != "0"
    seven_discard_enabled = os.environ.get("HZ_V5_SEVEN_DISCARD") != "0"
    # §3 转单骑（副露侧 `reform_to_tanki` + 弃牌侧 `_tanki_discard`）
    # 2026-09-17 起**默认关**（用户口径）：查真服牌谱时发现它在宽听上开刀 ——
    # `1w2w3w4w5w6w7b8b9b5t5t5t2t3t` 那类手会被判成该转单骑。要复现旧行为显式
    # `HZ_V5_TANKI=1`。⚠️ 默认关后 `SmartV5NoTanki`（消融臂 smart5tk）与 `SmartV5Policy`
    # 等价 —— 要跑「开 §3」的对照臂得用 `HZ_V5_TANKI=1`。
    tanki_reform_enabled = os.environ.get("HZ_V5_TANKI", "0") != "0"
    drift_claim_enabled = os.environ.get("HZ_V5_DRIFT") != "0"
    # §4 k1（`HZ_K1=0` 亦全局关）。
    # 2026-09-16 起**默认关**：真服自由对战实测 k1 是 v5 唯一的默认拒胡来源 ——
    # v5 拒胡/局 0.198 = v3（0.042~0.057）的约 3.9 倍，净亏 −0.645 分/局（36 轮/351 桌）。
    # 要复现旧行为显式 `HZ_V5_K1=1`。注意 v3 的 `HZ_K1` 是**正向**开关（`=="1"` 才开），
    # 这里的 `HZ_K1=0` 只作全局否决，别把两者语义混了。
    k1_enabled = (os.environ.get("HZ_V5_K1", "0") != "0"
                  and os.environ.get("HZ_K1") != "0")
    # §4 附加门（用户 2026-09-14）：对手最多允许多少副露。有人超过就自摸直接胡，与墙深无关。
    k1_opp_gate = os.environ.get("HZ_V5_K1_OPP") != "0"
    k1_opp_max = _env_int("HZ_V5_K1_OPP_MAX", 2)
    k1_live_half = _env_int("HZ_V5_K1_LIVE_HALF", K1_LIVE_HALF)
    k1_live_third = _env_int("HZ_V5_K1_LIVE_THIRD", K1_LIVE_THIRD)
    _k1_min_white = 1                 # §4 把 ev.chase_baotou 的白数下限放宽到 1
    _seed = _env_int("HZ_V5_SEED", 0)
    # §3 弃牌侧的判据倍率：`ratio × 单骑非白存量 >= 最优非白存量` 就取单骑。
    # 2 = 用户 2026-09-16 口径（两面 4/单骑 2 → 4>=4 换；两面 8/单骑 3 → 6<8 不换）。
    _tanki_ratio = _env_int("HZ_V5_TANKI_RATIO", 2)

    def _discard_kwargs(self, board=None):
        return {"v5": self, "is_dealer": _board_is_dealer(board)}

    def _tie_rng(self, ids, pub):
        """§2 平手弃张的**确定性**伪随机流：种子 = `HZ_V5_SEED` ⊕ 手牌/可见张指纹。

        刻意**不用全局 `random`**：bench 用 `random.seed(seed)` 固定全局流，策略若消耗它，
        同 seed 下 `random` 座位的出牌会全变、A/B 结果无法与旧跑对比。也**不持有长期状态**
        ——同一手牌永远给同一结果，重放/牌谱对拍可复现。
        """
        h = 0
        for t in ids:
            h = (h * 31 + t + 1) & 0xFFFFFFFF
        for i, v in enumerate(pub or ()):
            h = (h * 31 + v * (i + 1)) & 0xFFFFFFFF
        return random.Random((self._seed << 17) ^ h)

    def decide_claim(self, ctx):
        """副露窗口：§5 飘财 → §1 七对硬闸 → §3 单骑转化 → 父类 v3 那套。

        §5 排最前是因为"飘"是 ×2 的**升级**，优先于其它任何副露考虑（它本身只在
        **已在爆头听**时生效，不会抢走普通局面的副露）。

        **§3 庄家豁免**（用户 2026-09-16）：庄胡 ×8 求稳，庄家不做「转单骑」这类投机，
        只有闲家才追单骑 —— 与 §3 弃牌侧、以及 v3 既有的「非庄才做 k1」同一条口径。
        """
        if self.drift_claim_enabled:
            act = self._v5_emit(*drift_claim(ctx), want_melds=len(ctx.melds or ()) + 1)
            if act:
                return act
        # ⚠️ 「副露一口直接进爆头听」是**比七对保护/单骑转化都大的升级** —— 先算出来，
        # 有它就跳过下面两道、直接交给父类的 `claim_reform` ② 去执行。
        # 反例（用户 2026-09-15）：`1w1w 444t 78899t 中 白白`（4 对+2 白 → seven_lock 为真）
        # 别家打 `7t`，吃 `8t9t` 再弃 `中` 就是爆头；旧写法被 §1 闸门直接吃掉。
        reaches_baotou = any_meld_reaches_baotou(ctx)
        # §1 必须**硬 return None**：只靠父类的 base_guard_ok 会落到 value_claim，
        # 而 HZ_SEVEN_GUARD 默认关时它内部那道闸门也是关的 → 碰/吃照样放行。
        # 但**不挡"副露即爆头"的升级**（见上）。
        if (self.seven_lock_enabled and not reaches_baotou
                and seven_lock(parse(ctx.conc), has_meld=bool(ctx.melds))):
            return None
        if (self.tanki_reform_enabled and not reaches_baotou
                and not getattr(ctx, "is_dealer", False)):
            act = self._v5_emit(*reform_to_tanki(ctx), want_melds=len(ctx.melds or ()) + 1)
            if act:
                return act
        return super().decide_claim(ctx)

    def _v5_emit(self, act, dcode, want_melds=None):
        """登记 v5 自建的副露动作（吃/碰 + 该强制弃的张），返回要交回引擎的动作。

        v5 直接从 `decide_claim` 返回 chi 会绕过父类那句 `enable_chi` 检查，
        所以这里补一道——``HZ_NO_CHI=1`` 必须仍然管得住 v5 的吃。
        """
        if not act:
            return None
        if act.get("action") == "chi" and not getattr(self, "enable_chi", True):
            return None
        self._forced_discard = dcode
        self._forced_expect_melds = want_melds   # 绑定「期望副露数」，防残留（2026-10-03）
        return act

    def _k1_decision(self, ctx) -> bool:
        """§4：k1 的准入 = 「白数 × 墙深 × 庄闲」分档（`ev.k1_allowed`）
        **且** 对手最多 `k1_opp_max`(=2) 副露（后者与墙深无关，是硬门）。"""
        if not self.k1_enabled:
            return False
        # §4 附加门（用户 2026-09-14）：**对手没人超过 `k1_opp_max`(=2) 副露**才追。
        # 有人已经 3 副露及以上 → 他离听牌/胡牌很近了，弃胡再等一手很可能等不到
        # （别人先胡）；这手自摸直接胡。**与墙深无关** —— 不管还剩多少牌墙这条都生效，
        # 所以放在墙深门之前。k0（弃一张立即任意即胡）不受影响，它本来就是确定性收益。
        if self.k1_opp_gate and ctx.max_opp_melds > self.k1_opp_max:
            return False
        live = ctx.wall_remaining - ctx.tail      # 活墙 = 总墙余 − 牌底 20 张死牌
        if not k1_allowed(ctx.white_count, live,
                          bool(getattr(ctx, "is_dealer", False)),
                          live_half=self.k1_live_half, live_third=self.k1_live_third):
            return False
        # 与 §1/§2 的冲突拦截：k1 的动作就是"拆搭再摸一把"，与「保留刻子等豪七」直接打架。
        # `chase_baotou` 内部只排除了**七对形**（is_chiitoi_ids），拦不住"七对承诺态却以
        # 普通胡形判胡"的手，所以这里补一道（用户口径：这类手直接胡，不投机）。
        if self.seven_lock_enabled and not ctx.melds and seven_lock(list(ctx.conc14)):
            return False
        return True

    def _k1_veto(self, ctx) -> bool:
        """v5 保留的**追加风控**：对手有人 3 副露及以上 → 自摸直接胡（与墙深无关）。

        ⚠️ 2026-10-03 口径变更（用户拍板）：k1 的**白数/墙深/进张分档**统一由
        `ev.hu_decision` 负责 —— 「1白一律胡 / 2白早旬+进张双门 / 3白以上追飘财链路」。
        `k1_enabled`（`HZ_V5_K1`，默认关）**不再**否决 k1；这里只保留「对手副露」这道
        独立风控（`HZ_V5_K1_OPP` / `HZ_V5_K1_OPP_MAX`，默认 2）。
        """
        return bool(self.k1_opp_gate and ctx.max_opp_melds > self.k1_opp_max)


class SmartV5NoSevenLock(SmartV5Policy):
    """smart5 关 §1 七对保护（副露侧）——离线消融对照臂。"""

    name = "smart5n7"
    seven_lock_enabled = False


class SmartV5NoSevenDiscard(SmartV5Policy):
    """smart5 关 §2 七对存量弃牌（七对路线也退回 v3 弃牌）——离线消融对照臂。"""

    name = "smart5d7"
    seven_discard_enabled = False


class SmartV5NoTanki(SmartV5Policy):
    """smart5 关 §3 听牌单骑转化——离线消融对照臂。"""

    name = "smart5tk"
    tanki_reform_enabled = False


class SmartV5NoK1(SmartV5Policy):
    """smart5 关 §4 k1 分档门（= v3 的"非爆头自摸直接胡"）——离线消融对照臂。"""

    name = "smart5k1"
    k1_enabled = False


class SmartV5NoDrift(SmartV5Policy):
    """smart5 关 §5 爆头听飘财副露例外——离线消融对照臂。"""

    name = "smart5df"
    drift_claim_enabled = False


class SmartV6Policy(SmartV3Policy):
    """迭代 v6（用户 2026-09-27 口径）：v3 + 九条针对 Astra-0 复盘结论的改动。

    口径来源是 `bugs/` 的九份复盘（每条都有真实牌谱样例）；完整说明见 docs/STRATEGY §10。
    **每条一个独立开关**，可单独消融、单独回退 —— 九个自由度混在一起就验不出来了。

    - **§1 非听牌同级副露**：`HZ_V6_OPEN_SAME`（默认开）—— 非听牌态吃/碰不推进向听也收，
      但要「副露后朝爆头/单骑靠」。
    - **§2 吃法要比较**：`HZ_V6_CHI_BEST`（默认开）—— v3 的吃分支「首个通过就 return」，
      从不跨吃法比较（实测选过存量 28 的吃法，而另一个是 34）。
    - **§3 对子 > 边坎**：`HZ_V6_PAIR_W`（默认 2.5；v3 是 1.5）—— 「碰可碰三家、
      吃只吃上家」，这个自由度 v3 没有任何建模。
    - **§4 早旬暗刻留手**：`HZ_V6_HOLD_TRIP`（默认开）+ `HZ_V6_HOLD_TRIP_WALL`（默认 40）
      —— 手里有暗刻、牌墙还深时先留着，等摸白杠爆。
    - **§5 刻子不拆**：`HZ_V6_TRIP_LOSS`（默认 60；顺子仍是 30）—— v3 的 `cut_loss`
      对刻子与顺子同价（都是 30），**分不清两者**。
    - **§6 碰的对错**：`HZ_V6_PENG_GATE`（默认开）—— 绝张只降低补杠价值，不阻止当前
      副露自身的结构/爆头收益。
    - **§7 七对/豪七**：`HZ_V6_SEVEN`（默认开）—— 移植 v5 的 `seven_lock` +
      `pick_discard_seven_v5` + 杠侧捏张。
    - **§8 保留有关联的牌**：`HZ_V6_CONNECT_W`（默认 1.0；v3 是 0）—— v3 的
      `_connection_score`（自持邻居）排在 tiebreak 末位、几乎不起作用，这里折进主键。
    - **§9 早旬弃胡追爆头**：`HZ_V6_EARLY_CHASE`（默认开，**风险最高**）+
      `HZ_V6_EARLY_CHASE_WALL`（默认 44）—— 与 v5 的 k1 同向，而 k1 真服净亏
      −0.645 分/局（见 docs/STRATEGY §9.4）。

    环境变量**全部类级读**：每桌重建走 `type(policy)()`，实例级设置会在重建后丢失
    （见 `SmartPolicy.enable_chi` 的注释）。
    """

    name = "smart6"
    efficiency = "v6"
    # 通用块拆法：先完整面子、再搭子，最后才对子/浮张。
    # 2026-10-01 补开关：它原先是个裸类属性，没有任何旋钮能关 —— 于是「九条全关」也
    # 回不到 v3（实测仍差 7.75% 的决策点）。它同时驱动 `_pick_discard_v6` 的 `rank_key`
    # （`_v6_shape_key` 硬筛，优先于主键）、`_cut_loss_v6` 的拆法、`_v6_chase_discard`。
    shape_decomp = os.environ.get("HZ_V6_SHAPE_DECOMP", "1") != "0"
    # §1 非听牌同级副露（朝爆头/单骑靠）
    open_same_enabled = os.environ.get("HZ_V6_OPEN_SAME") != "0"
    # §2 吃法跨吃法比较，取最优
    chi_best_enabled = os.environ.get("HZ_V6_CHI_BEST") != "0"
    # §3 对子权重（v3 = blocks.PAIR_VALUE = 1.5）
    pair_w = _env_int("HZ_V6_PAIR_W", 250) / 100.0
    # §4 早旬暗刻留手
    hold_trip_enabled = os.environ.get("HZ_V6_HOLD_TRIP") != "0"
    hold_trip_wall = _env_int("HZ_V6_HOLD_TRIP_WALL", 32)
    # §5 刻子拆形代价（v3 = blocks.FACE_LOSS = 30）
    trip_loss = _env_int("HZ_V6_TRIP_LOSS", 60)
    # §5 听牌态的「破刻子罚」（单位=张，从听口存量里扣；0 = 退回 v3）
    trip_wait_penalty = _env_int("HZ_V6_TRIP_WAIT_PENALTY", 4)
    # §3 听牌态的「拆对子罚」：对子可碰三家，边坎只能等进张。
    pair_wait_penalty = _env_int("HZ_V6_PAIR_WAIT_PENALTY", 3)
    # §6 碰门：绝张不硬拒
    peng_gate_enabled = os.environ.get("HZ_V6_PENG_GATE") != "0"
    # §7 七对 / 豪七
    seven_enabled = os.environ.get("HZ_V6_SEVEN") != "0"
    # §8 自持关联张进主键（v3 = 0，排在 tiebreak 末位）
    # ⚠️ 2026-10-01 实测（真服 22 房 / 39150 个向听1候选）：`_connection_score` 中位 **332**、
    # `_eff_total`（进张）中位 **19** —— **原始尺度差 17.5 倍**，与注释里"缩放到与进张同量级、
    # 避免压过有效进张"的意图不符（×0.1 后中位仍 1.75×，尾部长到 6×）。且它有 ~83% 来自
    # 对子/刻子项（`24n²`/`60n²`）—— 那部分已由 §3 对子权、§5 拆形代价计过，属**重复计价**。
    # **但把默认值从 10 调到 5 会挂 `test_chi_tiebreak_prefers_less_live_discard`**
    # （`6667w223356b78t白` 吃 1b 后的强制弃张从 2b 变 6b），且修不好目标那手 —— 说明它的
    # 量级与 `rank_key` / 延伸罚纠缠在一起，不能单方面改。要动得先拆开那两项。
    connect_w = _env_int("HZ_V6_CONNECT_W", 10) / 100.0
    # 听牌态拆两面/坎张/边张/顺子时，从听口存量里扣的关联张罚。
    connect_wait_penalty = _env_int("HZ_V6_CONNECT_WAIT_PENALTY", 2)
    # 切掉紧邻自然刻子的延伸张时加价，保护 6667 这类“刻子 + 关联张”。
    trip_extension_penalty = _env_int("HZ_V6_TRIP_EXTENSION", 300) / 100.0
    # 「刻子延伸张」保护只在手牌**缺块或缺将**时才生效（用户 2026-10-01 口径）。
    # 缺块 → 能多凑一块；缺将 → 能补一个将。两者都不缺时它只会硬筛掉真搭子的候选 ——
    # 实测 `4567778w334b4455t` 因此弃 3b（进张 23→15）、`24778w89b1112444t` 弃 8w。
    # `HZ_V6_EXT_NEEDS_BLOCKS=0` 回旧口径（无条件保护）。
    ext_needs_blocks = os.environ.get("HZ_V6_EXT_NEEDS_BLOCKS", "1") != "0"
    # 听牌态弃牌：**不拆已完成面子**优先于保对子（用户 2026-10-01「切雀头不切面子」）。
    break_face_w = os.environ.get("HZ_V6_BREAK_FACE", "1") != "0"
    # §3 对子权/拆对罚只在**对子还有剩张**时才生效（用户 2026-10-01）。死对子不护。
    pair_live_only = os.environ.get("HZ_V6_PAIR_LIVE", "1") != "0"
    # rank 硬筛的两项修正（见 `_pick_discard_v6` 里那段注释）：
    #   ① 面子优先（铁律）；② `lost_non_float` 只在候选含孤张时参与（§8 本意）。
    rank_faces_only = os.environ.get("HZ_V6_RANK_FACES", "1") != "0"
    # 听牌态弃牌把**爆头潜力**（tier / 爆头摸张）排在听口之前（用户 2026-10-01）。
    # 真服 `a_0188fa30ef04` b3 第3局 `5w334b789t白`+吃123w碰888b：
    # 弃 5w 听口 18/**爆头摸张 13**，弃 4b 听口 21/**爆头摸张 5** → 该弃 5w（Astra）。
    tenpai_baotou = os.environ.get("HZ_V6_TENPAI_BAOTOU", "1") != "0"
    # 听牌态「转单骑」两路（弃牌侧的破刻子/破对/破关联罚 + 副露侧的爆头升级）
    # **只在手里有白时**才做（用户 2026-10-01）；无白时按听口数量切。
    tanki_needs_white = os.environ.get("HZ_V6_TANKI_NEEDS_WHITE", "1") != "0"
    # §9 早旬弃胡追爆头（保守开：活墙>=44 / 白>=1 / 对手<=1副露 / 非七对）
    early_chase_enabled = os.environ.get("HZ_V6_EARLY_CHASE") != "0"
    early_chase_wall = _env_int("HZ_V6_EARLY_CHASE_WALL", 44)
    early_chase_min_white = _env_int("HZ_V6_EARLY_CHASE_WHITE", 1)
    early_chase_min_draws = _env_int("HZ_V6_EARLY_CHASE_DRAWS", 5)
    # 形状键是否作为**硬筛**（rank_key）参与弃牌。默认开（= 现状）。
    # ⚠️ 2026-10-01 实测：**关掉它会挂两个 §8 自己的回归测试**
    # （`test_keep_connected_tile`、`test_middle_pair_gap_keeps_355_structure`）——
    # 即「`rank_key` 是 §8 保留关联张的**执行机制**」，不是意外绕过 `score_tolerance`。
    # 故本开关只作诊断用，**不是安全的调节杠杆**。
    shape_rank_enabled = os.environ.get("HZ_V6_SHAPE_RANK", "1") != "0"
    # 弃胡追爆头的**切牌键**：把「爆头进张数（`draws`）」提到 `rank`/形状之前
    # （用户 2026-10-02 口径：弃胡之后看的是爆头进张数，不是胡牌张数）。
    # 默认 **开**（2026-10-02）：靶子 62 → 60，且真服 `a_1603b5c17475` b3 第4局
    # （`1b1b3b4b5b2t4t5t6t7t7t8t白白` 该弃 2t）从「弃 7t」改对。
    # ⚠️ 它会挂掉两个**同样是你逐手钉过**的旧样例 ——
    #   `3355667w33378t白白`（你要 6w；新键给 3w，因为 3w 的 draws 17 最高但**拆了对子**）
    #   `12333w56788b北北白白`（你要 8b；新键给 1w）
    # 三手受**不同**原则支配，单靠重排这一个键满足不了 → 待你给口径（见对话）。
    chase_draws_first = os.environ.get("HZ_V6_CHASE_DRAWS_FIRST", "1") != "0"
    # 判胡点口径对齐玄武（见 `decide_hu` 的 docstring）。
    # `HZ_V6_HU_ALIGN=0` 回旧口径（「有爆必爆」+ k1 分档）。
    hu_align = os.environ.get("HZ_V6_HU_ALIGN", "1") != "0"
    # 已在爆头態时，**白 ≥ 这个值 且 活墙 ≥ `hu_align_wall`** 才弃胡（等财飘）；
    # 否则直接胡。阈值在 652 手真服靶子上扫过（`tools/hu_fixture.py`）。
    # 爆头態下按**手里白数**分档的「弃胡等财飘」活墙门槛（用户 2026-10-02：
    # 「有 2 张白的单独拟合，有 3 张白的单独一个分支，有 4 张白的再单独一个」）。
    # 真服 217 手按白数的最优门槛：白=1 → ≥50（≈一律胡）/ 白=2 → ≥40 / 白≥3 → ≥30。
    # 白越多越值得等（白是爆头態的载体，多了切白要么进财飘、要么等着摸第 4 张）。
    hu_align_wall1 = _env_int("HZ_V6_HU_ALIGN_WALL1", 99)
    hu_align_wall = _env_int("HZ_V6_HU_ALIGN_WALL", 40)
    hu_align_wall3 = _env_int("HZ_V6_HU_ALIGN_WALL3", 30)
    # 不在爆头態、且只能「再摸一张才进爆头听」(k=1) 时，**爆头摸张 ≥ 这个值**才弃胡追。
    # 真服 339 手里只有 20 手爆头摸张 ≥16（其中 55% 弃胡），其余档弃胡率 2–8%。
    # 默认 16；配合 `hu_align_early_wall=44`（见 `decide_hu` 里的那张表）。
    hu_align_draws = _env_int("HZ_V6_HU_ALIGN_DRAWS", 16)
    # 「早旬」门槛（**引擎口径**活墙）：k=1 且爆头摸张够时，还要活墙 >= 此值才追。
    hu_align_early_wall = _env_int("HZ_V6_HU_ALIGN_EARLY_WALL", 44)
    # 杠时机对齐玄武（见 `decide_gang`）：**有白时几乎不杠**。
    gang_align = os.environ.get("HZ_V6_GANG_ALIGN", "1") != "0"
    gang_align_white = _env_int("HZ_V6_GANG_ALIGN_WHITE", 1)
    # **兜底（最后的杠牌时间点）**：活墙 ≤ 此值就照常杠 —— 不让「有白且有爆头路径」变成
    # **永远不杠**（牌墙见底就流局了，杠的机会白丢）。
    # 门槛只放到「最后几旬」而不是中盘：靶子上扫过 —— 兜底 0→41 / ≤4→41 / **≤8→42** /
    # ≤15→45 / ≤35→66。**放到 35 会白赔 24 手**（他中盘杠率其实只有 ~12%）。
    # 默认 8 ≈ 最后两旬。
    gang_align_wall = _env_int("HZ_V6_GANG_ALIGN_WALL", 8)
    # 单骑安全门：杠完补摸之后还要能再摸一次（活墙 ≥ 此值）才肯杠。
    gang_align_single = _env_int("HZ_V6_GANG_ALIGN_SINGLE", 2)

    @property
    def v3_equivalent(self) -> bool:
        """所有 v6 旋钮都退回 v3 口径 → 本策略应**逐字节等价** `SmartV3Policy`。

        2026-10-01：原先「九条全关」回不到 v3（实测 5874 个决策点仍差 7.75%），
        因为 v6 还有几处不受开关管的差异。现在把判定收成一条，由各入口点整体回退：
        - `_discard_eff()` → `"v3"`（弃牌走 `_pick_discard_v3`）
        - `_discard_kwargs()` → `{}`（不注入 `v6=self`）
        - `decide_gang()` → `value_gang(ctx)`（v6=None）
        - `_v6_chase_discard()` 内部已有 `if not shape_decomp: return fallback`
        - `decide_claim()` 原有的三开关锚点也包含在本条件里

        判定用**值**而不是开关名：`HZ_V6_PAIR_W=150` 这类"把值调回 v3"也能被认到。
        """
        return (not self.open_same_enabled and not self.chi_best_enabled
                and not self.peng_gate_enabled and not self.seven_enabled
                and not self.hold_trip_enabled and not self.early_chase_enabled
                and not self.shape_decomp
                and self.pair_w == PAIR_W
                and self.trip_loss == blocks.FACE_LOSS
                and not self.connect_w
                and not self.trip_extension_penalty
                and not self.trip_wait_penalty
                and not self.pair_wait_penalty
                and not self.connect_wait_penalty)

    def _discard_eff(self) -> str:
        return "v3" if self.v3_equivalent else "v6"

    _k1_min_white = 1

    def _discard_kwargs(self, board=None):
        return {} if self.v3_equivalent else {"v6": self}

    def decide_claim(self, ctx):
        """副露窗口：§7 七对硬闸 → 明杠 → v6 统一吃碰评分。

        `v6=self` 经 `replace` 注入 ctx —— `ClaimCtx` 是 frozen dataclass，
        v6 不再回落到 v3 的普通 claim_reform/value_claim 开口决策。
        """
        from dataclasses import replace

        ctx = replace(ctx, v6=self)
        # §7 七对保护（移植 v5 §1）：门清 + 七对路线 → 不碰不吃不明杠。
        # **爆头升级优先**（`any_meld_reaches_baotou`）—— 那是比七对更大的升级，
        # 闸门只该拦平级/降级的副露（用户 2026-09-15 反例，见 STRATEGY §9.3）。
        if self.seven_enabled and not ctx.catch_play:
            from hzbot.strategy.claim import any_meld_reaches_baotou

            if not any_meld_reaches_baotou(ctx):
                from hzbot.strategy.seven import seven_lock

                # ★ 2026-10-05（用户口径）：**七对保护收窄到「只听牌态」** ——
                #   保护的对象是"**已经听牌的七对**"（开手清就真没了）；"还在往七对走的半路"
                #   不该拦 —— 玄武大量副露正是发生在**七对没听牌**的时候（实测「他要我们没要」
                #   60 手里 **19 手(32%)** 死在这道门上，且全是闲家/早旬）。
                #   `HZ_V6_SEVEN_LOCK_TENPAI_ONLY=0` 回到旧的"一律拦"。
                _seven_tenpai_only = os.environ.get(
                    "HZ_V6_SEVEN_LOCK_TENPAI_ONLY", "1") != "0"
                _sh0 = shanten(parse(ctx.conc), list(ctx.melds)).best
                # ⚠️ 2026-10-05 生产事故：这里原来写的是 `_ids(ctx.conc)` —— `_ids` 定义在
                #   `claim.py`、**本模块没导入** ⇒ 每次走到这道门都 `NameError` ⇒
                #   该桌异常退出 → 重连循环 → **重连期间服务端摸切**
                #   （真服 `a_d98761e62940_r1_b7_t0` 17:55 连崩 2 次）。
                #   改用本模块已有的 `parse`（紧邻下一行的 `seven_lock` 就用它）。
                if seven_lock(parse(ctx.conc), has_meld=bool(ctx.melds)) \
                        and (not _seven_tenpai_only or _sh0 == 0):
                    from hzbot.strategy.claim import any_claim_reaches_tenpai

                    # ★ 2026-10-04（用户口径）：七对保护**只保「已经听牌的七对」** ——
                    #   开手清确实断掉了那一路，已听牌时照旧拦。
                    #   但**未听牌**（还在往七对走的半路）时，若这一手副露**正好能听到牌**，
                    #   就该要 —— 拦它只是白丢一手听（用户："不能影响七对已经听牌的情况"）。
                    #   `any_claim_reaches_tenpai` 对**向听 0 恒返回 False** ⇒ 已听牌情形不变。
                    #   真服反例 `a_1603b5c17475_r1_b7_t0` 第8局：`1167788w335b发发发`
                    #   （1 向听、七对承诺）碰 1w → 弃 5b 即听牌；此前被本门拒（v3 无此门、会碰）。
                    if not any_claim_reaches_tenpai(ctx):
                        return None
        from hzbot.strategy.claim import ming_gang_claim, trip4_chase_route, value_claim_v6

        # §6 消融臂：死对子恢复 v3 的“绝张不碰”口径。
        if (not self.peng_gate_enabled and ctx.tile != BAI
                and parse(list(ctx.conc)).count(ctx.tile) >= 2):
            from hzbot.strategy.claim import left_unseen

            if left_unseen(ctx.conc, ctx.visible, ctx.tile) <= 0:
                return super().decide_claim(replace(ctx, v6=None))

        # 消融锚点：三个 v6 副露开关全关时，整条开口决策退回 v3。
        if (not self.open_same_enabled and not self.chi_best_enabled
                and not self.peng_gate_enabled):
            return super().decide_claim(replace(ctx, v6=None))

        # ★ 2026-10-05：有白 + k1 门放行 → 走「碰、留第 4 张」的爆头 + 加杠路线，
        #   此时**先拦掉 `ming_gang_claim`** —— 否则明杠先抢，碰那条路永远走不到。
        #   判据与 `value_claim_v6` 里那条 `chase` 同源（同一个 `trip4_chase_route`）。
        if not trip4_chase_route(ctx):
            mg = ming_gang_claim(ctx)
            if mg:
                return mg
        return value_claim_v6(ctx)

    def decide_gang(self, ctx):
        """自家杠：§4 早旬暗刻留手 / §7 七对捏（在 `value_gang` 内按 ctx.v6 生效）。

        外加**对齐玄武的 `HZ_V6_GANG_ALIGN` 门**（2026-10-02，见 `_gang_has_baotou_path`）：
        真服 268 个杠决策点里，**「有白且还留着爆头路径」的子集他只有 3% 杠**
        （有白·无路径 17% / 无白 20–29%）—— 那一类直接不杠。
        兜底 `gang_align_wall`：活墙 ≤ 该值（默认 8 ≈ 最后两旬）就照常杠，
        不让「不杠」变成**永远不杠**（牌墙见底就流局，杠的机会白丢）。

        ⚠️ **必须走 `replace(ctx, v6=self)`**（下面那支）——§4/§7 全靠这个注入生效。
        早先另写过一份 `decide_gang` 直接用 `super()`，把这里整段覆盖掉、
        注入丢了 → §4 早旬捏暗刻失效（`V6GangTest` 挂了 4 个）。
        """
        if getattr(self, "gang_align", False):
            live = getattr(ctx, "wall_remaining", 0) - getattr(ctx, "tail", 0)
            if live > getattr(self, "gang_align_wall", 8) and self._gang_align_blocks(ctx, live):
                return None
        from dataclasses import replace

        if self.v3_equivalent:                  # v3 锚点：不注入 v6 配置
            return value_gang(ctx)
        return value_gang(replace(ctx, v6=self))

    def _v6_chase_discard(self, ctx, fallback):
        """在等价追爆头弃张里保对子/刻子，并优先更宽的爆头摸张。"""
        from hzbot.strategy.ev import baotou_tier, one_draw_to_any, win_any_draw

        if not self.shape_decomp:
            return fallback
        ids = list(ctx.conc14)
        melds = list(ctx.melds)
        visible = list(ctx.visible) if ctx.visible else [0] * 34
        best = None
        for d in sorted(set(x for x in ids if x != BAI)):
            after = list(ids)
            after.remove(d)
            if win_any_draw(after, melds):
                k = 0
            elif one_draw_to_any(after, melds, visible):
                k = 1
            else:
                continue
            tier, draws = baotou_tier(after, melds, visible)
            redundant = max(0, _overlap_count(d, after) - 1)
            if _long_run_edge(d, after):
                rank = 4
            elif redundant:
                rank = 3
            elif (_breaks_pair(d, after, self.shape_decomp)
                  or _breaks_trip(d, after, self.shape_decomp)):
                rank = 1
            else:
                rank = 0
            key = (-k, -tier, rank,
                   blocks.shape_v6(after),
                   draws,
                   _eff_total(after, melds, visible),
                   blocks.cut_priority(d),
                   _connection_score(after))
            if getattr(self, "chase_draws_first", True):
                # ⚠️ 用户 2026-10-02 口径：**弃胡之后要最大化的是「爆头进张数」**，
                # 不是胡牌张数、也不是「减少重叠/保形」的 `rank`。
                # 反例（真服 `a_1603b5c17475` b3 第4局）：`1b1b3b4b5b 2t4t5t6t7t7t8t 白白`
                # 判胡点弃胡追爆头 —— 全候选 `k=1/tier=1`，切 2t 的爆头摸张 **17（最高）**、
                # 切 7t 只有 15；但 7t 的 `rank=3`（重叠张，切它"减少重叠"）、2t 的 `rank=0`
                # ⇒ 旧键用 rank 先决，draws 没轮到，切了 7t。故把 `draws` 提到 `rank`/形状之前。
                key = (-k, -tier, draws, rank,
                       blocks.shape_v6(after),
                       _eff_total(after, melds, visible),
                       blocks.cut_priority(d),
                       _connection_score(after))
            if best is None or key > best[0]:
                best = (key, d)
        return best[1] if best is not None else fallback

    def _hu_pick(self, ctx, cands, fallback):
        """v6/v8 的判胡弃张：走形状感知的 `_v6_chase_discard`（保对/刻 + 优先宽爆头摸张）。"""
        if getattr(self, "shape_decomp", False):
            return self._v6_chase_discard(ctx, fallback)
        return super()._hu_pick(ctx, cands, fallback)

    def decide_hu(self, ctx):
        """判胡点：默认委托**单一真源** `ev.hu_decision`（2026-10-03 用户口径）。

        ⚠️ 2026-10-03 修复：v6/v8 此前自带的 `hu_align` 分支在「摸前已爆头」时会
        `pass` + `_v6_chase_discard(...)`，而该函数**只枚举非白弃张** → ① 丢掉已到手的胡；
        ② 按平台规则「打出非飘非杠的牌 → 链断清零」，把已累积的飘链 ×2^链 抹掉
        （smart8 生产事故源；用户 2026-10-03 复现日志 `… 摸=4b → 弃胡12(=4b)`）。

        现在 v3/v5/v6/v8 **共用 `ev.hu_decision` 的一条链**：财飘（任何白数优先）→ 链保护
        → pb 白数分档 → k0/k1 白数分档。`HZ_V6_HU_ALIGN=0`（或实例置 `hu_align=False`）
        可回到**旧 v6 口径**做消融对照（旧口径有断链 bug，勿用于生产）。
        """
        if getattr(self, "hu_align", True):
            return super().decide_hu(ctx)
        return self._decide_hu_legacy(ctx)

    def _decide_hu_legacy(self, ctx):
        """**旧 v6 `hu_align` 口径（2026-10-02）——仅作消融对照**：有断链 bug，勿用于生产。"""
        if getattr(ctx, "catch_play", False):
            return "hu"                      # 别人打白后的抓打圈里 → 护住这一胡
        from hzbot.strategy.ev import chase, chase_baotou

        r = chase(ctx.conc14, ctx.melds, pending_baotou=ctx.pending_baotou,
                  visible=ctx.visible, wall_remaining=ctx.wall_remaining, tail=ctx.tail)
        if r:
            return r                                     # 财飘优先（原口径）

        if getattr(ctx, "pending_baotou", False):
            # **已在爆头態**：真服 217 手按手里白数**分成三条分支**（2026-10-02 用户要求
            # 「白=2 / 白=3 / 白=4 各自拟合」）—— 弃胡率与最优活墙门槛都随白数变：

            #   | 白 | n  | 弃胡 | 弃胡率 | 弃胡的活墙中位 | **最优门槛** | 错 |
            #   | 1  | 97 | 3   | 3%    | 52            | **≥50（≈一律胡）** | 2/97 |
            #   | 2  | 100| 31  | 31%   | 42            | **≥40**           | 20/100 |
            #   | ≥3 | 20 | 14  | 70%   | 37            | **≥30**           | 3/20 |
            #
            # ⇒ **白越多越值得等**（门槛越低）；白=1 时几乎一律直接胡。
            #   合计错 26/217（旧的「白≥2 且 活墙≥40」一刀切 = 30）。
            w = ctx.white_count
            live = ctx.wall_remaining - ctx.tail          # 引擎口径活墙
            thr = getattr(self, "hu_align_wall1", 99) if w <= 1 else (
                getattr(self, "hu_align_wall", 40) if w == 2
                else getattr(self, "hu_align_wall3", 30))
            if live >= thr:
                return {"action": "pass",
                        "discard": self._v6_chase_discard(ctx, ctx.conc14[-1])}
            return "hu"

        # **不在爆头態**：真服 431 手里，能「弃一张**立刻**进爆头听」(k=0) 的几乎都弃胡；
        # 而要「再摸一张才到」(k=1) 的 339 手里 316 手直接胡 —— **只有爆头摸张 ≥16 才追**
        # （20 手，弃胡率 55%；其余档 2–8%）。
        # ⚠️ 试过给 k=0 也加「白≥2 且 活墙≥40」门 —— 在 652 手靶子上扫遍参数**全部更差**
        # （最优 127 vs 一刀切 59），故 k=0 保持无条件追。
        k, draws, d0 = self._v6_chase_metric(ctx)
        if d0 is not None:
            live = ctx.wall_remaining - ctx.tail
            # k=1 要「再摸一张」才进爆头听 —— 真服 339 手按 (爆头摸张 × 活墙) 的弃胡率：
            #     摸张 0-12: 活墙<44 → 2-7%   | 活墙>=44 → 0%
            #     摸张 12-16: 活墙<44 → 6%    | 活墙>=44 → 17%
            #     摸张 **>=16**: 活墙<44 → 42% | 活墙>=44 → **75%**
            # ⇒ **早旬(活墙>=44) + 爆头进张>=16 才追**（该子集 8 手他弃胡 6 手）。
            #   注意 **不是** v6 §9 原来的「摸张>=5」——那个门槛太松，在同样 339 手上
            #   错 63 手（比「一律胡」的 23 还差）。
            chase = (k == 0
                     or (k == 1 and draws >= getattr(self, "hu_align_draws", 16)
                         and live >= getattr(self, "hu_align_early_wall", 44)))
            if chase:
                return {"action": "pass",
                        "discard": self._v6_chase_discard(ctx, d0)}
        return "hu"

    def _v6_chase_metric(self, ctx):
        """追爆头的判定量：``(k, 爆头摸张数, 该弃的牌)``。

        - ``k=0``：存在弃张使**立刻**「任意摸即胡」（进爆头听）。
        - ``k=1``：存在弃张使**再摸一张**可进爆头听；``draws`` = 能进爆头的摸张数之和。
        - ``k=9``：无路径。
        """
        from hzbot.strategy.ev import baotou_tier, one_draw_to_any, win_any_draw

        ids = list(ctx.conc14)
        ml = list(ctx.melds)
        vis = list(ctx.visible) if ctx.visible else [0] * 34
        need = 13 - 3 * len(ml)
        best = (9, 0, None)
        for d in sorted(set(x for x in ids if x != BAI)):
            a = list(ids)
            a.remove(d)
            if len(a) != need:
                continue
            if win_any_draw(a, ml):
                return 0, 0, d
            if one_draw_to_any(a, ml, vis):
                _t, dr = baotou_tier(a, ml, vis)
                if best[0] != 1 or dr > best[1]:
                    best = (1, dr, d)
        return best


    def _gang_align_blocks(self, ctx, live: int) -> bool:
        """杠门「该不该不杠」——**暗杠 / 补杠 / 明杠同一语义**（用户 2026-10-05 口径）。

        | 情形 | 动作 | 依据 |
        | --- | --- | --- |
        | ① **爆头/财飘态**（tier 0） | **直接杠** | 杠后补摸必胡 = **杠爆**（杠上花 + 爆头）；真服有白时他杠 **60%** |
        | 其余 | 照旧口径（`_gang_has_baotou_path`：`tier ≤ 1` → 不杠） | 真服有白·有路径他只杠 5% |

        与旧口径的关键差别：**tier0 与 tier1 必须分开** —— 有白时 tier0 他杠 60%、
        tier1 只杠 5%，差 12 倍；旧口径把爆头态也压住了。
        **实测 315 个杠决策点：80.3% → 83.5%（+3.2pp）**。

        ★ 2026-10-05 用户口径：**「远态（未听牌）直接杠」那条已删除**。
        （曾试过 ②未听牌→不杠 / ③k1态→不杠 / ④k1不过→直接杠；开关 `HZ_V6_GANG_K1`
        与其判据 `_gang_is_tenpai` **已一并删除**，只留历史记录）；实测掉到 73.0%：② 盖掉了 `value_gang` 里本来有的未听牌细分，
        ③ 把**判胡点**的分档（代价是"确定的胡"）硬搬到**杠点**，代价完全不同。）
        现在只留 ①，其余一律交回 `value_gang` 的原有判据 —— 它自己已经分好了
        `s_keep ≥ 2 → 远捏` / `s_keep == 1 且刻"死重" → 杠` 这些情形。
        """
        if self._gang_is_baotou_now(ctx):
            return False                                      # ① 爆头/财飘态 → 杠
        return self._gang_has_baotou_path(ctx)                # 其余：旧口径

    def _gang_is_baotou_now(self, ctx) -> bool:
        """14-3M 上存在一种去法使 13-3M **直接**「摸任意即胡」（tier 0）= 爆头/财飘态。

        与 `_gang_has_baotou_path`（tier ≤ 1）的区别是这**两档不能混**：
        真服 315 个杠决策点里，**有白**时
          · **tier0（爆头态）→ 他杠 60%**
          · tier1（有路径）→ 他只杠 **5%**
        （有白·无路径 16% / 无白·无路径 21% / 无白·有路径 29%）。
        差了 12 倍 ⇒ 旧口径「tier ≤ 1 一律不杠」把爆头态也压住了，是那个洞。
        """
        try:
            ids = parse(list(ctx.conc))
            ml = list(ctx.melds)
            vis = list(getattr(ctx, "visible", None) or [0] * 34)
            need = 13 - 3 * len(ml)
            for d in sorted(set(x for x in ids if x != BAI)):
                a = list(ids)
                a.remove(d)
                if len(a) == need and baotou_tier(a, ml, vis)[0] == 0:
                    return True
            return False
        except Exception:                          # noqa: BLE001
            return False

    def _gang_has_baotou_path(self, ctx) -> bool:
        """手里**还有爆头念想**吗 —— 14-3M 上存在一种去法使 13-3M 进
        「任意即胡」（tier 0）或「再摸一张即到」（tier 1）。

        真服 268 个杠决策点的分界线（见 `decide_gang`）：有白且有路径 → 他 3% 杠。
        """
        try:
            ids = parse(list(ctx.conc))
            if BAI not in ids:
                return False                      # 没白 → 谈不上爆头
            ml = list(ctx.melds)
            vis = list(getattr(ctx, "visible", None) or [0] * 34)
            need = 13 - 3 * len(ml)
            for d in sorted(set(x for x in ids if x != BAI)):
                a = list(ids)
                a.remove(d)
                if len(a) == need and baotou_tier(a, ml, vis)[0] <= 1:
                    return True
            return False
        except Exception:                          # noqa: BLE001
            return False

    def _gang_tanki_ok(self, ctx, live) -> bool:
        """**单骑安全门**（用户 2026-10-02）：「自己单骑时，要确保杠完摸杠牌之后还能再摸一次」。

        杠完要先摸那张杠牌（岭上/补摸），之后还得有机会再摸一次才等得到单骑的胡张。
        不满足就**不杠**（`live < 2`）。

        ⚠️ 这条**在本批真服牌谱里无法验证** —— 268 个杠决策点里「有白 + 单骑」是 **0 手**
        （他真杠的 13 手全是多面听或一向听）。纯按牌理加的安全门。
        """
        try:
            ids = parse(list(ctx.conc))
            ml = list(ctx.melds)
            if len(ids) != 14 - 3 * len(ml):
                return False                      # 拿不到摸后手牌 → 不拦
            b = list(ids)
            if len(b) == 13 - 3 * len(ml) + 1:
                pass
            if shanten(b, ml).best != 0:
                return False                      # 没听牌 → 与单骑无关
            waits = [w for w in tenpai_waits(b, ml) if w != BAI]
            if len(set(waits)) != 1:
                return False                      # 不是单骑
            return live >= getattr(self, "gang_align_single", 2)
        except Exception:                          # noqa: BLE001
            return False

    def _k1_decision(self, ctx) -> bool:
        """§9 早旬弃胡追爆头（**默认开**，活墙 >= 44）。

        v3 的 `_k1_decision` 是 `HZ_K1=="1" and not is_dealer`（默认 False）——
        即「非爆头的自摸直接胡掉」。v6 §9 在**早旬**（活墙 ≥ `early_chase_wall`）
        放开 k1：「弃一张 → 再摸一把就能收紧到爆头听」时弃胡。

        ⚠️ **风险最高的一条**：与 v5 的 k1 同一方向，而 k1 在真服净亏 −0.645 分/局、
        拒胡是 v3 的 3.9 倍（见 STRATEGY §9.4）。本策略只在活墙仍有 44 张时启用。
        两道保护仍由 `decide_hu` 把守：抓打圈必胡、爆头圈摸真牌必胡。
        """
        if not self.early_chase_enabled:
            return False
        live = getattr(ctx, "wall_remaining", 0) - getattr(ctx, "tail", 0)
        if live < self.early_chase_wall:
            return False
        if ctx.white_count < self.early_chase_min_white:
            return False
        if ctx.max_opp_melds > 1 and ctx.white_count < 2:
            return False
        if self.seven_enabled and not ctx.melds and seven_lock(list(ctx.conc14)):
            # seven_lock 只是“有七对本钱”，不是“七对路线更优”。
            # 普通形已听/更近时不让七对闸门误杀爆头追番。
            ids13 = list(ctx.conc14)
            if ctx.white_count:
                ids13.remove(BAI)
            sh = shanten(ids13, ctx.melds)
            if sh.seven is not None and sh.seven < sh.normal:
                return False
        from hzbot.strategy.ev import baotou_tier

        best_draws = 0
        for d in sorted(set(x for x in ctx.conc14 if x != BAI)):
            after = list(ctx.conc14)
            after.remove(d)
            tier, draws = baotou_tier(after, ctx.melds, ctx.visible)
            if tier == 1:
                best_draws = max(best_draws, draws)
        return best_draws >= self.early_chase_min_draws
        return True


class SmartV6No1(SmartV6Policy):
    """v6 关 §1 非听牌同级副露——离线消融对照臂。"""

    name = "smart6n1"
    open_same_enabled = False


class SmartV6No2(SmartV6Policy):
    """v6 关 §2 吃法比较——离线消融对照臂。"""

    name = "smart6n2"
    chi_best_enabled = False


class SmartV6No3(SmartV6Policy):
    """v6 关 §3 对子权重（退回 v3 的 1.5）——离线消融对照臂。"""

    name = "smart6n3"
    pair_w = 1.5
    pair_wait_penalty = 0


class SmartV6No4(SmartV6Policy):
    """v6 关 §4 早旬暗刻留手——离线消融对照臂。"""

    name = "smart6n4"
    hold_trip_enabled = False


class SmartV6No5(SmartV6Policy):
    """v6 关 §5 刻子加价（退回 v3 的 30，且关掉听牌态破刻子罚）——离线消融对照臂。"""

    name = "smart6n5"
    trip_loss = 30
    trip_wait_penalty = 0
    trip_extension_penalty = 0.0


class SmartV6No6(SmartV6Policy):
    """v6 关 §6 碰门——离线消融对照臂。"""

    name = "smart6n6"
    peng_gate_enabled = False


class SmartV6No7(SmartV6Policy):
    """v6 关 §7 七对/豪七——离线消融对照臂。"""

    name = "smart6n7"
    seven_enabled = False


class SmartV6No8(SmartV6Policy):
    """v6 关 §8 自持关联张（退回 v3 的 0）——离线消融对照臂。"""

    name = "smart6n8"
    connect_w = 0.0
    connect_wait_penalty = 0


class SmartV6No9(SmartV6Policy):
    """v6 关 §9 早旬弃胡（默认就是关，此臂用于显式钉住）——离线消融对照臂。"""

    name = "smart6n9"
    early_chase_enabled = False


class SmartV8Policy(SmartV6Policy):
    """迭代 v8（用户 2026-10-02 口径）：**v6 的副露 / 杠 / 判胡 + 全新的弃牌主键链**。

    只换弃牌那一层（`_pick_discard_v8`），其余全部继承 v6 —— 这样 bench 上
    「v8 vs v6」的差就是**主键链本身的净效果**。

    弃牌从「两级：rank_key 硬筛 → 组内比主键+容差」改成一条**显式主键链**：

    - 第 1 层（**唯一**有权淘汰候选的维度）：非听＝进张 `_eff_total`，听牌＝听口 `_wait_quality`；
      只有 `E_max − E(t) > ΔE`（`HZ_V8_BAND`，单位＝张）的候选被淘汰。
    - 第 2 层（**带内**按序，每维唯一槽位、无否决权）：
      番数潜力 → 形状质量 → 保块数 → 孤张vs关联张 → 弃张优先级 → 结构分。

    `ΔE` 于是成了**唯一的取向旋钮**：`0`→纯进张（形状只在完全打平时说话），
    越大越偏形状。设计、诊断与真服实测见 `docs/DISCARD_CHAIN.md`。
    """

    name = "smart8"
    efficiency = "v8"
    # ΔE：容差带宽度，单位＝存量加权有效张（`_eff_total` 的单位）。
    # 默认 **0**（用户 2026-10-02 定）：切牌按「纯进张」→ 形状/番数只在进张**完全打平**时说话。
    # 依据：真服 100 场×16 局，`ΔE=0` 相对 v6 胡率 **+2.0pp**（25.9% vs 23.9%），
    # 而 `ΔE=1` 相对 v6 持平（24.8% vs 24.9%）—— 即默认值取 0 才真正扳回「拿胡率换爆头」。
    # 另：决策级损失上界恒等于 ΔE（7843 个真服决策点实测 max 损 20→0/1）。
    chain_band = _env_int("HZ_V8_BAND", 0)
    # ★ 2026-10-03（用户口径）：「**三向听以上**在容忍 2 张进张差异的情况下，优先形状质量
    # 和搭子」—— 远态进张的意义模糊（离听牌还远），形状/搭子更值钱；近态仍以进张为准。
    # `HZ_V8_BAND_FAR` 调带宽（设成与 `HZ_V8_BAND` 同值即等于关掉差异）。
    # ★ 2026-10-06 试过把这条放宽到**全部非听牌**（`chain_band_far_all`），**实测否决**：
    #   玄武-2346 全量 22 房 / 16380 决策点 —— 切牌分歧 943→**1103**、
    #   「对方更好」19→**271**（占全部分歧 25%）。单独跑这一项就贡献了 +252。
    #   病因：`band` 是**唯一有淘汰权**的维度，放宽到 Δ≤2 ⇒ 29% 的决策点都被放进带内，
    #   而链上其余维度（cut_loss / keep_blocks / shape）都是按 `band=0` 的紧口径调的，
    #   一旦放开就在没有玄武口径支持的地方大量推翻进张最大的那张 ⇒ 系统性选进张更差的牌。
    #   它唯一的好处是拿下真服 H4（`127889w7b222677t白`，弃 `8w` 29 张 vs `6t` 31 张）——
    #   但 H4 的三个候选爆头 tier/摸张**完全相同**（都是 tier2/0），是纯**形状**判断，
    #   不该用放宽 ΔE 带来做。**H4 另立课题**，见 DISCARD_CHAIN.md §20.5。
    #   `HZ_V8_BAND_FAR_ALL=1`（或臂 `smart8bf`）可复现当时那版，供后续形状课题对照。
    chain_band_far = _env_int("HZ_V8_BAND_FAR", 2)
    chain_band_far_all = os.environ.get("HZ_V8_BAND_FAR_ALL", "0") != "0"
    # ★ 2026-10-07：把 `chain_band_far` 的适用范围**收窄到近态**的消融开关。
    #   `-1` = 关（维持 2026-10-03 的口径：只有 `best >= 3` 才用宽带）
    #   `1`  = `best == 1` 的**非听牌**也用宽带
    #   动机：H4（`127889w7b222677t白`）在 `best == 1`，而 `smart8bf`（全部非听牌放宽）
    #   在 4 房上 145→177 太贵。既然**只扩带、不加形状键**的 `smart8bf` 已经拿下 H4，
    #   就该问「把带宽限制在 H4 所在的那一档，代价能省多少」。
    chain_band_far_near = _env_int("HZ_V8_BAND_FAR_NEAR", -1)
    # ★ 2026-10-07（用户口径）：「**进张损失不超过 2 枚的情况下，更重视形状，
    #   多保留好形进张**」——真服 H4（`127889w7b222677t白`，旧选 `6t` / 玄武 `8w`）
    #   就是靠这条落地。
    #   两件事合起来才构成这条口径：
    #     ① **非听牌**把层 1 的带放到「进张损失 ≤ `chain_good_shape_band`」（默认 2）；
    #     ② 带内**在 `-cut_loss` 之前**插一维「`_good_shape_total` = 两面进张张数」降序。
    #   ⚠️ **①与 E1 同形，而 E1 单独被全量语料否决**（分歧 943→1103、「对方更好」
    #     19→271，见 §20.5）—— 但 E1 的错是「**只把带敞开**，让一整套在 `band=0` 下
    #     标定过的旧维度（`cut_loss`/`keep_blocks`/`shape`）去给 29% 的决策点投票」。
    #     这条比 E1 多的是②这个**新维度**，所以**不是同一件事**，必须单独跑语料。
    #     对照臂就是 `smart8bf`（= 只做①、不做②）。
    #   ⚠️ 判据用「**两面**进张张数」而不是笼统的「好形」：H4 上「好形**种类**」口径
    #     argmax 是 `7b`、「好形**张数**」（面子+两面）口径 `8w`/`7b` 并列 —— 都挑不出
    #     玄武的 `8w`；**只有只看两面才分得开**（19 / 15 / 12）。推导见 `_good_shape_total`。
    chain_good_shape = os.environ.get("HZ_V8_GOOD_SHAPE", "0") != "0"
    chain_good_shape_band = _env_int("HZ_V8_GOOD_SHAPE_BAND", 2)
    # 形状键在 `chain_key` 里的**位置**（消融用；`chain_key` 是越大越好）：
    #   `top`       = 带内**头号**键，压在 `-cut_loss` 之前（默认）—— 权力最大，也最可能
    #                 把「两面多 1 张、但整体更差」的候选抬上来（4 房实测：197 vs 只扩带 177）。
    #   `after_cut` = 只当 `-cut_loss` **打平**时的次级序 —— 权力最小。
    chain_good_shape_pos = os.environ.get("HZ_V8_GOOD_SHAPE_POS", "top")
    # 只在这些向听数上生效（默认 99 = 全部非听牌）。收窄到 `1` 就只碰 H4 所在的那一档。
    chain_good_shape_max_shanten = _env_int("HZ_V8_GOOD_SHAPE_MAX_SHANTEN", 99)
    # 2.1 番数潜力（爆头 tier / 摸张）是否进链
    chain_baotou = os.environ.get("HZ_V8_BAOTOU", "1") != "0"
    # **不把「摸白」算成爆头进张**（用户 2026-10-01 口径；见 DISCARD_CHAIN §12）
    chain_baotou_skip_white = os.environ.get("HZ_V8_BAOTOU_SKIP_WHITE", "1") != "0"
    # 2.2 形状质量（良形受入 / 改良 / −重复）
    chain_shape_terms = os.environ.get("HZ_V8_SHAPE", "1") != "0"
    # 2.3 保块数（面子 / 刻子 / 延伸张 / 活对子）
    chain_keep_blocks = os.environ.get("HZ_V8_BLOCKS", "1") != "0"
    # 2.4 孤张 vs 关联张（§8 本意）
    chain_connect = os.environ.get("HZ_V8_CONNECT", "1") != "0"
    # 听牌态「无白 + 愚形 → 保『摸白转爆头』期权」：肯为它让最多 `keep_baotou_tol` 张听口。
    # 用户 2026-10-03 口径：**愚形门**（听口里没有两面）+ 容差默认 **2**
    #（「即使拆成只有一枚的单骑也接受，因为下一旬自然还能换听」）。
    # `HZ_V8_KEEP_BAOTOU=0` 关；`HZ_V8_KEEP_BAOTOU_TOL` 调容差。
    keep_baotou_on_gyokei = os.environ.get("HZ_V8_KEEP_BAOTOU", "1") != "0"
    keep_baotou_tol = _env_int("HZ_V8_KEEP_BAOTOU_TOL", 2)
    # 「**保对二择**」（用户 2026-10-06 口径）：切浮张保对子 优先于 拆对子换边/坎搭
    #   —— 对子能碰（三家皆可喂）+ 能摸成刻/杠，这部分价值 `_eff_total` 完全没算。
    #   默认只在**非听牌**生效（听牌态链顶是听口 `_wait_quality`，单位不同）；
    #   听牌态由 `chain_keep_pair_tenpai`（默认**开**，tol=0）单独放开，见下。
    #   代价上界 = `keep_pair_tol` 张进张。识别与变换见 `_pair_over_partial` / `_pick_discard_v8`。
    #   ⚠️ 容差默认 **1**。加「块判」分支后**重测过**（玄武-2346 全量 22 房 / 16380 决策点）：
    #     切牌分歧 943 → **927**（净少 16 条 ⇒ 多同意玄武 16 手），「对方更好」19 → **22**（+3）。
    #     净收益为正，这是本轮唯一一个**单独看就是赚的**改动。
    #   ⚠️ tol=2 在**新识别规则下没有全量测**（臂已停）：旧「干净二择」口径下 tol=2 是
    #     修 16 条却新增 9 条「对方更好」——**放宽容差单调变差**（与 §17.4 爆头 slack 同款教训）。
    #     没有正面证据就不动默认，维持 1。
    chain_keep_pair = os.environ.get("HZ_V8_KEEP_PAIR", "1") != "0"
    keep_pair_tol = _env_int("HZ_V8_KEEP_PAIR_TOL", 1)
    # ★ 2026-10-06 用户口径：「**听牌态、听口相同时，不是更应该保留对子吗？**」
    #   反例（真服 `a_0188fa30ef04_r1_b0_t0 第1局 座2`）：`1377w122789b白` + 吃345t，
    #     分解 = kanchan(1w3w) · pair(7w7w) · float(1b) · pair(2b2b) · face(7b8b9b)。
    #     弃 `2b`（拆 `2b2b`）与弃 `1b`（保对）**听口都是 9** ⇒ 平；玄武弃 `1b`。
    #   `_pair_over_partial` 对这手**返回了 `(2b, 1b)`** —— 识别没问题，
    #   是上面那句 `not tenpai` 把整条规则挡在听牌态之外（E2 原计划只动非听牌；
    #   听牌态当时交给了 E3 爆头相对门，而 E3 的 `bn_ref` 在「唯一 tmax 候选」时自比自
    #   ⇒ `_elig` 为空 ⇒ 两条规则在这手上**都不动**）。
    #   ⚠️ 与 `keep_pair_tol` **分开**取值：非听牌那 1 张进张的容差有全量语料背书（见上），
    #     听牌态的容差**没有任何背书**，默认 **0** —— 只允许「听口**完全相同**才换」，
    #     不引入新的「损听口」口子（那正是 E3 的职责，别在这里再开一个）。
    #   ⚠️ **这不是一条新规则**，是上面 §18「保对二择」（E2）的**听牌分支**：
    #     同一个 `_pair_over_partial` 识别、同一套「剔 p 纳 y」变换，一行没改，
    #     只是把外层那道 `not tenpai` 作用域门改成可配。
    #     当初不加听牌是计划里拍的一句「E2 只动非听牌，E3 只动听牌」（理由是听牌态链顶
    #     是听口 `_wait_quality`、单位不同）——**那条 scoping 是错的**：本口径比的是
    #     「保对侧 `y` 自己是不是 `tmax`」，跟链顶单位无关，听牌态用同一个 `top[]` 照样成立。
    #   ⚠️ 容差 `keep_pair_tol_tenpai` 仍取 **0**（只允许听口完全相同的目标），
    #     4 房实测（玄武-2346 同 4 房 / 157 决策点）：分歧 157 → **144**，
    #     **新增分歧 0 条**、零分类迁移，消解的 13 条全部是「听口相等」且全部改成玄武的牌
    #     （含 1 条原本「对方更好」的 13→16 张，是这条规则把 E3 丢掉的听口捡了回来）。
    #     正式默认由 22 房全量背书，见 DISCARD_CHAIN.md §20.7。
    chain_keep_pair_tenpai = os.environ.get("HZ_V8_KEEP_PAIR_TENPAI", "1") != "0"
    keep_pair_tol_tenpai = _env_int("HZ_V8_KEEP_PAIR_TOL_TENPAI", 0)
    # 听牌态「**损听口比例 ≤ R 就最大爆头**」（用户 2026-10-06 口径）：
    #   「听牌损张不超过所有听牌的 25%……如果听牌损失低于这个比例，那么我直接追求爆头进张最大化。」
    #   与 `HZ_V8_BAOTOU_SLACK`（加法 slack）的**本质区别**：加法 slack 在听口侧没有上界，
    #   会连同「丢15赚13」一起收下（实测 85.6%→82.6%→79.9%）；这里损失被锁在 ≤ R × 听口最好值。
    #   且有「爆头摸张必须严格增加」硬门。判据见 `_pick_discard_v8` 听牌分支。
    #   标定：玄武自身让牌 13 次（4.0%）里 9 次为爆头，p90=25.0% ⇒ 默认 0.25。
    #   ⚠️ **实测单价（全量 22 房）：E2 只动非听牌、E3 只动听牌，两者决策集合不相交 ⇒ 可加。**
    #     E2 单独 927 / 对方更好 22；E2+E3 936 / 对方更好 34
    #     ⇒ **E3 的边际 = 多 9 条分歧 + 多 12 条进张更差的牌**，换真服 H3 一手（用户指定靶子）。
    #   这是"用户口径 vs 牌效一致性"的取舍，**保留是用户的决定**；想回退一行 `=0`。
    #   `HZ_V8_BAOTOU_RATIO=0` 关闭。
    chain_baotou_ratio = _env_float("HZ_V8_BAOTOU_RATIO", 0.25)

    def _discard_eff(self) -> str:
        return "v3" if self.v3_equivalent else "v8"

    def _discard_kwargs(self, board=None):
        return {} if self.v3_equivalent else {"v8": self}


class SmartV8NoKeepPair(SmartV8Policy):
    """v8 关「保对二择」（§18）——离线消融对照臂。

    环境变量是**类定义时**读的（`chain_keep_pair` 写在类体），同进程里没法靠 env 分臂，
    故单独一个类：bench 才能做 `--seats smart8 … smart8np …` 的同进程对照。
    """

    name = "smart8np"
    chain_keep_pair = False


class SmartV8BandFarAll(SmartV8Policy):
    """v8 **打开**「非听牌放宽 ΔE 带」（2026-10-06 E1）——**已被语料否决**的版本。

    留作对照臂：H4（`127889w7b222677t白`，弃 `8w` 29 张 vs `6t` 31 张）只有这版能拿下，
    而它的代价是全量分歧 943→1103、「对方更好」19→271。后续做 H4 的**形状**课题时，
    可以用它当"过宽"的参照点。
    """

    name = "smart8bf"
    chain_band_far_all = True


class SmartV8NoRatio(SmartV8Policy):
    """v8 关「听牌损听口比例换爆头」（2026-10-06 E3）——离线消融对照臂。"""

    name = "smart8nr"
    chain_baotou_ratio = 0.0


class SmartV8NoKeepPairTenpai(SmartV8Policy):
    """v8 只关「**听牌态**保对二择」（§20.7）——离线消融对照臂。

    **不是新规则的开关**：§18「保对二择」（E2）的听牌分支，默认已开。
    这个臂用来把 E2 的贡献拆成「非听牌」与「听牌」两块分别量。
    容差 `keep_pair_tol_tenpai = 0`（只允许听口完全相同才换）。
    """

    name = "smart8nt"
    chain_keep_pair_tenpai = False


class SmartV8GoodShape(SmartV8Policy):
    """v8 **打开**「进张损失 ≤ 2 时，带内按两面进张张数排序」（2026-10-07，H4 课题）。

    与 `SmartV8BandFarAll`（`smart8bf`，只有「放宽带」这半条、被语料否决）配对：
    两臂的差别**只有**「带内多不多一个『两面进张』维度」——
    拿 `smart8gs` vs `smart8bf` 就能把「新维度」的净贡献从「扩带」的代价里剥出来。
    """

    name = "smart8gs"
    chain_good_shape = True


class SmartV8GoodShapeLate(SmartV8Policy):
    """v8 `smart8gs` 的**弱位置**版：形状键挪到 `-cut_loss` **之后**。

    只当 `cut_loss` 打平时才由「两面进张张数」分高下 —— 用来区分
    「这个概念不成立」还是「权重放太前了」（`smart8gs` 是带内头号键）。
    """

    name = "smart8gl"
    chain_good_shape = True
    chain_good_shape_pos = "after_cut"


class SmartV8GoodShapeNear(SmartV8Policy):
    """v8 `smart8gs` 的**收窄**版：形状键仍居带内首位，但**只在 `best == 1`** 生效。

    H4（`127889w7b222677t白`）就在 `best == 1`。用来区分「这条口径只在近态成立」
    还是「一放到全部非听牌就失控」。
    """

    name = "smart8gs1"
    chain_good_shape = True
    chain_good_shape_max_shanten = 1


class SmartV8BandFarNear(SmartV8Policy):
    """v8 **只**在 `best == 1`（近态）把 ΔE 带放宽到 `chain_band_far` —— **不给形状键**。

    ⚠️ 关键事实：`smart8bf`（全部非听牌放宽）**只靠扩带**就已经拿下 H4（四手 4/4），
    形状键对 H4 **不是必需的**。所以真正要回答的是「扩带能不能收窄」：
      · `smart8bn` vs `smart8bf` → 「扩带的**适用范围**」值多少代价；
      · `smart8gs1` vs `smart8bn` → 「形状键」在这个窄范围内的**净贡献**（正负都算）。
    """

    name = "smart8bn"
    chain_band_far_near = 1


class SmartV8GoodShapeNoBand(SmartV8Policy):
    """v8 开形状键但 **ΔE 带一动不动**（`chain_good_shape_band=0`）——
    把「两面进张排序」单独隔离出来的**唯一干净配置**。

    其余六个形状/扩带臂的带全都被放宽了，所以它们的差异里混了「扩带」这一项，
    没法回答「形状键自己值不值」。本臂下带仍是 `band=0`（`best<=2` 时只有恰好
    `tmax` 的候选进带），形状键退化成**只在这些 `tmax` 候选之间破平局**。

    预期：**拿不下 H4**（8w 的 ΔE=2 > 0 ⇒ 进不了带）—— 它不服务 H4 课题，
    存在的意义是给「这套 `_good_shape_total` 机制要不要留着」一个答案。
    """

    name = "smart8g0"
    chain_good_shape = True
    chain_good_shape_band = 0


class SmartPolicyControl(SmartPolicy):
    """P3b A/B 对照臂：smart 弃牌 + 旧口径 碰/明杠/杠（无吃、明杠遇即杠）。

    弃牌与 SmartPolicy 完全一致，仅 claim/gang 走旧口径——bench 里用它隔离
    「副露决策 + 杠时机」本身的收益（compare 同弃牌的 SmartPolicy）。
    """

    name = "smartctl"
    hold_quad = False              # 旧口径即时杠，无需弃牌侧保护杠张

    def decide_claim(self, ctx):
        from hzbot.strategy.claim import legacy_claim

        return legacy_claim(ctx)

    def decide_gang(self, ctx):
        from hzbot.strategy.claim import legacy_gang

        return legacy_gang(ctx)


def _wait_quality(after_ids, melds, pub) -> int:
    own = counts(after_ids)
    tot = 0
    for w in tenpai_waits(after_ids, melds):
        tot += max(0, 4 - pub[w] - own[w])
    return tot


def _has_ryanmen_wait(after_ids, melds) -> bool:
    """听牌面里是否存在**两面**听口（良形）。用于「无白·愚形才肯为爆头期权让听口」的门。

    两面判定：听张 `t` 由搭子 `{t+1,t+2}` 或 `{t-2,t-1}` 构成（搭子两端都在手里）；
    **且该搭子不含边（12/89）**；字牌/白不作两面（无顺子）。
    `after_ids` = 切完之后的 13-3M 暗牌。

    ★ 2026-10-04（用户口径）：``12`` 与 ``89`` 是**边张**，和坎张同级、最多 4 枚，
    **不是良形**；两面只认 ``23~78``。这里原本只判「搭子两端在手」，把 ``12`` 听 ``3``、
    ``89`` 听 ``7`` 也当成了两面 ⇒ 愚形门被误开、爆头期权被错误关闭。
    口径与 `claim._is_ryanmen`（"邻张、且不在边 12/89"）、`seven.py`（"两面搭子 23~78"）对齐。
    真服反例 `a_0188fa30ef04_r1_b6_t0` 第 1 局：`12789w444t` + 吃 789b/123t，
    切 4t 留 `12w` 听 3w（边张 4 枚）被读成两面 → 该走单骑的没走。

    ★ 2026-10-05（用户口径）**第二次修**：光排掉 12/89 还不够 —— 判据必须看
    **自由搭子**，不能只看"手里有没有那两张"。上一条用的还是 `own[t±1] and own[t±2]`
    这种**存在性**判法，而手里那两张可能**已经被面子吃掉了**。
    真服反例 `a_4884d7ad14d5` b7 第 6 局：`1w2w 456w 3b3b 666t` + 碰西，听 3w
    （真听口来自 `12w`，是**边张**）—— 但手上有 4w5w ⇒ 被读成「45w 搭子听 3w = 两面」
    ⇒ **愚形门被误关** ⇒ 该走单骑的没走、反而去拆刻子（弃 3b：听口 8 但爆头 tier 2）。
    改用 `blocks.decompose` 判 —— 它读得对：`penchan(12w) + face(456w) + pair + face`。
    **只认拆分里真的存在 `RYANMEN` 块、且它的完成张就是当前听张**：
    若某 ryanmen 块的完成张不是我们的听张（如 `kanchan(24w)+ryanmen(56w)` 听 2w 单骑），
    也不算 —— 因为我们的听口不是两面。
    """
    waits = set(tenpai_waits(after_ids, melds))
    if not waits:
        return False
    for b in blocks.decompose(after_ids):
        if b.kind != blocks.RYANMEN:
            continue
        for w in blocks._waits_of(b):
            if w in waits:
                return True
    return False


def _wait_nonwhite(after_ids, melds, pub) -> int:
    """``_wait_quality`` 的**排除财神**版：只数非白听口的存量。

    v5 §3 弃牌侧（真单骑优先）用。白是百搭、两侧都能胡，计入会把比值压平到失真：
    用户口径「两面 8 张 / 单骑 3 张」里的 8 是**经典两面张数 = 不含白**，
    含白会变成 12 vs 7、`2×7≥12` 反而成立 → 变成「两面满 8 张也去追单骑」，
    与口径相反（见 docs/STRATEGY §9.3）。
    """
    own = counts(after_ids)
    tot = 0
    for w in tenpai_waits(after_ids, melds):
        if w == BAI:
            continue
        tot += max(0, 4 - pub[w] - own[w])
    return tot


def _tanki_discard(ids, melds, pub, hold=None, shape=None,
                   is_dealer=False, ratio=2):
    """(v5 §3 弃牌侧) 听牌态「真单骑优先」：为后手「摸白 → 爆头」保住 4面子+白 的结构。

    背景（用户 2026-09-16）：`1w2w3w4w5w6w7b8b9b5t5t5t2t3t`，v3 弃 `5t` 退回
    「雀头+搭子」形（听 1t/4t/白，存量 12）；但那条路摸到白是**直接平胡**，
    没有任何弃张能进「摸任意即胡」。弃 `2t` 保留 `5t5t5t` 成面子、走 `4面子+3t`
    真单骑形，摸到白可 k0 弃 `3t` → 4面子+白 = 爆头（×2 起），存量只掉到 11。

    判据（用户口径）：**`ratio × 单骑非白存量 >= 最优非白存量`** 就取单骑。
    例：两面 4 / 单骑 2 → `4>=4` 换；两面 8 / 单骑 3 → `6<8` 不换（鱼形 ≤4 张是该式特例）。

    这是**持续**判据、非一次性转换：`decide()` 每次摸牌都重新枚举，后继若开出
    真正更宽的听口，`最优非白` 上升、规则自动不触发（切两面的代价是拆掉刻子、
    爆头路径关闭 —— 判据门槛就是该取舍的定价）。

    返回要打出的牌 id；`None` = 本条不适用 → 调用方回退 `_pick_discard_v3`。
    """
    from hzbot.strategy.claim import _tanki_wait

    if is_dealer:
        return None                      # 庄家豁免：庄胡 ×8，纯牌效（用户 2026-09-16）
    if pub[BAI] >= 4:
        return None                      # 白绝张 → 爆头路径不存在
    # 刻意**不设墙深门**（§3 副露侧有 `TANKI_LIVE_MIN`）：那需要 tail（牌底 20 张），
    # 而 sim 侧 ctx 不带该量、跨引擎对齐收益不抵风险（net 侧 tail 恒 = 20，见
    # `game_loop._tail_for_ev`）。触发条件（真单骑 + 白活着 + 听牌态）本身已够窄。

    # 候选枚举与早退口径**逐字对齐** `_pick_discard_v3` 的候选段：任一处走不通都
    # 直接 None 交给 v3，绝不在候选集上自作主张。改了 v3 那段请同步这里。
    m = len(melds)
    held = set(hold or ())
    cands = [t for t in sorted(set(ids)) if t != BAI and t not in held]
    if not cands:
        cands = [t for t in sorted(set(ids)) if t != BAI]
    if not cands:
        return None
    cands = _narrow_cands(ids, melds, cands, shape)
    best = 1 << 30
    keep = []
    for t in cands:
        after = ids[:]
        after.remove(t)
        if len(after) != 13 - 3 * m:
            continue
        s = shanten(after, melds).best
        if s < best:
            best, keep = s, [(t, after)]
        elif s == best:
            keep.append((t, after))
    if best != 0 or not keep:
        return None                      # 只在听牌态生效，其余整体交给 v3
    # 真单骑候选（复用 §3 副露侧的原语，不另写形状分析）
    tanki = [(t, a) for t, a in keep if _tanki_wait(a, melds) is not None]
    if not tanki:
        return None
    best_q = max(_wait_nonwhite(a, melds, pub) for _, a in keep)
    qualified = [(t, a) for t, a in tanki if ratio * _wait_nonwhite(a, melds, pub) >= best_q]
    if not qualified:
        return None
    # 合格集内用 v3 同款键取最优（单骑之间自然选存量更多的）
    return max(qualified, key=lambda kv: (_wait_quality(kv[1], melds, pub),
                                          blocks.cut_priority(kv[0]),
                                          _struct_score(kv[1], pub)))[0]


def _advance_sum(after_ids, melds, pub) -> int:
    """非听态弃后手的“有效进张数”：摸 t 后能降向听的剩余张数之和。

    即“最大化进张 / 5-block 取向”的计算化（同向听时保留摸牌多者）。只数 advance
    （best>=1 无 win 张），不做 partition 判听 → 依赖 shanten 的 _wild_min 缓存，快。
    """
    own = counts(after_ids)
    base = shanten(after_ids, melds).best
    if base <= 0:
        return 0
    want = 13 - 3 * len(melds)
    tot = 0
    for t in range(34):
        w = 4 - pub[t] - own[t]
        if w <= 0:
            continue
        h = after_ids + [t]                       # 14-3M
        bv = 8
        for d in set(h):
            if d == BAI:
                continue
            a = list(h)
            a.remove(d)
            if len(a) != want:
                continue
            s = shanten(a, melds).best
            if s < bv:
                bv = s
        if bv < base:
            tot += w
    return tot


def _relevant_draws(c) -> list[int]:
    """可能让手牌进步的相关摸张：财神、已有牌、其同花色邻牌（+-1）。"""
    out = []
    for t in range(34):
        if t == BAI or c[t] > 0:
            out.append(t)
            continue
        s = suit_of(t)
        if s is not None:
            for d in (-1, 1):
                j = t + d
                if 0 <= j < 34 and suit_of(j) == s and c[j] > 0:
                    out.append(t)
                    break
    return out


def _float_drop(after_ids) -> int | None:
    """预选一个“可弃的废张”（先切孤张字 > 一九 > 邻少的边；对子/成刻留）。"""
    c = counts(after_ids)
    best_t, best_k = None, None
    for t in sorted(set(after_ids)):
        if t == BAI:
            continue
        if c[t] >= 2:
            k = 500                       # 尽量不拆对/刻
        elif is_honor(t):
            k = 0
        else:
            s = suit_of(t)
            nb = 0
            for d in (-2, -1, 1, 2):
                j = t + d
                if 0 <= j < 34 and suit_of(j) == s and c[j] > 0:
                    nb += 1
            base = 2 if t % 9 in (0, 8) else 6
            k = -(base + 3 * nb)          # 越孤立/越边 越该丢
        if best_k is None or k < best_k:
            best_k, best_t = k, t
    return best_t


def _advance_sum_fast_bai(after_ids, melds, pub) -> int:
    """财神手快速进张近似：只扫“相关摸张”，每次试丢“预选废张或刚摸的 t”。

    财神向听本身贵，精确全枚举会到 ~0.5s/决策；此近似在带白时把成本压到 ~几 ms，
    同向听内仍保留可排序的进张取向（无财神候选继续用精确 _advance_sum）。
    """
    own = counts(after_ids)
    base = shanten(after_ids, melds).best
    if base <= 0:
        return 0
    drop = _float_drop(after_ids)
    tot = 0
    for t in _relevant_draws(own):
        w = 4 - pub[t] - own[t]
        if w <= 0:
            continue
        h = after_ids + [t]
        bv = base
        for d in set(x for x in (drop, t) if x != BAI):
            a = list(h)
            if d not in a:
                continue
            a.remove(d)
            if len(a) != len(after_ids):
                continue
            s = shanten(a, melds).best
            if s < bv:
                bv = s
        if bv < base:
            tot += w
    return tot


def _struct_score(ids, pub=None) -> int:
    """同向听时的次级排序（保留价值）。用于非听态 tie-break / 候选预筛。

    排序取向 = 保留“将来能成型且改良牌还多”的牌：孤张字牌(最该先切) < 一九孤张 < 中张孤张
    < 有邻牌的中张(两面潜力)；成对/成刻的字牌才有高价值。
    邻牌“潜力”同时计入 自持邻牌 与 邻牌存量(4-可见-自持)——墙里邻牌还多 = 改良空间大。
    """
    pub = pub or [0] * 34
    c = counts(ids)
    sc = 0
    for i, n in enumerate(c):
        if n == 0 or i == BAI:
            continue
        if is_honor(i):
            sc += 60 * n * n if n >= 2 else 3      # 字牌单张近废→先切
            continue
        if n >= 2:
            sc += 24 * n * n
            continue
        s = suit_of(i)
        pot = 0
        for d in (-2, -1, 1, 2):
            j = i + d
            if 0 <= j < 34 and suit_of(j) == s:
                pot += c[j] + 3 * max(0, 4 - pub[j] - c[j])   # 自持邻 + 邻牌存量
        base = 6 if i % 9 in (0, 8) else (10 if i % 9 in (1, 7) else 14)
        # 一九孤张价值低、2/8 次之、中张单张高（靠张能力：2 种 / 3 种 / 4 种邻牌）
        sc += base + 6 * pot
    return sc


# ---- 弃牌形状层（v3，2026-09-12）----
# 修复背景：旧排序键 (_eff_total, _struct_score) 在进张数打平时靠 _struct_score 拆搭，
# 而 _struct_score 是**逐张求和**、不是逐搭子比较——它的存量项让「两张相邻中张」(一个坎张,
# 仅 4 张进张) 打分 ≈292，而对子只有 24*n*n=96，于是系统性**拆对子、留弱搭**。
# 实测 123w456w 99b 55b 67t 24t 六候选进张全平在 16，旧码切 5b（拆对子）。
#
# 演进（结论以用户逐手判定为准，共 29 例靶）：
#   中途试过「对子项 + 面/两/坎/边常数项」的加权和。对子项有效（落的是「对碰」口径），
#   但那几个常数是临时拍的、没有牌理依据，在 10 例字牌翻切上**全错（0/10）**。
#   最终改为**靠张框架**：主键里唯一的形状项是「**被切掉那张牌自己的靠张数**」——
#   字牌靠张恒 0（"发财只有自己"），多出的中张有邻牌靠着（`6788` 的多余 8 有 6/7/9），
#   所以先切靠张少的。实测 29 例判定 24/29，且 10 例字牌翻切全对。
SHAPE_KEY_ENABLED = os.environ.get("HZ_SHAPE_KEY") != "0"
# 块数已够时**浮张的拆形代价归零**（用户 2026-10-01 口径，默认开；`HZ_V6_FLOAT_FREE=0` 关）
FLOAT_FREE_WHEN_ENOUGH = os.environ.get("HZ_V6_FLOAT_FREE", "1") != "0"
# 拆形代价权重（单位＝张）：见 blocks.cut_loss（按拆分逐块计价）
BLOCK_LOSS_W = 0.5
# 对子权（单位＝张）：杭麻「碰了再杠」的收益。**必须留**——原始 H1/H2/H5 那类
# 「六搭超额、拆最弱搭不拆对子」的局面只有它撑得住（靠张项会把`2t`判成"有靠张别切"）。
PAIR_W = blocks.PAIR_VALUE
# 5 搭收窄开关。实测**默认关**：在 29 例靶上净亏 1，低向听时会把唯一的将拆掉
# （听牌存量 10 → 6）。代码保留，`HZ_NARROW=1` 可开。
NARROW_ENABLED = os.environ.get("HZ_NARROW") == "1"


# 非听态同向听的排序键（从主到次）：
#   ① 进张 + 对子权 − 靠张损失   —— 主指标（同尺度，单位＝张）
#   ②③④ 形状项（良形受入 → 改良 → −重复）—— 只在①打平时生效，见 engine/shape.py
#   ⑤ 弃张优先级                —— 字牌/边 先切；含筋牌「留中间切外侧」
#   ⑥ 靠张（只数自持邻牌）
#   ⑦ _struct_score              —— 末位兜底
def _shape_terms(after, melds=(), pub=None):
    """形状项的平级破平三元组：``(良形受入数, 改良数, −重复数)``（`engine/shape.py`）。"""
    ga = shape.analyze_hand(after, melds, pub)
    return (sum(len(x.good) for x in ga),
            sum(len(x.improve) for x in ga),
            -sum(x.overlap for x in ga))


def _primary_score(t, after, melds, pub, shape_on=None):
    """主键：进张 + 对子权 − **拆形代价**（同尺度，单位＝张）。

    ``blocks.cut_loss`` 按拆分逐块给「切这张的代价」：孤张比**打折后的**墙上靠张、
    对子/搭子比**该块自己的完成张**、面子不可拆。这替掉了早期拍脑袋的
    「0.25 × 对任何牌都算的靠张」——那条既没区分浮张与搭子（尺度错），
    也看不见复合形（`889` 的 9 被当孤张）。
    """
    on = SHAPE_KEY_ENABLED if shape_on is None else shape_on
    score = _eff_total(after, melds, pub)
    if on:
        hand = after + [t]
        score += PAIR_W * blocks.pair_count(after)      # 弃后还剩几对（拆对子要赔）
        score -= BLOCK_LOSS_W * blocks.cut_loss(t, hand, pub)
    return score


def _cut_loss_v6(t, after, melds, pub, trip_loss=None, v6_decomp=False):
    """v3 的 `blocks.cut_loss`，但**刻子单独加价**（顺子仍是 `FACE_LOSS=30`）。

    用户口径（`bugs/kezi+danqi.txt`）：「手里有刻子的情况，尽量不要拆 …… 保留刻子也是
    为了单骑的形状，有爆头甚至杠爆的机会」。

    ⚠️ v3 的 `blocks.cut_loss` 对**刻子和顺子同价**（都走 `if b.kind == FACE: return 30`）
    —— 它**分不清两者**。实测 `67788w999b56t白`+吃345b：拆 `999b` 刻子与拆 `678w` 顺子
    都是 `30.0`，于是 v3 只按进张多（18 vs 17）就拆了刻子。这里把刻子提到 `trip_loss`。

    不改 `blocks.py`（v3 共享）。
    """
    hand = after + [t]
    decomposition = (blocks.decompose_v6(hand) if v6_decomp
                     else blocks.decompose(hand))
    if not v6_decomp:
        for b in decomposition:
            if t not in b.tiles:
                continue
            if b.kind == blocks.FACE and len(set(b.tiles)) == 1:
                return float(blocks.FACE_LOSS if trip_loss is None else trip_loss)
            break
        return blocks.cut_loss(t, hand, pub, decomposition=decomposition)
    costs = []
    for b in decomposition:
        if t not in b.tiles:
            continue
        if b.kind == blocks.FACE and not _reduces_faces(t, after, v6_decomp):
            # 面子切完还在（如 `123477b` 切 1b → `234b`）→ 不收面子价，
            # 按「拆一搭」计价（见下 else 分支的口径）。
            own = counts(hand)
            vis = list(pub) if pub else [0] * blocks.N_KINDS
            cost = 0.0
            rest = list(hand)
            rest.remove(t)
            for w in blocks._waits_of(b):
                if (0 <= w < blocks.N_KINDS
                        and suit_of(w) == suit_of(b.tiles[0])):
                    cost += max(0, 4 - vis[w] - own[w])
            cost *= blocks.FLOAT_LOSS_SCALE
        elif b.kind == blocks.FACE and len(set(b.tiles)) == 1:
            cost = float(blocks.FACE_LOSS if trip_loss is None else trip_loss)
        elif b.kind == blocks.FACE:
            cost = float(blocks.FACE_LOSS)
        elif b.kind == blocks.FLOAT:
            # **块数已够时浮张是废牌，切它零代价**（用户 2026-10-01 口径）。
            # 依据：块够了之后，浮张再怎么靠也只能凑出**多余的搭子**，永远用不上。
            # 典型 `578t` —— 5 不能算 78 的关联牌（`6t` 是 `78t` 在等的、`7t` 已属于
            # `78t`），5 没有「自己的」关联 ⇒ 直接切它。
            # 缺块时方向相反（浮张的靠张能补搭子），故用 `_short_of_blocks` 把守。
            if FLOAT_FREE_WHEN_ENOUGH and not _short_of_blocks(hand, melds, v6_decomp):
                cost = 0.0
            else:
                cost = blocks.FLOAT_LOSS_SCALE * blocks.cut_connectivity(t, hand, pub)
        else:
            own = counts(hand)
            vis = list(pub) if pub else [0] * blocks.N_KINDS
            cost = 0.0
            for w in blocks._waits_of(b):
                if (0 <= w < blocks.N_KINDS
                        and suit_of(w) == suit_of(b.tiles[0])):
                    cost += max(0, 4 - vis[w] - own[w])
        costs.append(cost)
    if costs:
        # 同一牌可能在多个块里：7w8w9w+9w 切 9w 应能切浮张，而不是误判为拆面子。
        return min(costs)
    return 0.0


def _extends_trip(t, after) -> bool:
    """`t` 是否紧邻同花色的自然刻子，例如 6667 中的 7。"""
    if suit_of(t) is None:
        return False
    c = counts(after + [t])
    return any(0 <= j < 34 and suit_of(j) == suit_of(t) and c[j] >= 3
               for j in (t - 1, t + 1))


def _has_trip_extension(ids) -> bool:
    c = counts(ids)
    for t in range(34):
        if suit_of(t) is None or c[t] < 3:
            continue
        if any(0 <= j < 34 and suit_of(j) == suit_of(t) and c[j] > 0
               for j in (t - 1, t + 1)):
            return True
    return False


def _lacks_pair(hand_ids, t) -> bool:
    """手牌里除 `t` 与**它所依附的那个刻子**外，是否一个对子都没有（= 缺将）。

    延伸张的核心价值是「刻子拆成顺子 + 对子」→ **补一个将**。所以缺将时最该保护它。
    """
    c = counts(hand_ids)
    skip = {t}
    suit = suit_of(t)
    if suit is not None:
        for j in (t - 1, t + 1):
            if 0 <= j < 34 and suit_of(j) == suit and c[j] >= 3:
                skip.add(j)
    return not any(n >= 2 and j not in skip and j != BAI for j, n in enumerate(c))


def _ext_worthy(hand_ids, melds, t, v6_decomp=True) -> bool:
    """「刻子延伸张」保护该不该生效（用户 2026-10-01 口径）：**缺块 或 缺将**。

    缺块 → 延伸张能多凑一块；缺将 → 延伸张能补一个将。两者都不缺时，它的保护只会
    硬筛掉真搭子的候选（实测 `4567778w334b4455t` 弃 3b、`24778w89b1112444t` 弃 8w）。
    """
    return _short_of_blocks(hand_ids, melds, v6_decomp) or _lacks_pair(hand_ids, t)


def _short_of_blocks(hand_ids, melds, v6_decomp=True) -> bool:
    """手牌是否**缺块**：14−3M 张的手要凑齐 5−M 块（面子/搭子/对子都算一块）。

    「刻子延伸张」保护（§5 的 `trip_extension_penalty` + `_v6_shape_key` 的
    `lost_extensions`）只在**缺块**时才有意义 —— 手牌已经五块齐全（4 面子 + 1 将的
    骨架都搭好了）时，再去为"保住某张浮张的延伸改良"而拆/切真搭子就是错的。

    用户 2026-10-01 口径，三个真服实例：
    - `24778w89b1112444t`（缺块？否，5 块）→ 该切浮张 `2t`（延伸张是 `2t`）
    - `4567778w334b4455t`（否，5 块）→ 该切浮张 `8w`（延伸张是 `8w`）
    - `36667w23356b578t白`（**是**，4 块）→ 该保 `7w`、切 `3w`（回归测试的期望）
    """
    dec = (blocks.decompose_v6(hand_ids) if v6_decomp
           else blocks.decompose(hand_ids))
    n = sum(1 for b in dec if b.kind != blocks.FLOAT)
    return n < 5 - len(melds or [])


def _live_pairs(ids, pub) -> int:
    """手里**还有牌可摸/可碰**的对子数（`4 − 已现 − 自持 > 0`）。

    用户 2026-10-01：「现在保对子有 bug，无脑保对子。这个 9b 都没有了，还在硬保」——
    真服 `a_0188fa30ef04` b2 第3局：吃 6b 后弃 7b（保死对子 `99b`）而不弃 9b，
    可 9b 已现 2 张 + 自持 2 张 = **剩 0 张**；弃 9b 的听口反而更好（16 vs 14）。
    死对子既不能碰、也不能摸成刻，§3 的对子权/拆对罚都不该护它。
    """
    c = counts(ids)
    n = 0
    for i in range(34):
        if i == BAI or c[i] != 2:
            continue
        if 4 - pub[i] - c[i] > 0:
            n += 1
    return n


def _pair_has_stock(p, ids, pub) -> bool:
    """对子 `p` 是否还有剩张（自持 2 张时：`4 − 已现 − 2 > 0`）。"""
    return 4 - pub[p] - counts(ids)[p] > 0


def _pair_over_partial(ids, pub):
    """「保对二择」：切浮张保对子 ⇄ 拆对子换边/坎搭 —— 返回 `[(拆对侧 p, 保对侧 y), …]`。

    用户 2026-10-06 口径原话：

    > 形如 889 / 886 / 224 / 221 / 335 / 331 这种二择，**在对碰还有的时候，优先保留对子**，
    > 而不是拆对子要边/坎进张 —— 保留对子可以碰出，后面还有杠的机会。

    即 `_eff_total` 只数**自摸**进张，把对子的「三家皆可碰 + 可摸成刻/杠」整块漏掉了。

    两个**并集**分支：

    **A. 干净二择**（§18 原式，2026-10-06 上午的窄口径；语料基线就是它）：
      1. **对碰还有**：`p` 是活对子（`_pair_has_stock`，即 `4 − 已现 − 自持 > 0`）；
      2. **同花边/坎**：`|p − y| == 2`（坎张），或 `{p%9, y%9} ∈ {(0,1), (7,8)}`（边张）；
      3. **干净二择**：同花窗口 `[p−2, p+2]`（截到本花色内）里，除 `p`（2 张）与 `y`（1 张）
         外**再无任何牌** —— 这条排掉「拆对做面子」（`788w9w` 切 8w 成 `789w`）与一切复合形。

    **B. 块判**（用户 2026-10-06 傍晚的宽口径：「留坎、边张和留活对子之间，**基本都要
    选留对子不要坎边张**」）。分支 A 的「窗口内再无他牌」把它自己限制在了**孤立的**二择上，
    真服里绝大多数分歧手牌都是复合形，压根触发不到。分支 B 改用 `blocks.decompose` 的
    **块类型**判身份，不再要求干净窗口：

      - 对子侧 `p`：`decompose(ids)` 里存在 `PAIR` 块含 `p` ∧ `_pair_has_stock(p, ids, pub)`；
      - 被换侧 `y`：`KANCHAN`/`PENCHAN` 块含 `y` ∧ `counts(ids)[y] == 1`（弃掉即真拆掉该搭子）
        ∧ **与 `p` 同花**（跨花色不是二择，两个都能留 —— 见下）。

    ⚠️ **必须是块类型，不能退化成「手里有 2 张」**。真服反例 H4
    （`1w2w 7w8w8w9w 7b 2t2t2t 6t7t7t 白`）：手里 `8w` 明明有 2 张，但 `decompose` 把它读成
    `ryanmen(7w8w) + penchan(8w9w)` —— **一个 `PAIR` 块都没有**（正是用户说的「7889 的 8
    是已经完成了一个面子」）。用计数判会误伤这手（实测把 `8w` 挡掉、选回 `6t`），
    用块判则规则天然不触发。反过来 H1 `kanchan(4w6w) pair(8b8b) kanchan(3t5t) pair(7t7t)`
    里 `7t7t` **是** `PAIR` 块 ⇒ 正确触发。

    只管**序数牌**（字牌没有边/坎之说）；返回 `sorted(set(...))`，调用方只当集合用。
    """
    c = counts(ids)
    out = set()
    # ---- 分支 A：§18 原式「干净二择」----
    for p in range(27):
        if c[p] != 2 or not _pair_has_stock(p, ids, pub):
            continue
        base = (p // 9) * 9
        for y in range(base, base + 9):
            if y == p or c[y] != 1:
                continue
            d = abs(p - y)
            edge = d == 1 and {(p % 9, y % 9), (y % 9, p % 9)} & {(0, 1), (7, 8)}
            if not (d == 2 or edge):
                continue
            lo, hi = max(base, p - 2), min(base + 8, p + 2)
            if any(c[j] for j in range(lo, hi + 1) if j != p and j != y):
                continue
            out.add((p, y))

    # ---- 分支 B：块判（宽口径）----
    pairs, partials = set(), set()
    for b in blocks.decompose(ids):
        if b.kind == blocks.PAIR:
            for t in b.tiles:
                if t < 27 and c[t] == 2 and _pair_has_stock(t, ids, pub):
                    pairs.add(t)
        elif b.kind in (blocks.KANCHAN, blocks.PENCHAN):
            for t in b.tiles:
                if t < 27 and c[t] == 1:
                    partials.add(t)
    for p in pairs:
        for y in partials:
            # ★ 2026-10-06（用户口径）「肯定要限定花色啊」：**必须同花**。
            #   跨花色的 (对子, 坎/边搭) 根本不是二择 —— 两者在不同花色里可以**同时留**，
            #   弃哪张都不是「拆对子换边/坎」。不加这条，规则就退化成一个比用户口径**更宽**的
            #   「只要有张替代牌不比拆对差就别拆对」，会在无关花色上误触发。
            #   反例（判据手 `1377w122789b白`）：宽口径下多配出 `(2b,1w)` `(2b,3w)`
            #   —— `2b` 对子配 `1w3w` 坎张，八竿子打不着；真命中只有同花的 `(2b,1b)`。
            if y != p and p // 9 == y // 9:
                out.add((p, y))
    return sorted(out)


def _is_isolated(t, ids) -> bool:
    """`t` 是否**孤张**：同花色 ±2 内没有任何别的牌。

    用于 §8「保留关联张」的**正确口径**（用户 2026-10-01）：
    「8 的本意是进张差别不大的时候保留关联张 …… 之前的情况都是因为**别的牌是孤张**，
    所以要保留关联张」。即它是「孤张 vs 关联张」的取舍，不是对关联张的无条件保护 ——
    **两个候选都是关联张时该比进张**（`56899w24b556t白` 的 `556t`-5t 与 `889w`-8w）。
    """
    suit = suit_of(t)
    if suit is None:
        return counts(ids)[t] < 2
    base = suit * 9
    c = counts(ids)
    for d in (-2, -1, 1, 2):
        j = t + d
        if base <= j < base + 9 and c[j] > 0:
            return False
    return True


def _faces_after(ids, v6_decomp=False) -> int:
    """`ids`（13-3M 张）里**完整面子（顺子/刻子）的块数** —— 「拆面子」的单一真源。"""
    dec = (blocks.decompose_v6(ids) if v6_decomp else blocks.decompose(ids))
    return sum(1 for b in dec if b.kind == blocks.FACE)


def _reduces_faces(t, after, v6_decomp=False) -> bool:
    """切 `t` 是否**让完整面子的块数减少**（用户 2026-10-01 铁律）。

    口径（用户原话）：「怎么拆，都不能拆成型的面子」——
    判据不是「t 属不属于某个 face 块」（那太粗：`67788w` 里的 7 属于 face[678w]，
    但同时被 ryanmen[78w] 用着；`66789w` 里的 9 属于 face[789w]，拆了还剩 `678w + 6w`），
    而是**拆完之后手里的完整面子还剩几个**。

    实测六例（`decompose_v6` 数 face 块）：

    | 手 / 切张 | 切前 | 切后 | 允许 |
    |---|---|---|---|
    | `66789w` 切 9w | 1（789w） | 1（678w） | ✅ 面子还在 |
    | `67788w` 切 7w | 2 | 2 | ✅ |
    | `335567w` 切 5w | 2 | 2 | ✅ |
    | `999b` 切 9b | 1 | 0 | ❌ §5 要保刻子 |
    | `99w456b1t1t789t白` 切 9t | 2（456b+789t） | 1 | ❌ |
    """
    return _faces_after(after, v6_decomp) < _faces_after(list(after) + [t], v6_decomp)


def _is_float_tile(t, after, v6_decomp=False) -> bool:
    decomposition = (blocks.decompose_v6(after + [t]) if v6_decomp
                     else blocks.decompose(after + [t]))
    if not v6_decomp:
        for b in decomposition:
            if t in b.tiles:
                return b.kind == blocks.FLOAT
        return False
    return any(t in b.tiles and b.kind == blocks.FLOAT for b in decomposition)


def _primary_score_v6(t, after, melds, pub, shape_on=None, *,
                      pair_w=None, trip_loss=None, connect_w=0.0,
                      trip_extension_penalty=0.0, v6_decomp=False,
                      ext_needs_blocks=False, melds_for_blocks=None,
                      pair_live_only=False):
    """v6 主键：v3 的三项 + 对子权重（§3）、刻子加价（§5）、自持关联张进主键（§8）。

    用户三条口径（`bugs/`）：
    - **§3 对子 > 边坎**：`789w335599b12t`+吃345t 那手，v3 只多 2 张进张就拆了对子。
      原话「不看对子带来的碰的自由度（可以碰三家，吃只能吃上家）」—— 全仓无此建模，
      故直接调高 `pair_w`。
    - **§5 刻子不拆**：见 `_cut_loss_v6`。
    - **§8 孤张 vs 有关联**：`_connection_score`（自持邻居）在 v3 里排 `_tiebreak_key`
      **最后一位**、几乎不起作用；这里按 `connect_w` 折进主键。

    ⚠️ 三个系数全默认 v3 值（`pair_w=PAIR_W`、`trip_loss=FACE_LOSS`、`connect_w=0`）
    时，本函数与 `_primary_score` **逐字节等价** —— 这是 `V6FallbackTest` 的锚点。
    """
    on = SHAPE_KEY_ENABLED if shape_on is None else shape_on
    score = _eff_total(after, melds, pub)
    if on:
        hand = after + [t]
        if pair_live_only:
            score += (PAIR_W if pair_w is None else pair_w) * _live_pairs(after, pub)
        else:
            score += (PAIR_W if pair_w is None else pair_w) * blocks.pair_count(after)
        score -= BLOCK_LOSS_W * _cut_loss_v6(
            t, after, melds, pub, trip_loss, v6_decomp)
        if connect_w:
            score += connect_w * _connection_score(after)
        # `ext_needs_blocks=True`（用户 2026-10-01 口径）：手牌不缺块时，延伸张保护整体
        # 不生效 —— 块数已够，再为浮张的延伸潜力拆/切真搭子就是错的。
        _mb = melds if melds_for_blocks is None else melds_for_blocks
        if (trip_extension_penalty and _has_trip_extension(hand)
                and not (ext_needs_blocks and not _ext_worthy(hand, _mb, t, v6_decomp))):
            if _extends_trip(t, after):
                score -= trip_extension_penalty
            elif _is_float_tile(t, after, v6_decomp):
                score += trip_extension_penalty
    return score


def _tiebreak_key(t, after, melds, pub, shape_on=None):
    """主键打平后的破平键：形状项 → 弃张优先级 → 靠张 → 结构分。"""
    on = SHAPE_KEY_ENABLED if shape_on is None else shape_on
    mid: tuple = _shape_terms(after, melds, pub) if on else ()
    return mid + (blocks.cut_priority(t), _connection_score(after), _struct_score(after, pub))


def _connection_score(ids) -> int:
    """靠张分（**只数自持邻牌**，不数墙内存量）：字牌近废 < 边 < 2/8 < 中张，有邻牌加成。

    与 `_struct_score` 的唯一区别是**不数存量**。存量对「这张牌现在靠不靠得上」没有意义，
    却会把孤张 9t（7t/8t 存量满）算得比握着 3w 的 1w 更活——实测该手因此错切。
    """
    c = counts(ids)
    sc = 0
    for i, n in enumerate(c):
        if n == 0 or i == BAI:
            continue
        if is_honor(i):
            sc += 60 * n * n if n >= 2 else 3
            continue
        if n >= 2:
            sc += 24 * n * n
            continue
        s = suit_of(i)
        pot = 0
        for d in (-2, -1, 1, 2):
            j = i + d
            if 0 <= j < 34 and suit_of(j) == s:
                pot += c[j]                        # 只数自持邻牌
        base = 6 if i % 9 in (0, 8) else (10 if i % 9 in (1, 7) else 14)
        sc += base + 6 * pot
    return sc


def _narrow_cands(ids, melds, cands, shape=None):
    """收窄候选：真搭子 > 5 时只留「最差的几搭 + 全部孤张」（拆掉最差的一搭）。

    真搭子 = 面子/对子/搭子（不含孤张；孤张随时可切、不吃槽位）；副露面子计入。
    未超额或收窄后为空 → 保持原候选集。

    **默认关**（``HZ_NARROW=1`` 才开）：实测在 29 例判定靶上净亏 1，低向听时会把
    唯一的将拆掉（听牌存量 10→6）。
    """
    if not NARROW_ENABLED or not (SHAPE_KEY_ENABLED if shape is None else shape):
        return cands
    narrowed = blocks.narrowed_candidates(ids, melds)
    if narrowed is None:
        return cands
    drop = set(narrowed) - {BAI}
    keep = [t for t in cands if t in drop]
    return keep or cands


def _pick_discard_v3(ids, melds, pub, hold=None, ctx=None, shape=None, scorer=None,
                     tenpai_key=None, win_key=None, tiebreak_key=None,
                     score_tolerance=0.0, rank_key=None):
    """(v3) 新版弃牌：去门控 + 存量化进张排序 + 搭子形状加成 + 5 搭收窄。

    return 要打出的牌 id（含刚摸的 14-3M 张手牌）。永不出财神。

    hold：本轮不可打的牌 id 集（如“捏第 4 张等补杠/暗杠”）；若无其它可打再解禁。
    shape：按实例覆盖形状层开关（消融 A/B）；None → 取 HZ_SHAPE_KEY。
    scorer：非听态同向听的**主键**，默认 `_primary_score`（= v3 口径）。v6 传
        `_primary_score_v6` 覆盖对子/刻子/关联张三项；**默认 None 时 v3 逐字节不变**。
    tenpai_key：听牌态的择优键 `(t, after) -> tuple`，默认 v3 的
        `(听口存量, cut_priority, _struct_score)`。同上，默认 None 时 v3 不变。
    """
    if scorer is None:
        scorer = _primary_score
    m = len(melds)
    held = set(hold or ())
    cands = [t for t in sorted(set(ids)) if t != BAI and t not in held]
    if not cands:                       # 只剩保护张/财神 → 解除保护兜底
        cands = [t for t in sorted(set(ids)) if t != BAI]
    if not cands:
        return ids[-1] if ids else None
    cands = _narrow_cands(ids, melds, cands, shape)   # 真搭子 >5 → 只从最差的几搭 + 孤张里切
    best = 1 << 30
    keep = []
    for t in cands:
        after = ids[:]
        after.remove(t)
        if len(after) != 13 - 3 * m:
            continue
        s = shanten(after, melds).best
        if s < best:
            best, keep = s, [(t, after)]
        elif s == best:
            keep.append((t, after))
    if not keep:
        return cands[0]
    # 爆头/任意胡听优先（同张数内取最早命中）
    if best == 0:
        wins = [(t, after) for t, after in keep if win_any_draw(after, melds)]
        if wins:
            if win_key is None:
                return wins[0][0]
            return max(wins, key=lambda kv: win_key(kv[0], kv[1]))[0]
    if best == 0:
        # 听牌：先比听牌张存量，再比形状（同为 4 张听口时留两面、切坎/边，保改良）
        key = tenpai_key or (lambda tt, aa: (
            _wait_quality(aa, melds, pub),
            blocks.cut_priority(tt),
            _struct_score(aa, pub)))
        return max(keep, key=lambda kv: key(kv[0], kv[1]))[0]
    # 两级比较：**先比主键，只在打平的候选里才算形状项**。
    # 形状项是纯破平键，但对每个候选都算要多花 ~140ms/决策（14 候选 × 6ms 枚举，
    # 2026-09-13 实测 80ms → 220ms）；两级写法语义完全等价而代价≈0。
    scored = [(scorer(t, a, melds, pub, shape), (t, a)) for t, a in keep]
    if rank_key is None:
        top = max(s for s, _ in scored)
        tied = [kv for s, kv in scored if s >= top - score_tolerance]
    else:
        ranked = [(rank_key(t, a), s, (t, a)) for s, (t, a) in scored]
        top_rank = max(k for k, _, _ in ranked)
        same_shape = [(s, kv) for k, s, kv in ranked if k == top_rank]
        top = max(s for s, _ in same_shape)
        tied = [kv for s, kv in same_shape if s >= top - score_tolerance]
    if len(tied) == 1:
        return tied[0][0]
    key_fn = tiebreak_key or _tiebreak_key
    return max(tied, key=lambda kv: key_fn(kv[0], kv[1], melds, pub, shape))[0]


def _pick_discard_v4(ids, melds, pub, hold=None, ctx=None, shape=None):
    """(v4/smart4) v3 骨架 + 非听态同向听池内由 mortal 顾问选牌。

    与 v3 唯一分歧点：非听态 final pick 先问 ``ctx(pool_tiles)``（mortal 在同向听池内取 argmax）；
    ctx 不可用/抛错/返回不在池 → 回退 v3 的 ``(_eff_total, _struct_score)``。
    tenpai(best==0) 分支（爆头/任意胡、_wait_quality）与 v3 逐字一致，默认不喂 mortal
    （mortal 无财神/爆头语义，且那本来就是 v3 自身校验过的快捷分支）。
    """
    m = len(melds)
    held = set(hold or ())
    cands = [t for t in sorted(set(ids)) if t != BAI and t not in held]
    if not cands:                       # 只剩保护张/财神 → 解除保护兜底
        cands = [t for t in sorted(set(ids)) if t != BAI]
    if not cands:
        return ids[-1] if ids else None
    cands = _narrow_cands(ids, melds, cands, shape)   # 真搭子 >5 → 只从最差的几搭 + 孤张里切
    best = 1 << 30
    keep = []
    for t in cands:
        after = ids[:]
        after.remove(t)
        if len(after) != 13 - 3 * m:
            continue
        s = shanten(after, melds).best
        if s < best:
            best, keep = s, [(t, after)]
        elif s == best:
            keep.append((t, after))
    if not keep:
        return cands[0]
    # 爆头/任意胡听优先（同张数内取最早命中）——与 v3 一致
    if best == 0:
        for t, after in keep:
            if win_any_draw(after, melds):
                return t
    if best == 0:
        return max(keep, key=lambda kv: (_wait_quality(kv[1], melds, pub),
                                         blocks.cut_priority(kv[0]),
                                         _struct_score(kv[1], pub)))[0]
    # 非听态同向听：优先问 mortal（同向听池内）；失败回退 v3 的精确进张排序
    if len(keep) > 1 and ctx is not None:
        pool_tiles = [t for t, _ in keep]
        pick = ctx(pool_tiles)
        if pick is not None and pick in pool_tiles:
            for t, _ in keep:
                if t == pick:
                    return t
    # 非听态同向听：进张 + 搭子形状加成（同尺度），取全局最大者；打平后按
    # 两级比较：先比主键，只在打平的候选里才算形状项（见 _primary_score/_tiebreak_key）。
    # （不做 struct 预筛 cap——它会把真正 max-eff 的弃法提前裁掉，见带白多候选手。）
    scored = [(_primary_score(t, a, melds, pub, shape), (t, a)) for t, a in keep]
    top = max(s for s, _ in scored)
    tied = [kv for s, kv in scored if s == top]
    if len(tied) == 1:
        return tied[0][0]
    return max(tied, key=lambda kv: _tiebreak_key(kv[0], kv[1], melds, pub, shape))[0]


def _pick_discard_v5(ids, melds, pub, hold=None, ctx=None, shape=None, v5=None,
                     is_dealer=False):
    """(v5) v3 弃牌骨架 + 七对路线分叉（§2）+ 真单骑优先（§3 弃牌侧）。

    与 v3 的两处分歧，任一命中就接管，否则**逐字**走 `_pick_discard_v3`：

    - **§2**：门清且处于七对路线（`seven.seven_lock`）→ `seven.pick_discard_seven_v5`
      按「存量升序 → 弃张优先级升序 → 平手随机」决定；返回 None（退化形）时回退。
    - **§3 弃牌侧**：听牌态 + 闲家 + 白还活着 → `_tanki_discard` 在「真单骑形」与
      「最优听牌」之间按 `ratio × 单骑非白 >= 最优非白` 取向。

    签名与 `_pick_discard_v3` 保持位置参数一致（`tools/shape_analyze.py`、
    `mortal/probe.py` 与 tests 都按位置调用）。``v5`` 是策略实例（取 §2 的开关与
    平手随机流），为 None 时退化为纯 v3；``is_dealer`` 由
    `SmartV5Policy._discard_kwargs` 从 board 注入（v2/v3/v4 拿不到、也不需要）。
    """
    if v5 is not None and getattr(v5, "seven_discard_enabled", True) and not melds:
        if seven_lock(ids):
            from hzbot.strategy.seven import pick_discard_seven_v5

            t = pick_discard_seven_v5(ids, pub, rng=v5._tie_rng(ids, pub))
            if t is not None and t not in set(hold or ()):
                return t
    if v5 is not None and getattr(v5, "tanki_reform_enabled", True):
        t = _tanki_discard(ids, melds, pub, hold, shape,
                           is_dealer=is_dealer,
                           ratio=getattr(v5, "_tanki_ratio", 2))
        if t is not None and t not in set(hold or ()):
            return t
    return _pick_discard_v3(ids, melds, pub, hold, ctx, shape)


def _breaks_trip(t, after, v6_decomp=False) -> bool:
    """切 `t` 是否在拆**刻子**（`after + [t]` 里同种 3 张读作 FACE）。"""
    hand = after + [t]
    decomposition = (blocks.decompose_v6(hand) if v6_decomp
                     else blocks.decompose(hand))
    if not v6_decomp:
        for b in decomposition:
            if t in b.tiles:
                return b.kind == blocks.FACE and len(set(b.tiles)) == 1
        return False
    matching = [b for b in decomposition if t in b.tiles]
    return bool(matching) and all(
        b.kind == blocks.FACE and len(set(b.tiles)) == 1 for b in matching)


def _breaks_pair(t, after, v6_decomp=False) -> bool:
    """切 `t` 是否拆掉一个**独立对子块**（复合形里的对张不算）。"""
    hand = after + [t]
    decomposition = (blocks.decompose_v6(hand) if v6_decomp
                     else blocks.decompose(hand))
    if not v6_decomp:
        for b in decomposition:
            if t in b.tiles:
                return b.kind == blocks.PAIR
        return False
    matching = [b for b in decomposition if t in b.tiles]
    return bool(matching) and all(b.kind == blocks.PAIR for b in matching)


def _breaks_connection(t, after, v6_decomp=False) -> bool:
    """切 `t` 是否从两面/坎张/边张/顺子里抽出一张。"""
    hand = after + [t]
    decomposition = (blocks.decompose_v6(hand) if v6_decomp
                     else blocks.decompose(hand))
    if not v6_decomp:
        for b in decomposition:
            if t in b.tiles:
                return b.kind in (blocks.RYANMEN, blocks.KANCHAN,
                                  blocks.PENCHAN, blocks.FACE)
        return False
    matching = [b for b in decomposition if t in b.tiles]
    return bool(matching) and all(
        b.kind in (blocks.RYANMEN, blocks.KANCHAN,
                   blocks.PENCHAN, blocks.FACE)
        for b in matching)


def _long_run_edge(t, after) -> bool:
    """1/9 是否为至少 5 连长搭子的冗余外侧张。"""
    s = suit_of(t)
    if s is None:
        return False
    pos = t % 9
    if pos == 0:
        run = range(t + 1, t + 6)
    elif pos == 8:
        run = range(t - 5, t)
    else:
        return False
    return all(x in after and suit_of(x) == s for x in run)


def _overlap_bonus(t, after, v6_decomp=False) -> int:
    """复合形里同一张牌同时服务多个块时，切这张的冗余收益。"""
    hand = after + [t]
    decomposition = (blocks.decompose_v6(hand) if v6_decomp
                     else blocks.decompose(hand))
    if not v6_decomp:
        overlap = sum(t in b.tiles for b in decomposition)
    else:
        overlap = sum(t in b.tiles and b.kind != blocks.FLOAT
                      for b in decomposition)
    if overlap <= 1:
        return 0
    return 20 * overlap * (5 - blocks.cut_priority(t))


def _overlap_count(t, after, v6_decomp=True) -> int:
    """`t` 在当前拆法里同时服务多少个非浮张块。"""
    decomposition = (blocks.decompose_v6(after + [t]) if v6_decomp
                     else blocks.decompose(after + [t]))
    return sum(t in b.tiles and b.kind != blocks.FLOAT for b in decomposition)


def _v6_shape_key(t, before, after, v6_decomp=True, ext_needs_blocks=False,
                  melds=None):
    """按 v6 拆法保留已有块：先不拆面子，再尽量保留非浮张块。

    块损失总数打平后仍走正常进张/对子/靠张评分，因此不会把“搭子 > 对子”
    无条件全局化；它只保护当前拆法已经识别出的关联块。
"""
    decomposition = (blocks.decompose_v6(before) if v6_decomp
                     else blocks.decompose(before))
    left = counts(after)
    lost_faces = 0
    lost_extensions = 0
    lost_non_float = 0
    for b in decomposition:
        if b.kind == blocks.FLOAT:
            continue
        need = counts(b.tiles)
        if all(left[i] >= need[i] for i in range(34)):
            for i in range(34):
                left[i] -= need[i]
            continue
        # ⚠️ 2026-10-01：`123477b` 切 1b 后 `234b` **仍是面子** —— 这种"面子换了个
        # 位置"不该算丢块/拆面子（用户：「拆掉 9，还有一个 678」就不算拆）。
        # 判据统一到 `_reduces_faces`（切后完整面子块数是否真的减少）。
        if b.kind == blocks.FACE and not _reduces_faces(t, after, v6_decomp):
            continue
        lost_non_float += 1
        if b.kind == blocks.FACE:
            lost_faces += 1
    # 6667 的 7 不是普通浮张，而是刻子的延伸张；切它会丢掉杠爆/单骑的改良。
    # 同上：手牌**不缺块**时延伸张保护不生效（否则它会硬筛掉真搭子的候选）。
    lost_extensions = int(_extends_trip(t, after)
                          and not (ext_needs_blocks
                                   and not _ext_worthy(before, melds, t, v6_decomp)))
    # ⚠️ 试过「搭子保护（`lost_non_float`）也按缺块门控」—— 能修好
    # `56899w24b556t白`+吃234t（弃 8w 进张 27 最好却被淘汰），但会挂 §8 的两个回归
    # （`test_keep_connected_tile` / `test_middle_pair_gap_keeps_355_structure`）：
    # `lost_non_float` 正是 §8「保留有关联的牌」的执行机制。**待用户定 §8 去留。**
    return -lost_faces, -lost_extensions, -lost_non_float


def _pick_discard_v6(ids, melds, pub, hold=None, ctx=None, shape=None, v6=None,
                     claim_tiebreak=False):
    """(v6) v3 弃牌骨架 + 七对同级破平（§7）+ v6 主键（§3/§5/§8）。

    与 v3 的分歧**全部经两个钩子**（`scorer` 管非听态、`tenpai_key` 管听牌态），
    候选枚举、向听分桶、爆头快捷分支与 v3 **逐字一致**；系数退化为 v3 值时
    与 v3 逐字节等价（`V6FallbackTest` 的锚点）。

    ⚠️ **听牌态必须单独处理**：v3 的听牌分支用的是 `_wait_quality`（听口存量），
    **不经过 `_primary_score`** —— 所以 §3/§5/§8 只改主键的话，对听牌的手毫无作用。
    实测用户 `bugs/kezi+danqi.txt` 的样例 `67788w999b56t白`+吃345b **正是听牌态**：
    v3 弃 `9b`（拆 `999b` 刻子）只因它听口存量 18、`7w` 是 17 —— **只多 1 张就拆了刻子**。
    故 §5 在听牌态按「破刻子罚 `trip_wait_penalty` 张」实现。

    §7 不做硬路线锁：先按普通 v6 选出最优弃张；仅当 v5 七对弃张的
    `(向听, 精确有效进张)` 与其完全一致时，才采用 v5 七对弃张顺序。

    签名与 `_pick_discard_v3` 保持位置参数一致（`tools/shape_analyze.py`、
    `mortal/probe.py` 与 tests 都按位置调用）。``v6`` 为 None 时退化为纯 v3。
    """
    if v6 is None:
        return _pick_discard_v3(ids, melds, pub, hold, ctx, shape)
    shape_decomp = getattr(v6, "shape_decomp", False)
    scorer = (lambda t, a, m, p, sh: _primary_score_v6(
        t, a, m, p, sh, pair_w=v6.pair_w, trip_loss=v6.trip_loss,
        connect_w=v6.connect_w,
        trip_extension_penalty=v6.trip_extension_penalty,
        ext_needs_blocks=getattr(v6, "ext_needs_blocks", False),
        pair_live_only=getattr(v6, "pair_live_only", False),
        v6_decomp=shape_decomp))
    penalty = getattr(v6, "trip_wait_penalty", 0)
    pair_penalty = getattr(v6, "pair_wait_penalty", 0)
    connect_penalty = getattr(v6, "connect_wait_penalty", 0)
    pair_live_only = getattr(v6, "pair_live_only", False)
    # ⚠️ 2026-10-01 用户口径：这三个罚项会「保刻子/对子/关联张」→ 逼着拆两面去听**单骑**。
    # 单骑只有**摸到白**才能接着爆头；手里没白时，这一路是**纯损进张**。
    # 故手里**没有白**时三项一律不生效 —— 直接按听口数量切。
    # `HZ_V6_TANKI_NEEDS_WHITE=0` 回旧口径（无白也照保刻子/对子）。
    _needs_white = getattr(v6, "tanki_needs_white", False)
    if _needs_white and counts(ids)[BAI] == 0:
        penalty = pair_penalty = connect_penalty = 0

    def tenpai_key(t, after):
        # ⚠️ 2026-10-01：听牌态新增**爆头潜力**两项，排在听口之前。
        # 用户：「同样听牌的情况下，副露后能爆头的几率，留下 334 的几率比留一张单张 5w
        # 爆头的概率高很多 …… 要考虑爆头一向听的情况下，有机会到爆头听牌的枚数」。
        # 真服 `a_0188fa30ef04` b3 第3局 `5w334b789t白`+吃123w碰888b：
        #   弃 5w → 听口 18 张，**爆头摸张 13**
        #   弃 4b → 听口 21 张，**爆头摸张 5**
        # 只看听口会选 4b（v6 旧行为），看爆头潜力才选 5w（Astra）。
        # 与 `_v6_candidate`（认领侧 `(-sh, -tier, n, eff, …)`）同一口径。
        if v6.tenpai_baotou:
            from hzbot.strategy.ev import baotou_tier as _bt_fn
            _bt, _bn = _bt_fn(after, melds, pub)
        else:
            _bt, _bn = 0, 0
        # ⚠️ 2026-10-01 用户澄清：「不切面子是**在听牌之前**，不是真正的铁律 …… 我的意思
        # 是在**有效进张差不多**的情况，不要拆面子」。故听牌态它只作 `wq`（听口）之后的
        # 破平项 —— 听口明显更好时可以拆面子（真服 `11338w1b33455t北北白` 真人弃 4t
        # 拆 `3t4t5t` 换 +1 听口）。未听牌态仍由 `_v6_shape_key` 的 `lost_faces` 优先。
        face_pen = -int(_reduces_faces(t, after, shape_decomp)) if v6.break_face_w else 0
        wq = _wait_quality(after, melds, pub)
        # 听牌态沿用通用拆法的“对子 > 边坎/坎张”罚项；v6 的 XYY 重读
        # 只用于非听态结构候选，否则切 8b 会被误当成切浮张。
        if penalty and _breaks_trip(t, after, False):
            wq -= penalty                    # §5 听牌态：不为多几张胡牌拆刻子
        if (pair_penalty and _breaks_pair(t, after, False)
                and (not pair_live_only or _pair_has_stock(t, after + [t], pub))):
            wq -= pair_penalty               # §3 听牌态：对子可碰三家，先保对子（死对子不护）
        if connect_penalty and _breaks_connection(t, after, False):
            wq -= connect_penalty           # §8 听牌态：保留有关联的靠张
        overlap = (_overlap_bonus(t, after, shape_decomp)
                   if v6.connect_w else 0)
        pair_stock = 0
        if (pair_penalty and _breaks_pair(t, after, False)
                and (not pair_live_only or _pair_has_stock(t, after + [t], pub))):
            decomposition = blocks.decompose(after)
            for b in decomposition:
                if b.kind != blocks.PAIR:
                    continue
                p = b.tiles[0]
                pair_stock = max(pair_stock, 4 - pub[p] - after.count(p))
        if not penalty and not pair_penalty and not connect_penalty and not v6.connect_w:
            return (-_bt, _bn, wq, face_pen, blocks.cut_priority(t), _struct_score(after, pub))
        if connect_penalty or v6.connect_w:
            return (-_bt, _bn, wq, face_pen, pair_stock, overlap,
                    _connection_score(after), blocks.cut_priority(t), _struct_score(after, pub))
        return (-_bt, _bn, wq, face_pen, pair_stock,
                blocks.cut_priority(t), _struct_score(after, pub))

    def v6_tiebreak(t, after, m, p, sh):
        # 近似平手时，优先切剩余张更少的牌，保留墙里更多的相关牌。
        kept_stock = max(0, 4 - p[t] - after.count(t))
        return (-kept_stock,) + _tiebreak_key(t, after, m, p, sh)

    shaped = (
        v6.pair_w != PAIR_W
        or v6.trip_loss != blocks.FACE_LOSS
        or v6.connect_w
        or v6.trip_extension_penalty
    )
    extra = ({"tiebreak_key": v6_tiebreak, "score_tolerance": 0.25}
             if shaped and claim_tiebreak else {})
    if shape_decomp and getattr(v6, "shape_rank_enabled", True):
        # `HZ_V6_SHAPE_RANK=0` 时不把形状键当**硬筛**（rank_key），退回「主键 + 容差」。
        # 见 `_v6_shape_key`：它作硬筛会**绕过 `score_tolerance`**，于是能在主键差 2.5
        # 的手上翻盘（真服 `24778w89b1112444t`：主键偏好弃 2t，却被判去弃 8w）。
        _enb = getattr(v6, "ext_needs_blocks", False)
        _v6k = lambda t, after: _v6_shape_key(t, ids, after, True, _enb, melds)
        # `HZ_V6_RANK_FACES=1`：rank 硬筛**只按「面子」那一维**（用户 2026-10-01 铁律
        # 只保护面子 —— `-lost_non_float` 保护的「搭子/对子」不该有一票否决权）。
        # 反例（真服 `a_0188fa30ef04` b1 第4局）：`56899w24b556t白`+吃234t，
        # 弃 8w 进张 **27（全场最好）**，却因 8w 属 `penchan[8w,9w]` 被淘汰，
        # 改弃进张 23 的 5t。
        # `HZ_V6_RANK_FACES=1`：rank 硬筛改成「**面子 → 孤张**」两级（用户 2026-10-01）：
        #   ① 面子优先（铁律：怎么拆都不能拆成型面子）；
        #   ② 再看这张是不是**孤张** —— §8「保留关联张」的本意只是「孤张 vs 关联张」的取舍
        #      （用户：「之前的情况都是因为别的牌是孤张」）；
        #   ③ 两个候选**都是关联张**时两级都打平 → 交给主键比进张。
        # 反例（真服 `a_0188fa30ef04` b1 第4局）：`56899w24b556t白`+吃234t，`556t` 的 5t
        # 与 `889w` 的 8w 都是关联张；弃 8w 进张 **27（全场最好）**，旧口径却因 8w 属
        # `penchan[8w,9w]`（`lost_non_float`）把它一票否决。
        # 收窄版：`lost_non_float`（保搭子）**只在候选里存在孤张时才参与 rank**
        # —— 它的职责本来就是把"孤张 vs 关联张"排序（§8 本意）；
        # 全是关联张时它没有区分意义，却会一票否决进张更好的候选。
        _any_iso = any(_is_isolated(t, ids) for t in sorted(set(ids)) if t != BAI)

        def _v6_rank(t, after):
            f, e, nf = _v6k(t, after)
            return (f, e, nf if _any_iso else 0)

        extra["rank_key"] = (_v6_rank if getattr(v6, "rank_faces_only", False)
                             else _v6k)
    normal_t = _pick_discard_v3(ids, melds, pub, hold, ctx, shape,
                                scorer=scorer, tenpai_key=tenpai_key,
                                win_key=tenpai_key, **extra)
    # §7 七对 / 豪七：牌效优先。七对只在“向听 + 精确进张”与普通最优完全一致时，
    # 才用 v5 的存量优先顺序破平；否则服从普通 v6 弃牌。
    if getattr(v6, "seven_enabled", False) and not melds and seven_lock(ids):
        from hzbot.strategy.seven import pick_discard_seven_v5

        seven_t = pick_discard_seven_v5(ids, pub)
        if seven_t is not None and seven_t not in set(hold or ()):
            if normal_t is None:
                return seven_t

            def efficiency_key(t):
                after = ids[:]
                after.remove(t)
                return (shanten(after, melds).best, _eff_total(after, melds, pub))

            # ⚠️ 2026-10-01 试过「打平时改由『孤张 vs 关联张』破平」（用户对
            # `1133w79b23358t北北白` 的口径：5t 有 3t 靠张，该留 5t 切纯孤张 8t）——
            # 能修好那手，但**与 §8 记录的原话冲突**（`V6ConnectTest`：
            # 「孤张和关联张二择时，**拆掉有关联的牌、留下纯孤张**，因为孤张周边靠张
            # 在墙里枚数更多」），并挂 `test_v5_order_breaks_efficiency_tie`。
            # **待用户定以哪条为准**，暂不改。
            # ⚠️ 2026-10-01：`(向听, 进张)` 打平时**不能无条件让七对路线接管** ——
            # 用户：「保七对的时候，也要看牌效，因为有时候七对子也是会有回面子手
            # （不能完全做七对）的情况的」+「进张平的情况，再按照**由内向外**的顺序」。
            # 「由内向外 / 筋牌留靠里」本来就由 `blocks.cut_priority` 表达
            # （docstring：一组筋「留靠中间的、切外侧」；5t=0 < 8t=3）。七对只在
            # **弃张不比普通路线更靠里**时才接管。
            if (efficiency_key(seven_t) == efficiency_key(normal_t)
                    and blocks.cut_priority(seven_t) >= blocks.cut_priority(normal_t)):
                return seven_t
    return normal_t


# ---- v8 弃牌：显式主键链 + 进张容差带（2026-10-02；设计见 docs/DISCARD_CHAIN.md）----
# 取代 v3/v6 的「两级：rank_key 硬筛 → 组内比主键+容差」。那个结构的病根是
# `rank_key` 在 `_pick_discard_v3` 里走 `max(元组)` = **字典序一票否决**，
# 于是「保面子/保延伸/保搭子」能淘汰进张明显更好的候选（用户 b9/b8 两例）。
# v8 把它改成：**链顶唯一**（进张 / 听口），其余维度只在 ΔE 带内按序比较。

def _v8_keep_blocks(t, ids, after, melds, pub, v6_decomp=True):
    """2.3 保块数（高者优先）：不拆面子 → 不破刻子 → 不丢延伸张 → 保活对子。"""
    return (-int(_reduces_faces(t, after, v6_decomp)),      # 面子块数不减
            -int(_breaks_trip(t, after, v6_decomp)),        # 刻子不拆（§5）
            -int(_extends_trip(t, after)
                 and _ext_worthy(ids, melds, t, v6_decomp)),  # 延伸张（缺块/缺将才护）
            _live_pairs(after, pub))                        # 活对子（§3：碰可碰三家）


def _pick_discard_v8(ids, melds, pub, hold=None, ctx=None, shape=None, v8=None):
    """(v8) 弃牌主键链：第 1 层＝唯一有权淘汰的维度（进张/听口）+ ΔE 容差带；
    第 2 层＝带内按序（番数潜力 → 形状质量 → 保块数 → 孤张vs关联张 → 弃张优先级 → 结构分）。

    与 v3/v6 的分歧**只有**「怎么在同一个向听桶里选」。硬约束（向听最小、永不出财神、
    抓打圈、protected）与 v3 完全一致。``v8=None`` 时退化为纯 v3。

    与 v6 的两处刻意不同（见 docs/DISCARD_CHAIN.md §11–§13）：
    - **爆头不再排在听口之前**：v6 的听牌键第一位是 `(-爆头tier, 摸张)`，
      实测让 191/6166 手为爆头丢掉最多 17 张听张；v8 把它降进带内（§2.1）。
    - **不把「摸白」算成爆头进张**（`chain_baotou_skip_white`）：白不可见
      （永不出现在副露、真服 93.7% 局面河里无白），v6 等于把对手手里的白也算成自己的摸张。
    """
    if v8 is None:
        return _pick_discard_v3(ids, melds, pub, hold, ctx, shape)
    m = len(melds)
    held = set(hold or ())
    cands = [t for t in sorted(set(ids)) if t != BAI and t not in held]
    if not cands:                       # 只剩保护张/财神 → 解除保护兜底
        cands = [t for t in sorted(set(ids)) if t != BAI]
    if not cands:
        return ids[-1] if ids else None
    best = 1 << 30
    keep = []
    for t in cands:
        after = ids[:]
        after.remove(t)
        if len(after) != 13 - 3 * m:
            continue
        s = shanten(after, melds).best
        if s < best:
            best, keep = s, [(t, after)]
        elif s == best:
            keep.append((t, after))
    if not keep:
        return cands[0]

    tenpai = best == 0
    # ---- 第 1 层（链顶，唯一有权淘汰）：非听＝进张，听牌＝听口 ----
    top = {t: (_wait_quality(a, melds, pub) if tenpai else _eff_total(a, melds, pub))
           for t, a in keep}
    tmax = max(top.values())
    skip_white = v8.chain_baotou_skip_white
    v6_decomp = bool(getattr(v8, "shape_decomp", False))
    # ★ 2026-10-03（用户口径）：「**三向听以上**，在容忍 2 张进张差异的情况下，
    # 优先形状质量和搭子」。远态进张的意义本就模糊（离听牌还远、进张集合会变），
    # 形状/搭子的价值更高；近态（≤2 向听）仍以进张为准。
    # ★ 2026-10-06 试过放宽到**全部非听牌**，全量语料实测**否决**（分歧 943→1103、
    #   「对方更好」19→271）—— 详见类体 `chain_band_far_all` 那段注释。
    #   终态：**维持 2026-10-03 的旧谓词**；`chain_band_far_all=1` 可复现被否决那版。
    _far = (not tenpai
            and (best >= 3
                 or getattr(v8, "chain_band_far_all", False)
                 or (0 <= best <= getattr(v8, "chain_band_far_near", -1))))
    _band = getattr(v8, "chain_band_far", 2) if _far else v8.chain_band
    # ★ 2026-10-07 好形进张优先（用户口径，见类体 `chain_good_shape`）：
    #   非听牌把带放到「进张损失 ≤ chain_good_shape_band」，带内再由新维度按两面进张排序。
    _gs_on = bool(not tenpai and getattr(v8, "chain_good_shape", False)
                  and best <= getattr(v8, "chain_good_shape_max_shanten", 99))
    if _gs_on:
        _band = max(_band, getattr(v8, "chain_good_shape_band", 2))
    band = [(t, a) for t, a in keep if tmax - top[t] <= _band]
    # 只对**带内**候选算（带外没机会，算了白花）；`_good_shape_cached` 有 lru_cache 兜底。
    _gs = {t: _good_shape_total(a, melds, pub) for t, a in band} if _gs_on else {}

    # ★ 2026-10-03 听牌态**交换率**（用户口径，与副露侧同源）：
    # 「**有白**的时候，如果切 a 的**爆头进张增量**超过切 a 的**听口损失**，
    #   就按更容易爆头的方向去切 a。」
    # ⇒ 带内集合 = { 听口损失 ≤ ΔE } ∪ { 有白 且 爆头摸张增量 ≥ 听口损失 }。
    # 基准 = **听口最好的那一组**（爆头摸张取该组最大）。
    # 为什么需要它：`ΔE` 只表达「进张差不多时看形状」，而爆头是**番数**维度 ——
    # 真服 `a_0188fa30ef04` b3 第3局 `5w334b789t白`+吃123w碰888b：
    #   弃 4b → 听口 **24** / 爆头摸张 **2**
    #   弃 5w → 听口 **20** / 爆头摸张 **10**   ← 玄武这么打（= v6 也这么打）
    # ΔE=0 会让 4b 独占带内、爆头维根本没机会说话 ⇒ 丢 4 张听口换 +8 爆头摸张，
    # 玄武认为值。v6 的无条件「`-tier` 排最前」又太松（实测 191 手为爆头丢最多
    # 17 张听口）；**交换率**正好是两者的折中，且副露侧已用同一判据验证过。
    # 无白时 `n` 恒 0 ⇒ 越不了级 ⇒ 自动退化成 ΔE 带，符合「没有白就没有爆头」。
    _bt_t = {}
    _baotou_ratio = getattr(v8, "chain_baotou_ratio", 0.0)
    # 计算条件里带 `or _baotou_ratio > 0`：E3 相对门只看「爆头摸张」，与 chain_baotou 无关，
    # 关掉交换率块时也必须能拿到 `_bt_t`（否则 E3 静默失效）。
    if (tenpai and counts(ids)[BAI] > 0
            and (getattr(v8, "chain_baotou", False) or _baotou_ratio > 0)):
        from hzbot.strategy.ev import baotou_tier as _bt
        _bt_t = {t: _bt(a, melds, pub, skip_white=skip_white)[1] for t, a in keep}
    bn_ref = 0
    if _bt_t:                       # 非听牌/无白 ⇒ `_bt_t` 为空，此时 `bn_ref` 无意义
        bn_ref = max([_bt_t[t] for t, _ in keep if top[t] == tmax] or [0])
    if _bt_t and getattr(v8, "chain_baotou", False):
        # ★ 2026-10-04（用户口径）：交换率可调宽 —— `Δ爆头 ≥ Δ听口 − slack`。
        #   **默认 0 = 原式**（`Δ爆头 ≥ Δ听口`）。
        #   试过放宽，语料实测单调变差，故回退：
        #     slack=0 → 玄武一致率 **85.6%**（2253 手）／slack=1 → 82.6%／slack=2 → 79.9%。
        #   原因：加法 slack 在听口侧**没有上界** —— 收下"丢 4 赚 2"那类手的同时，也放进了
        #   "丢 15 赚 13"那批，而语料里**听口损失大的一批正是玄武从不换的**。
        #   另外「改成无白侧同款的容差（听口损失 ≤ 2）」也不可行：会拒掉 2026-10-03 的
        #   校准范例（`弃5w 听20/爆10` vs `弃4b 听24/爆2`，Δ听口=4 > 2），等于推翻当初口径。
        #   结论：真服 `a_1603b5c17475_r1_b3_t0` 第4局（Δ听口=4、Δ爆头=2）这类手，
        #   代价大于收益，**维持让它切 7t**。想再试可 `HZ_V8_BAOTOU_SLACK=N`。
        _slack = int(os.environ.get("HZ_V8_BAOTOU_SLACK", "0"))
        have = {t for t, _ in band}
        for t, a in keep:
            if t in have:
                continue
            if (_bt_t[t] - bn_ref) >= (tmax - top[t]) - _slack:
                band.append((t, a))
    band = band or [(t, a) for t, a in keep if top[t] == tmax]

    # ★ 2026-10-03 听牌态「**无白 · 愚形 → 保「摸白转爆头」的期权**」（用户口径）：
    # 「手里**没有白**、听口又是**愚形**（边/坎/单骑，没有两面）时，肯为『摸白转爆头』
    #   牺牲最多 `HZ_V8_KEEP_BAOTOU_TOL`(默认 2) 张听口 —— 保刻子 / 拆成单骑都行，
    #   因为下一旬自然还能换听。」
    # 反例（真服 a_8e6c8edc8854 b0 第1局，活墙 18，无白）：副露 北北北 + 9t9t9t，
    #   暗牌 `2b3b4b + 444t + 6w8w` 摸 4t。
    #     · 切 4t → 44t 雀头 + 6w8w 坎张，听 {7w,白} = 8 张，**摸白只能平胡**；
    #     · 切 6w/8w → 保 444t + 8w/6w 单骑，听 {8w,白} = 7 张，而**摸白后把单骑张切掉
    #       = 4 面子 + 白 = 爆头**（下一摸任意即胡，×2）。
    #   ΔE=0 只让 `8 > 7` 说话、直接把后者淘汰；`chain_baotou` 又因 `skip_white=1`
    #   （无白局面 `baotou_tier` 恒 2）看不到这条期权 ⇒ 需要**存在性**判据而不是张数判据。
    # 判据用 `ev.one_draw_to_any(a)`（存在一张牌 t 使 `a+t` 再切一张即进 win_any_draw）；
    # 无白局面里这条几乎只能是"摸白"路线（两面听口另有平胡价值，故仍以两面门排除）。
    _keep_baotou: set = set()
    if (tenpai and counts(ids)[BAI] == 0
            and getattr(v8, "keep_baotou_on_gyokei", True)):
        from hzbot.strategy.ev import one_draw_to_any as _odta

        tol = getattr(v8, "keep_baotou_tol", 2)
        best_group = [a for t, a in keep if top[t] == tmax]
        if best_group and not any(_has_ryanmen_wait(a, melds) for a in best_group):
            for t, a in keep:
                if tmax - top[t] > tol:
                    continue
                if _odta(a, melds, pub):
                    _keep_baotou.add(t)
            if _keep_baotou:
                have = {t for t, _ in band}
                band = band + [(t, a) for t, a in keep
                               if t in _keep_baotou and t not in have]

    # ★ 2026-10-06（用户口径）听牌态「**损听口比例 ≤ R ⇒ 直接最大爆头**」：
    #   「听牌损张不超过所有听牌的 25%……如果听牌损失低于这个比例，那么我直接追求爆头进张最大化。」
    #   与上面交换率块是**两条独立通道**，不互相取代：
    #     交换率 = 逐张比增量（`Δ爆头 ≥ Δ听口`）；E3 = 只问「这手损失得起吗」，损失得起就整组切到
    #     爆头摸张最大的那几张。
    #   **为什么相对阈值不会重演 slack 的退化**（slack 实测 85.6%→82.6%→79.9%）：slack 在听口侧
    #   **没有上界**，「丢4赚2」和「丢15赚13」一起收；这里 `(tmax − w_t) ≤ R × tmax` 把损失锁死，
    #   听口本身越多容得越多 —— 正是用户说的「本身如果听牌多，损了1/4还剩很多」。
    #   硬门 `_bt_t[t] > bn_ref`：爆头摸张必须**严格增加**，纯亏的让牌一律进不来。
    #   ⚠️ `bn_ref` 是「听口最好那一组」的最大爆头 ⇒ **听口最好的候选永远进不了 `_elig`**，
    #   E3 一旦触发就是真让听口（这正是本口径的本意，不是 bug）。
    #   无白局面 `_bt_t` 为空（`baotou_tier` 在 `skip_white=1` 下恒 0）⇒ 整块自动跳过。
    if tenpai and _baotou_ratio > 0 and _bt_t:
        _elig = {t for t, a in keep
                 if (tmax - top[t]) <= _baotou_ratio * tmax and _bt_t[t] > bn_ref}
        if _elig:
            _bt_max = max(_bt_t[t] for t in _elig)
            band = [(t, a) for t, a in keep if t in _elig and _bt_t[t] == _bt_max]

    # ★ 2026-10-06（用户口径）「**保对二择**」：切浮张保对子 优先于 拆对子换边/坎搭。
    #   病根：`_eff_total` 只数**自摸**进张，对子的「三家可碰 + 可摸成刻/杠」整块漏掉。
    #   真服反例 `a_9120ed3bffcb … 56w133b44889t白` + 吃123w（向听 1）：
    #     切 8t（拆 `88t`）= 进张 **21** ← ΔE=0 让它独占带内；切 9t（保 `88t`）= **20**
    #   ⇒ `9t` 在层 1 就被淘汰，第 2 层（`-cut_loss` 本来也偏向 8t）根本没机会说话。
    #   这里做成**口径变换**（不是新维度、不改 `chain_key` 维序）：
    #   识别见 `_pair_over_partial`；**只有当"拆对侧"真在带内**（=真在选的那一对）才管，
    #   把拆对侧剔出带内、把保对侧纳入 —— 保对侧**不必**自己满足 ΔE，代价上界 = `keep_pair_tol` 张。
    if getattr(v8, "chain_keep_pair", True) and (
            not tenpai or getattr(v8, "chain_keep_pair_tenpai", False)):
        _kp_tol = (getattr(v8, "keep_pair_tol", 1) if not tenpai
                   else getattr(v8, "keep_pair_tol_tenpai", 0))
        _kp_have = {t for t, _ in band}
        _kp_drop, _kp_add = set(), set()
        for p, y in _pair_over_partial(ids, pub):
            if p not in _kp_have or p in _kp_drop:
                continue
            if y not in top or tmax - top[y] > _kp_tol:
                continue
            _kp_drop.add(p)
            if y not in _kp_have:
                _kp_add.add(y)
        if _kp_drop:
            band = ([(t, a) for t, a in band if t not in _kp_drop]
                    + [(t, a) for t, a in keep if t in _kp_add])
    band = band or [(t, a) for t, a in keep if top[t] == tmax]

    # ---- 第 2 层：带内按序比较，每维唯一槽位、无否决权 ----

    def chain_key(t, a):
        k: list = []
        # 2.-1「能转爆头」的存在性优先（见上面那条口径）。⚠️ `chain_key` 是**越大越好**，
        # 所以命中集合给 1、其余给 0（写反了就等于没生效 —— 第一版就是这么栽的）。
        if _keep_baotou:
            k.append(1 if t in _keep_baotou else 0)
            # ★ 2026-10-04（用户口径）：「听牌态选听口，**尤其是单骑**，听口应优先于形状」。
            # 限定在**期权集合内部**：同为「能转爆头」时，听口多的那张先留。
            # 为什么必须限定在这一维：`_keep_baotou` 只由**无白·愚形**期权填充
            # （`counts(ids)[BAI] == 0` 那条门），与**有白**的爆头交换率分支互斥 ——
            # 所以这条只碰无白愚形场景，不会架空有白那条「丢听口换爆头摸张」的口径
            # （那条是 2026-10-03 定的，还拿副露侧同判据验证过）。
            # 若把听口放到 `-cut_loss` **之外**（对全体候选生效），有白交换率分支放进带内的
            # 候选会被听口一票否决 ⇒ 那个特性直接死掉。故此处只补组内序。
            # 真服反例 `a_0188fa30ef04_r1_b6_t0` 第 1 局：切 1w（听 2w，墙上 3 张）
            # 曾压过切 2w（听 1w，墙上 4 张）—— 因为旧序让 `cut_loss`/`cut_priority`
            # （"边张先切"）先说话，4 张与 3 张这个差别从头到尾没被比较过。
            k.append(top[t] if tenpai else 0)
        # ★ 2026-10-07（用户口径）「**带内更重视形状，多保留好形进张**」：两面进张张数，
        #   降序（越多越好）。位置在 `_keep_baotou` 的存在性之后、`-cut_loss` 之前 ——
        #   即「能转爆头」这条硬口径仍然压在最上面，形状只压 `cut_loss`/`keep_blocks`/
        #   `shape`/`connect` 那一组（它们都是按 `band=0` 标定的，见 `chain_good_shape`）。
        _gs_late = _gs_on and getattr(v8, "chain_good_shape_pos", "top") == "after_cut"
        if _gs_on and not _gs_late:
            k.append(_gs.get(t, 0))
        # ★ 2026-10-04（用户口径）「听牌态追爆头」：**番数潜力提到 `cut_loss` 之前**。
        # 病根：带被「爆头交换率」放宽之后，放进来的候选本该靠番数潜力说话，可旧序里
        # `-cut_loss`（第 3 位）排在番数潜力（第 4 位）**前面** ⇒ 交换率放行了、形状又把
        # 它否掉，第 4 维根本轮不到 —— 等于门槛白开。
        # 真服实证（玄武-2346，4177 个听牌决策点）：`cut_loss` 置零后一致率
        # 91.6% → 92.9%（+1.3pp）；其中「玄武打爆头、v8 没打」的 37 手里有 **28 手
        # 其实已过交换率门槛**，全被这一维否决。
        # ⚠️ 只对**听牌态**生效：非听牌仍保持「被切那张自身代价」在番数之前 ——
        # 2026-10-03 那条口径（`2w2w3w6w6w3b7b9b5t5t8t中中发` 进张全平该切字牌【发】，
        # 别被「剩余手的改良数」判去切 9b）依赖的就是这个次序，动它会改掉普通切牌偏好。
        _btv = None
        if v8.chain_baotou:                                  # 2.1 番数潜力
            from hzbot.strategy.ev import baotou_tier as _bt
            _btv = _bt(a, melds, pub, skip_white=skip_white)
            if tenpai:
                k += [-_btv[0], _btv[1]]                     # tier 越小越好、摸张越多越好
        # 2.0 **被切那张自身**的代价（低者先切）—— 浮张/孤张最便宜、字牌孤张恒 0、
        #     面子最贵（`FACE_LOSS`）。⚠️ 这与 `_shape_terms` **语义不同**：后者量的是
        #     「切完之后**剩余手**好不好」，选切张时它不是主序（2026-10-03 用户指出：
        #     `2w2w3w6w6w3b7b9b5t5t8t中中发` 进张全平，本该切孤张字牌【发】，
        #     却被「剩余手的改良数」判去切 9b）。
        k.append(-round(_cut_loss_v6(t, a, melds, pub,
                                     getattr(v8, "trip_loss", None), v6_decomp), 3))
        if _gs_late:                                         # 形状键的弱位置：只破 cut_loss 的平局
            k.append(_gs.get(t, 0))
        if _btv is not None and not tenpai:                  # 非听牌：番数仍在 cut_loss 之后
            k += [-_btv[0], _btv[1]]
        # 2.2 弃张优先级：字牌 > 边 > 中（同是浮张时**字牌先切**；与 2.0 配合
        #     `SHAPE_KEY` 的原始口径「字牌靠张恒 0，先切靠张少的」）
        k.append(blocks.cut_priority(t))
        if v8.chain_keep_blocks:                             # 2.3 保块数
            k.append(_v8_keep_blocks(t, ids, a, melds, pub, v6_decomp))
        if v8.chain_shape_terms:                             # 2.4 形状质量（**剩余手**）
            k += list(_shape_terms(a, melds, pub))
        if v8.chain_connect:                                 # 2.5 关联分
            k.append(_connection_score(a))
        k.append(_struct_score(a, pub))                      # 2.6 末位兜底
        return tuple(k)

    return max(band, key=lambda kv: chain_key(kv[0], kv[1]))[0]


def _meld_cache_key(melds):
    """把 meld dict 规范化成可哈希键；ukeire 只读 kind/tiles。"""
    return tuple((m.get("kind", ""), tuple(m.get("tiles") or ()))
                 for m in melds or ())


@lru_cache(maxsize=4096)
def _eff_total_cached(ids_key, meld_key, pub_key):
    melds = [{"kind": k, "tiles": list(tiles)} for k, tiles in meld_key]
    return sum(v["weight"] for v in ukeire(list(ids_key), melds,
                                            visible=list(pub_key)).values()
               if v["kind"] in ("win", "advance"))


def _eff_total(ids13, melds, pub) -> float:
    """精确“存量加权有效张”（win+advance 权重和）＝ 严格最大进张口径。

    与 white0dew getEffectiveTileInfo 的 copyCount 语义一致；v3 弃牌在同向听候选间
    取该值最大者（对拍验证：120 手 0 次劣于 v2）。
    """
    visible = tuple(pub) if pub else tuple([0] * 34)
    return _eff_total_cached(tuple(ids13), _meld_cache_key(melds), visible)


@lru_cache(maxsize=4096)
def _good_shape_cached(ids_key, meld_key, pub_key):
    melds = [{"kind": k, "tiles": list(tiles)} for k, tiles in meld_key]
    ids = list(ids_key)
    n = 0
    for t, info in ukeire(ids, melds, visible=list(pub_key)).items():
        if info["kind"] not in ("win", "advance"):
            continue
        # 摸进 `t` 之后，看 `t` 落进哪个块 —— 落在**两面**里才算好形进张
        for b in blocks.decompose(ids + [t]):
            if b.kind == blocks.RYANMEN and t in b.tiles:
                n += info["weight"]
                break
    return n


def _good_shape_total(ids13, melds, pub) -> int:
    """「**两面进张张数**」＝ 进张里落到两面搭子的那部分（张数，非种类数）。

    ★ 2026-10-07（用户口径）：「**进张损失不超过 2 枚的情况下，更重视形状，
    多保留好形进张**」—— 真服 H4（`127889w7b222677t白`）要靠这条落地。

    ⚠️ **为什么是「两面」而不是笼统的「好形」**（实测 H4 四个候选，穷举进张 + 逐张归类）：

    | 弃 | 进张 | 好形**种类**(面子/两面块数) | 好形**张数**(面子+两面) | **两面张数** |
    |---|---|---|---|---|
    | 8w ← 玄武 | 29 | 7 | 23 | **19** |
    | 7b | 29 | **8** | 23 | 15 |
    | 6t ← 旧 | **31** | 7 | 22 | **12** |

    种类口径 → argmax 是 `7b` ✗；面子+两面张数 → `8w` 与 `7b` 并列 23 ✗；
    **只有「只看两面」时分得开**（19 / 15 / 12），且把 `RANK[FACE]` 调到 13 结论不变
    （19 / 11 / 8）。原因：`6t` 那张的「好形」有一半是把**本来就快成的形状凑成面子**
    （`7w`/`8w`/`7t`），而 `8w` 的 19 张**全是两面**（占它进张的 66%，`6t` 只占 39%）。
    """
    visible = tuple(pub) if pub else tuple([0] * 34)
    return _good_shape_cached(tuple(ids13), _meld_cache_key(melds), visible)


def _struct_score_v2(ids) -> int:
    """(v2/smart 基线) 只算自持邻牌、无存量的旧结构分（保持 smart 提交版行为）。"""
    c = counts(ids)
    sc = 0
    for i, n in enumerate(c):
        if n == 0 or i == BAI:
            continue
        if is_honor(i):
            sc += 60 * n * n if n >= 2 else 3
            continue
        if n >= 2:
            sc += 24 * n * n
            continue
        s = suit_of(i)
        pot = 0
        for d in (-2, -1, 1, 2):
            j = i + d
            if 0 <= j < 34 and suit_of(j) == s:
                pot += c[j]
        base = 6 if i % 9 in (0, 8) else 14
        sc += base + 8 * pot
    return sc


def _pick_discard_v2(ids, melds, pub, hold=None, ctx=None, shape=None):
    """(v2/smart 基线) 旧版弃牌：向听最低 → 门控进张（候选≤6 且无财神）→ 结构分。

    保持与“提交版 smart”相同的门控行为，作为 A/B 基线。``shape`` 收下但忽略
    （v2 是旧口径基线，不参与形状层；仅为让 decide 的派发签名统一）。
    """
    m = len(melds)
    held = set(hold or ())
    cands = [t for t in sorted(set(ids)) if t != BAI and t not in held]
    if not cands:
        cands = [t for t in sorted(set(ids)) if t != BAI]
    if not cands:
        return ids[-1] if ids else None
    best = 1 << 30
    keep = []
    for t in cands:
        after = ids[:]
        after.remove(t)
        if len(after) != 13 - 3 * m:
            continue
        s = shanten(after, melds).best
        if s < best:
            best, keep = s, [(t, after)]
        elif s == best:
            keep.append((t, after))
    if not keep:
        return cands[0]
    if best == 0:
        for t, after in keep:
            if win_any_draw(after, melds):
                return t
    if best == 0:
        return max(keep, key=lambda kv: _wait_quality(kv[1], melds, pub))[0]
    clean = [kv for kv in keep if BAI not in kv[1]]
    if len(keep) <= 6 and len(clean) == len(keep):
        return max(clean, key=lambda kv: (_advance_sum(kv[1], melds, pub),
                                          _struct_score_v2(kv[1])))[0]
    return max(keep, key=lambda kv: _struct_score_v2(kv[1]))[0]

# 兼容旧名：外部/旧测试 import smart._pick_discard 时指向旧(v2)行为基线
_pick_discard = _pick_discard_v2

# 兼容别名：smart2（v2 弃牌基线）= SmartPolicy；旧名/类名继续可用
Smart2Policy = SmartPolicy
