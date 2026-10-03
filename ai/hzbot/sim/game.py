"""单局杭州麻将引擎 + 旧策略驱动（P0）。

职责：
- 权威合法动作与回合推进（自摸制、白板=财神不吃碰杠、抓打圈、牌底禁杠、流局连庄）。
- 以与真服一致的方式驱动任一 `Policy`：摸牌后引擎先判胡/杠（纪律镜像
  net/game_loop._plan_action），再在出牌态调用 `policy.decide(view)` 挑弃张；
  他人出牌窗口按**旧口径**处理（镜像 net/game_loop._try_claim：明杠/碰 + 绝张与护七对门槛；
  P0 版本无吃 chi）。
- 判胡用**结构性口径**：杠计为 1 组面子，补摸后 concealed 恰为 14-3M，能 partition 即胡。
  注意与 net 侧 hu.win_from_state 默认 gang_extra_credit=True 的差异（它会让"杠上花"判不出来）——
  离线引擎取正确口径，差异记入 docs/SIMULATOR.md，待 P2 统一。
- 公开计数（绝张）增量维护 self.pub，镜像 game_loop._reveal_meld 的 +2/+3/+4/+1 口径。

约定：本模块只 import engine 与 strategy.seven（纯函数），不 import net/。
Policy 仅做鸭子类型访问（claims/gangs/hu_on_win/decide）。
"""
from __future__ import annotations

import logging
import random
from dataclasses import dataclass

from hzbot.engine.eval_hand import win_any_draw
from hzbot.engine.hu import is_chiitoi_ids
from hzbot.engine.tiles import BAI, counts, ids2codes, parse
from hzbot.sim.board_view import BoardView
from hzbot.sim.wall import TAIL_TILES, Wall
from hzbot.engine import scoring as _sc
from hzbot.strategy.base import HuCtx
from hzbot.strategy.claim import (
    chi_consumes,   # noqa: F401  从本模块 re-export（tests/test_sim 直接导入）
    legacy_claim,
    legacy_gang,
)
from hzbot.strategy.claim import ClaimCtx, GangCtx  # noqa: F401（类型标注/构造 ctx）


log = logging.getLogger("hzbot.sim.game")

BAI_CODE = "白"
_ALL_CODE = ids2codes(range(34))

# 连庄（庄位轮转）口径 —— 跨局规则，由 run_match 驱动，_Game 只在结算时算 next_dealer。
# 「连庄」本身**不额外翻倍**（用户 2026-09-12 口径）：连庄只决定下一局谁坐庄，
# 赔付沿用 scoring.py 的固定 ×8/×1。若要加"连庄 N 次 ×N"，改 next_dealer_seat 之外
# 还需在 score_round 层乘系数（当前未做，留作可配扩展位）。
DEALER_RULES = ("winner", "classic")


def next_dealer_seat(rule: str, winner, dealer: int) -> int:
    """连庄规则 → 下一局庄位（``winner=None`` 表示流局）。

    - ``"winner"``（**默认**，用户口径）：**胡家上庄**——庄家胡即庄家连庄，闲家胡则赢家
      坐庄；流局庄家连庄。等价于"谁胡谁坐庄"。
    - ``"classic"``：庄家胡→连庄；闲家胡→庄家**下家**上庄；流局庄家连庄。

    两口径只在"闲家胡牌后谁坐庄"上分歧（赢家 vs 家庄下家），流局/庄家胡完全一致。
    """
    if rule not in DEALER_RULES:
        raise ValueError(f"未知连庄规则 {rule!r}（可选 {DEALER_RULES}）")
    if winner is None:                      # 流局：两口径都是庄家连庄
        return dealer
    if rule == "winner":
        return winner
    return dealer if winner == dealer else (dealer + 1) % 4


class RoundResult:
    """单局结果。"""

    __slots__ = ("winner", "dealer", "next_dealer", "reason", "delta",
                 "winner_detail", "wall_left", "moves")

    def __init__(self, winner, dealer, next_dealer, reason, delta,
                 winner_detail=None, wall_left=0, moves=0):
        self.winner = winner          # None = 流局
        self.dealer = dealer
        self.next_dealer = next_dealer
        self.reason = reason          # "tsumo" | "draw"
        self.delta = delta            # 4 家净得点（近似公式，P2 用 fan-calc 校准）
        self.winner_detail = winner_detail or {}
        self.wall_left = wall_left
        self.moves = moves


@dataclass(frozen=True)
class SeatSnap:
    """单个座的中途态（快照用）。"""
    conc: tuple                     # 牌码 str
    melds: tuple                    # dict {kind,tiles}
    discards: tuple                 # 牌码 str
    pending_baotou: bool
    gang_draw: bool = False         # 刚摸的那张是否杠后补摸（杠上花胡用）
    drift: int = 0                  # 已"飘"次数（判胡点切白，×2^drift）
    chain: int = 0                  # **未断动作链**（飘/杠 各 +1，非飘非杠弃牌清零）


@dataclass(frozen=True)
class GameSnapshot:
    """整局中途态（快照用；墙序原样保存 → 同快照续跑逐字节一致）。"""
    dealer: int
    round_no: int
    tail: int
    moves: int
    wall_tiles: tuple               # 剩余墙序 ids（list 末端先摸）
    catch_discarder: int
    last_discard: str | None
    last_discarder: int
    pub: tuple                      # 34 int
    seats: tuple                    # 4 × SeatSnap


class _Seat:
    __slots__ = ("policy", "conc", "melds", "discards", "pending_baotou",
                 "gang_draw", "drift", "chain")

    def __init__(self, policy, hand_codes):
        self.policy = policy
        self.conc: list[str] = list(hand_codes)
        self.melds: list[dict] = []   # {kind: chi|peng|gang_an|gang_bu|gang_ming, tiles:[codes]}
        self.discards: list[str] = [] # 出牌历史（P5 回放 / 绝张 / 视图用）
        self.pending_baotou = False   # 摸牌前为"摸任意即胡"爆头听则置位（含副露，杠后重算）
        self.gang_draw = False        # 本次刚摸的牌是否为杠后补摸（胡即杠上花）
        self.drift = 0                # "飘"次数：判胡点(摸后可胡)选择切白而非胡 → +1
        # **未断动作链**（= 平台 `god.chain_count`）：飘与杠各 +1，打出任何非飘非杠的牌清零。
        # 与 `drift` 的区别：`drift` 只数飘（4 白口径/展示用），`chain` 是**平台计番那条链**
        # （"打出非飘非杠的牌 → 链断重新计数"，门户 §1.3）——落在 fan = 2^chain。
        self.chain = 0

    @property
    def four_white(self) -> int:
        return self.conc.count(BAI_CODE)

    def gang_count(self) -> int:
        return sum(1 for m in self.melds if (m.get("kind") or "").startswith("gang"))

    def meld_code(self, i: int):
        return (self.melds[i].get("tiles") or [None])[0]


def _can_win(conc_codes: list[str], melds: list[dict]) -> bool:
    """结构性判胡：concealed（含刚摸/杠后补摸）成 4-|melds| 面子+1 将；门清额外允许七对。"""
    from hzbot.engine.hu import is_chiitoi_ids as _ci, partition_ids

    m = len(melds)
    if m > 4:
        return False
    if m == 0:
        if len(conc_codes) != 14:
            return False
        ids = parse(conc_codes)
        return partition_ids(ids, 4, True) or _ci(ids)
    if len(conc_codes) != 14 - 3 * m:
        return False
    return partition_ids(parse(conc_codes), 4 - m, True)


class _Game:
    def __init__(self, rng, policies, dealer: int, round_no: int, tail: int,
                 dealer_rule: str = "winner"):
        self.rng = rng
        self.wall = Wall(rng)
        self.tail = tail
        self.dealer = dealer
        self.round_no = round_no
        self.dealer_rule = dealer_rule
        self.catch_discarder = -1
        self.last_discard: str | None = None
        self.last_discarder = -1
        self.pub = [0] * 34           # 已亮出计数（各家打出+副露，镜像 game_loop._pub）
        self.moves = 0
        self.seats = [
            _Seat(pol, ids2codes(sorted([self.wall.draw() for _ in range(13)])))
            for pol in policies
        ]
        # 逐事件记录（P4 弃牌顾问 / 自视角回放用）：只增不改，不影响规则路径。
        self.initial13 = [list(s.conc) for s in self.seats]   # 各家起手 13 牌码
        self.trace: list = []                                  # record 序列（见 hzbot.mortal.encode）
        self._last_draw: dict = {}                             # 各座最近一次摸的牌码（摸切判定）

    # ---- 纪律 ----
    @property
    def catch_active(self) -> bool:
        return self.catch_discarder >= 0

    def _claim_ctx(self, seat_idx: int) -> ClaimCtx:
        """构造他人出牌窗口的决策上下文（口径与 net/game_loop 一致）。"""
        seat = self.seats[seat_idx]
        return ClaimCtx(
            conc=tuple(seat.conc),
            melds=tuple(dict(m) for m in seat.melds),
            tile=parse([self.last_discard])[0],
            visible=tuple(self.pub),
            wall_remaining=self.wall.remaining(),
            tail=self.tail,
            catch_play=self.catch_active,
            up_player=((self.last_discarder + 1) % 4 == seat_idx),
            chi_count=sum(1 for m in seat.melds if m.get("kind") == "chi"),
            is_dealer=(seat_idx == self.dealer),
        )

    def _gang_candidates(self, seat_idx: int) -> list[tuple[str, str]]:
        """合法杠候选（旧优先级：暗杠 id 升序 → 补杠首个命中），不含禁项。"""
        seat = self.seats[seat_idx]
        c = counts(parse(seat.conc))
        out: list[tuple[str, str]] = []
        for i, n in enumerate(c):
            if i != BAI and n >= 4:
                out.append(("gang_an", ids2codes([i])[0]))
        if not self.catch_active:
            for md in seat.melds:
                if md.get("kind") == "peng":
                    x = (md.get("tiles") or [None])[0]
                    if x and x != BAI_CODE and seat.conc.count(x) >= 1:
                        out.append(("gang_bu", x))
        return out

    def _gang_ctx(self, seat_idx: int, cands) -> GangCtx:
        seat = self.seats[seat_idx]
        return GangCtx(
            conc=tuple(seat.conc),
            melds=tuple(dict(m) for m in seat.melds),
            visible=tuple(self.pub),
            wall_remaining=self.wall.remaining(),
            tail=self.tail,
            catch_play=self.catch_active,
            candidates=tuple(cands),
        )

    def _claim_decision(self, seat_idx: int) -> dict | None:
        """询问该座是否要吃/碰/明杠；无 decide_claim 的鸭子策略走旧口径兜底。"""
        pol = self.seats[seat_idx].policy
        fn = getattr(pol, "decide_claim", None)
        if fn is None:
            return legacy_claim(self._claim_ctx(seat_idx))
        return fn(self._claim_ctx(seat_idx))

    def _gang_decision(self, seat_idx: int, cands) -> dict | None:
        """询问该座是否暗/补杠；无 decide_gang 的鸭子策略走旧口径兜底（=候选首项）。"""
        pol = self.seats[seat_idx].policy
        fn = getattr(pol, "decide_gang", None)
        if fn is None:
            return legacy_gang(self._gang_ctx(seat_idx, cands))
        return fn(self._gang_ctx(seat_idx, cands))

    def _visible_view(self) -> list[int]:
        return list(self.pub)

    def _view(self, seat_idx: int, drawn_tile) -> BoardView:
        seat = self.seats[seat_idx]
        return BoardView(
            seat=seat_idx, phase="draw", turn=seat_idx, dealer=self.dealer,
            round_no=self.round_no, my_hand=list(seat.conc), drawn_tile=drawn_tile,
            my_melds=list(seat.melds), catch_play=self.catch_active,
            wall_remaining=self.wall.remaining(), last_discard=self.last_discard,
            discards=[list(s.discards) for s in self.seats],
            melds_by_seat={i: list(s.melds) for i, s in enumerate(self.seats)},
            visible=self.pub, scores=None,
        )

    # ---- 动作执行 ----
    def _draw_code(self) -> str:
        """从墙摸一张并转成牌码。"""
        return ids2codes([self.wall.draw()])[0]

    def _draw(self, seat_idx: int) -> str:
        """摸一张并记录 trace：返回牌码。"""
        code = self._draw_code()
        self._last_draw[seat_idx] = code
        self.trace.append(("draw", seat_idx, parse([code])[0]))
        return code

    def _discard(self, seat_idx: int, tile_code: str):
        """把 tile_code 从 seat 手牌移除、入河、更新公开计数与抓打圈。"""
        seat = self.seats[seat_idx]
        if tile_code not in seat.conc:
            tile_code = seat.conc[-1]
        tsumogiri = (self._last_draw.get(seat_idx) == tile_code)
        self.trace.append(("discard", seat_idx, parse([tile_code])[0], tsumogiri))
        seat.conc.remove(tile_code)
        seat.discards.append(tile_code)
        self.pub[parse([tile_code])[0]] += 1
        self.last_discard = tile_code
        self.last_discarder = seat_idx
        if tile_code == BAI_CODE:
            self.catch_discarder = seat_idx
        elif self.catch_discarder == seat_idx:
            self.catch_discarder = -1
        # 爆头圈出白 = 财飘（用户口径，任意回合统一）：切这张白后手仍“摸任意即胡”才记一飘
        # （判胡点弃胡切白、副露后切白、普通打白 都走这里；非任意即胡的打白不记，白搭）。
        if tile_code == BAI_CODE and win_any_draw(seat.conc, seat.melds):
            seat.drift += 1
            seat.chain += 1               # 飘 = 动作链 +1
        else:
            # 平台规则（门户 §1.3）：「打出非飘非杠的牌（含非爆头态打白板）→ 链断重新计数」。
            # 不在这里清零的话，sim 会系统性高估番（对拍/ A/B 都会被带偏）。
            seat.chain = 0

    def _do_gang(self, seat_idx: int, code: str, kind: str, n: int):
        """从手牌移除 n 张同牌并上杠；补杠需把原 peng 升格为 gang。"""
        seat = self.seats[seat_idx]
        if kind == "gang_an":
            self.trace.append(("gang_an", seat_idx, parse([code])[0]))
        elif kind == "gang_bu":
            self.trace.append(("gang_bu", seat_idx, parse([code])[0]))
        else:                                     # gang_ming：claim 窗口，target=刚才的出牌者
            self.trace.append(("gang_ming", seat_idx, self.last_discarder, parse([code])[0]))
        # 手/副露变更走共享实现（engine.state）：补杠把原 peng 升格为杠
        from hzbot.engine import state as _state  # noqa: PLC0415
        _state.apply_gang(seat.conc, seat.melds, code, kind[5:])
        seat.chain += 1                   # 杠 = 动作链 +1（杠开 ×2 由这个动作提供）

    def _gang_replenish_win(self, seat_idx: int):
        """杠后补摸 → 判胡（**与普通摸牌同构**，门户 2026-09-13）。

        返回 ``"win"``（本座胡）| ``"discarded"``（弃胡且已打牌）| ``None``（不胡，继续）。
        旧实现补到能胡的牌就**直接结算**，客户端从未拿到弃胡决策窗口（与 net 侧
        `_plan_action` 的「杠爆先杠 → 判胡」序不同构）——这里补上。
        """
        seat = self.seats[seat_idx]
        # 补摸前的 13-3M 暗牌态重算爆头（不再一律清 False）：杠上花 × 爆头可叠加。
        seat.pending_baotou = (BAI_CODE in seat.conc
                               and win_any_draw(seat.conc, seat.melds))
        seat.conc.append(self._draw(seat_idx))
        if not (getattr(seat.policy, "hu_on_win", True)
                and _can_win(seat.conc, seat.melds)):
            return None
        d = self._ask_hu(seat_idx)
        if d == "win":
            return "win"
        if d == "discarded":
            return "discarded"
        return None
        add = {"gang_an": 4, "gang_ming": 3, "gang_bu": 1}[kind]
        self.pub[parse([code])[0]] += add
        self._last_draw[seat_idx] = None          # 杠后非“刚摸即打”语义，摸切由补摸重设

    def _apply_peng(self, seat_idx: int):
        """他人打出 last_discard、本座碰：取 2 张入副露。"""
        seat = self.seats[seat_idx]
        code = self.last_discard
        self.trace.append(("peng", seat_idx, self.last_discarder, parse([code])[0]))
        from hzbot.engine import state as _state  # noqa: PLC0415
        _state.apply_peng(seat.conc, seat.melds, code)
        self.pub[parse([code])[0]] += 2   # 河牌已 +1，这里补 2
        self._last_draw[seat_idx] = None  # 碰后出牌非“摸切”

    def _apply_chi(self, seat_idx: int, consumes: list[str]):
        """他人打出 last_discard、本座吃 consumes（付张 2 张）：入副露 + 亮付张。"""
        seat = self.seats[seat_idx]
        code = self.last_discard
        self.trace.append(("chi", seat_idx, self.last_discarder, parse([code])[0],
                           tuple(parse(consumes))))
        from hzbot.engine import state as _state  # noqa: PLC0415
        _state.apply_chi(seat.conc, seat.melds, code, consumes)
        for c in consumes:                      # 河牌已 +1，付张各补 1
            self.pub[parse([c])[0]] += 1
        self._last_draw[seat_idx] = None        # 吃后出牌非“摸切”

    def _choose_discard(self, seat_idx: int) -> str:
        """出牌态：policy.decide 挑弃张（镜像 game_loop._plan_action 出牌段）。"""
        seat = self.seats[seat_idx]
        view = self._view(seat_idx, None)
        if getattr(seat.policy, "needs_trace", False):
            view.mjai_trace = self.trace               # 到当前决策点的记录流
            view.mjai_initial = self.initial13[seat_idx]   # 本座起手 13（编码用）
        act = seat.policy.decide(view)
        if act and act.get("action") == "discard" and act.get("tile") in seat.conc:
            return act["tile"]
        return seat.conc[-1]

    def _resolve_claims(self) -> tuple[int, dict] | None:
        """收集本轮所有想 claim 的座并裁决（P3b）。

        从 last_discarder 下家起依次询问 decide_claim；碰/杠(强) 优先于 吃(chi)，
        强档内取座序最前者；无吃 或 全部过 → None。只上家可吃、chi≤2 由 ctx/策略把守。
        返回 (claimer, act) 或 None。
        """
        code = self.last_discard
        if code == BAI_CODE or self.catch_active:
            return None
        d = self.last_discarder
        strong: list[tuple[int, dict]] = []
        chi: list[tuple[int, dict]] = []
        for k in (1, 2, 3):
            s = (d + k) % 4
            if len(self.seats[s].melds) >= 4:
                continue
            if any(not isinstance(c, str) for c in self.seats[s].conc):
                continue               # 含非法牌的桩手（定向测试注入）不可 claim
            act = self._claim_decision(s)
            if not act:
                continue
            if act.get("action") == "chi":
                chi.append((s, act))
            else:
                strong.append((s, act))
        if strong:
            return strong[0]
        if chi:
            return chi[0]
        return None

    def _scan_claim(self) -> int | None:
        """兼容测试的薄壳：返回强档（碰/明杠）首座的座号，无则 None。"""
        r = self._resolve_claims()
        if r is None or r[1].get("action") == "chi":
            return None
        return r[0]

    # ---- 回合推进（方法化，供整局 play_full 与中途续跑 play_after 复用）----

    def _hu_ctx(self, seat_idx: int) -> HuCtx:
        """构造判胡点上下文（14-3M 暗牌含刚摸那张）。"""
        seat = self.seats[seat_idx]
        return HuCtx(
            conc14=tuple(parse(seat.conc)), melds=tuple(dict(m) for m in seat.melds),
            pending_baotou=seat.pending_baotou, visible=tuple(self.pub),
            wall_remaining=self.wall.remaining(), tail=self.tail,
            catch_play=(self.catch_discarder >= 0 and self.catch_discarder != seat_idx),
            drawn_white=(bool(seat.conc) and seat.conc[-1] == BAI_CODE),
            is_dealer=(seat_idx == self.dealer),
            # v5 §4：其余三家的副露副数（补杠不另计一副，见 net 侧同款计数）
            opp_melds=tuple(len(s.melds) for i, s in enumerate(self.seats)
                            if i != seat_idx),
            # 本座累计飘数（smart7 移植臂要喂给他的 `piao`；旧策略不读该字段）
            drift=seat.drift,
            # 未断动作链（平台 `god.chain_count` 同源）：判胡点的「链保护」用
            chain=seat.chain,
            # 刚摸那张的 id（`conc` 末位即刚摸；显式带上，供 pb「摸切」分支）
            drawn=parse([seat.conc[-1]])[0] if seat.conc else None)

    def _ask_hu(self, seat_idx: int) -> str:
        """摸后可胡：问策略要"hu"还是弃胡追番(pass)。返回 "win"|"action"|"discarded"。

        - decide_hu → "hu" / 缺省 → "win"（提交胡）。
        - {"action":"pass","discard":白} = 弃胡切白 → 记一次"飘"(drift+1)、打白进抓打圈，
          返回 "discarded"（走弃牌窗口，本局继续）。
        - {"action":"pass"}（无弃张）= 弃胡不改张 → "action"（进杠链/正常弃牌，等杠等）。
        指南口径：摸牌后不强制自动胡，客户端自行判胡，可弃胡打牌（飘/杠链前提）。
        """
        seat = self.seats[seat_idx]
        fn = getattr(seat.policy, "decide_hu", None)
        if fn is None:
            return "win"
        try:
            r = fn(self._hu_ctx(seat_idx))
        except Exception:  # noqa: BLE001 策略异常兜底：按胡处理，不拖垮整局
            return "win"
        if r == "hu":
            return "win"
        if isinstance(r, dict) and r.get("action") == "pass":
            code = r.get("discard")
            if isinstance(code, int):
                code = ids2codes([code])[0]
            if isinstance(code, str) and code in seat.conc:
                self._discard(seat_idx, code)   # 飘记账统一在 _discard（爆头圈切白=飘）
                return "discarded"
            return "action"
        return "win"

    def _draw_and_check(self, seat_idx: int):
        """摸牌 → 爆头预筛 → 判胡（可弃胡飘/杠链）。返回 "draw_end" | ("win", seat) |
        "action" | "claim"(已切白弃胡，进弃牌窗口)。"""
        seat = self.seats[seat_idx]
        if self.wall.remaining() <= self.tail:
            return "draw_end"
        pre = list(seat.conc)
        seat.gang_draw = False        # 普通自摸非杠后补摸
        # 爆头判定极贵（34 次判听）；无财神必不可能"任意摸即胡"，先按财神预筛。
        # win_any_draw 判"摸任意 34 种都胡"（含副露：爆头不要求门清，用户口径；杠后补摸同理）。
        seat.pending_baotou = (BAI_CODE in pre and win_any_draw(pre, seat.melds))
        seat.conc.append(self._draw(seat_idx))
        # 杠爆先杠：有 补杠/暗杠 且抽掉后仍任意即胡(补摸必胡=杠上花+爆头) → 先杠（胜于直接胡/追爆头）
        if getattr(seat.policy, "gangs", False):
            from hzbot.strategy.ev import find_gang_baotou  # noqa: PLC0415

            restricted = self.catch_active and self.catch_discarder != seat_idx
            g = find_gang_baotou(seat.conc, seat.melds, allow_bu=not restricted)
            if g and (g[0] == "gang_an" or not restricted):
                kind, code = g
                self._do_gang(seat_idx, code, kind, 4 if kind == "gang_an" else 1)
                seat.gang_draw = True
                w = self._gang_replenish_win(seat_idx)
                if w == "win":
                    return ("win", seat_idx)
                if w == "discarded":
                    return "claim"
                return "action"
        if getattr(seat.policy, "hu_on_win", True) and _can_win(seat.conc, seat.melds):
            d = self._ask_hu(seat_idx)
            if d == "win":
                return ("win", seat_idx)
            if d == "discarded":
                return "claim"
            # d == "action"：弃胡未切张 → 正常杠链/弃牌
        return "action"

    def _finish_turn(self, seat_idx: int):
        """摸后未胡：杠链 → 弃牌。返回 None 或 ("win", seat)。"""
        seat = self.seats[seat_idx]
        while getattr(seat.policy, "gangs", False) and self.wall.remaining() > self.tail:
            cands = self._gang_candidates(seat_idx)
            if not cands:
                break
            act = self._gang_decision(seat_idx, cands)
            if not act:
                break
            kind = act.get("kind")
            code = act.get("tile")
            if (kind, code) not in cands:
                break                       # 策略返回非法 → 兜底不杠
            self._do_gang(seat_idx, code, kind, 4 if kind == "gang_an" else 1)
            # 杠后补摸：按"补摸前的 13-3M 暗牌态"重算爆头（不再一律清 False）——
            # 杠上花若又逢"摸任意即胡"则杠上花×爆头叠加；gang_draw 标记本张是补摸胡。
            seat.gang_draw = True
            w = self._gang_replenish_win(seat_idx)
            if w == "win":
                return ("win", seat_idx)
            if w == "discarded":
                return None               # 已弃牌 → 交 _resolve_discard
        # 出牌：抓打圈内只能打刚摸的
        d = seat.conc[-1] if self.catch_active else self._choose_discard(seat_idx)
        self._discard(seat_idx, d)
        return None

    def _resolve_discard(self, seat_idx: int):
        """处理刚被打出的牌：抓打圈/副露(碰/明杠/chi)窗口。返回下家或 ("win", seat)。"""
        # _discard 已更新 pub / catch / last_discarder
        code = self.last_discard
        claims_allowed = code != BAI_CODE and not self.catch_active
        if not claims_allowed:
            return (seat_idx + 1) % 4
        r = self._resolve_claims()
        if r is None:
            return (seat_idx + 1) % 4
        claimer, act = r
        seat = self.seats[claimer]
        a = act["action"]
        if a == "gang_ming":
            # 明杠：取 3 张，杠后补摸（进入此动作说明墙尚有余量）
            self._do_gang(claimer, code, "gang_ming", 3)
            seat.gang_draw = True
            w = self._gang_replenish_win(claimer)
            if w == "win":
                return ("win", claimer)
            if w == "discarded":
                return self._resolve_discard(claimer)   # 已弃牌 → 直接开窗口
        elif a == "peng":
            self._apply_peng(claimer)
        elif a == "chi":
            consumes = act.get("consumes") or []
            if any(c not in seat.conc for c in consumes):
                return (seat_idx + 1) % 4    # 付张不齐 → 视为过（防策略损坏状态）
            self._apply_chi(claimer, consumes)
        else:
            return (seat_idx + 1) % 4         # 未知动作兜底：当无人 claim
        c_code = seat.conc[-1] if self.catch_active else self._choose_discard(claimer)
        self._discard(claimer, c_code)
        # claimer 的出牌继续开窗口（可被再碰/明杠/吃，形成链）
        nxt = self._resolve_discard(claimer)
        if isinstance(nxt, tuple):
            return nxt
        return nxt

    def _one_iteration(self, seat: int, post: bool) -> object:
        """推进一轮（自摸→杠链→弃牌→副露窗口）。返回 int 下家 | ("win",seat) | "draw_end"。

        post=True 表示 seat 已摸完（14-3M 含刚摸、胡已判过），本轮回只做 杠链/弃牌。
        供整局 play_full / 续跑 play_after / 前缀推进（快照测试与 MC）共用同一语义。
        """
        self.moves += 1
        if post:
            out = self._finish_turn(seat)
            post = False
        else:
            out = self._draw_and_check(seat)
            if isinstance(out, tuple):
                return out
            if out == "draw_end":
                return "draw_end"
            if out == "claim":
                # 弃胡切白（飘）：已打白，直接进弃牌窗口（白不可碰吃 → 下家）
                nxt = self._resolve_discard(seat)
                if isinstance(nxt, tuple):
                    return nxt
                return nxt
            out = self._finish_turn(seat)
        if isinstance(out, tuple):
            return out
        nxt = self._resolve_discard(seat)
        if isinstance(nxt, tuple):
            return nxt
        return nxt

    def play_full(self) -> RoundResult:
        """从发牌态打整局。"""
        return self._run(dealer=self.dealer, start_seat=None)

    def play_after(self, seat: int, post_draw: bool = False) -> RoundResult:
        """从中途态续打到底（P4 MC rollout 入口）。

        seat = 接下来行动的座；post_draw=True 表示该座已摸完（14-3M 含刚摸、
        胡已判过），从此直接进 杠链/弃牌。policies/墙序由 from_snapshot 预先注入。
        """
        return self._run(dealer=self.dealer, start_seat=seat, post_draw=post_draw)

    def _run(self, dealer: int, start_seat: int | None, post_draw: bool = False) -> RoundResult:
        seat = dealer if start_seat is None else start_seat
        winner = None
        while winner is None and self.moves < 1000:
            r = self._one_iteration(seat, post_draw)
            post_draw = False
            if isinstance(r, tuple):
                winner = r[1]
                break
            if r == "draw_end":
                break
            seat = r
            if self.wall.remaining() <= self.tail:
                break  # 无墙可摸 → 流局

        delta = [0, 0, 0, 0]
        wdetail = {}
        if winner is not None:
            wseat = self.seats[winner]
            seven = not wseat.melds and is_chiitoi_ids(parse(wseat.conc))
            baotou = wseat.pending_baotou
            gang_win = wseat.gang_draw
            drift = wseat.drift
            chain = wseat.chain
            tally = _sc.compute_fan_tally(parse(wseat.conc), wseat.melds,
                                          seat_baotou=baotou, seat_gang_win=gang_win,
                                          seat_drift=drift,
                                          seat_chain=chain,
                                          seat_is_dealer=(winner == dealer))
            delta = _sc.score_round(winner, dealer, base=1,
                                    fan_factors=_sc.FanFactors(), tally=tally)
            wdetail = {"seven": seven, "baotou": baotou, "gang_win": gang_win,
                       "drift": drift, "chain": chain, "gangs": tally.gangs,
                       "four_white": tally.four_white, "fan": tally.fan,
                       "seven_quads": tally.seven_quads,   # 组四张数（0/1/2/3 = 七对/豪华/双豪华/三豪华）
                       "breakdown": tally.breakdown}
        next_dealer = next_dealer_seat(self.dealer_rule, winner, dealer)
        return RoundResult(winner=winner, dealer=dealer, next_dealer=next_dealer,
                           reason="tsumo" if winner is not None else "draw",
                           delta=delta, winner_detail=wdetail,
                           wall_left=self.wall.remaining(), moves=self.moves)

    # ---- 快照 / 续跑（P4 MC 用）----

    def snapshot(self) -> GameSnapshot:
        """冻结当前整局状态（墙序原样保存，保证同快照续跑逐字节一致）。"""
        return GameSnapshot(
            dealer=self.dealer, round_no=self.round_no, tail=self.tail,
            moves=self.moves, wall_tiles=tuple(self.wall.tiles()),
            catch_discarder=self.catch_discarder, last_discard=self.last_discard,
            last_discarder=self.last_discarder, pub=tuple(self.pub),
            seats=tuple(
                SeatSnap(conc=tuple(s.conc), melds=tuple(dict(m) for m in s.melds),
                         discards=tuple(s.discards), pending_baotou=s.pending_baotou,
                         gang_draw=s.gang_draw, drift=s.drift, chain=s.chain)
                for s in self.seats))

    @classmethod
    def from_snapshot(cls, snap: GameSnapshot, policies) -> "_Game":
        """按快照重建 _Game（policies = 4 个新策略对象；墙序取快照原样）。"""
        g = cls(random.Random(0), policies, snap.dealer, snap.round_no, snap.tail)
        g.wall = Wall.from_tiles(list(snap.wall_tiles))
        g.moves = snap.moves
        g.catch_discarder = snap.catch_discarder
        g.last_discard = snap.last_discard
        g.last_discarder = snap.last_discarder
        g.pub = list(snap.pub)
        for i, (seat, ss) in enumerate(zip(g.seats, snap.seats)):
            seat.policy = policies[i]
            seat.conc = list(ss.conc)
            seat.melds = [dict(m) for m in ss.melds]
            seat.discards = list(ss.discards)
            seat.pending_baotou = ss.pending_baotou
            seat.gang_draw = ss.gang_draw
            seat.drift = ss.drift
            seat.chain = ss.chain
        return g


def play_round(rng, policies, dealer: int = 0, round_no: int = 0,
               tail: int = TAIL_TILES, dealer_rule: str = "winner") -> RoundResult:
    """打一整局：13 张发牌 → 庄家先摸 → 至自摸胡或流局。policies = 4 个 Policy。

    ``dealer_rule`` 只影响结果里的 ``next_dealer``（连庄口径），本局过程与之无关。
    """
    return _Game(rng, policies, dealer, round_no, tail, dealer_rule).play_full()
