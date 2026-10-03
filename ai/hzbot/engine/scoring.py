"""杭州麻将"番型 × 得点"纯函数模块（里程碑 P2）。

口径以 ``docs/STRATEGY.md`` §0 原文为最权威：

    总番 = 1 × 分支(平胡×1 / 七对×2) × 2^动作链(飘/杠每动作×2) ×(4白板×2)×(爆头×2)
    庄家胡三家各付 ×8、闲家胡庄付×8/闲×1。

本模块把公式里的可变项做成 ``FanFactors`` 数据类，默认值见下，
**待日后用真服 ``POST /portal/api/tools/fan-calc`` 校准（不要据猜测修死数值）**：

待校准项 / 默认值：
- ``seven_coef=2``     七对分支系数。STRATEGY §0 行文"分支(平胡×1/七对)"与正文"七对×2"
                       （§0 末行、STRATEGY §1 结论 3）存在歧义 → 默认取 ×2，可配 1 校准。
- ``gang_coef=2``      每个杠"动作"乘 ×2。暗杠/明杠/补杠是否各计一次 ×2 待校准，
                       当前按"每一条 kind 以 gang 开头的副露记一次 ×2"宽松处理。
- ``drift_coef=2``     每次"飘"（判胡点弃胡打白追番，见 STRATEGY §0 动作链"每杠/飘"）
                       乘 ×2。引擎尚未统计飘次数（待 E 的 decide_hu 接线 + 平台财飘口径
                       确认），本配置位已就绪：调用方以 seat_drift=N 传入即生效。
- ``gang_win_coef=1``  杠上花（杠后补摸胡）系数。STRATEGY §0 公式未列此项 → 默认 ×1
                       只记账（breakdown 标"杠上花×1"、tally.gang_win=True），**不额外翻倍**；
                       待 fan-calc 校准是否与"每杠×2"叠加、取 ×2 与否。改值即可生效。
- ``four_white_coef=2`` 恰好 4 张财神是否恒 ×2、以及与"4 白不算爆头"是否互斥待校准；
                       本模块把两者视为独立开关（4 白照记 ×2；爆头由调用方传值）。
- ``baotou_coef=2``    爆头 ×2。爆头定义（摸任意即胡、4 白除外；**含副露**）在
                       eval_hand.win_any_draw，此处只接收调用方判定好的布尔。
- ``dealer_loser_mult=8`` / ``normal_loser_mult=1``  庄胡三家各付×8、闲胡庄付×8/闲×1
                       的精确方向待校准；赔付规则按 STRATEGY 原文实现如下：
                       ``mult(p) = 8 if (winner==dealer or p==dealer) else 1``。

不在本模块处理：底分与"分"的换算（由调用方以 ``score_round(..., base=..)`` 注入）、
M=10 是否仅指并行配额（接入/规则层问题）。

调用与表示约定：
- ``conc_ids`` 为胡家**暗牌（含刚摸/补摸后的那张）**；``melds`` 为副露列表
  ``[{kind, tiles}, ...]``，kind 取 chi/peng/gang*（sim 用 gang_an/gang_bu/gang_ming）。
- 暗牌里的"白板张数"即为财神持有数（白板不能进副露）；``gang`` 计数 = melds 中
  kind 以 ``gang`` 开头者。
- 本模块**不做胡牌结构判定**（那是 engine/hu 的职责，且 sim 与 hu 对杠的物理计数口径
  有记录差异，见 docs/SIMULATOR.md）。conc 长度按调用方口径原样接受：杠是否计第 4 张、
  conc 是否 14-3M 等由上层保证，这里只关心 conc 内白板数与 melds 里的杠 kind。

本模块只 import 标准库与 ``hzbot.engine.tiles`` / ``hzbot.engine.hu``，可纯函数离线测试。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from hzbot.engine.hu import is_chiitoi_ids
from hzbot.engine.tiles import BAI, counts, parse


@dataclass
class FanFactors:
    """待校准数值的集中配置；调用方可传参覆盖，用于日后 fan-calc 校准。"""

    seven_coef: int = 2            # 七对子分支系数（门户 §1.3「七对子 ×2」）
    # 豪华七对：门户 §1.3 七对含 1/2/3 组四张 → ×4 / ×8 / ×16，
    # 即 七对×2 × (七对四张档 ×2)^组数。**按"几组四张"取幂**，不是单档系数。
    seven_quad_coef: int = 2       # 每多 1 组四张再 ×2
    gang_coef: int = 2             # 每个杠动作 ×2
    drift_coef: int = 2            # 每次"飘"(弃胡打白追番) ×2（STRATEGY 动作链；待口径确认）
    gang_win_coef: int = 1         # 杠上花**不额外叠乘**：那个 ×2 由该杠的 gang_coef 提供。
                                   # 口径（用户 2026-09-12 对门户核对）：杠上花 = 杠了抓牌胡 = **×2**；
                                   # 同时符合爆头（杠爆）= ×2 × 爆头×2 = **×4**。
                                   # 门户 §1.3 最大牌型「3 连杠 + 三财飘 + 爆头 + 4 白板 = 2⁶×2×2」
                                   # 也印证：杠开不再额外算一个动作（否则是 2⁷）。
                                   # ⚠️ 别改成 2 —— 番型表那行"杠开 ×2"指的是**这个杠动作本身**。
    four_white_coef: int = 2       # 恰好 4 张财神 ×2
    baotou_coef: int = 2           # 爆头 ×2
    dealer_loser_mult: int = 8     # 输家为庄或赢家为庄时该输家付的倍率
    normal_loser_mult: int = 1     # 其余输家（闲付闲）倍率


@dataclass
class FanTally:
    """一手的番型清单：fan=乘完的番因子（整数），breakdown=逐条来源便于对拍。"""

    fan: int                        # 番因子（分支/动作链/4白/杠上花/爆头的连乘，含基础 ×1）
    breakdown: list[str] = field(default_factory=list)
    four_white: bool = False        # 恰好 4 张财神
    baotou: bool = False
    seven: bool = False
    seven_quads: int = 0            # "组四张"数（0=七对 / 1=豪华 / 2=双豪华 / 3=三豪华）
    gangs: int = 0                  # 杠动作次数
    gang_win: bool = False          # 杠上花：本胡落在杠后补摸张上
    drift: int = 0                  # 飘次数（判胡点弃胡打白，×2^drift）
    chain: int = 0                  # 未断动作链次数（飘+杠，传 seat_chain 时有值）


def _conc_ids(conc_ids14) -> list[int]:
    """把 conc（id 列表或牌码列表/字符串）归一化为 id 列表。"""
    if conc_ids14 is None:
        return []
    seq = list(conc_ids14)
    if seq and all(isinstance(x, str) for x in seq):
        return parse(seq)
    return seq


def _count_seven_quads(ids) -> int:
    """数"组四张"（豪华七对档位）= 暗牌里 **count ≥ 4 的真牌种数**。

    门户 §1.3 白板特例：「**4 张真白板**在其余牌全为自然对、未用于补落单时也算 1 组；
    白板已作百搭补配其他牌成对时不重复计豪华」——即白**没被当百搭去补奇数张**时
    （其余真牌计数全为偶数）才额外算 1 组。白板本身不参与"count≥4 的真牌种"计数。
    """
    c = counts(ids)
    quads = sum(1 for i, n in enumerate(c) if i != BAI and n >= 4)
    if c[BAI] >= 4 and all(n % 2 == 0 for i, n in enumerate(c) if i != BAI):
        quads += 1
    return quads


def compute_fan_tally(
    conc_ids14,
    melds,
    *,
    seat_baotou: bool,
    seat_gang_win: bool = False,
    seat_drift: int = 0,
    seat_chain: int | None = None,
    seat_is_dealer: bool,
    factors: FanFactors | None = None,
) -> FanTally:
    """按 STRATEGY §0 口径计算番型因子清单。

    - ``seven``：门清七对。仅当无副露且 ``is_chiitoi_ids(conc)`` 成立（7 对，白可补对）。
    - ``gangs``：melds 里 kind 以 "gang" 开头的条数（暗/明/补杠各记一次动作）。
    - ``drift``：直接取 ``seat_drift``（判胡点弃胡打白追番次数），乘 ``drift_coef**drift``。
    - ``seat_chain``：**未断动作链次数**（飘与杠各 +1，打出非飘非杠的牌清零 —— 门户 §1.3
      「动作链」。传了就按 `2^chain` 计（**与平台 `god.chain_count` 同口径**），
      不再分别乘 `gang_coef**gangs` 与 `drift_coef**drift`（那两条在链断后仍会乘 = 高估）。
      不传（``None``）保持旧公式，旧调用方/旧测试逐字节不变。
    - ``gang_win``：直接取 ``seat_gang_win``（由调用方标记本胡是否杠后补摸胡/杠上花）；
      乘 ``gang_win_coef``（默认 ×1，仅记账不额外翻倍，待 fan-calc 校准）。
    - ``four_white``：conc 内白板总数 == 4（白板不能副露，conc 即全部持有）。
    - ``baotou``：直接取 ``seat_baotou``（由调用方按摸前听牌态判定，4 白除外、含副露）。
    - ``seat_is_dealer``：庄位对番因子无影响（只影响 score_round 的赔付倍率），
      保留参数仅为对齐上层签名、供后续"庄家番/天胡"等扩展。
    """
    ff = factors or FanFactors()
    ids = _conc_ids(conc_ids14)
    melds = list(melds or [])

    seven = (not melds) and is_chiitoi_ids(ids)
    seven_quads = _count_seven_quads(ids) if seven else 0
    gangs = sum(1 for m in melds if str(m.get("kind") or "").startswith("gang"))
    four_white = ids.count(BAI) == 4
    baotou = bool(seat_baotou)
    gang_win = bool(seat_gang_win)
    drift = int(seat_drift)
    chain = None if seat_chain is None else int(seat_chain)

    fan = 1
    breakdown = ["底1"]  # 基础 ×1（"总番 = 1 × …"里的 1）
    if seven:
        coef = ff.seven_coef * (ff.seven_quad_coef ** seven_quads)
        fan *= coef
        name = {0: "七对", 1: "豪华七对", 2: "双豪华七对",
                3: "三豪华七对"}.get(seven_quads, f"{seven_quads}组四张七对")
        breakdown.append(f"{name}×{coef}")
    if chain is not None:
        # 平台口径：整条**未断**动作链（飘+杠）合起来 2^chain；链断过的部分已经不在链里。
        if chain:
            fan *= ff.gang_coef ** chain
            breakdown.append(f"链{chain}×{ff.gang_coef}")
    else:
        if gangs:
            fan *= ff.gang_coef ** gangs
            breakdown.append(f"杠{gangs}×{ff.gang_coef}")
        if drift:
            fan *= ff.drift_coef ** drift
            breakdown.append(f"飘{drift}×{ff.drift_coef}")
    if gang_win:
        fan *= ff.gang_win_coef
        breakdown.append(f"杠上花×{ff.gang_win_coef}")
    if four_white:
        fan *= ff.four_white_coef
        breakdown.append(f"4白×{ff.four_white_coef}")
    if baotou:
        fan *= ff.baotou_coef
        breakdown.append(f"爆头×{ff.baotou_coef}")

    return FanTally(
        fan=fan,
        breakdown=breakdown,
        four_white=four_white,
        baotou=baotou,
        seven=seven,
        seven_quads=seven_quads,
        gangs=gangs,
        gang_win=gang_win,
        drift=drift,
        chain=0 if chain is None else chain,
    )


def score_round(
    winner_seat: int,
    dealer_seat: int,
    *,
    base: int,
    fan_factors: FanFactors,
    tally: FanTally,
) -> list[int]:
    """自摸胡本局 4 家净得点（列表按 0..3 座位）。

    只可能自摸胡（无点炮）：赢家外的三家都付 ``base × tally.fan × mult(p)``，其中
    ``mult(p) = dealer_loser_mult if (winner_seat == dealer_seat or p == dealer_seat)
    else normal_loser_mult`` —— 与 STRATEGY §0 原文一致：
    赢家是庄 → 三家输家各付 ×8；赢家是闲 → 输家中庄付 ×8、其余闲付 ×1。
    返回的 4 数之和恒为 0（守恒）。
    """
    ff = fan_factors
    if not (0 <= winner_seat < 4 and 0 <= dealer_seat < 4):
        raise ValueError(f"seat 越界: winner={winner_seat} dealer={dealer_seat}")
    delta = [0, 0, 0, 0]
    for p in range(4):
        if p == winner_seat:
            continue
        mult = (
            ff.dealer_loser_mult
            if (winner_seat == dealer_seat or p == dealer_seat)
            else ff.normal_loser_mult
        )
        pay = base * tally.fan * mult
        delta[p] -= pay
        delta[winner_seat] += pay
    return delta
