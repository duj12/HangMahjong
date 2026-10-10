"""单场主循环 v3：事件即回 + 本地记手牌（官方 M=10 配额下可吃碰杠）。

要点：
- 每桌一个 Task，逐事件长轮询：收到事件立即处理并再次轮询（不空窗），
  请求频率由 Client 全局令牌桶钳制（默认全请求 GET+POST ≤15/s，服务端 per-user 16/s；
  /notify SSE 不占额度、并发挂起 ≤32），长轮询本身把事件按时返回；这样能在 1s 吃/碰窗口内实时响应。
- 本地维护自己的暗牌/副露/抓打圈；只在相关事件（自家摸牌/他人出牌可claim/
  自家副露后）决策，不再为决策拉全量快照；快照只在局界/落后时重同步。
- 吃/碰/明杠：本地判定可claim后——碰/明杠 收到「他人弃牌」事件即刻提交（按 `(round_no, tile)`
  去重，`_try_claim`）；吃须等碰窗走满后才开的吃窗，**由服务端权威信号驱动**：事件流里的
  `timeout{response, window:"peng"}`（碰窗走满时服务端发出）一到即开吃窗并 `_window_check` 提交；
  本地定时器（`PengTimeoutSec`）只作兜底。**全程不拉 `seq=0` 全量快照探窗**（那会烧掉单 token
  的 16/s 额度、饿死主摄入）；窗口「已响应」状态本就该客户端本地跟踪（协议 §2.1）。
  判 claim 一律走共享 `decide_claim`（与 sim 同函数，不各自实现）。抓打圈内不claim。
- 本地记账：自己的 peng/chi 事件扣暗牌 + 记副露，随后须出牌；gang 事件后等
  补摸（tile_drawn）再决策。drift 隐患由每次快照重同步兜底。

事件语义（权威，均按事件驱动本地状态）：
  tile_drawn(我)      手牌 append；本座行动(胡/出牌)
  tile_discarded(我)  手牌 remove（含服务端超时代打）
  tile_discarded(他人) 可能开吃/碰/明杠窗口 → 本座可claim；白被打出→抓打圈
  chi/peng/gang(我)    副露记账 + 扣暗牌；peng/chi 后须出牌，gang 后等补摸
"""
from __future__ import annotations

import asyncio
import collections
import logging
import os
import random
import sys
import time
from collections import Counter

from hzbot.engine.hu import win_from_state
from hzbot.engine.tiles import BAI, ids2codes, parse
from hzbot.net.http import ACT_TIMEOUT, ApiError
from hzbot.net.latency import ArrivalProbe, ClockEstimator, _TS_HALF_MS
from hzbot.net.state import Board

log = logging.getLogger("hzbot.game")

_BAI_CODE = "白"
_ALL_CODES = ids2codes(range(34))   # 34 种牌的码表（visible 数组化用）


def wall_delta(ev) -> int:
    """单个事件对**牌墙消耗量**的贡献（+1 = 墙少一张，−1 = 墙少算了一张）。

    **为什么不能数自己的 `tile_drawn`**：真服事件流是私有的 —— 门户 §2.1「私有信息：
    事件流只含自己的摸牌」，其他三家的 `tile_drawn` 根本不在流里。旧实现按摸牌 +1，
    于是每过一轮只掉 1 张（真实掉 4 张），越往后活墙越虚高（真服日志实测：
    我方第 6 次摸牌时报 `live=57`，真值 ≈41；第 15 次摸牌时报 `live=48`，真值 ≈5）。

    **改用「看得见的事件」推总摸牌数**。恒等式（2026-10-03 用赛后真值
    8 局 × 2338 个摸牌点逐点验证，**零误差**）：

        总摸牌 D = X − (peng + chi) + (暗杠 + 补杠)

    - 每有一张牌被打出（`tile_discarded`，全场可见）：那一次循环的摸牌已发生 → +1
    - 碰 / 吃：占掉一张河牌，且这一次**跳过摸牌**（弃牌数比摸牌数多 1）→ −1
    - 明杠：占一张河牌（−1）同时又补摸一张（+1）→ 抵消 → 0
    - 暗杠 / 补杠：额外补摸一张、没有对应打出 → +1

    （对照：`seq` 差值不能用 —— 相邻两次摸牌的 `seq` 间隔只在 81% 的轮次是 6，
    吃/碰/杠/抓打圈都会改变一轮的事件条数。）
    """
    t = ev.get("type")
    if t == "tile_discarded":
        return 1 if ev.get("tile") else 0
    if t in ("peng", "chi"):
        return -1
    if t == "gang":
        return 1 if (ev.get("data") or {}).get("kind") in ("an", "bu") else 0
    return 0


# 牌底死牌：门户 §一「牌墙：最后 10 墩（20 张）保留不摸；最后 10 墩之内禁止杠牌」。
# **规则写死，无需运行时推断**：服务端 `wall_remaining` 是**含这 20 张的实时值**
# （局初 82/83、局中实测 82/62/48）→ 策略闸门一律 `活墙 = wall_remaining − _DEAD_WALL`
# （见 `_tail_for_ev`）。旧版按「局初 raw > 64 ⇒ 含死牌」单向推断，**中途入席/重连**
# 时第一次快照已在局中（raw 已是 ≤64 的实时值）→ 判不出 → tail 留 0 → 活墙虚高 20
# → 弃胡闸门偏松；2026-10-03 按用户口径删除推断。
_DEAD_WALL = 20
_WALL_AFTER_DEAL = 136 - 4 * 13                 # = 84：发牌后整墙余量
# 每"消耗"这么多张牌拉一次**全量快照重锚**。
#
# ⚠️ 2026-10-05 实测：**20 太密**。一局最多只消耗 **63 张**（136−52 发牌−20 死牌），
# 故 20 会在一局里触发 **3 次**（20/40/60），10 桌并发 = 45 分钟打出 **505 次 `seq=0` 全量快照**
# → 顶满 15/s 令牌桶 → **612 次 429** → 出牌 POST 排队 **1.1s** → 越过 3s 出牌窗
# → 服务端代打 15 次 + 兜底自出 20 次（表现就是"乱摸切"）。
# 取 **40** ⇒ 一局**恰好触发一次**（40；80 > 63 不再触发），代价降到 1/3，
# 同时保住它唯一的价值：**局内**漂移校正（跨局由 `run()` 开头的全量快照自动对齐，
# 所以 ≥64 就等价于关掉 —— 局内一旦丢事件，visible 会带错到本局结束，实测约 5% 决策点）。
_WALL_RESYNC_DRAWS = int(os.environ.get("HZ_WALL_RESYNC_DRAWS", "40") or 40)

# 连续提交失败到几次就判定本桌已废（抛 TableUnhealthy 让监督层重连）。
# 取 3：单次抖动/瞬时 5xx 仍能靠上层重同步自愈，连续 3 次才说明是系统性问题。
_SUBMIT_FAIL_LIMIT = 3
# 一条 /notify 流"活得够久"的判定线：活过这么久（或收到过帧）就当作正常生命周期结束、
# 立刻重连；秒开秒断才退避。见 `_notify_loop` 的说明。
_SSE_HEALTHY_SECS = float(os.environ.get("HZ_SSE_HEALTHY_SECS", "30"))
# `_advance_cursor` 补拉的超时：**刻意短**。它跑在快照路径上，而那条路径包含"新局第一手"
# （最吃延迟的一手）。补拉只是补救，不能把出牌窗吃掉。
_CURSOR_BACKFILL_SECS = float(os.environ.get("HZ_CURSOR_BACKFILL_SECS", "0.6"))
# 出牌兜底定时器：在窗口还剩这么多秒时就自己把牌打出去，**抢在服务端代打之前**。
# 为什么必须留足：服务端超时后是**摸切**（打刚摸的那张）——摸到的是财神（白）时，
# 这一手等于白送一张财神（实测房 a_f7da20bbc114_r1_b1_t0 第 3 局就这么丢了一张白）。
# 留 1.2s 给"提交 + 回执"一个来回，同时仍比服务端的 3s 早约 1.8s。
_DISCARD_SAFETY_SECS = float(os.environ.get("HZ_DISCARD_SAFETY_SECS", "1.2"))
# 兜底 safety 按**实测**标定（Phase 2.3），默认开。
#
# 推导：出牌窗从**服务端** `ts`（那张摸牌）起算，而我们处理到它时摄入延迟 `L` 已经流逝，
# 兜底在本地 `delay` 后触发、POST 再花 `P` 往返 ⇒ 要落在窗内需 `delay ≤ W − L − P − margin`，
# 即 `safety ≥ L + P + margin`。用实测的 `L_p90`（自家摸牌的摄入延迟尾部）与 `P_p50`
# （POST 往返中位数）**只上调、不下调**：不低于 `_DISCARD_SAFETY_SECS`，也不超过 `W*0.6`
# （再大会把思考时间压到没意义）。样本不足时回退到 1.2。
# ⚠️ `P` 刻意用 **p50 而不是 p90**：R1 实测 peng 提交 p90=5002ms（拥塞尾巴），拿它当预算
#    会让 `delay` 直接掉到 0.2s —— 那不是"止损"，那是**放弃思考**。
_DISCARD_SAFETY_AUTO = os.environ.get("HZ_DISCARD_SAFETY_AUTO", "1") != "0"
# ★★ 2026-10-07 R7：兜底定时器**按本次摸牌的实测摄入延迟**扣，而不是按历史 p90 扣。
#
# R7（M=10 纯默认，4 局）实测：`兜底自出` 105 次，其中 **59 次**（56%）下一次服务端回执
# 就是 `409 cannot discard in phase 2/3/4/5`（111 次出牌 phase 拒绝与它一一对应）；
# 另有 89 次中局代打。于是这个"救援机制"实际上是一台**稳定产出废 POST 的机器**。
#
# 为什么：`_open_window` 早在 Phase 2.1 就拿 `recv` 当锚了（碰/吃窗），
# **可出牌兜底表一直没跟上** —— `delay = W − safety` 是从"我们现在才知道"起算的，
# 而服务端的 3s 是从**它把牌发出去**那一刻起算的，两者差一整个摄入延迟 `L`。
# 定时器实际在 `ts + L + W − L_p90 − P − 0.15` 开火，要落在窗内需 **`L ≤ L_p90 + 0.15`**
# ⇒ 摄入延迟的尾部（R7 实测 `L` p50=360ms / p90=1256ms / **max=7857ms**）必然打空。
# 更糟的是前 8 次摸牌样本不足、`safety` 退回盲猜的 1.2 —— 那一段无一例外全打空。
#
# 改法：这次摸牌的 `ts` 我们已经有了（`_lat_draw_ts`），`ArrivalProbe` 也早就把
# "服务器 ts + 时钟偏移"的数学实现好了（它的 docstring 明说给调用方复用）。
# 于是 `已流逝 L` 直接量出来，`delay = W − P − margin − L`：
# `L` 小 ⇒ 和今天差不多；`L` 逼近窗长 ⇒ 立刻开火（那正是最该抢的一手）；
# `L` 已经超过窗长 ⇒ **窗已经没了，这一枪必空，干脆不发**（省一次 POST + 一次 429）。
# `HZ_DISCARD_ANCHOR=0` 精确恢复今日行为（`delay = max(0.2, W − safety)`）。
_DISCARD_ANCHOR = os.environ.get("HZ_DISCARD_ANCHOR", "1") != "0"
# 锚定模式下 `delay` 的下限：别把"留给策略决策"的时间也一起抢掉。
# 走到兜底说明策略那条路已经悬了，但仍给它这最后一点时间（策略正常时几百毫秒就出结果）。
_DISCARD_MIN_DELAY = float(os.environ.get("HZ_DISCARD_MIN_DELAY", "0.12"))
# POST 预算的兜底估计（秒），仅在 `_post_rt_ms` 样本不足 8 条时使用。
_DISCARD_POST_EST = float(os.environ.get("HZ_DISCARD_POST_EST", "0.35"))
# 响应窗（碰/吃）也锚到**服务端弃牌的 ts**，理由与出牌兜底表完全同构（见 `_arm_chi_timer`）。
# `HZ_CLAIM_ANCHOR=0` 精确恢复今日行为（`_win_deadline = recv + peng`、吃窗定时器从"现在"起算）。
_CLAIM_ANCHOR = os.environ.get("HZ_CLAIM_ANCHOR", "1") != "0"
# ★★ 2026-10-08 R6：**平峰的增量拉取不重试**（配合 http 层的 `HZ_RETRY_STRICT` / `HZ_RETRY_JITTER`）。
#
# 依据（R0 真服实测）：物理发送 10324 次 vs 逻辑请求 7966 次 ⇒ **重试占了 22.8% 的发送量**，
# 而它是**纯自伤** —— 服务端从没要求我们重试。更关键的是**根本不需要**：
# `/state?seq=N` 的语义是"给我 **N 之后的所有事件**"，一次 429 丢掉的那批，**下一次唤醒会
# 连本带利一次补回来**。而 `_poll_short` 现在 429 后本来就 `return None`（当本轮无数据，
# 调用方不会紧循环），所以"不重试"是安全的。
# 只有**窗口开着**（`_win_phase` 非空，我们正在等 T+1 碰关 / T+2 吃关 那条权威信号）时才值得
# 重试 —— 那一次拉取是有时效的，丢了就丢窗。
# `HZ_RETRY_WINDOW_ONLY=0` 精确恢复今日行为（一律重试）。
_RETRY_WINDOW_ONLY = os.environ.get("HZ_RETRY_WINDOW_ONLY", "0") != "0"
# ★ 2026-10-07 R10 事故：`lag` 单条样本**不可用于亚秒级抢窗**。
#
# 事件 `ts` 只有整秒精度。探针已经按 `ts+0.5` 去偏（`latency._TS_HALF_MS`），
# 所以 `lag` 是**无偏**的 —— 但残余误差仍然是 **±500ms 均匀分布**。
# R10 拿这个无偏估计直接去抢"吃窗刚开"那一瞬（`anchor = recv − lag`，枪口 = `ts+peng+0.08`），
# 于是约 `(500−80)/1000 = 42%` 的枪打在窗口**开之前**，服务端一律回
# `chi only in chi window`。**实测吃窗失败率 45.9%**（R8 是 8.4%，`chi only in chi window` 10→61），
# 与之吻合。出牌窗 3s 扛得住这 500ms，**碰吃窗 1s 扛不住** —— 同一把尺子，两种窗不能同用。
#
# 修法：**只用单边**。先扣掉半个量化步长再当锚，残余误差就单边化 ——
# 枪口只会**晚于**服务端窗口开启，永不早到；而晚的量被**钉死在
# `半个量化步长 + _CHI_MARGIN` ≤ 0.58s** 以内（旧行为 `HZ_CLAIM_ANCHOR=0` 是晚 `L`，无上界）。
# 两者对 `L<1s` 的绝大多数情形等价，差别全在 `L` 的尾巴上：那里旧行为必空、新行为还能进窗。
# `HZ_CLAIM_CONSERVATIVE=0` 恢复 R10 那个会早到的版本（**仅供对拍，别在生产开**）。
_CLAIM_CONSERVATIVE = os.environ.get("HZ_CLAIM_CONSERVATIVE", "1") != "0"
# 吃窗定时器相对"吃窗开启"的后置余量（秒）。单边化之后误差不再对称，
# 这点余量只用来吸收时钟偏移估计本身的残差，不再用来对冲 ±0.5s 量化噪声。
_CHI_MARGIN = float(os.environ.get("HZ_CHI_MARGIN", "0.08"))
# ★★ 2026-10-08 R23 定案：**兜底定时器不许抢在"服务端亲口说吃窗开了"之前开火**。
#
# 服务端真窗口（R18 从 `/api/test-rooms/.../events` 逐局核对，**不是我方模型**）：
#   弃牌 `ts=T` → `timeout{window:"peng"}` 恒在 **T+1** → `timeout{window:"chi"}` 恒在 **T+2**。
#   即碰窗 `[T,T+1]`、吃窗 `[T+1,T+2]`，各 1s，**没有余量**。
#
# ⚠️ 本节**推翻了 §R18 的两条结论**（原文留档在 PROGRESS.md，供追溯；别再照抄）：
#   ① "锚系统性偏晚 0.5s、`anchor ∈ [T,T+1]`" —— **实测不支持**。`窗沿` 是从**我方锚**
#      量起的，锚自己的误差在差值里被约掉了，所以它 p50 恒在 1.08~1.12（各臂都一样），
#      **它不是服务端流逝时间，判不了早/晚**（同一 `窗沿=1.09` 既出现在成功行也出现在失败行）。
#   ② "开火点 = `peng`（打窗口中心）" —— 实测**更差**：`窗沿` 只能推到 1.08（offset −0.08），
#      那个点**早于**服务端吃窗开启。
#
# 实测的剂量-反应（同一房、同一天、4 角色并行，`兜底` = 定时器那条路）：
#
#   | 臂 | 兜底开火(`窗沿`) | 兜底枪 | 兜底失败 | 通知/权威枪 | 其失败 | 补枪 | 吃窗净丢 |
#   | R18 | 1.16            |  25    |  2 (8%)  |    93       |   3    |  0   |  5/118   |
#   | R20 | 1.08            |  21    | 10 (48%) |    90       |   0    | 10   |  0/111   |
#   | R21 | 1.08            |  19    |  8 (42%) |   104       |   5    |  9   |  5/114   |
#   | R22 | **1.38**        |  **4** | **0**    |  **124**    | **0**  |**0** |  0/128   |
#   | R23 | **1.38**（默认）|  **3** | 1        |   114       |   3    |**0** |  4/117   |
#
# **机制（这张表自己讲出来的，不是推测）**：`兜底` 是**最后兜底的那一枪**，不是主力。
# 主力是**通知/权威**那条路 —— 服务端亲口推来 `timeout{window:"chi"}` 时才开火。所以正确的
# 做法是**让兜底老实等着、别抢**：
#   · `窗沿≈1.08`（offset −0.08）时，兜底定时器**抢在权威事件到达之前**开火（那条事件要经过
#     一个摄入延迟 `L` 才到我们手上），服务端看到的是"吃窗还没开" ⇒ 回
#     `chi only in chi window`。R20/R21 兜底的 48%/42% 失败率就是这么来的；
#     而补枪之所以能救回来，是因为补的那一枪**恰好落在权威事件已经到达之后**。
#   · `窗沿≈1.38`（本默认）时，兜底几乎永远抢不到：**抢跑占比 16.4%→2.9%** 的吃窗枪数
#     （40/244→7/245，Fisher p<0.0001），兜底自身失败率 45%→14%。
# 也就是说：**补枪不是在修时间，是在修"兜底抢跑"这个自伤**；把兜底推后，补枪就自然用不上了
# （R22/R23：吃窗 245 个窗口只用 245 枪，补枪 **0** 次）。
#
# ⚠️ **但别把这个说成"净丢掉了"**：合并两轮，净丢改善是**补枪**买的
#   （R18 5.7% → R20+R21 2.5%，p≈0.048），**offset 这一步在净丢上不显著**
#   （2.5% → R22+R23 2.0%，p≈0.66）。offset 买的是"少发废枪 + 消掉自伤"。
#   另外 **R22 的"吃窗 0/128"没有复现**（R23 = 4/117）——单轮 0/N 一律按"待复现"处理。
#
# `HZ_CHI_TARGET_OFFSET=0` 恢复 R18 的旧行为（开火点 = `peng + _CHI_MARGIN`，即 `窗沿≈1.16`）。
_CHI_TARGET_OFFSET = float(os.environ.get("HZ_CHI_TARGET_OFFSET", "0.30"))
# 吃窗被拒后的补枪次数。**默认 2**：兜底万一还是抢早了（锚的残差、摄入延迟的尾巴），
# 后面两枪能落在权威事件到达之后。每枪只花一次 POST；不补枪的代价是**整个吃窗作废**
# （机会成本远大于一次废 POST）。R18→R20/R21 净丢 5.7%→2.5%（p≈0.048），但**那一步
# 同时把开火点从 1.16 挪到了 1.08**，所以这 3.2 个百分点是两者合起来的功劳，
# 不能只记在补枪上（要做单变量归因得跑「开火点 1.38 + 补枪关」那一臂）；
# 兜底推后之后它用得很少（R22+R23 共 245 个吃窗、补枪 0 次），但 R20/R21 里救回过 17 次。
# `HZ_CHI_RETRY=0` 精确恢复今日行为（失败即放弃 `_want_chi`，绝不补枪）。
_CHI_RETRY_MAX = int(os.environ.get("HZ_CHI_RETRY", "2"))
# 补枪间隔（秒）。取值要 ≥ 一次 POST 的 p99（R18 实测 1.1~2.2s 的尾巴偶发）——
# 但补枪本来就是在"窗内最后一段"抢，等太久等于不补，故取 0.25s：宁可多打一枪，
# 也不要在等服务端回执的这段时间里让窗口走完。
_CHI_RETRY_GAP = float(os.environ.get("HZ_CHI_RETRY_GAP", "0.25"))
# ★ 2026-10-09 R15：同一张牌**成功吃到之后**，多久之内不再为它重新开窗（秒）。
#   用来挡"同一张弃牌被投递两次"造成的重复开窗（现场见 `_try_claim` 的 chi 分支注释）。
#   取 1.5s：远大于重复投递的间隔（实测 ~50ms），又小于"下一次真的有人打同一张牌"的尺度。
_CHI_DUP_GUARD = float(os.environ.get("HZ_CHI_DUP_GUARD", "1.5"))
# 合并短拉的等待窗（毫秒，Phase 1.4）。**默认 0 = 现状**，一个字节的行为都不改。
#
# 为什么需要它：R1（M=10）实测 GET 8135 次 / 事件 16396 条 ⇒ **每次拉取只带回 2.0 个事件**，
# 近乎一帧一拉。需求 ~11/s 撞 15/s 桶 ⇒ `GET_bucket` p99 1651ms、`rps1s`>15 占 14.1%。
# `/state?seq=N` 一次返回 N 之后的**所有**事件 ⇒ 稍等一下再拉，同样一次拉回更多，**等价但更省**。
#
# ⚠️ 这是**明确的取舍**，不是免费的：它给每个事件加上这个固定延迟，而延迟正是我们要降的东西。
#    所以默认关，靠实测逐档（50/120ms）挑最优；**任一档都比 0 差就整个放弃 1.4**
#    （剩下的 1.1/1.2/1.3 已经拿走大部分收益）。
#   只对"刚从静止被唤醒"的那次拉取生效：已经落后（cursor < wake_seq）时**立刻拉**，绝不加延迟。
_INGEST_COALESCE_MS = float(os.environ.get("HZ_INGEST_COALESCE_MS", "0"))
# ★★ 2026-10-08 R5：**吃窗相位的"静默合并"**（`HZ_INGEST_QUIET_DEFER`，默认 0 = 今日行为）。
#
# **为什么会有这个开关**（真服自由对战五臂实测，详见 docs/PROGRESS.md「五臂收敛结论」）：
# 五臂（超发开/关、长轮询×2、墙守卫）都只是在**搬同一份需求**去挤同一个 15/s 的桶 ——
# 实测一次 GET 只带回 **2.00** 条事件、GET/s = **9.19**、ρ = **0.61**，没有一臂改变总量。
# 而需求侧的大头极其集中：**`timeout` 事件占全部摄入的 58.8%**（27178/46241），
# **每张弃牌伴随 3.4 条**，且全部 `win=0`（不开任何窗口）；真正开窗的只有 16.7%。
#
# **这 3 次拉取分别是**（服务端窗口是硬的，见 `_CHI_MARGIN` 上方那段）：
#   ① `T+0` 弃牌本身 —— **必须实时**（我们要决定碰/吃）；
#   ② `T+1` `timeout{window:"peng"}` —— **必须实时**：它是"权威"吃窗信号（`来源=权威`）；
#   ③ `T+2` `timeout{window:"chi"}` —— **可以省**：它在代码里的**唯一效应**是
#      `_close_window(); _want_chi = None`，而 `_win_phase_now()` 的本地相位给出同一结论。
#
# ⇒ 开关打开时：**只在吃窗相位、且本窗口已经拉过 ≥2 次**时，把这第 ③ 次唤醒**只记水位不拉**，
#   攒到吃窗关（`_win_deadline`）之后与下一条事件**合并成一次 GET**。
#   **合并点落在 `T+2`，正是下一个可动作事件（下一家的摸牌/弃牌）的最早时刻 ⇒ 不损失任何时序**：
#   那些事件要再过一个摄入延迟才到我们手上，而我们在 `T+2+margin` 就已经恢复拉取。
#
# **省的是 1/3 的 GET**（每张弃牌 3 拉 → 2 拉）⇒ 目标 ρ 0.61 → ~0.41。
# ⚠️ **要老实说清它能买什么**：默认臂（R0）的桶排队 p99 已经是 **215ms**，是被
#   `HOT_WAIT=0.15` 硬封顶的，**不是被 ρ 顶的** —— 所以**别指望桶 p99 会明显下降**；
#   它买的是**429 与 `rps1s` 贴墙**（R0 实测 rps1s>15 占 18.9%）。
# ⚠️ **不许**把这个开关做成"弃牌那一拉也推迟"或"碰窗关那一拉也推迟"：
#   前者推迟 = 碰/吃决策直接晚一个窗；后者推迟 = 丢掉"权威"吃窗信号（R22 定案的主力路径）。
_INGEST_QUIET_DEFER = os.environ.get("HZ_INGEST_QUIET_DEFER", "0") != "0"
# 恢复拉取的**安全余量**：吃窗截止后还要等这么久才去拉，确保服务端那条吃窗关已经落地
# （我们只在本地锚上算 T+2，锚本身有残差）。太小 = 白拉一次（合并失败），太大 = 白白多等。
_QUIET_MARGIN = float(os.environ.get("HZ_QUIET_MARGIN", "0.10"))
# 副露提交预算闸（Phase 2.2）。**默认 0 = 只计数、不跳过**（见 `_claim_budget_ok` docstring）。
#
# 为什么默认不拦：R1 实测 peng 提交 p90=5002ms / p50=32ms（尾巴极长），
# 拦下的那点流量（每 role 8,991 次请求里的几十次废 POST）对桶的缓解**可以忽略**，
# 而代价是"本来能赶上的也被拦掉"，更糟的是**跳过的尝试会让超窗率凭空变好**（分母被抽掉）。
# 所以 R2 先把 `[claim-budget-dry]` 的 `would_skip` 量出来，再决定要不要开。
HZ_CLAIM_BUDGET = os.environ.get("HZ_CLAIM_BUDGET", "0") != "0"
# ★ 2026-10-09 R14：**本批的行动义务（出牌/副露后补出牌）放到后台**，别在批次尾 `await`。
#   默认 1（开）；`HZ_BATCH_BG_DECIDE=0` 恢复旧行为（批次尾同步等待）—— 供 A/B 对照。
#   依据：25 轮逐轮相关 `apply 最大批处理` ↔ 副露失败率 **r=+0.704**；繁忙轮 `apply` p99max
#   实测 **1800~4250ms**（出牌 POST 的服务端尾巴），而它挡在批次尾就会**堵住下一批事件的消费**
#   —— 下一批里可能就有别人的弃牌（我们的碰/吃机会，1s 窗）。
# ⚠️ 2026-10-10 R16 **默认改回 0（同步）**：这半天的实测是
#   ① ab_r14 的同窗 A/B 里它对**副露净丢**没有可测效果（35.5% vs 34.4%，B 只赢一对）；
#   ② 更糟的是它**引入了一个真回归** —— 主循环不再被决策的 POST 挡住，回声可能先到，
#      把 `_await_self_discard` 的置位时机问题暴露成**大批假"服务端代打"**
#      （soak3 十五轮 954 次 / 11%，而同步版的 soak2 只有 0.47%），还连带了多余的全量重同步。
#   置位时机已按 R16 修好（开火前置位），但**这个后台化本身无收益** ⇒ 默认关掉，保守回滚。
_BATCH_BG_DECIDE = os.environ.get("HZ_BATCH_BG_DECIDE", "0") != "0"

# ★★ 2026-10-08 R8：**「已知有新闻」的短拉失败不该被当成「没事」**（`HZ_INGEST_KNOWN_NEWS`）。
#
# **病灶分档**（自由对战 1651s / 20 桌实测，`logs/free_prod_1008_verify2`）：
# `短拉失败` 合计 **1047 次 = RATE_LIMITED 639（61%）+ ReadTimeout 408（39%）**，
# 而 `CONC_BUSY` **0 次** ⇒ 与并发槽无关（`GET_conc` p50=0 是同一个结论的另一个仪器），
# 病灶是**桶突发（429）**与**第二跳慢（ReadTimeout）**。
#
# **为什么这是缺陷、不是"本来就没事"**：主循环在 `_poll_short` 返回 None 时**一律**当成
# 「这段时间没事件」，然后指数退避 0.2→1.0s。但 SSE 路径**能分辨**这两种情形：
#   · `cursor >= _wake_seq` —— 兜底空拉，确实可能没事件 ⇒ 退避是对的；
#   · `cursor <  _wake_seq` —— notify 水位**已经越过**我们的 cursor，即**服务端亲口说了有新闻**。
#     此时失败只可能是传输/限流，**不是"没有"**。按"没有"处理 = 白等一个退避周期，
#     而那条事件（可能正是开窗的那张弃牌）还躺在服务端。
#
# **两侧都改、方向相反**（所以抽成纯函数、好单独钉单测）：
#   · 已知有新闻：读超时**放宽**到 `_KNOWN_NEWS_TIMEOUT` —— 内容一定在来，等到比放弃强；
#     失败后退避**不增长**（固定 `_KNOWN_NEWS_BACKOFF`）⇒ 尽快再补一枪；
#   · 兜底空拉：维持今日行为（1.5s + 指数退避）。
#
# 默认 0 = 今日行为（照 R5 纪律：先跑臂，赢了再改默认）。
#
# ★★ **2026-10-08 跑臂结论：净负，别开**（10 桌 × 1 轮 × 两臂，同冻结包 `4777626`）★★
#   · 范围先量过：已知有新闻只占摄入拉取 **18.6%**（7615 次里 1416 次）。
#   · **开关只做到一半**：2.5s 超时确实把 `ReadTimeout` 砍了 **−25%**（361→270）、
#     `known_fetch` 窗最大值 −30%（2961→2082ms）；
#   · **但固定 50ms 退避把重试放大顶上去**：1.310→**1.388** ⇒ 429 **3852→4945**、
#     `rps1s`>15 占比 25.5%→**44.6%**、`RATE_LIMITED` **+34%**、合计失败 882→949、
#     疑似代打 16→21。**「更猛地重试」压不住 429，又一次应验 R0–R6 那条。**
#   · 即便只保留"放宽超时、退避不动"这半个，最好情形也只是 ~0.8% 的已知拉取被救回
#     ⇒ **杠杆太小，不值得再开轮次**。文档见 `docs/PROGRESS.md` §R8。
_INGEST_KNOWN_NEWS = os.environ.get("HZ_INGEST_KNOWN_NEWS", "0") != "0"
_KNOWN_NEWS_TIMEOUT = float(os.environ.get("HZ_KNOWN_NEWS_TIMEOUT", "2.5"))
_KNOWN_NEWS_BACKOFF = float(os.environ.get("HZ_KNOWN_NEWS_BACKOFF", "0.05"))
# 短拉缺省读超时。**单一来源**：`_poll_short` 的签名默认值也指向它，免得两处各写一个 1.5。
_SHORT_POLL_TIMEOUT = float(os.environ.get("HZ_SHORT_POLL_TIMEOUT", "1.5"))

# ★ 探针窗宽**按 key 定**：缺省 200（沿用旧行为），但样本稀疏的 key 必须调小。
#   `known_fetch` 就是后者：只有「已知有新闻」的拉取才取样，而实测它只占摄入拉取的
#   **20%**（2026-10-08 基线臂 `[ingest]` 口径：b8 桌 599 次拉取里 122 次），
#   每桌一整轮下来才 ~120 条 ⇒ 按 200 一窗**一行都不打**。
#   R8 基线臂就这样白跑了一轮（把「仪器没打印」误读成「没有延迟」），故窗宽降到 50
#   （每桌 ~2 窗，全队 ~20 窗），并在收摊时 `_probe_flush()` 冲掉尾巴。
_PROBE_WINDOW = {"known_fetch": 50}


def _ingest_poll_timeout(known_news: bool) -> float:
    """本次短拉该给多长读超时。开关关着时**恒** `_SHORT_POLL_TIMEOUT`（= 今日行为）。"""
    if _INGEST_KNOWN_NEWS and known_news:
        return _KNOWN_NEWS_TIMEOUT
    return _SHORT_POLL_TIMEOUT


def _ingest_retry_plan(known_news: bool, short_back: float) -> tuple[float, float, bool]:
    """一次短拉**失败**之后：(睡多久, 新的指数退避游标, 是否算「已知有新闻的失败」)。

    开关关着时恒返回 `(min(max(short_back*2, 0.2), 1.0), 同上, False)` —— 与今日行为逐位一致，
    否则跑臂量到的是别的东西。
    """
    if _INGEST_KNOWN_NEWS and known_news:
        return _KNOWN_NEWS_BACKOFF, short_back, True
    nxt = min(max(short_back * 2, 0.2), 1.0)
    return nxt, nxt, False


def _pct(xs, p: float) -> float:
    """从样本里取分位数（空集调用方自己兜）。与探针/体检脚本同一口径。"""
    s = sorted(xs)
    return s[min(int(len(s) * p), len(s) - 1)]


class GameOverSignal(Exception):
    pass


class TableUnhealthy(Exception):
    """本桌**连续提交失败**到阈值 —— 主动抛出，让监督层（`net/supervise`）重连本桌。

    为什么需要它：`_submit` 对所有异常一律 `return False`（不抛）是对的 —— 抛出去会打死整张桌。
    但那样一来，**"每次提交都失败"的桌既不抛、也不死**：主循环照转（心跳正常）、
    监督层看不到异常、不会重连 → 服务端全程超时代打（正是 2026-09-12 那次"一直摸切"的症状）。
    所以判失败要**有计数、到阈值就主动升级成异常**，把"沉默失败"重新变成"可被监督层看见的失败"。
    """
    pass


class _Turn:
    """本地行动上下文（对齐 Board 可行动相位）。

    **构造时复制 hand 与 melds**：`_decide` 会在 `asyncio.to_thread(_plan_action)` 上让出
    事件循环，而 notify 任务里的吃窗回执（`_window_check` → `_book_meld_optimistic`）
    会**原地**改 `self.hand`/`self.melds`。持有活引用 = 策略算到一半手上牌变了
    （实测 0914 夜場 `_decide` 时刻 33 条手长异常、5 次 `shanten` 抛 ValueError）。
    复制放进构造函数里，调用方漏了也不会错。
    """

    def __init__(self, hand_codes: list[str], drawn_tile: str | None, catch_play: bool,
                 melds: list[dict] | None = None, seq: int = -1):
        self.my_hand = list(hand_codes)
        self.drawn_tile = drawn_tile
        self.catch_play = catch_play
        # 触发本次决策的**事件 seq**（自家 `tile_drawn` / 自家副露事件）——纯粹用于
        # 离线对账：真值（`replay_compare` 的记录）也带同一条事件的 seq，两边可**严格对齐**，
        # 不再靠"手牌 + 顺序"配对（那套会在碰/吃后的强制弃张处整体错位一格）。
        self.seq = seq
        # 连内层 tiles 一起复制：浅拷 dict 仍与调用方共享同一个 list
        self.melds = [dict(m, tiles=list(m.get("tiles") or [])) for m in (melds or [])]
        self.phase = "draw"

    def is_my_turn(self):
        return True

    def in_window(self):
        return False

    def can_act(self):
        return True

    @property
    def my_melds(self):
        return self.melds

    @property
    def responding_seats(self):
        return []


class GamePlayer:
    def __init__(self, client, gid: str, policy, cfg):
        self.client = client
        self.gid = gid
        self.policy = policy
        self.cfg = cfg
        self.cursor = 0
        self.seat = -1
        self.round_no = -1
        self.hand: list[str] = []        # 本地暗牌（码）
        self.melds: list[dict] = []      # 本地副露 {kind,tiles}
        self.last_drawn: str | None = None
        self.catch_discarder = -1        # 抓打圈发起者；-1=无
        self._claimed: set[tuple] = set()
        self._need_discard = False
        self._pending_draw = False
        self._needs_resync = False   # 置位后下一轮循环拉 seq=0 重同步（留给漂移检测；claim 被拒
                                     # 已不再置位——见 _try_claim/_window_check；出牌 409 在 _decide 内自行重同步）
        # 「已亮出」计数（各家打出 + 副露），用于绝张/听口/进张的 `left(t) = 4 − visible − own`。
        # **拆成"河"与"副露"两部分**：副露永远能从快照精确重建；河只在快照带 `discards` 时可重建。
        # 为什么要拆：`_pub` 是**事件累加**，而游标跳号时事件会丢（指南「游标纪律」）——
        # 实测真服一轮里 **96% 的决策点 `visible` 与真值不符**（净少算，含我们自己打出的牌），
        # 直接影响绝张/听口/进张判断 → 弃张与离线对拍出现假分歧。
        # 现在：每次快照按 `melds`（恒有）+ `discards`（若有）重建；自家弃牌在提交成功时**先记账**，
        # 回声到达时消账，因此即使回声被吞也不会少算。
        self._pub: Counter = Counter()        # 合计（= _pub_pond + _pub_meld），其余代码只读它
        self._pub_pond: Counter = Counter()   # 各家牌河
        self._pub_meld: Counter = Counter()   # 各家副露亮出的牌
        self._pub_self_booked: Counter = Counter()   # 自家已提交、waiting 回声的弃牌（防重复计）
        self._pub_discards_field = None       # 快照是否带 `discards`（None=未观测；只打一次日志）
        # 触发本次决策的事件 seq（自家摸牌 / 自家副露）——供 `[diag]` 打印，
        # 离线对账时与真值记录的 seq 严格对齐（见 `_Turn.seq`）。
        self._dec_seq = -1
        # 各座位累计副露**副数**（v5 §4 的 k1 追爆头门要用；补杠不另计一副）。
        # 与 `_pub` 同生命周期：换局/局终一起清。
        self._meld_cnt: list[int] = [0, 0, 0, 0]
        self.end_scores: list[int] | None = None
        # ---- smart4(mortal) net 自视角记录流（只增不改；拿不准就降级 smart3）----
        self._tr: list = []              # record 序列（见 hzbot.mortal.encode）
        self._tr_ok = False              # 本轮能否安全重构（局初干净同步且无中途重同步）
        self._dealer = -1                # 本局庄位（Board.dealer）
        self._initial13: list[str] = []  # 本座局初 13 张（13 张时才能重构；14 张的庄不重构）
        self._last_disc_actor = -1       # 最近一次 tile_discarded 的出牌者（副露 target 用）
        self._last_disc_tile = ""
        self._last_self_draw: str | None = None   # 本座最近一次摸的牌（摸切判定）
        self._await_self_discard = False  # 我方刚提交过弃牌？用于探测“服务端代打”
        self._snap_bad_streak = 0         # 连续收到"暗牌+3×副露 ∉ {13,14}"的坏快照次数（见 `_sync`）
        self._wall_rem = 0                # 最近**快照**的墙余量（**实时值**，只有拉快照时才刷新）
        # 活墙 = 最后一次快照的 `wall_remaining` − 此后**牌墙消耗量**（见 `wall_delta`）。
        #
        # 两条历史教训（2026-10-02 / 2026-10-03）：
        # ① `_sync` 只在局初/重同步/409/吞牌兜底调用 → 直接拿 `wall_remaining` 当活墙，在一局内
        #    等于拿了**局初值**（hu-probe 实测 16/16 都是 83）→ 所有活墙闸门变成死条件、
        #    「爆头态 + 白≥2 一律弃胡」（该胡没胡）。故必须**本地递减 + 定期重锚**。
        #    （注：该字段本身是**会掉的实时值** —— 局中快照实测 82 / 62 / 48；只是我们极少在局中拉。）
        # ② 递减**不能数自己的 `tile_drawn`**：事件流私有，只有自己的摸牌在流里，
        #    于是每轮只掉 1/4 → 活墙虚高（日志实测：第 6 次摸牌 live=57 真值≈41；
        #    第 15 次 live=48 真值≈5）。改用 `wall_delta` 的**可见事件**恒等式，逐点精确。
        self._wall_anchor = 0             # 快照时刻的墙（锚）
        self._wall_consumed = 0           # 距上次快照的牌墙消耗量（= 总摸牌数，见 wall_delta）
        # 我方「刚摸、尚未打出」那一张的欠账：`wall_delta` 的恒等式**按"这一手结束"记账**
        # （我方的摸牌要等**弃牌事件**才 +1），故判胡那一刻 `_wall_consumed` 少 1 张
        # → 活墙虚高 1；而牌谱/真值是 `tile_drawn` 一到就记 → 两边恒差 +1（2026-10-03
        # 实测 4/4 条都是正差 +1）。这里补上：我方摸牌 +1、我方弃牌/副露事件清零
        # （清零后恒等式自己会把它算进去，不会重复扣）。
        self._own_draw_pending = 0
        # 传给策略 ctx 的 tail：**恒 = 牌底 20 张**（规则写死，不校准）→ 策略侧
        # `活墙 = wall_remaining − tail` 即"这一旬还能摸几张"。`HZ_NET_TAIL` 仅作
        # 对拍/回滚的显式覆盖（旧版在这里放的是「推断结果」，已删）。
        _force_tail = os.environ.get("HZ_NET_TAIL")
        if _force_tail is None:
            self._tail_for_ev = _DEAD_WALL
        else:
            try:
                self._tail_for_ev = int(_force_tail)
            except ValueError:
                log.warning("[%s] HZ_NET_TAIL=%r 非整数，忽略", self.cfg.role, _force_tail)
                self._tail_for_ev = _DEAD_WALL
        self._baotou = False              # 最近快照是否爆头听（pending_baotou 近似）
        # **未断动作链**（= 平台 `god.chain_count`）：飘与杠各 +1，打出任何非飘非杠的牌清零。
        # 优先用快照里的 `god.chain_count`（有就覆盖），否则本地按「自己的弃牌/杠事件」维护
        # ——快照只在局初/重同步/409 拉，链信息必须逐手本地跟，才不至于在判胡点读到陈旧值。
        self._chain = 0
        self._reset_kyoku = False         # round_ended 后需在下一快照重建本局 trace（一桌多局）
        self._pending_since = None        # 我方摸牌待行动时刻（探测代打/超时）
        self._plan_start = None           # 决策线程开始时刻
        self._plan_ms = 0.0               # 最近一次决策耗时(ms)
        # ---- 开局第一手埋点（2026-09-14）----
        # 「新局第一手必晚」是老问题（fe6616d 修过一次），但日志一直**分不出**它和普通
        # 摸牌后超时：两者都打同一行「疑似服务端代打」，且都以 `距摸牌` 计。
        # 关键区别是**第几手**：开局第一手（庄家 14 张起手、没有 tile_drawn 事件）如果
        # 被代打，是"新局事件到得晚"；第 N 手被代打才是普通的窗口超时。
        # 实测 2026-09-13 那轮 298 次代打全是 `距摸牌 0ms`（有摸牌事件、但事件到得太晚），
        # 没有一例 `-1`，说明当时的日志根本照不到庄家起手那一手。
        self._round_t0 = 0.0              # 本局开始时刻（monotonic）
        self._my_discards = 0             # 本局我方已打出的手数（含被代打的）
        self._last_event_at = 0.0         # 最近一次成功 apply 事件的时刻（"我的视野多旧"）
        self._last_closed_ms = 0.0        # 最近一次摄入闭环时长（"弃牌晚"归因用）
        self._last_act = None             # 最近一次成功提交的动作（代打现场用）
        self._want_chi = None             # 想吃但等 response_chi：{tile,key,consumes}
        self._window_busy = False         # 吃窗判定 single-flight
        self._wake_seq = 0                # 最近 SSE notify 水位（当前事件水位；用于判断是否需要拉）
        # 本地响应窗口状态机：协议 §2.1「窗口『已响应』状态须客户端本地跟踪」——窗口相位/成员
        # 由「事件 + 本地时钟」推导（窗口固定走满、时长取房间 config），**不再 GET /state?seq=0**
        # 探窗：那会烧掉单 token 的 16/s 额度、饿死主摄入（实测 5132 次全量快照 → 429 暴涨）。
        self._win_phase = ""              # "" | "response_peng" | "response_chi"
        self._win_tile: str | None = None  # 窗口对应的弃牌
        self._win_discarder = -1          # 该弃牌者座
        self._win_deadline = 0.0          # 当前相位截止（time.monotonic）
        # ★ 2026-10-08 R5：本窗口内**已发生过的唤醒拉取次数**（`_INGEST_QUIET_DEFER` 的判据）。
        #   期望序列 = ①弃牌本身、②`timeout{window:"peng"}`；第 ③ 次（吃窗关）可省。
        #   在 `_open_window` 归零，每次 `_poll_short` 成功返回时 +1。
        self._win_polls = 0
        self._n_quiet_skip = 0            # 取证：静默合并实际省掉的拉取次数
        self._chi_task: asyncio.Task | None = None   # 吃窗本地定时器（碰窗走满后判吃）
        # ★ 2026-10-07 深夜：吃窗这一枪到底是谁开的 —— "兜底"（本地估计定时器）还是
        #   "权威"（服务端 timeout{window:"peng"} 事件）。纯取证字段，不参与任何判定。
        #   ★ R22 实测**假设成立**（这是本轮定案的依据）：失败 100% 落在"兜底"，
        #   因为它按我方锚 + peng 开火、抢在权威事件（要过一个摄入延迟才到）之前；
        #   而抢跑被拒后旧代码还会清空 _want_chi，令随后到达的权威事件无事可做（自伤）。
        #   出处见 docs/PROGRESS.md「当前交接 · §二之补」。
        self._chi_src = "-"
        # ★ 2026-10-08 R22：吃窗补枪计数。它是**给"兜底抢跑"兜的安全网**：兜底推后
        #   （`_CHI_TARGET_OFFSET` 默认 +0.30）之后，R22 实测 128 个窗口**一次都没用上**；
        #   保留是因为锚与摄入延迟都还有尾巴。每次新的吃窗机会（`_want_chi` 赋值）归零。
        self._chi_tries = 0
        self._discard_task: asyncio.Task | None = None  # 出牌兜底定时器（窗口将尽自出，见 _arm_discard_timer）
        self._discard_owed = False        # 我此刻还欠一次出牌？兜底表的唯一判据
        # 提交成功即本地记账的副露 (round_no, kind, tile) → 未消化的回声条数：出牌窗只有
        # DiscardTimeoutSec(3s)，等权威回声常要 1~2s（实测吃后 2s 才回）→ 出牌撞窗被服务端
        # 代打。回声到达时按此计数消账，不重复扣牌。
        self._booked: dict[tuple, int] = {}
        # SSE-notify 驱动摄入：不挂长轮询，改为"notify 唤醒 / 5s 兜底 → 短 GET 拉增量"。
        # **2026-09-12 提为默认**（实测 A/B：碰成率 65%→84%、吃 95%→98%；GET_bucket 689→123ms、
        # GET_net 12→212ms「不再落后」、apply p90 1279→1ms）。依据门户 §2.3：/notify **不占**
        # state 的 16/s 额度、每用户并发连接 ≤32。**默认开**；关掉用 HZ_SSE_INGEST=0
        # （退回长轮询，作对照臂）。
        #
        # ★★ 2026-10-08：**改用平台口径的纯长轮询**（`HZ_LONGPOLL`，默认开）。
        #   门户 §2.1 把 `/notify` 写成**可选**的信号通道（"不想高频轮询发现他人动作，可开"），
        #   而把 `/state` 的设计讲得很明确：挂起中的长轮询**在发牌那一刻被唤醒并下发新局快照**、
        #   "轮询循环无需任何改动、超时预算也不必调整"。也就是说平台是先想好了"一条长轮询挂一桌"
        #   才把 `/state` 的墙从 8/s 抬到 16/s 的（v11 原文：M=10-11 桌事件驱动 bot 需求
        #   ≈10×1.34/s = 13.4/s，16/s 下全覆盖）。
        #   SSE 那条路的代价是把内容推后了一跳（每帧还要再 GET 一次内容才能决策），
        #   而这一跳正好吃在**开窗事件**上（吃碰窗只有 1s）：实测开窗摄入 p90 1158~1365ms。
        #   纯长轮询把内容直接装在响应里 ⇒ 没有第二跳。
        #   ⇒ 默认 `HZ_LONGPOLL=1`（长轮询摄入 + **不再起 notify 任务** + 批尾查窗）；
        #     要回到 SSE 那条路：`HZ_LONGPOLL=0`。
        self._longpoll = os.environ.get("HZ_LONGPOLL", "1") != "0"
        self._sse_ingest = (not self._longpoll
                            and os.environ.get("HZ_SSE_INGEST", "1") != "0")
        self._short_back = 0.0            # 短拉失败后的指数退避游标（见主循环）
        self._last_seen = time.monotonic()   # 最近一次活着/心跳的时刻（main_free 心跳监控用）
        # 连续提交失败计数：409（窗关了，正常）不计；其余错误累加，到 _SUBMIT_FAIL_LIMIT
        # 主动抛 TableUnhealthy 让监督层重连（见该类 docstring）。成功即清零。
        self._submit_fails = 0
        # hu 探针：最近一次"已提交"的 hu 现场，等 round_ended 自动对账。
        # 背景：实测一次自由对战 10 桌会话，hu 提交 32 条**全部回 ok:True**，但实际只胡
        # 27 次（≈16% 差额）——"ok 但没算胡"定不了性（本地判胡假阳？提交太晚幂等返回？）。
        # 只有把 **提交那一刻的手牌+副露+本地 win_from_state 判据** 跟"服务端最后认不认"
        # 记在同一条线上，事后才能直接拿这些手过平台 fan-calc 神谕对拍。
        self._hu_probe: dict | None = None
        # 局间（round_ended → 新局首快照）改挂【长轮询】：门户 §2.1 明说"发牌那一刻
        # **挂起中的轮询**被唤醒并收到新局全量快照"——而 notify 的推帧清单是
        # 出牌/摸牌/吃/碰/杠/胡/流局/超时，**不含"发牌"**。改 SSE 后若继续等 notify，
        # 只能等满 5s 兜底才去拉 → 新局第一手必晚 2~5s → 撞 3s 出牌窗被服务端代打
        # （实测房 a_26eeee903170_r1_b1_t0 16:48:07 发牌、16:48:10 才发现 → 409 → 代打摸切）。
        self._await_new_round = False
        self._wake_ing = asyncio.Event()  # notify 帧置位，唤醒主循环立刻短拉
        self._closed = False              # run() 收摊标志（finally 置位）→ _notify_loop 自查退出
        self._notify_reconnects = 0       # 本桌 notify 重连次数（健康度指标：正常应个位数）
        # 短拉失败分类计数（旧版是全静默的，见 `_note_poll_miss`）
        self._poll_miss: dict[str, int] = {}
        self._poll_miss_n = 0
        self._poll_miss_t = 0.0
        # R11：长轮询空等（`pending`）回来的次数 —— 每一次都意味着"这桌刚才没有 poll 在飞"。
        # 必须看得见：它原来还会额外睡 0.15~0.9s 才重挂，而 `poll_gap` p99 正好是这个量级。
        self._n_pending = 0
        # ★ R8：其中「**已知有新闻**（cursor < _wake_seq）却拉失败」的次数 —— 这一档是**病灶**，
        #   与"兜底空拉失败"（多半本来就没事）分开数，否则跑臂时两者会互相掩盖。
        self._known_miss = 0
        # ★ R8 的**判据仪器**：`known_fetch` = 从「notify 水位越过我们」到「内容到手」的毫秒数，
        #   **跨失败重试累加**（第一次失败不清零）⇒ 它量的正是"这条事件被我们晚了多久拿到"。
        #   为什么必须要它：跑臂若只看超窗率，单轮 n≈100 的 CI 约 ±7 点（R7f 实测 7.8% vs 12.7%），
        #   什么改动都读不出来；而这个量轴是**同一条链上的秒表**，才是能分辨的仪器。
        self._known_t0: float | None = None
        self._n_known_poll = 0     # 分母①：摄入端"已知有新闻"的拉取次数
        self._n_ingest_poll = 0    # 分母②：摄入端拉取总次数（判别这一档到底占多少）
        # cursor 被跳过的量（补拉埋点，见 `_advance_cursor`）
        self._cursor_gap_n = 0
        self._cursor_gap_ev = 0
        self._claimed_tile = (-1, "")     # 本局已 claim 过的 (round_no, tile)——防事件迟到重复碰
        # ---- 亚秒探针（M10 吃碰窗口排查用）----
        # 碰窗只有 1s（PengTimeoutSec），秒级日志分辨不出是哪一段吃掉了它，故按段记
        # monotonic 毫秒并**全量**采样；每 200 次打一行分位数（避免每轮一行刷爆日志）。
        #   poll_gap = 上一次长轮询返回 → 本次长轮询发出（= 这桌"没在长轮询上挂着"的时间）
        #   apply    = 长轮询返回 → 本批事件处理完（含决策/记账/出牌提交）
        self._probes: dict[str, list[float]] = {}   # key → 样本（poll_rt / apply / poll_gap）
        self._t_poll_return: float | None = None   # 最近一次长轮询返回时刻
        # ---- 摄入延迟 + 窗口效率探针（2026-10-07，**纯观测、零行为改动**）----
        # 上面几个探针只量"我方内部各段"，量不出"事件在服务端发生 → 我们处理到它"的端到端延迟，
        # 于是 13.7% 的碰/吃超窗只能靠拼凑归因。这里补上那一段（口径与局限见 net/latency.py）。
        # 触发点：自家摸牌 → 出牌窗；他家弃牌 → 碰/吃窗。都用**服务器 ts** 锚，不用本地时钟。
        self._lat = ArrivalProbe(
            self.cfg.role, gid, getattr(client, "clock", None) or ClockEstimator(),
            enabled=os.environ.get("HZ_LATENCY_PROBE", "1") != "0")
        self._lat_draw_ts = None       # 自家最近一次摸牌事件的 ts（秒）
        self._lat_win_ts = None        # 最近一次开响应窗那张弃牌事件的 ts（秒）
        # ★ 2026-10-07：本次弃牌**没有**对应的自家摸牌事件（局初庄家第一手 / 吞牌兜底快照路径）
        #   ⇒ 出牌窗效率**量不了**，显式计数而不是拿上一局的 ts 硬算（那会造出 5 秒级假超窗）。
        self._discard_probe_no_ts = 0
        # 本次响应窗的**服务端锚点**（本地 monotonic）：= 收到弃牌的时刻 − 实测摄入延迟。
        # 碰/吃两个窗的相位都从它推（见 `_open_window`）。`None` = 未开窗。
        self._win_anchor: float | None = None
        # ★ 本次摸牌的**实测摄入延迟**（毫秒，服务器 ts 侧量出来的；见 `_arm_discard_timer`）。
        #   `None` = 没有可信样本（不是 0！0 会被当成"一点都没晚"，正是旧的误判）。
        self._cur_draw_lag_ms: float | None = None
        # Phase 2.3：兜底 safety 的实测样本（只留最近若干条，够估分位就够）
        self._draw_lag_ms: collections.deque[float] = collections.deque(maxlen=64)
        self._post_rt_ms: collections.deque[float] = collections.deque(maxlen=64)
        # Phase 2.2：窗内"来不及"的提交尝试次数（拦不拦由 `HZ_CLAIM_BUDGET` 决定）；
        # `_logged` 是已经打进日志的份数 ⇒ 干跑行打的是**增量**（体检脚本可直接相加）。
        self._n_claim_budget = 0
        self._n_claim_budget_logged = 0
        # 「本可副露但策略不要」——与"注定超窗"分开，否则永远看不出策略有没有放过该碰的
        self._n_claim_skip = 0
        self._n_claim_skip_logged = 0
        # 本批事件**到达**时刻（= 拿到响应那一刻，不是处理完那一刻）。`_apply_events` 用它
        # 当 recv 时间；超过 5s 未更新就当"这批是刚到的"（防补拉路径拿到陈旧值算出荒唐数）。
        self._t_batch_recv: float | None = None
        try:
            _peng, _chi = self._win_secs()
            self._lat.set_budgets({
                "peng": _peng * 1000.0, "gang": _peng * 1000.0,
                "chi": (_peng + _chi) * 1000.0,        # 吃窗在碰窗走满后才开 ⇒ 总预算 = 碰+吃
                "discard": self._discard_window() * 1000.0,
            })
        except Exception:      # noqa: BLE001 探针配置拿不到不该影响开局
            log.debug("[%s] %s 窗口预算读取失败，窗口效率指标将只记延迟不判超预算",
                      self.cfg.role, gid)

    def _note_arm(self):
        """记录「上一次长轮询返回 → 本次发出」的间隔 = 本桌**没挂在长轮询上**的时长。

        这段就是碰窗的盲区：期间别人打出的牌要等我们重挂才收到，1s 碰窗易失守。
        """
        if self._t_poll_return is not None:
            self._probe_add("poll_gap", (time.monotonic() - self._t_poll_return) * 1000.0)

    def _probe_emit(self, key: str, buf: list[float]):
        s = sorted(buf)

        def q(p):
            return s[min(int(len(s) * p), len(s) - 1)]

        log.info("[probe] %s %s %s(ms) n=%d p50=%.0f p90=%.0f p99=%.0f max=%.0f",
                 self.cfg.role, self.gid, key, len(s), q(.5), q(.9), q(.99), s[-1])

    def _probe_add(self, key: str, ms: float):
        # 按 key 分桶。**别用 `if key == "poll_gap" else ...` 这种二选一**——新增第三个 key
        # （poll_rt）时会被静默塞进别人的桶，把两个指标混在一起（踩过）。
        buf = self._probes.setdefault(key, [])
        buf.append(ms)
        # ★ 窗宽**按 key 定**，不是一律 200：见 `_PROBE_WINDOW` 的说明（R8 的仪器盲区）。
        if len(buf) >= _PROBE_WINDOW.get(key, 200):
            self._probe_emit(key, buf)
            buf.clear()

    def _probe_flush(self):
        """收摊：把每个桶里**不满一窗的尾巴**也照打一行。

        没有这一步，样本数不到一窗的指标就**一行都不打** —— 跑臂的人会把它读成
        「没有延迟/没有事件」，而其实是「仪器没打印」（2026-10-08 R8 踩过）。
        """
        for key, buf in list(self._probes.items()):
            if buf:
                self._probe_emit(key, buf)
                buf.clear()


    # ---- 基础 ----
    def _jitter(self) -> float:
        """长轮询重挂的错峰：按桌 hash 定起始相位(每桌不同) + 每轮小幅抖动——把 10 桌的
        同拍突发摊平，避免撞 per-user 限频(429) 造成摄入空窗漏窗。

        它是**预防**（重挂前错峰），与 http.py 里"吃到 429 之后 sleep 1s 再试"的兜底互补。
        实测删掉它后 429 反而更多（同配置 47→111），故保留。
        """
        base = (hash(self.gid) % 100) / 100.0 * 0.30   # 各桌固定相位 0~0.30s
        return base + random.uniform(0.0, 0.08)

    # ---- 本地响应窗口状态机（吃碰杠窗口）----
    def _win_secs(self) -> tuple[float, float]:
        """窗口时长取房间 config（§1.6：以 API 返回为准、不可写死）。"""
        cfg = ((self.cfg.rules or {}).get("config") or {})

        def g(key: str) -> float:
            try:
                return float(cfg.get(key) or 0) or 1.0
            except (TypeError, ValueError):
                return 1.0

        return g("PengTimeoutSec"), g("ChiTimeoutSec")

    @staticmethod
    def _claim_lag_ms(lag_ms: float) -> float:
        """把探针的摄入延迟估计**单边化**，专供 1s 量级的碰/吃窗当锚用。

        `lag` 是无偏的（探针已按 `ts+0.5` 去偏），但单条样本的残余误差均匀落在 ±500ms。
        无偏用在 1s 的窗上 = 一半的枪打在窗口开之前（R10 实测就是这个失败模式）。
        扣掉半个量化步长之后，估计变成**真值的下界**：`anchor = recv − lag_used` 只会
        **早于或等于**服务端弃牌时刻 ⇒ 推出来的枪口只会**晚于**窗口开启，永不早到。
        代价是晚的量被钉在半个步长内（≤0.58s，见 `_arm_chi_timer`）——
        对 `L` 小的绝大多数情形与旧行为等价，只在 `L` 的尾巴上把"必空"变成"还能进窗"。
        """
        if not _CLAIM_CONSERVATIVE:
            return lag_ms
        return max(0.0, lag_ms - _TS_HALF_MS)

    def _open_window(self, discarder: int, tile: str | None, recv: float | None = None,
                     lag_ms: float | None = None):
        """他人出牌 → 本地开响应窗：碰/明杠窗先固定走满，之后才是吃窗（§1.1 窗口顺序）。

        ★ `recv` = **这个事件到达我们手上的时刻**（`time.monotonic()`），不是"我们开始处理它"的时刻
        （Phase 2.1）。旧实现用 `time.monotonic() + peng`，锚的是**处理时刻**，比服务端真实弃牌
        整整晚一个摄入延迟 `L`（R1 实测开窗那类事件 `L` 的 p50=412ms / **p90=1315ms**），
        而碰窗只有 1s ⇒ `_win_phase_now` 推的吃窗相位、`_arm_chi_timer` 排的兜底**全部系统性晚 L**。
        `_arm_chi_timer` 自己的 docstring 就承认"算出的吃窗开启只可能晚于服务端真实窗口"——
        锚对了，那句才不成立。

        ★★ 2026-10-07 R7/R9：光锚到 `recv` **还不够** —— `recv` 本身已经比服务端弃牌晚了一个 `L`。
        `lag_ms` = 这条事件实测的摄入延迟（探针按"服务器 ts + 时钟偏移"算出）。
        `recv − lag` 就是**服务端那张弃牌发生的本地时刻**。用它当锚，两个窗才真正对齐服务端。
        `_CLAIM_ANCHOR=0` 或不给 `lag_ms`（探针关/无 ts）时退回 `recv`。

        ★★★ 2026-10-07 R10：`recv − lag` 这个锚**不能直接用** —— `lag` 的残余量化噪声是 ±500ms，
        而无偏估计用在 1s 的吃窗上=42% 早到（详见 `_CLAIM_CONSERVATIVE` 的注释）。
        实际喂给锚点的是 `_claim_lag_ms()`：**单边化**过的版本，只会晚不会早。
        """
        self._win_discarder = discarder
        self._win_tile = tile or None
        anchor = recv if recv is not None else time.monotonic()
        if _CLAIM_ANCHOR and lag_ms:
            anchor -= self._claim_lag_ms(lag_ms) / 1000.0
        self._win_anchor = anchor
        # R5：本窗口内的拉取次数从 **1** 起算 —— 带回这张弃牌的**那一次**拉取就是第 1 次。
        # 之后 `_poll_short` 成功返回时再 +1（见 `_INGEST_QUIET_DEFER` 的序列注释）。
        self._win_polls = 1
        if not tile or tile == _BAI_CODE:
            self._win_phase = ""          # 财神不能被吃/碰/杠
            self._win_deadline = 0.0
            return
        peng, _ = self._win_secs()
        self._win_phase = "response_peng"
        self._win_deadline = anchor + peng

    def _quiet_deferrable(self) -> bool:
        """R5：这次唤醒是否**只可能**承载 `timeout{window:"chi"}` ⇒ 可以不拉（见 `_INGEST_QUIET_DEFER`）。

        四个条件全都必要，少一个都不能省：
        · **在吃窗相位** —— 碰窗相位那条 `timeout{window:"peng"}` 是"权威"吃窗信号，必须实时拿；
        · **本窗口已经拉过 ≥2 次** —— 第 1 次是弃牌本身、第 2 次是碰窗关；只有第 3 次才是吃窗关；
        · **我们自己不吃这张牌**（`_want_chi is None`）—— 想吃就必须实时看事件，不能睡；
        · **不在提交/重同步/等新局的途中** —— 那几种状态里任何一条事件都可能改变下一步。
        """
        if self._want_chi is not None or self._window_busy:
            return False
        if self._needs_resync or self._await_new_round:
            return False
        if self._win_polls < 2:
            return False
        # ⚠️ `_win_phase_now()` 有副作用（按本地时钟推进相位）—— 这里**要的就是**它推进：
        #    吃窗一过相位就变 ""，下一轮循环自然不再 defer、立刻去拉。
        return self._win_phase_now() == "response_chi"

    def _quiet_remaining(self) -> float:
        """睡到吃窗关（`_win_deadline`）之后 `_QUIET_MARGIN`，**封顶 1.5s** 防止锚异常时死睡。"""
        return min(max(0.0, self._win_deadline - time.monotonic()) + _QUIET_MARGIN, 1.5)

    def _win_phase_now(self) -> str:
        """按本地时钟推进窗口相位并返回当前相位（碰窗走满 → 吃窗 → 关）。

        窗口「固定走满」（§1.6），所以本地定时与服务端一致，不需要拉快照核对。

        ★ 吃窗的起点是**碰窗走满那一刻**（上一个 `_win_deadline`），不是"我们发现自己来晚了的那一刻"
        （Phase 2.1）。旧写法 `self._win_deadline = now + chi` 会**凭空把吃窗往后推**——
        摄入越晚、推得越远，等于自欺欺人地以为窗口还在。现在若两个窗都真的过去了，直接返回 ""。
        """
        if not self._win_phase:
            return ""
        now = time.monotonic()
        if now <= self._win_deadline:
            return self._win_phase
        if self._win_phase == "response_peng":
            _, chi = self._win_secs()
            self._win_deadline = self._win_deadline + chi
            if now <= self._win_deadline:
                self._win_phase = "response_chi"
                return self._win_phase
        self._win_phase = ""              # 吃窗也走完 → 窗口关
        return ""

    def _close_window(self):
        self._win_phase = ""
        self._win_tile = None
        self._win_deadline = 0.0
        self._win_anchor = None
        t = self._chi_task
        if t and not t.done() and t is not asyncio.current_task():
            t.cancel()

    def _arm_chi_timer(self):
        """吃窗本地定时器（**兜底**）：权威信号是事件流里的 `timeout{response,window:"peng"}`，
        正常情况下碰窗一结束服务端就会推它、即刻提交；这里只是在没等到该事件时兜一把。

        ★ 2026-10-07 R7/R9：起点必须锚到**服务端那张弃牌的 `ts`**，不是"我们摄入到它"的时刻。
        旧写法从**现在**睡 `peng+0.01` ⇒ 定时器实际在 `ts + L + peng` 开火，而服务端吃窗是
        `[ts+peng, ts+peng+chi]` —— 整整一个摄入延迟 `L` 从 1s 的吃窗里被扣掉了
        （R7 实测 `L` p50=360ms / p90=1256ms，吃窗只有 1s ⇒ 尾部必然超窗）。
        原 docstring 自己写着"算出的吃窗开启**只可能晚于**服务端真实窗口"——它知道会晚，
        只是把这件事当成可以接受；**不能接受**。出处见 R7 的 `chi only in chi window` ×17。

        ★★ 2026-10-07 R10：锚到 `recv − lag` **本身也是个坑** —— `lag` 残余 ±500ms 量化噪声，
        照它抢"窗刚开"那一瞬有 42% 打在开之前，实测吃窗失败率 **45.9%**（R8 只有 8.4%）。
        现在锚点走 `_claim_lag_ms()`（单边化，只晚不早），开火时刻恒 **≥** 服务端吃窗开启，
        并且晚的量被**钉在 `半个量化步长 + _CHI_MARGIN` ≤ 0.58s** 以内。
        旧行为（`HZ_CLAIM_ANCHOR=0`）是晚 `L`、**无上界**：两者对 `L<1s` 的绝大多数情形等价，
        差别全在 `L` 的尾巴上 —— 那里旧行为必空，现在还能进窗。
        """
        if self._chi_task and not self._chi_task.done():
            self._chi_task.cancel()
        peng, chi = self._win_secs()
        if not _CLAIM_ANCHOR or self._win_anchor is None:
            self._chi_task = asyncio.create_task(self._chi_after(peng + 0.01))
            return
        elapsed = time.monotonic() - self._win_anchor   # 按**服务端时钟**已流逝的秒数（下界口径）
        if elapsed > peng + chi:
            # 吃窗整段都过去了：这一枪必空（服务端回执恒为 `chi only in chi window`），
            # 只白送一次 POST + 一次 429。不打，留一条可 grep 的记录。
            log.warning("[%s] %s 吃窗兜底放弃：距服务端弃牌已 %.2fs，超过碰窗+吃窗 %.2fs"
                        "（摄入延迟吃掉了整段窗口）",
                        self.cfg.role, self.gid, elapsed, peng + chi)
            return
        # `_CHI_MARGIN` 只用来吸收**时钟偏移估计**本身的残差（那部分是双向的）；
        # ±0.5s 的量化噪声已经在 `_claim_lag_ms()` 里单边化掉了，不在这里重复对冲。
        # `_CHI_TARGET_OFFSET`（默认 +0.30）**把兜底那一枪推后到权威事件到达之后** ——
        # 这是 R22 定案：兜底按 `peng` 开火会抢在"服务端亲口说吃窗开了"之前，
        # 服务端看到的是"吃窗还没开" ⇒ `chi only in chi window`（R20 兜底失败率 48%）。
        # 推后之后兜底几乎抢不到窗口，主力（通知/权威）干净拿下：R22 = 0 失败 / 0 补枪。
        # 完整剂量-反应表见该常量的长注释，**别再按"锚偏晚 0.5s"那套去理解**（已被推翻）。
        self._chi_task = asyncio.create_task(
            self._chi_after(max(0.0, peng + _CHI_MARGIN + _CHI_TARGET_OFFSET - elapsed)))

    # ---- 出牌兜底定时器：**绝不把出牌权让给服务端** ----
    def _discard_window(self) -> float:
        """本房出牌窗（`DiscardTimeoutSec`）。缺省 3.0（门户缺省值）。"""
        try:
            return float((self.cfg.rules.get("config") or {}).get("DiscardTimeoutSec", 3.0))
        except Exception:  # noqa: BLE001 配置异常不该打死出牌
            return 3.0

    def _arm_discard_timer(self, lag_ms: float | None = None):
        """轮到我出牌时挂上兜底定时器（窗口将尽仍未提交 → 自己抢着打）。

        为什么必须有：服务端超时后是**摸切**——打刚摸的那张。摸到的是财神（白）时，
        这一手等于白送一张财神。实测房 `a_f7da20bbc114_r1_b1_t0` 第 3 局第一手就是这么丢的：
        决策已完成（447ms），但提交被我加的链路闸压了 4 秒 → 409 → 服务端代打打掉了刚摸的白。
        我们能控制的只有"按时把牌交出去"；交不出去，打哪张就永远由服务端说了算。

        `lag_ms` = **本次摸牌已经流逝掉的摄入延迟**（毫秒）。锚定模式（`_DISCARD_ANCHOR`，
        默认开）下它是 `delay` 的起点修正：服务端的窗从**发牌那一刻**起算，我们却在 `L`
        之后才开始数 —— 不扣掉它，兜底就系统性晚 `L` 开火（R7：105 次里 59 次必吃 409）。
        调用方（`_apply_events` 的自家 `tile_drawn`）把探针算出的 `_lag` 直接传进来；
        `None` 时退化为"从本批到达时刻起算"（副露后补出牌那条路径没有摸牌事件）。
        """
        if self._closed:
            return
        t = self._discard_task
        if t and not t.done() and t is not asyncio.current_task():
            t.cancel()
        self._discard_owed = True            # ★ 显式记"我还欠一次出牌"（见 `_discard_after`）
        w = self._discard_window()
        if not _DISCARD_ANCHOR:
            # 恢复今日行为：从"现在"起算，扣历史 p90。一个字节都不改。
            self._discard_task = asyncio.create_task(
                self._discard_after(max(0.2, w - self._discard_safety())))
            return
        lag = lag_ms
        if lag is None:
            # 无摸牌事件（副露后补出牌）：只能拿本批到达时刻当**下界**
            # （不含单程网络时间）——偏乐观，但有 `_discard_post_budget` 的 margin 兜着。
            lag = ((time.monotonic() - self._t_batch_recv) * 1000.0
                   if self._t_batch_recv is not None else 0.0)
        budget = w - self._discard_post_budget()      # 从服务器 ts 起算，还能用的秒数
        delay = budget - lag / 1000.0
        if delay < 0:
            # 窗**已经**过去了：这一枪必空。R7 实测这类占兜底自出的 56%
            # （服务端回执恒为 `cannot discard in phase N`），只白送一次 POST + 一次 429
            # ——而 429 恰好在最不该有的时刻加剧拥塞。不打，并留一条可 grep 的记录。
            self._discard_owed = False
            log.warning("[%s] %s 兜底自出放弃：摄入延迟 %.0fms 已超过出牌窗 %.1fs"
                        "（预算剩 %.1fs）—— 已注定超窗，不发这一次必空的 POST",
                        self.cfg.role, self.gid, lag, w, delay)
            return
        self._discard_task = asyncio.create_task(
            self._discard_after(max(_DISCARD_MIN_DELAY, delay)))

    def _discard_post_budget(self) -> float:
        """交牌出去要花的秒数（**只含 POST**，不含摄入延迟 —— 后者由锚点单独扣）。

        锚定模式下摄入延迟是**实测**的，不再需要按 p90 预留来对冲它 ⇒ 这里只留
        `POST + margin`。样本不足时用 `_DISCARD_POST_EST`（不从 1.2 起跳：
        那是"L 也一起预留"的旧口径，会把策略思考时间白白吃掉）。
        """
        if len(self._post_rt_ms) >= 8:
            return _pct(self._post_rt_ms, 0.50) / 1000.0 + 0.15
        return _DISCARD_POST_EST

    def _discard_safety(self) -> float:
        """兜底定时器要比窗口早多少秒触发（Phase 2.3，按实测标定）。

        `L_p90 + P_p50 + 0.15`，只上调不下调，并夹在 `[1.2, W*0.6]`。样本不足回退 1.2。
        见模块级 `_DISCARD_SAFETY_AUTO` 的推导。
        """
        if not _DISCARD_SAFETY_AUTO or len(self._draw_lag_ms) < 8 or len(self._post_rt_ms) < 8:
            return _DISCARD_SAFETY_SECS
        lag_p90 = _pct(self._draw_lag_ms, 0.90) / 1000.0
        post_p50 = _pct(self._post_rt_ms, 0.50) / 1000.0
        w = self._discard_window()
        return min(max(_DISCARD_SAFETY_SECS, lag_p90 + post_p50 + 0.15), w * 0.6)

    def _settle_discard(self):
        """我方这一次出牌已经落地（提交成功 / 收到自家弃牌事件 / 换局）→ 撤表。"""
        self._discard_owed = False
        t = self._discard_task
        if t and not t.done() and t is not asyncio.current_task():
            t.cancel()

    def _rearm_after_failed_discard(self) -> None:
        """出牌提交**确定没落地**（网络中断 / 429 退避耗尽）→ 把兜底表重新挂上。

        为什么必须重挂：`_submit` **一开火就把表撤了**（见那里的 R10 注释：防兜底在 POST
        在飞时把同一张再打一遍）。撤了不补，这一手就彻底没有兜底，服务端会替我们摸切。
        `_arm_discard_timer(None)` 按**当前**估计的剩余预算算 delay；窗口已过它会自己判
        "放弃"（不会打出必空的一枪）。**409 不在这里补**：那说明服务端已受理/已过相位，
        补枪只会再吃一发 `cannot discard in phase N`，交给紧随其后的重同步重判。
        """
        if self._closed or self._discard_owed:
            return
        self._discard_owed = True
        self._arm_discard_timer(None)

    async def _discard_after(self, delay: float):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        # ★ 判据必须是"**还欠一次出牌**"，不能用 `_await_self_discard` ——
        #   后者在**收到自家弃牌事件时会被重置成 False**，于是挂在后面的定时器会再醒过来，
        #   在非我方回合打出一张（实测第 8 轮 49 次自出里有相当一部分是这种，白吃 409）。
        if self._closed or not self._discard_owed:
            return
        tile = self._fallback_discard()
        if tile is None:
            return
        log.error("[%s] %s ⚠出牌窗将尽仍未提交 → 兜底自出 %s｜手=%s"
                  "（抢在服务端摸切之前；若摸到财神，这一手就是保住它）",
                  self.cfg.role, self.gid, tile, " ".join(self.hand))
        await self._submit({"action": "discard", "tile": tile})

    def _fallback_discard(self) -> str | None:
        """兜底弃张：**绝不选财神（白）**，优先孤张字牌、再孤张幺九、再最靠边的数牌。

        刻意不调策略：走到这里说明"策略那条路"已经来不及了，任何额外计算都可能再吃掉
        剩下的时间。只用一个 O(n) 的启发式。
        """
        hand = list(self.hand)
        if not hand:
            return None
        pool = [t for t in hand if t != _BAI_CODE] or hand   # 满手白（理论上不可能）才让财神挨刀

        def rank(t: str):
            i = parse([t])[0]
            n = hand.count(t)
            if i >= 27:                 # 字牌：先打孤张，其次看张数
                return (0, n)
            pos = i % 9
            return (1, n, min(pos, 8 - pos))   # 数牌：孤张优先，再靠边（1/9 < 2/8 < 中张）

        return min(pool, key=lambda t: (rank(t), hand.index(t)))

    async def _chi_after(self, delay: float):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        try:
            self._chi_src = "兜底"           # 取证：这一枪是本地估计定时器开的
            await self._window_check()
        except Exception as e:  # noqa: BLE001 单桌异常不拖垮会话
            log.debug("[%s] %s 吃窗定时器异常: %r", self.cfg.role, self.gid, e)

    async def _chi_after_retry(self, n: int):
        """吃窗补枪：被 409 拒后再打一次。

        窗口只有 1s，而锚的噪声是 ±0.5s（事件 `ts` 整秒）⇒ 单发不可能同时保证
        "不早"与"不晚"。被拒一次只是白费一次 POST（服务端不惩罚、不推进牌局），
        而漏掉吃窗是**永久**损失。所以宁可多打。上限见 `_CHI_RETRY_MAX`。
        相位在 `_window_check` 里重判：窗口真关了它自己会把 `_want_chi` 清掉。
        """
        try:
            await asyncio.sleep(_CHI_RETRY_GAP)
        except asyncio.CancelledError:
            return
        try:
            self._chi_src = f"补枪{n}"
            await self._window_check()
        except Exception as e:  # noqa: BLE001 单桌异常不拖垮会话
            log.debug("[%s] %s 吃窗补枪异常: %r", self.cfg.role, self.gid, e)

    async def _poll(self, seq: int):
        """长轮询一轮的完整耗时（**在任务内部量**，不含我们的批处理耗时）。

        = 令牌桶等待 + 并发槽排队 + 长轮询挂起（等下一个事件）。三者都在这里面，
        与 http 层的分段探针（`GET_bucket` / `GET_conc` / `GET_net`）对起来就知道卡在哪层。
        健康时它应≈本桌的事件间隔（~1s）；若经常 2~5s，说明这桌在排队而不是在等事件。

        ★ 2026-10-08：走 `priority="hang"` —— **挂起的长轮询不吃 `_conc`**（那条闸是给
        "在飞干活"的请求用的，10 张桌各挂一条会把它占满），改用 `HANG_CONC` 这条独立额度；
        取令牌也走严格档（挂起时等令牌零成本，超发只会换来 429）。

        ★★ `max_429_retries=0`：**长轮询吃到 429 一次都不重试**。理由：`/state?seq=N` 的语义是
        "给我 N 之后的**所有**事件" ⇒ 这次被拒**不丢数据**，下一次 poll 会把内容全带回来。
        而重试的代价极大：`request()` 在重试前要睡 `NORM_429_BACKOFF_CAP`（0.6s），
        这一桌在那 0.6s 里**完全没有 poll l 在飞**（R9 第 1 轮实测 916 次 429 × 0.6s
        ≈ 每桌 14% 的时间是瞎的），而吃碰窗只有 1s。
        不重试时重挂是**立即**的，节奏由严格桶（`TOTAL_RPS`）自然控制，不会空转。
        """
        t0 = time.monotonic()
        try:
            return await self.client.get(f"/api/games/{self.gid}/state?seq={seq}",
                                         timeout=45.0, priority="hang", max_429_retries=0)
        finally:
            self._probe_add("poll_rt", (time.monotonic() - t0) * 1000.0)

    async def _poll_short(self, seq: int, timeout: float = _SHORT_POLL_TIMEOUT,
                          priority: str = "hot"):
        """短超时拉增量（不挂长轮询）：无新事件→超时→返回 None（当作无事，稍后再拉）。

        这样 10 桌不再各挂一条长轮询（并发 10 > 服务端 ~8 上限 → 429）；改由 SSE notify 唤醒
        后立刻短拉，既避免并发超限，又保持“有事件即刻摄入”。

        **不许静默**（2026-09-14 修）：旧版把 `status in (0, 429)` 一律 `return None`，
        一行日志都没有 —— 于是 6 分钟"服务端零响应"在日志里只表现为 `[req]` 计数在爬，
        夜间健康指标「NETWORK 错误 0 次」是**假的**（长轮询路径有 warning，只有 SSE 这条没有）。
        现在按异常类型分类计数，首次与每 30s 打一条 `[net-health]`。

        `timeout` 可调小：`_advance_cursor` 走的是**快照路径**（含"新局第一手"这条
        最吃延迟的路径），那里的补拉只值 0.6s，不能按常规 1.5s 等。

        `priority`：默认 `hot`（**有界超发**）。实测（R1 vs R2b，M=10）严格排队会让 10 桌
        同拍唤醒时排在最后的丢碰窗：`GET_bucket` p99 1651ms vs **188ms**、超窗 11.9% vs 5.1%。
        `_advance_cursor` 的补拉传 `bg` —— 它是 best-effort 补救，**不该跟增量拉取抢令牌**。
        """
        try:
            # R6：平峰不重试（见 `_RETRY_WINDOW_ONLY`）。用**原始属性** `_win_phase` 而不是
            # `_win_phase_now()` —— 后者有副作用（按本地时钟推进相位），不该在这里被触发。
            retries = 0 if (_RETRY_WINDOW_ONLY and priority == "hot" and not self._win_phase) else None
            return await self.client.get(f"/api/games/{self.gid}/state?seq={seq}",
                                         timeout=timeout, priority=priority,
                                         max_429_retries=retries)
        except ApiError as e:
            if e.status in (0, 429):     # 超时(无事件) / 429 → 本轮无数据
                self._note_poll_miss(e)
                return None
            raise

    def _note_poll_miss(self, e: ApiError) -> None:
        """短拉失败分类计数 + 限频日志（「零响应」必须看得见）。"""
        kind = (e.body or {}).get("kind") if isinstance(e.body, dict) else None
        kind = kind or ("RATE_LIMITED" if e.status == 429 else "NETWORK?")
        self._poll_miss[kind] = self._poll_miss.get(kind, 0) + 1
        self._poll_miss_n += 1
        now = time.monotonic()
        # ReadTimeout（短轮询的常态：这段时间本来就没事）不刷屏；其它一律要看见。
        notable = e.status != 0 or kind not in ("ReadTimeout",)
        if notable and (self._poll_miss_n == 1 or now - self._poll_miss_t >= 30.0):
            self._poll_miss_t = now
            log.warning("[net-health] %s 短拉失败 ×%d（分类 %s）",
                        self.gid, self._poll_miss_n, dict(self._poll_miss))

    async def _advance_cursor(self, seq, where: str) -> None:
        """推进轮询 cursor；**推进前先把跳掉的那段事件补拉回来**（2026-09-14 修）。

        旧写法一律 `self.cursor = res.get("seq", ...)` —— 一跳推到最新，中间未消费的事件
        （**含自家 `tile_drawn`**）就永远拿不到了。这正是「摸牌被吞」的来源：0914 夜場
        `快照揭示轮到我(批次内快照…)` 出现 **668 次 / 378 局 ≈ 1.8 次/局**，而兜底补决策
        总比正常路径晚，离 3s 出牌窗更近 → 更容易被服务端代打。

        补拉是 best-effort：拉不到不影响主流程，但会记数并限频告警（好知道它到底拉不拉得到）。
        **超时只给 0.6s**：这条路径包含"新局第一手"——最吃延迟、也最容易因为晚而超窗的一手。
        补拉只是"别丢自家摸牌"的补救，不值得为此把出牌窗吃掉（`fe6616d` 就是修这个的）。
        """
        seq = int(seq or 0)
        if seq <= self.cursor:
            return
        gap = seq - self.cursor
        self._cursor_gap_n += 1
        self._cursor_gap_ev += gap
        inc = None
        try:
            inc = await self._poll_short(self.cursor, timeout=_CURSOR_BACKFILL_SECS,
                                         priority="bg")
            self._t_batch_recv = time.monotonic()
        except Exception:  # noqa: BLE001 补拉只帮忙，不该影响主流程
            inc = None
        evs = (inc or {}).get("events") or []
        if evs:
            await self._apply_events(evs)      # GameOverSignal 照常上抛
            log.info("[net-health] %s cursor 补拉回 %d 条（跳过 %d 条，来源=%s）",
                     self.gid, len(evs), gap, where)
        elif self._cursor_gap_n == 1 or self._cursor_gap_n % 50 == 0:
            log.warning("[net-health] %s cursor 跳 %d 条但补拉为空（累计 %d 次/%d 条，来源=%s）",
                        self.gid, gap, self._cursor_gap_n, self._cursor_gap_ev, where)
        self.cursor = max(self.cursor, seq)

    async def _full_snapshot(self) -> Board:
        res = await self.client.get(f"/api/games/{self.gid}/state?seq=0", timeout=20.0,
                                    priority="bg")
        self._t_batch_recv = time.monotonic()
        await self._advance_cursor(res.get("seq"), "全量快照")
        return Board(res.get("snapshot") or {})

    async def _resync_board(self) -> Board | None:
        """重同步取快照：**先用当前 cursor 拉**，拿不到再退回 `seq=0`。

        门户 §2.1/v10 原文：poll 的 `seq` **落后当前局**（客户端还停在上一局）时
        **立即返回全量快照**（`gap:true`，含 `my_hand/round_no/phase`）⇒ 用当前 cursor 拉
        与 `seq=0` **语义等价**（两者给出的快照都是规范真相），但两点更好：
          ① **不把游标归零** —— 本局已消费的事件不会被"卷走"再补拉一遍；
          ② 落在同一局内时它返回的是**增量**，比全量小得多。
        为什么在意：这一步在主循环上是**阻塞**的（`await` 一轮往返），而实测
        **88% 的中局摸切前面 4 秒内都有一次 `seq=0` 全量重同步** —— 阻塞的那一轮
        正好把 3s 出牌窗吃掉。全量 `seq=0` 只在真正需要"从头重建"时用（局初、重连）。

        ★★ 2026-10-10 R17：**两条路都失败时返回 `None`，绝不抛异常**。
        现场（`logs/free_prod_1010_r16_verify` 11:59:59 / 12:00:09，两张桌）：
            run → _apply_events → _decide → _resync_board → _full_snapshot(seq=0)
                → `ApiError: 429 RATE_LIMITED … exhausted retries` → **抛穿 → 整张桌被打死**
        一次 `seq=0` 快照撞上 429 风暴，代价是**这桌剩下几局全由服务端代打** ——
        远大于"这一手先不打、下一圈再重同步"。调用方拿到 `None` 时应**置
        `_needs_resync` 让主循环下一圈再试**，而不是崩。
        """
        try:
            res = await self.client.get(f"/api/games/{self.gid}/state?seq={self.cursor}",
                                        timeout=20.0, priority="bg")
            self._t_batch_recv = time.monotonic()
            snap = res.get("snapshot") or {}
            if snap:
                self.cursor = max(self.cursor, int(res.get("seq") or 0))
                return Board(snap)
        except Exception:                       # noqa: BLE001 退回全量，绝不把异常抛进主循环
            pass
        try:
            return await self._full_snapshot()
        except Exception as e:                  # noqa: BLE001 同上：失败就交回调用方择机重试
            log.warning("[%s] %s ⚠重同步两条路都失败（%r）→ 本轮不重同步，下一圈再试",
                        self.cfg.role, self.gid, e)
            return None

    async def _peek_snapshot(self) -> Board:
        """只读快照：不推进轮询 cursor。辅助查窗等探针专用——推进 cursor 会把
        “自己摸牌”等新事件吞掉（事件 seq ≤ 快照 seq 后不再增量投递 → 代打）。"""
        res = await self.client.get(f"/api/games/{self.gid}/state?seq=0", timeout=20.0,
                                    priority="bg")
        self._t_batch_recv = time.monotonic()
        return Board(res.get("snapshot") or {})

    async def _decide_snapshot_turn(self, b: Board, where: str = "?") -> bool:
        """快照揭示“轮到我出牌/庄家开牌”却未走 tile_drawn 事件 → 补一次决策。

        吞牌场景：中途 seq=0 快照把 cursor 跳到最新后，自己的摸牌事件不会再增量投递，
        若不加此兜底就永远不发起出牌、3s 后服务端代打。守卫：仅 draw 相位、手≥13、
        且不在等我方弃牌回执(_await_self_discard)时触发，避免重复提交。
        """
        if not (self.seat >= 0 and b.phase == "draw" and b.turn == self.seat):
            return False
        if self._await_self_discard:
            return False
        hand = list(b.my_hand) if b.my_hand else list(self.hand)
        if len(hand) < 13:
            return False
        catch = bool((b.god or {}).get("catch_play"))
        # `距上次事件 Xms` = 我方视野的陈旧度。这条兜底路径按定义就是"事件没到、靠快照补"，
        # 所以这个值直接量出"我们落后了多少"——越大越说明自家事件投递在丢/在晚。
        # `[where]` 是调用来源，用来分辨是哪条路径把 cursor 推过去了（吞牌的机制）：
        # 「局初」「重同步后」走 `_full_snapshot`、「批次内快照」「吞牌兜底」都在设
        # `cursor = res["seq"]` —— 那一跳就是自家 tile_drawn 被吞的地方。
        log.info("[%s] %s 快照揭示轮到我(%s, 摸牌被吞) → 补决策 手=%d drawn=%s 距上次事件%.0fms",
                 self.cfg.role, self.gid, where, len(self.hand), b.drawn_tile,
                 (time.monotonic() - self._last_event_at) * 1000.0 if self._last_event_at else -1.0)
        await self._decide(_Turn(list(self.hand), b.drawn_tile or None, catch, self.melds))
        return True

    # ---- 主循环（事件即回）----
    async def run(self):
        self.policy.on_game_start(self.gid, self.cfg)
        log.info("[%s] 进入比赛 %s", self.cfg.role, self.gid)
        board = await self._full_snapshot()
        self._sync(board)
        await self._decide_snapshot_turn(board, "局初")   # 初始：若已是我的回合（含庄家开牌）即决策
        # ★ 2026-10-08：**纯长轮询模式下不起 notify 任务**。理由有两条，缺一不可：
        #   ① 长轮询的响应里**直接带着内容**，`_wake_seq`/`_wake_ing` 这套"水位→再拉一次"
        #      的信号机制在长轮询模式下根本没有消费者；
        #   ② 留着一半代价：10 条 SSE 流仍然占着连接、局末仍会被服务端推一帧就关流、
        #      再按 `_SSE_HEALTHY_SECS` 退避重连（R7g 那条"长轮询臂"就背着这个包袱，
        #      所以它不是纯长轮询）。
        #   开火那条路（`_window_check`）不再依赖 notify：改到主循环每批处理完之后调用，
        #   见 `self._longpoll and await self._window_check()`。
        notify_task = None
        if not self._longpoll:
            notify_task = asyncio.create_task(self._notify_loop())
        closed_at = None   # 上批真实内容的处理起点（测“处理→决策→再武装”的摄入闭环时长）
        prefetch: asyncio.Task | None = None   # 已发出、待消费的长轮询（流水线重武装，见下）
        try:
            while True:
                self._last_seen = time.monotonic()   # 心跳：主循环每转一圈就算"活着"
                if closed_at is not None:
                    closed_ms = (time.monotonic() - closed_at) * 1000.0
                    self._last_closed_ms = closed_ms   # 供「弃牌晚」归因（见 _submit）
                    if closed_ms > 1200:
                        # ★★ 2026-10-08 R8：**归因修正**（旧话是「长轮询重武装偏晚」+「/notify 只推
                        #   {seq} 的第二跳」——**错**，而且是两种错叠在一起，故留档）：
                        #   · **装不下拉取**：这个数只量「上一批**到达** → 处理完绕回循环顶」这一段，
                        #     源码上就是 `closed_at`（紧挨 `_apply_events` 那一行）到循环顶的距离。
                        #     等待唤醒与 `_poll_short` 都发生在**下一次** `closed_at` 赋值**之后**
                        #     ⇒ 第二跳根本不在这个窗口里。
                        #   · **文档自己反证过**：B5 的三段拆解写着「决策 + POST + 摄入闭环」里
                        #     「摄入闭环 **0**」—— 若它真是摄入/重挂，那里不可能恒为 0。
                        # ⇒ 它超 1.2s = **本批处理（处理事件 + 决策 + POST /action）慢**，
                        #   实测尾部就是 POST 的服务端响应尾巴（B5：POST 占 93%）。
                        # **保留 `摄入闭环` 这个字样**：`tools/audit_run.py` 按这个子串计数，改名会让
                        # 体检静默少一列（正是本仓库最忌讳的"仪器坏了却报干净"）。
                        log.warning("[%s] %s 摄入闭环 %.0fms(>1.2s)——本批处理（事件+决策+POST）慢；"
                                    "尾部是 POST 的服务端响应尾巴，**与拉取/重挂无关**"
                                    "（本次拆解：决策 %.0fms / POST %.0fms）",
                                    self.cfg.role, self.gid, closed_ms,
                                    self._plan_ms,
                                    self._post_rt_ms[-1] if self._post_rt_ms else 0.0)
                    closed_at = None
                if self._needs_resync:
                    if prefetch is not None:       # 重同步会跳 cursor → 在飞的那条作废
                        prefetch.cancel()
                        prefetch = None
                    self._needs_resync = False
                    try:
                        # ★ R10：重同步**用当前 cursor**，不用 seq=0（见 `_resync_board`）。
                        b = await self._resync_board()
                        if b is not None:      # ★ R17：失败（None）就留着 `_needs_resync` 下一圈再试
                            self._sync(b)
                            await self._decide_snapshot_turn(b, "重同步后")   # 若正轮到我 → 补决策
                        else:
                            self._needs_resync = True
                    except Exception:  # noqa: BLE001
                        pass
                # 摄入：SSE notify 驱动（不挂长轮询）——等 notify 唤醒或兜底超时，再短拉增量。
                # 服务端限的是“并发在飞请求(>~8 即 429)”，10 桌各挂长轮询必超；短 GET 并发≈0。
                if self._sse_ingest:
                    if self._await_new_round:
                        # ★ 局间专用：挂长轮询等"发牌唤醒"（门户 §2.1），别等 notify（发牌不推帧）。
                        # 否则 5s 兜底一到才去拉，新局第一手已经晚了 → 3s 出牌窗被代打。
                        try:
                            self._note_arm()
                            res = await self._poll(self.cursor)
                        except ApiError as e:
                            if e.status in (0, 429):
                                await asyncio.sleep(0.2)
                                continue
                            raise
                        t_ret = time.monotonic()
                        self._t_poll_return = t_ret
                        snap = res.get("snapshot") or {}
                        if snap:
                            await self._advance_cursor(res.get("seq"), "批次内快照")
                            b = Board(snap)
                            self._sync(b)
                            await self._decide_snapshot_turn(b, "批次内快照")
                        self._probe_add("apply", (time.monotonic() - t_ret) * 1000.0)
                        continue
                    # 只在「本地 cursor 落后于 SSE 水位」时才需要拉；否则等帧/兜底，不空拉。
                    _waited = False
                    if self.cursor >= self._wake_seq:
                        try:
                            await asyncio.wait_for(self._wake_ing.wait(), timeout=5.0)
                        except asyncio.TimeoutError:
                            pass
                        self._wake_ing.clear()
                        _waited = True
                    if _waited and _INGEST_COALESCE_MS > 0:
                        # ★ Phase 1.4 合并：刚从静止被唤醒 ⇒ 再等一小会，让同一波里的后续事件
                        #   一起被这一次拉取带回（`/state?seq=N` 本来就返回 N 之后的**全部**事件）。
                        #   **只在这种"本来就在等"的情况下合并**：已经落后（cursor<wake_seq）
                        #   说明手上有积压，立刻拉，绝不额外加延迟。
                        await asyncio.sleep(_INGEST_COALESCE_MS / 1000.0)
                    if _INGEST_QUIET_DEFER and self._quiet_deferrable():
                        # ★ 2026-10-08 R5：吃窗相位的"静默合并"（见 `_INGEST_QUIET_DEFER`）。
                        #   本次唤醒只可能承载 `timeout{window:"chi"}`（吃窗关），而那条在代码里的
                        #   **唯一效应**是 `_close_window()` —— 本地 `_win_phase_now()` 有同一结论。
                        #   睡到吃窗关之后（`_win_deadline + _QUIET_MARGIN`）再拉，与下一条事件
                        #   合并成一次 GET。**不损失时序**：合并点 T+2 正是下一家的最早可动作时刻，
                        #   那些事件还要再过一整个摄入延迟才到我们手上。
                        self._n_quiet_skip += 1
                        await asyncio.sleep(self._quiet_remaining())
                        continue
                    # ★ R8：本次拉取「已知有新闻」吗？判据就是 notify 水位 —— `_wake_seq` 由
                    #   `_notify_loop` 推进，`cursor < _wake_seq` = 服务端说了有新事件而我们还没拿到。
                    #   开关关着时 `_ingest_poll_timeout` 恒返回缺省 1.5s ⇒ 与今日行为一致。
                    _known = self.cursor < self._wake_seq
                    self._n_ingest_poll += 1
                    if _known:
                        self._n_known_poll += 1
                        # 起点**跨这次失败重试保持**（第一次失败不清零）⇒ `known_fetch` 量的是
                        # "从服务端说有新闻 到 内容真到手"的全长，而不是"最后一次成功那一下"。
                        if self._known_t0 is None:
                            self._known_t0 = time.monotonic()
                    res = await self._poll_short(self.cursor,
                                                 timeout=_ingest_poll_timeout(_known))
                    if res is None:
                        # 短拉 429/超时：**指数退避** 0.2→0.4→0.8 封顶 1s。
                        # 旧实现固定睡 0.1s 再重试 —— 落后时（cursor < wake_seq）会连着被 429、
                        # 每 0.1s 再打一次，形成重试风暴（实测 429 涨到 ~20/分钟、rps1s 贴住 15 上限）。
                        # ⇒ 但"落后时退避"本身就是把两种失败混为一谈（见 `_INGEST_KNOWN_NEWS` 段）：
                        #   **已知有新闻时退避不增长**（固定 50ms），兜底空拉才走指数。
                        # ★ **计数不受开关控制**：`_ingest_retry_plan` 的第三位在开关关着时
                        #   恒 False（它描述的是"要不要改行为"），若用它计数，基线臂就会
                        #   把「已知有新闻的失败」恒报成 0 —— 那正是对照组最需要的那一列
                        #   （R8 首轮基线臂就踩了这个，见 `_PROBE_WINDOW` 的说明）。
                        #   计数只认事实：本次拉取**是不是**「已知有新闻」。
                        _sleep, self._short_back, _ = _ingest_retry_plan(
                            _known, self._short_back)
                        if _known:
                            self._known_miss += 1
                        await asyncio.sleep(_sleep)
                        continue
                    self._short_back = 0.0
                    if self._known_t0 is not None:
                        # 内容到手 → 收一次"已知有新闻"的获取全长（含中间所有失败与退避）。
                        self._probe_add("known_fetch", (time.monotonic() - self._known_t0) * 1000.0)
                        self._known_t0 = None
                    if self._win_phase:
                        # R5：本窗口内的第 N 次拉取（`_open_window` 已把弃牌那一拉记成 1）。
                        self._win_polls += 1
                else:
                    # ★ 流水线重武装（2026-09-12，M10 碰窗专项）：
                    #   下一轮长轮询**在处理本批事件之前**就已经挂上了（见下方"先挂后处理"），
                    #   这里直接消费。否则"处理本批（决策 p90≈430ms）+ 错峰 jitter(0~0.38s)"
                    #   这段时间本桌没有长轮询挂着 —— 期间别人打出的牌要等我们重挂才收到，
                    #   1s 的碰窗必失守（实测碰成率 71.9% vs 吃 91.9%）。
                    if prefetch is not None:
                        _p = prefetch
                        prefetch = None
                        try:
                            res = await _p
                        except ApiError as e:
                            # 预取任务也要走同一套容错：它是在"先挂后处理"时发出的，
                            # 若当时 429/断网，异常会在 await 这里才冒出来。
                            if e.status in (0, 429):
                                log.warning("[%s] %s 预取长轮询 %s，%s",
                                            self.cfg.role, self.gid,
                                            "网络中断" if e.status == 0 else "429（不重试）",
                                            "0.2s 后重挂" if e.status == 0 else "立刻重挂")
                                # ★ R10：429 **不睡**（`_poll` 已 `max_429_retries=0`）——
                                #   下一次 poll 会把内容全带回来，节奏交给严格桶；睡 0.2s
                                #   只是白瞎 0.2s。网络中断才让路。
                                await asyncio.sleep(0.2 if e.status == 0 else 0.0)
                                continue
                            raise
                    else:
                        # 长轮询重挂前错峰：把 10 桌的同拍突发摊平（预防 429；兜底见 http.py 的 429 退避）
                        await asyncio.sleep(self._jitter())
                        try:
                            self._note_arm()
                            res = await self._poll(self.cursor)
                        except ApiError as e:
                            if e.status in (0, 429):
                                # 429/网络抖动：只短暂让路就重挂。节流已由 http.py 的令牌桶 +
                                # 429 退避承担，这里再 sleep 1.5s 等于把这桌多瞎 1.5 秒。
                                log.warning("[%s] %s 轮询 %s，0.2s 后重挂", self.cfg.role, self.gid,
                                            "网络中断" if e.status == 0 else "429 退避耗尽")
                                await asyncio.sleep(0.2 if e.status == 0 else 0.0)
                                continue
                            raise
                t_ret = time.monotonic()
                self._t_poll_return = t_ret
                self._t_batch_recv = t_ret   # 本批**到达**时刻（摄入延迟探针的 recv 时间）
                snap = res.get("snapshot") or {}
                if res.get("finished") or snap.get("phase") == "finished":
                    self.end_scores = snap.get("scores")
                    net = self.end_scores[self.seat] if (self.end_scores
                                                         and 0 <= self.seat < len(self.end_scores)) else None
                    # 终局补拉一次尾巴：实测（2026-09-14 房 a_da573d4789fc）判终局的那次响应
                    # `seq=1491` 比 `cursor=1487` 高、`events` 却是 **0** —— 事件是存在的，
                    # 只是没随这次响应投递。按 cursor 再拉一次增量，把小尾巴（含末局
                    # round_ended）捞回来。这就是「末局对账 0/84」的正解。
                    tail_evs = await self._drain_final_tail()
                    if tail_evs:
                        self._log_final_batch(tail_evs, "poll-tail")
                    self._drain_final_round((res.get("events") or []) + tail_evs)   # 补末轮 round_ended
                    self._log_final_batch(res.get("events"), "poll")
                    self._log_final_res(res, "poll")
                    self._warn_pending_hu_probe("poll 终局")
                    log.info("[%s] %s 终局 seat=%d 我净=%s 积分=%s",
                             self.cfg.role, self.gid, self.seat, net, self.end_scores)
                    self.policy.on_game_end(self.gid, {"scores": self.end_scores,
                                                       "net": net})
                    if notify_task is not None:
                        notify_task.cancel()
                    if prefetch is not None:
                        prefetch.cancel()
                    return
                if res.get("pending"):
                    # ★ 2026-10-09 R11：**不再随机退避**（原为 `uniform(0.15, 0.9)`）。
                    #   旧注释说"这是已经白等 30s 之后的重挂，不在关键路径上"——**实测不成立**：
                    #   R11 长跑 3 轮的 `poll_gap` **p99 = 748~1118ms**，与那段退避同量级 ⇒
                    #   这桌在"空等回来 → 睡 ~0.5s → 才重挂"这段里**完全没有 poll 在飞**，
                    #   期间别人打的牌收不到；而 25 次副露失败里有 12 次是"提交只有 9~24ms
                    #   仍被拒"（= 我们拿到时就已过窗）。削峰不需要在这里做：严格桶 + `TOTAL_BURST`
                    #   已经能把 10 桌同拍重挂摊平（那才是桶容量的用途）。
                    self._n_pending += 1
                    await asyncio.sleep(0)      # 只让出事件循环，立刻重挂
                    continue
                # ★ 先挂下一次长轮询（用本批水位），**再**处理本批事件 → 处理期间本桌不瞎。
                #   本批事件 seq ≤ res["seq"]，故用新水位重挂不会重收本批。
                if not self._sse_ingest and prefetch is None and not self._needs_resync:
                    self.cursor = res.get("seq", self.cursor)
                    self._note_arm()
                    prefetch = asyncio.create_task(self._poll(self.cursor))
                closed_at = time.monotonic()   # 有真实内容：从此计“处理/决策/复核”时长
                if res.get("snapshot"):
                    await self._advance_cursor(res.get("seq"), "吞牌兜底")
                    b = Board(res["snapshot"])
                    self._sync(b)
                    await self._decide_snapshot_turn(b, "吞牌兜底")   # 吞牌兜底：快照轮到我即决策
                else:
                    await self._apply_events(res.get("events") or [])
                self._probe_add("apply", (time.monotonic() - t_ret) * 1000.0)
                if self._longpoll:
                    # ★ 2026-10-08：纯长轮询模式下**没有 notify 任务**，而吃窗开火原先
                    #   只挂在 notify 那条路上（见下面那行旧注释）⇒ 必须在这里补一次。
                    #   时机比 notify 只早不晚：本批刚处理完（事件已经在手），
                    #   而 `_window_check` 只用**本地相位 + 本地手牌**判、不 GET 快照。
                    await self._window_check()
                # ② 吃窗只由 SSE/notify 侧驱动（_window_check 移到 notify 任务）——主循环批处理
                #    尾部不再查窗，摄入闭环不再被吃窗快照占用；吃可丢、出牌窗口不能丢。
        except GameOverSignal:
            if notify_task is not None:
                notify_task.cancel()
            if prefetch is not None:
                prefetch.cancel()
            # 走到这里说明 game_ended 在本批里；`_apply_events` 已把同批的末局 round_ended
            # 处理完才抛出（见那里的注释）。探针还挂着 = 这批确实没有 round_ended。
            # （原始响应不在这里重复打：`_apply_events` 收到的是 events 列表、没有 res，
            #   宁可少打一条，也不打拼出来的假字段。实测这条路径 334/334 次都没触发过。）
            self._warn_pending_hu_probe("apply 终局")
            self.policy.on_game_end(self.gid, {"scores": self.end_scores})
            return
        finally:
            # ★ 本桌所有子任务必须有归宿（2026-09-14 修）。
            # 旧版只在「正常终局」与 `GameOverSignal` 两处 cancel，而另外两条退出路径
            # 都会把 `notify_task` 孤儿化：
            #   ① 策略抛异常（本夜实测 5 次 `conc 张数须为 13-3M`）直接冒泡出 run()；
            #   ② supervise.py 心跳自愈用 `tk.cancel()`，`CancelledError` 绕过 `except`。
            # 孤儿任务持有 self 引用（对象不回收）并**活到进程结束**，此前的热重连循环
            # 会一直打着连接。铁证：0914 夜場 5 个崩溃点与该夜 /notify 请求数 top5
            # 一一对应（最高 12208 次），第 6、7 名正是冻结期被心跳取消的两桌。
            self._closed = True
            if notify_task is not None:
                notify_task.cancel()
            if prefetch is not None:
                prefetch.cancel()
            if self._chi_task is not None:
                self._chi_task.cancel()
            if self._discard_task is not None:
                self._discard_task.cancel()
            # ★ 探针收工：把没攒够 200 的尾巴抖出来，并**显式**报告零样本。
            #   放 finally 里 ⇒ 崩溃/被取消的桌也留得下数据（那正是最该看的桌）。
            #   每桌各收一次是有意的：探针**每桌一个**，40 张桌 → 40 个小批，体检脚本按
            #   Σover/Σn 与批次 p50 中位数聚合，比"全进程一个大批"更抗单桌异常。
            #   🔴 别改成按进程共用一个探针 —— R1 已经用每桌口径采了数据，换了就不对拍了。
            try:
                self._lat.summary()
                if self._discard_probe_no_ts:
                    # 零样本纪律：量不了的**必须出声**，否则出牌窗效率的样本数会静默缩水，
                    # 看起来"超窗率变好了"其实是分母里把最难的那批抽走了。
                    log.info("[window-eff] %s %s discard 量不了=%d 次"
                             "（局初庄家/吞牌兜底：本次出牌没有自家摸牌事件，无 ts 可锚）",
                             self.cfg.role, self.gid, self._discard_probe_no_ts)
                self._flush_claim_budget()      # 干跑计数的尾巴（<200 的那一截）
                self._flush_claim_skip()        # 「策略不要」计数的尾巴
                if self._n_pending:
                    # ★ R11：长轮询"空等回来"的次数。先前每次都还要睡 0.15~0.9s 才重挂 ⇒
                    #   这段没有 poll 在飞；这个计数就是那个空窗的频率（判据：应尽量接近 0 次/桌·轮）。
                    log.info("[probe] %s %s pending 空等回来 %d 次（重挂前不再退避）",
                             self.cfg.role, self.gid, self._n_pending)
                if _INGEST_QUIET_DEFER:
                    # R5 取证：省掉的拉取次数。**必须打**，否则"需求降了"只能靠 `[req]` 的
                    # 总数倒推，分不清是合并起了作用还是这一轮本来就闲。
                    log.info("[quiet] %s %s 吃窗静默合并：省掉 %d 次拉取",
                             self.cfg.role, self.gid, self._n_quiet_skip)
                if self._poll_miss_n:
                    # ★ R8：把「已知有新闻却拉失败」单独报一次（**零样本也要报**，
                    #   否则跑臂时分不清"这一档没发生"和"这一档没在数"）。
                    log.info("[net-health] %s %s 短拉失败收官：合计 %d，其中"
                             "**已知有新闻** %d（cursor<_wake_seq 却拉不到）",
                             self.cfg.role, self.gid, self._poll_miss_n, self._known_miss)
                # ★ R8 判据仪器收官：`known_fetch` 的分位由 `_probe_add` 打分位窗，
                #   这里补"这一档占摄入端多少"的分母 —— 占比小的话，开关再对也不值得开。
                log.info("[ingest] %s %s 摄入端拉取 %d 次，其中**已知有新闻** %d 次（%.0f%%）",
                         self.cfg.role, self.gid, self._n_ingest_poll, self._n_known_poll,
                         100.0 * self._n_known_poll / max(1, self._n_ingest_poll))
                self._known_t0 = None      # 未完成的那一轮（收桌时还挂着）不计入，避免假样本
                # ★ 冲尾：把每个探针桶里**不满一窗**的样本也打出来。`known_fetch` 每桌
                #   一整轮才 ~120 条，不冲尾就是一行都不打（R8 首轮基线臂的教训）。
                self._probe_flush()
                self.client.clock.check()
            except Exception:  # noqa: BLE001 探针收工绝不能影响收摊
                log.debug("[%s] %s 探针收工异常", self.cfg.role, self.gid, exc_info=True)

    # ---- 快照同步（唯一真相）----
    def _sync(self, board: Board) -> bool:
        if board.seat >= 0:
            self.seat = board.seat
        new_round = board.round_no != self.round_no
        begin = new_round or self._reset_kyoku   # 真服一桌多局：round_ended 后下一局也要重建 trace
        self._reset_kyoku = False
        # 只有**真的换局**（round_no 变了）才清"等新局"标志。局间那份 settled 快照是上一局
        # 的终态（round_no 仍相同），只是走 _reset_kyoku 分支重初始化 —— 不能在这里清，
        # 否则下一步又会退回 notify 长等 5s，新局第一手照样晚。
        if new_round:
            self._await_new_round = False
            # ★ 每**真·换局**打一行 INFO（2026-09-14 加）。
            # 此前局号只出现在 `log.debug`（正常跑批 INFO 级永远不打）与 hu-probe 里，
            # 于是"用户在平台回放里看到第 5 局被代打"这件事**没法与日志对齐** ——
            # 只能靠 `[hu-probe] rN` 的稀疏锚点反推（本次复盘就差 1~2 局说不清）。
            # 注意必须挂在 `new_round` 上：`begin` 还包含 `_reset_kyoku`（上一局的
            # 结算快照，round_no 不变），挂在 begin 上会把同一局打两次。
            log.info("[%s] %s ===== 第 %d 局开始 =====",
                     self.cfg.role, self.gid, board.round_no)
        self.round_no = board.round_no
        # ★ 2026-10-07 修：1006 夜场 5 次「conc 张数须为 13-3M」崩桌的根因闸门。
        #   快照里 **暗牌 + 3×副露** 只可能是 13（待摸）或 14（我方回合/庄家开牌）；实测真服偶发
        #   投递**事务中间态**快照 —— 手牌已减、副露未记（或反之），比合法值少一张。旧写法无条件
        #   `self.hand = list(board.my_hand)`，坏值直接吃进来，下一个 `decide_claim` 的
        #   `shanten(parse(ctx.conc), melds)` 就抛 ValueError → **整桌异常退出 → 重连期间服务端摸切**。
        #   5/5 次崩溃都是"刚好少 1 张"（12 = 13−1，含 9+副露1 = 12），且都紧跟在
        #   `[net-health] … cursor 补拉回 N 条（来源=全量快照）` 之后 —— 即刚吃过一张这种快照。
        #   处置：**手牌/副露不自洽就不采纳**（保留本地那份），告警 + 排重同步去要一张新鲜快照。
        #   重同步有上限（≤3 次），避免服务端持续坏值时打成请求风暴。
        _hn, _mn = len(board.my_hand), len(board.my_melds or [])
        if _hn == 0 or _hn + 3 * _mn in (13, 14):
            self._snap_bad_streak = 0
            self.hand = list(board.my_hand)
            self.melds = board.my_melds or []
        else:
            self._snap_bad_streak += 1
            _bad = (f"[{self.cfg.role}] {self.gid} ⚠快照不自洽(第{self._snap_bad_streak}次)："
                    f"暗 {_hn} + 副露 {_mn}×3 = {_hn + 3 * _mn}（应 13/14）→ 不采纳其手牌/副露，"
                    f"保留本地 暗 {len(self.hand)} 副露 {len(self.melds)}")
            if self._snap_bad_streak <= 3:
                log.warning("%s", _bad)
                self._needs_resync = True
            else:
                log.debug("%s", _bad)
        self.last_drawn = board.drawn_tile or None
        self._pending_draw = False
        self._need_discard = False
        if begin:
            self.catch_discarder = -1
            self._chain = 0                  # 新局：动作链清零
            self._round_t0 = time.monotonic()   # 开局第一手埋点：本局计时/手数起点
            self._my_discards = 0
            self._claimed.clear()
            self._claimed_tile = (-1, "")
            # 换局/局终 → 撤掉出牌兜底表：否则它可能对着已经结束的那一局提交
            self._settle_discard()
            self._close_window()
            self._want_chi = None
            self._booked.clear()
            self._pub_self_booked.clear()
            # 局初干净快照才启用 mortal 记录流：无副露且暗牌 13 张（庄家 14 张的“首摸”不在事件
            # 流里，无法自洽重构 → 不启用，该局 smart4 自动 = smart3）。
            self._dealer = board.dealer if board.dealer >= 0 else self.seat
            self._last_disc_actor = -1
            self._last_disc_tile = ""
            self._last_self_draw = None
            # ★ 2026-10-07：换局必须把"这一手出牌的计时起点"清掉。
            #   `_lat_draw_ts` / `_pending_since` 都只在**自家 `tile_drawn` 事件**里赋值，
            #   而局初第一手（庄家）与「吞牌兜底」快照路径**没有摸牌事件** ⇒ 若不清，
            #   它们会拿着**上一局**的 ts 去算延迟，凭空造出 5 秒级的"超窗"
            #   （R17 实测：`弃牌提交距摸牌 5240ms` 归因只有 `决策 32ms + POST 67ms`，
            #    剩余 5.1s 全在镜头之外 —— 那 5.1s 就是轮间空档）。
            #   清掉之后这类出牌会在 `_discard_probe_no_ts` 里**显式计数**，不再冒充超窗。
            self._lat_draw_ts = None
            self._pending_since = None
            if not (board.my_melds or []) and len(self.hand) == 13:
                self._initial13 = list(self.hand)
                self._tr = []
                self._tr_ok = True
            else:
                self._initial13 = []
                self._tr = []
                self._tr_ok = False
            log.debug("[%s] %s 第 %s 局，暗 %d 副露 %d (mortal_trace_ok=%s)",
                      self.cfg.role, self.gid, board.round_no, len(self.hand),
                      len(self.melds), self._tr_ok)
            if os.environ.get("HZ_MORTAL_DEBUG"):
                sys.stderr.write(
                    f"[mortal-net] {self.cfg.role} {self.gid} r{board.round_no} "
                    f"new_round dealer={self._dealer} hand={len(self.hand)} "
                    f"melds={len(self.melds)} tr_ok={self._tr_ok}\n")
                sys.stderr.flush()
        else:
            # 中途快照对齐（吃窗口重试/hu 复核/409）不一定代表漂移：仅当本地记账与权威手牌
            # 不一致（真漂移）才停用 trace，避免“一吃一碰就整局 no-trace”误杀 mortal 咨询。
            same = (sorted(str(x) for x in self.hand)
                    == sorted(str(x) for x in (board.my_hand or []))
                    and len(self.melds) == len(board.my_melds or []))
            if not same:
                self._tr_ok = False
        self._wall_rem = int(board.wall_remaining or 0)
        self._wall_anchor = self._wall_rem          # ★ 每次快照都重锚（快照是新鲜的）
        self._wall_consumed = 0
        self._own_draw_pending = 0                  # 快照含当下所有摸牌 → 欠账清零
        self._baotou = bool(board.baotou)
        # 「已亮出」计数按快照重建（副露恒精确；牌河在快照带 `discards` 时同样精确）。
        # 放在 `begin` 分支**之后**：换局时不能简单清零（见 `_rebuild_pub` 的说明）。
        self._rebuild_pub(board)
        self._meld_cnt = [len(board.melds_of(s)) for s in range(4)]
        # 服务端 `god.chain_count`（指南 §2.1：本人动作链，飘/杠累计、断链清零）是权威值；
        # 快照里有该键就覆盖本地记账（本地只在两次快照之间兜底）。
        _god = board.raw.get("god") if isinstance(board.raw, dict) else None
        if isinstance(_god, dict) and "chain_count" in _god:
            self._chain = int(_god.get("chain_count") or 0)
        return begin

    def _live_wall(self) -> int:
        """**活墙** ＝ 最后一次快照的墙 − 此后**牌墙消耗量**（=`wall_delta` 的累计，夹到 ≥0）。

        这里减的是**总摸牌数**（由可见的弃牌/吃碰/杠事件推出来，见 `wall_delta`），
        不是自己的摸牌数 —— 后者是真服私有事件流下唯一可见的摸牌，只占 1/4。
        每 `_WALL_RESYNC_DRAWS` 张消耗量拉一次全量快照重锚（也顺带校正丢事件的漂移）。
        """
        return max(0, self._wall_anchor - self._wall_consumed
                   - self._own_draw_pending)


    def _is_dealer_turn(self, board: Board) -> bool:
        return (board.phase == "draw" and board.turn == self.seat
                and self.seat >= 0 and len(self.hand) >= 13)

    # ---- 事件 ----
    def _remove_one(self, tile: str) -> bool:
        """从暗牌摘掉一张（自家弃牌回声 / 副露消耗）。返回**是否真摘到**。

        摘不到 = 本地手牌已经和事件流错位（快照把牌带走、或同一条事件重复投递）。
        原来这里静默 `pass`，错位只能等到 `decide_claim` 抛 `ValueError` 才暴露
        （2026-10-06 夜场 5 次崩桌）——现在让调用方看得见并排一次重同步。
        """
        try:
            self.hand.remove(tile)
        except ValueError:
            return False
        return True

    # ---- smart4(mortal) 自视角记录 ----
    def _rec_draw_self(self, tile: str):
        if self._tr_ok:
            self._tr.append(("draw", self.seat, parse([tile])[0]))

    def _rec_discard(self, seat: int, tile: str, tsumogiri: bool):
        if self._tr_ok:
            self._tr.append(("discard", seat, parse([tile])[0], bool(tsumogiri)))

    def _count_meld(self, ev):
        """按座位累计**副露副数**（v5 §4 的 k1 追爆头门要用）。

        **补杠（`gang_bu`）不另计一副** —— 它是把已有的碰升格成杠，副露数不变
        （与 `engine.state.apply_gang(..., "bu")` "替换 peng 而非新增" 同口径）。
        chi / peng / gang_an / gang_ming 各 +1。与 `_pub` 同生命周期（换局/局终一起清）。
        """
        seat = ev.get("seat", -1)
        if not (0 <= seat < 4):
            return
        if ev.get("type") == "gang" and (ev.get("data") or {}).get("kind") == "bu":
            return
        self._meld_cnt[seat] += 1

    def _rec_meld_ev(self, ev):
        """把副露广播（自己/他家）录进记录流；target=最近一张同牌出牌者。"""
        if not self._tr_ok:
            return
        seat = ev.get("seat", -1)
        etype, tile = ev.get("type"), ev.get("tile")
        data = ev.get("data") or {}
        if not tile:
            return
        if etype == "peng":
            self._tr.append(("peng", seat, self._last_disc_actor, parse([tile])[0]))
        elif etype == "chi":
            consumed = [x for x in (data.get("tiles") or []) if x != tile]
            self._tr.append(("chi", seat, self._last_disc_actor, parse([tile])[0],
                             tuple(parse(consumed))))
        elif etype == "gang":
            kind = data.get("kind", "ming")
            tid = parse([tile])[0]
            if kind == "an":
                self._tr.append(("gang_an", seat, tid))
            elif kind == "bu":
                self._tr.append(("gang_bu", seat, tid))
            else:  # ming
                self._tr.append(("gang_ming", seat, self._last_disc_actor, tid))
        if seat == self.seat:
            self._last_self_draw = None      # 副露后出牌非“摸切”

    async def _apply_events(self, evs):
        self._pending_draw = False
        self._need_discard = False
        if evs:
            self._last_event_at = time.monotonic()   # 视野新鲜度（见 _decide_snapshot_turn 的日志）
        for ev in evs:
            self.cursor = max(self.cursor, ev.get("seq", 0))
            etype, seat = ev.get("type"), ev.get("seat", -1)
            tile = ev.get("tile")
            # ★ 摄入延迟探针：**必须在任何 return/continue 之前**，否则漏采的恰是慢批
            #   （慢批更容易走到异常分支）。开窗的那两类单列一桶——它们才是吃窗口的元凶。
            _now_ev = time.monotonic()
            _recv = self._t_batch_recv
            if _recv is None or (_now_ev - _recv) > 5.0:
                _recv = _now_ev          # 陈旧/缺失 → 退化为"就是现在到的"，别算出荒唐数
            _lag = self._lat.note_event(
                ev, _recv,
                has_window=((etype == "tile_drawn" and seat == self.seat)
                            or (etype == "tile_discarded" and seat != self.seat)))
            if _lag is not None and etype == "tile_drawn" and seat == self.seat:
                # Phase 2.3 的 `L` 样本：**自家摸牌**的摄入延迟（正是吃掉出牌窗的那一段）。
                self._draw_lag_ms.append(_lag)
                # ★ 本次摸牌的实测延迟，供兜底定时器扣起点（见 `_arm_discard_timer`）。
                #   再加上"本批到达 → 处理到这一条"的批内耗时：`_lag` 量到的是**批到达**为止，
                #   而我们是在批内更晚的时刻才挂表的。这段通常只有几十毫秒，但既然是白算的，
                #   就没理由留给它一个系统性偏乐观的误差。
                self._cur_draw_lag_ms = _lag + max(0.0, _now_ev - _recv) * 1000.0
            # 牌墙消耗量（活墙的本地递减；只认**可见**事件，见 `wall_delta`）。
            # 每 `_WALL_RESYNC_DRAWS` 张消耗就拉一次全量快照重锚（低频，防 429 + 校正漂移）。
            _wd = wall_delta(ev)
            if _wd:
                self._wall_consumed += _wd
                if (_wd > 0 and _WALL_RESYNC_DRAWS
                        and self._wall_consumed % _WALL_RESYNC_DRAWS == 0):
                    self._needs_resync = True
            if seat < 0:
                if etype == "game_ended":
                    self.end_scores = (ev.get("data") or {}).get("scores")
                    self._log_final_batch(evs, "apply")
                    raise GameOverSignal()
                continue
            if etype == "round_ended":
                self._on_round_ended(ev)
            elif etype == "tile_drawn":
                if seat == self.seat and tile:
                    self._dec_seq = ev.get("seq", -1)   # 本次决策由这张摸牌触发（对账用）
                    self._lat_draw_ts = ev.get("ts")    # 出牌窗预算的计时起点（服务器 ts）
                    # 本地算爆头听（摸前）：不依赖服务端 god.baotou（真服偶发没置 True → 摸真牌被追爆头误拒）
                    if tile != _BAI_CODE:
                        from hzbot.engine.eval_hand import win_any_draw  # noqa: PLC0415
                        self._baotou = win_any_draw(parse(self.hand), self.melds)
                    self.hand.append(tile)
                    self.last_drawn = tile
                    self._last_self_draw = tile
                    self._own_draw_pending += 1          # 这张还没进 consumed（见其定义处）
                    self._pending_draw = True
                    self._pending_since = time.monotonic()   # 本轮摸牌待行动起点
                    self._arm_discard_timer(self._cur_draw_lag_ms)  # ★ 兜底：绝不把出牌权让给服务端
                    self._rec_draw_self(tile)
            elif etype == "tile_discarded":
                if tile:
                    # 自家弃牌若已"提交成功即记账"，这里只消账、不重复计（见 _pub_add_self_discard）
                    if not (seat == self.seat and self._pub_consume_self_discard(tile)):
                        self._pub_pond[tile] += 1   # 这张已亮出（进牌河）
                        self._pub[tile] += 1
                if seat == self.seat:
                    self._my_discards += 1        # 本局第几手（含被代打的），供开局埋点
                if seat == self.seat and not self._await_self_discard:
                    # 没提交过弃牌却被服务端“打出”我们的牌 → 代打（响应超时）。打现场：
                    now = time.monotonic()
                    wait_ms = int((now - self._pending_since) * 1000) if self._pending_since else -1
                    plan_ms = self._plan_ms
                    in_plan = (self._plan_start is not None)
                    hand_now = "".join(ids2codes(sorted(parse(self.hand))))
                    # 近似“该胡没胡”：若代打张补回本地手即成胡（本地可胡但没来得及提交）
                    pre = list(self.hand) + ([tile] if tile else [])
                    would_hu = win_from_state(parse(pre), self.melds)
                    # 开局第一手 = 本局我方第 1 手，且**没有摸牌事件**（庄家 14 张起手，
                    # 走 `_decide_snapshot_turn`）。单独打一个可 grep 的标记，别和
                    # 普通摸牌后超时混在一个计数里。
                    opening = (self._my_discards == 1 and wait_ms < 0)
                    if opening:
                        log.warning("[%s] %s ⚠【开局第一手被代打】庄家=%s 本局已过 %.0fms; "
                                    "手=%s; 若含代打张可胡=%s",
                                    self.cfg.role, self.gid, self._dealer == self.seat,
                                    (now - self._round_t0) * 1000.0 if self._round_t0 else -1.0,
                                    hand_now, would_hu)
                    log.warning("[%s] %s 疑似服务端代打：我方未提交却被打出 %s "
                                "(r%d; 距摸牌 %.0fms; 第%d手; 庄家=%s; 本局已过 %.0fms; "
                                "决策耗时 %.0fms; 决策线程在跑=%s; last=%s; "
                                "手=%s; 若含代打张可胡=%s)",
                                self.cfg.role, self.gid, tile, self.round_no,
                                wait_ms, self._my_discards, self._dealer == self.seat,
                                (now - self._round_t0) * 1000.0 if self._round_t0 else -1.0,
                                plan_ms, in_plan,
                                getattr(self, "_last_act", None), hand_now, would_hu)
                    self._pending_since = None
                    self._plan_start = None
                if seat == self.seat:
                    self._pending_since = None
                    self._await_self_discard = False
                    self._settle_discard()   # ★ 自家弃牌事件落地 → 撤兜底表（否则它会再自出一张）
                tsumogiri = (seat == self.seat and tile and tile == self._last_self_draw)
                self._rec_discard(seat, tile, tsumogiri)
                self._last_disc_actor = seat
                self._last_disc_tile = tile or ""
                if tile == _BAI_CODE:
                    self.catch_discarder = seat
                elif self.catch_discarder == seat:
                    self.catch_discarder = -1  # 白打出者再出牌 → 抓打圈结束
                if seat == self.seat:
                    if tile and not self._remove_one(tile):
                        # ★ 2026-10-07 加（1006 夜场崩桌的诊断灯）：自家弃牌回声却摘不到那张牌
                        #   = 本地暗牌已与事件流错位。以前静默吞掉，错位要等到下一次
                        #   `decide_claim` 的 `shanten` 抛 `conc 张数须为 13-3M` 才炸（整桌退出重连，
                        #   重连期间服务端摸切）。这里显式告警 + 排一次重同步，把状态拉回权威快照。
                        log.warning("[%s] %s ⚠自家弃牌回声摘不到牌：弃 %s；本地暗 %d 张=%s；副露 %d "
                                    "→ 排重同步",
                                    self.cfg.role, self.gid, tile, len(self.hand),
                                    "".join(ids2codes(sorted(parse(self.hand)))), len(self.melds))
                        self._needs_resync = True
                    self._own_draw_pending = 0           # 恒等式已把这次摸牌计进去
                    self._pending_draw = False
                    self._need_discard = False
                    self._last_self_draw = None
                    self._close_window()      # 自己出牌 → 任何响应窗都已结束
                    # 本地链路记账（快照 `god.chain_count` 覆盖）：
                    # 爆头圈切白（切后仍任意即胡）= 飘 → 链 +1；打出其它任何牌 → 链断清零。
                    if tile:
                        try:
                            from hzbot.engine.eval_hand import win_any_draw  # noqa: PLC0415

                            if (tile == _BAI_CODE
                                    and win_any_draw(parse(self.hand), self.melds)):
                                self._chain += 1
                            else:
                                self._chain = 0
                        except Exception:                             # noqa: BLE001
                            self._chain = 0
                else:
                    # 他人出牌：先本地开响应窗（碰窗走满→吃窗），再考虑吃/碰/明杠
                    self._lat_win_ts = ev.get("ts")   # 碰/吃窗预算的计时起点（服务器 ts）
                    self._open_window(seat, tile, _recv, _lag)   # 锚到**服务端弃牌时刻**
                    await self._try_claim(ev)
            elif etype in ("chi", "peng", "gang"):
                self._count_meld(ev)
                self._rec_meld_ev(ev)
                self._reveal_meld(ev)   # 各家副露都会亮牌（影响绝张判断）
                if seat == self.seat:
                    self._own_draw_pending = 0          # 我方副露这一手没摸牌（杠后补摸会另置）
                    self._dec_seq = ev.get("seq", -1)   # 自家副露 → 随后那次强制弃张的对账锚
                if seat == self.seat and etype == "gang":
                    self._chain += 1     # 杠 = 动作链 +1（本地记账；快照有 chain_count 时被覆盖）
                if seat == self.seat:
                    key = (self.round_no, etype, tile)
                    if self._booked.get(key, 0) > 0:
                        self._booked[key] -= 1      # 提交时已乐观记账 → 回声不重复扣牌
                        if self._booked[key] <= 0:
                            del self._booked[key]
                    else:
                        self._book_meld(ev)
                else:
                    self._close_window()      # 别人先副露 → 本窗作废
                    self._want_chi = None
            elif etype == "timeout":
                # 服务端权威的窗口相位信号（§2.1 事件流）——不吃额度、不靠本地时钟猜时长。
                d = ev.get("data") or {}
                if d.get("kind") == "response" and self._win_phase:
                    if d.get("window") == "peng":
                        # 碰窗走满（服务端发出）→ 吃窗此刻开启；不再等本地 PengTimeoutSec 走满
                        self._win_phase = "response_chi"
                        _, chi = self._win_secs()
                        self._win_deadline = time.monotonic() + chi
                        if self._want_chi is not None:
                            self._chi_src = "权威"   # 取证：服务端亲口给的窗沿开的枪
                            await self._window_check()
                    elif d.get("window") == "chi":
                        self._close_window()  # 吃窗也走满 → 关
                        self._want_chi = None
        # 结算本批的行动义务
        if self._need_discard:
            self._need_discard = False
            if _BATCH_BG_DECIDE:
                self._spawn_decide(_Turn(self.hand, None, False, self.melds, seq=self._dec_seq))
            else:
                await self._decide(_Turn(self.hand, None, False, self.melds, seq=self._dec_seq))
        elif self._pending_draw and self.last_drawn:
            self._pending_draw = False
            _t = _Turn(self.hand, self.last_drawn,
                       self.catch_discarder >= 0, self.melds, seq=self._dec_seq)
            if _BATCH_BG_DECIDE:
                self._spawn_decide(_t)
            else:
                await self._decide(_t)

    def _reveal_meld(self, ev):
        """各家副露都会亮牌：更新已亮出计数（供“绝张/还有剩余”判断）。"""
        etype, tile = ev.get("type"), ev.get("tile")
        data = ev.get("data") or {}
        if etype == "peng" and tile:
            self._pub[tile] += 2          # 河牌已计，这里补手里亮出的 2 张
            self._pub_meld[tile] += 2
        elif etype == "chi":
            for x in data.get("tiles") or []:
                if x != tile:
                    self._pub[x] += 1
                    self._pub_meld[x] += 1
        elif etype == "gang":
            kind = data.get("kind", "ming")
            add = {"an": 4, "ming": 3, "bu": 1}.get(kind, 3)
            if tile:
                self._pub[tile] += add
                self._pub_meld[tile] += add

    # ---- 护七对 / 绝张 判定（碰决策用）----
    def _left_unseen(self, tile: str) -> int:
        """该牌尚不可见的张数（墙内+他家手里）；<=0 = 绝张。"""
        return 4 - self._pub[tile] - self.hand.count(tile)

    def _hand_counts(self) -> Counter:
        return Counter(parse(self.hand))

    def _has_completed_meld(self, c: Counter) -> bool:
        """手中是否已有“成型面子”（自然顺子/刻子；不含以白补的）。"""
        for k, v in c.items():
            if k != BAI and v >= 3:      # 自然刻子（含字）
                return True
        for lo, hi in ((0, 8), (9, 17), (18, 26)):   # 自然顺子
            for i in range(lo, hi - 1):
                if c[i] and c[i + 1] and c[i + 2]:
                    return True
        return False

    def _has_good_shape(self, c: Counter) -> bool:
        """余牌是否存在“好型”：已成型顺子或两面搭子（能靠普通胡推进）。"""
        if self._has_completed_meld(c):
            return True
        for lo, hi in ((0, 8), (9, 17), (18, 26)):
            # 两面搭子：两个连续（23~78；两端各有延伸空间才算两面）
            for i in range(lo + 1, hi - 1):
                if c[i] and c[i + 1]:
                    return True
        return False

    def _seven_protect(self) -> bool:
        """护七对：门清且处于好七对形态（与 strategy/seven.seven_committed 同口径）。"""
        if self.melds:
            return False  # 已副露 → 不可能七对
        from hzbot.strategy.seven import seven_committed, seven_guard_on

        return seven_guard_on() and seven_committed(parse(self.hand))

    def _trip_no_white(self) -> bool:
        c = self._hand_counts()
        trips = any(v >= 3 for k, v in c.items() if k != BAI)
        return trips and c.get(BAI, 0) == 0

    def _peng_allowed(self, tile: str) -> bool:
        """护七对规则下的碰许可。"""
        if self._left_unseen(tile) <= 0:
            return False  # 绝张不碰（留补杠/四归一可能）
        if self._seven_protect():
            # 好七对形态默认不碰；例外：有刻子且无白板 → 转普通胡才碰
            return self._trip_no_white()
        return True

    def _book_meld(self, ev):
        """本地记账自己的副露事件（权威）——手/副露变更走共享实现（engine.state），
        sim/net 同一份，避免“补杠漏删 peng”这类两套实现漂移。"""
        from hzbot.engine import state as _state  # noqa: PLC0415

        etype, tile = ev.get("type"), ev.get("tile")
        data = ev.get("data") or {}
        tiles = data.get("tiles") or []
        ok = True
        if etype == "peng":
            if tile:
                ok = _state.apply_peng(self.hand, self.melds, tile)
            self._need_discard = True
        elif etype == "chi":
            used = [t for t in tiles if t != tile]  # 河牌不来自手
            ok = _state.apply_chi(self.hand, self.melds, tile, used,
                                  run_tiles=tiles or [tile])
            self._need_discard = True
        elif etype == "gang":
            kind = data.get("kind", "ming")
            if tile:
                ok = _state.apply_gang(self.hand, self.melds, tile, kind)
            # 杠后服务端补摸 tile_drawn → 不在此处出牌
            self._need_discard = False
        else:
            log.warning("[%s] %s 未识别副露事件 %s", self.cfg.role, self.gid, ev)
        if not ok:
            # 手牌里没有该副露要付的牌 = 本地账已经和"这一次副露"对不上。
            # 继续下去手会比 14-3M 长（付 2 张只删掉 0~1 张），之后 shanten 直接抛
            # `conc 张数须为 13-3M`。这里必须响：它是"哪条路径把账写坏"的唯一线索。
            log.error("[%s] %s 副露记账对不上：%s %s 手=%s 副露=%s 事件=%s",
                      getattr(self.cfg, "role", "?"), getattr(self, "gid", "?"), etype, tile,
                      "".join(ids2codes(sorted(parse(self.hand)))),
                      ";".join(f"{m.get('kind')}:{''.join(m.get('tiles') or [])}"
                               for m in self.melds) or "-", ev)
            self._needs_resync = True

    def _meld_key(self, action: dict) -> tuple:
        return (self.round_no, action.get("action"), action.get("tile"))

    def _reserve_meld_echo(self, action: dict) -> tuple:
        """**提交之前**先占住"回声消账位"，返回 key 供失败时撤销。

        必须早于 `await self._submit(...)`。`_submit` 是 await，期间主摄入循环会继续
        跑 `_apply_events`；它判断"这条副露回声要不要本地记账"**只看 `_booked`**。
        旧顺序是「先 await 提交 → 成功后才记 `_booked`」，于是回声若抢在提交返回前被
        消费掉，就**记了两遍**：melds 多一条、手却只减了一次 → 手比 14-3M 长 3 张。
        实测铁证：0914 夜場 33 条「手长异常」的副露里都带一条**只有两张的 `chi:XXYY`**
        —— 那正是第二次（乐观）记账写下的形态（服务端回声写的是三张）。
        """
        key = self._meld_key(action)
        self._booked[key] = self._booked.get(key, 0) + 1
        return key

    def _release_meld_echo(self, key: tuple) -> None:
        """提交失败 → 撤销占位（没占上就是 no-op）。"""
        if self._booked.get(key, 0) > 0:
            self._booked[key] -= 1
            if self._booked[key] <= 0:
                del self._booked[key]

    def _book_meld_optimistic(self, action: dict):
        """吃/碰提交成功即本地记账（*不等*权威回声）。

        出牌窗只有 DiscardTimeoutSec(3s)，而回声走事件摄入常滞后 1~2s（实测吃后 2s 才到）——
        等回声再出牌会把窗口耗光、被服务端代打。提交返回 200 即服务端已执行（协议 §2.1
        「合法即执行」），此刻本地按同一份 `_book_meld` 记账是安全的；回声到达时按
        `_booked` 跳过重复记账。

        **注意顺序**：`_booked` 的占位由调用方在 `_submit` **之前**
        `_reserve_meld_echo()`，本函数只做本地记账 —— 见那里的说明。
        """
        etype, tile = action.get("action"), action.get("tile")
        self._book_meld({"type": etype, "tile": tile,
                         "data": {"tiles": action.get("tiles") or []}})

    async def _discard_after_meld(self):
        """副露成功后立刻出牌（不等回声）。打不通时同样有 3s 窗，也要挂兜底表。"""
        if self._need_discard:
            self._need_discard = False
            self._arm_discard_timer()
            await self._decide(_Turn(self.hand, None, False, self.melds))

    # ---- 吃碰杠决策（他人出牌）----
    def _visible34(self) -> list[int]:
        """把 code 键的 _pub 计数转成 34 维（claim/gang 决策 ctx 用）。"""
        return [self._pub[c] for c in _ALL_CODES]

    # ---- 「已亮出」计数的重建（可见牌口径的唯一真源 = 快照）----
    def _rebuild_pub(self, board: Board) -> None:
        """用**快照**重建 `_pub` 的副露部分（恒可重建）与牌河部分（快照带 `discards` 时）。

        口径（与 `replay_compare` 的真值、sim 的 `pub` 一致）：
            visible[t] = Σ 四家牌河里的 t + Σ 四家副露里的 t
        （被吃/碰/杠拿走的那张河牌会从牌河里消失、出现在副露里 → 只算一次。）

        ⚠️ **不要在换局时 `_pub.clear()` 了事**：`round_ended`（事件）已经清过一次，而回填
        可能把新局的事件**先于**新局快照投递进来 —— 此时再 clear 就会把新局已计入的亮牌抹掉
        （实测 2026-10-03：重连那次 b0 第2局第一手 `可见={}`，真值已有 1 张东）。所以这里
        只做**重建**，不做清零；牌河部分在缺字段时保持事件累加值。
        """
        meld = Counter()
        for s in range(4):
            for md in board.melds_of(s):
                for t in (md.get("tiles") or []):
                    meld[t] += 1
        self._pub_meld = meld
        has_discards = isinstance(board.raw, dict) and "discards" in board.raw
        if has_discards:
            pond = Counter()
            for s in range(4):
                for t in board.discards_of(s):
                    pond[t] += 1
            self._pub_pond = pond
        elif self._pub_discards_field is None:
            log.warning("[%s] %s 快照**不含** `discards` 字段 → 牌河只能靠事件累加"
                        "（游标跳号丢事件时会少算；副露部分仍按快照精确重建）",
                        self.cfg.role, self.gid)
        if self._pub_discards_field is None:
            self._pub_discards_field = bool(has_discards)
            if has_discards:
                log.info("[%s] %s 快照含 `discards` → 每次同步精确重建「已亮出」计数",
                         self.cfg.role, self.gid)
        self._pub = self._pub_pond + self._pub_meld

    def _pub_add_self_discard(self, tile: str) -> None:
        """自家弃牌**提交成功即记账**（不等回声）：回声被游标吞掉也不会少算。

        对应地在 `_apply_events` 收到自家 `tile_discarded` 时按 `_pub_self_booked` 消账。
        """
        if not tile:
            return
        self._pub_pond[tile] += 1
        self._pub[tile] += 1
        self._pub_self_booked[tile] += 1

    def _pub_consume_self_discard(self, tile: str) -> bool:
        """自家弃牌回声到达：若提交时已记账 → 消账并返回 True（调用方**不要**重复计）。"""
        if tile and self._pub_self_booked.get(tile, 0) > 0:
            self._pub_self_booked[tile] -= 1
            if self._pub_self_booked[tile] <= 0:
                del self._pub_self_booked[tile]
            return True
        return False

    def _claim_ctx(self, ev, tile_code):
        """副露窗口决策 ctx（口径=sim/game，策略统一 consume）。"""
        from hzbot.strategy.claim import ClaimCtx

        return ClaimCtx(
            conc=tuple(self.hand), melds=tuple(self.melds),
            tile=parse([tile_code])[0], visible=tuple(self._visible34()),
            wall_remaining=self._live_wall(), tail=self._tail_for_ev,
            catch_play=self.catch_discarder >= 0,
            up_player=((ev.get("seat", -1) + 1) % 4 == self.seat),
            chi_count=sum(1 for md in self.melds if md.get("kind") == "chi"),
            is_dealer=(self._dealer == self.seat),
        )

    def _gang_ctx(self, turn: _Turn, cands):
        from hzbot.strategy.claim import GangCtx

        return GangCtx(
            conc=tuple(turn.my_hand), melds=tuple(turn.melds),
            visible=tuple(self._visible34()),
            wall_remaining=self._live_wall(), tail=self._tail_for_ev,
            catch_play=turn.catch_play, candidates=tuple(cands),
        )

    async def _try_claim(self, ev):
        # claim 段探针（#1）：碰窗只有 1s，要把"决策"与"提交往返"分开量，才知道是谁吃掉了它。
        t_claim0 = time.monotonic()
        if not getattr(self.policy, "claims", False):
            return
        seat = ev.get("seat", -1)
        tile = ev.get("tile")
        if seat == self.seat or not tile:
            return
        if tile == _BAI_CODE:
            return  # 财神不能被吃碰杠
        if self.catch_discarder >= 0:
            return  # 抓打圈内其余玩家不能吃碰明杠
        key = (self.round_no, ev.get("seq", 0))
        if key in self._claimed:
            return
        if len(self.melds) >= 4:
            return
        # ★ 2026-10-07 加的硬闸（防崩桌）：`decide_claim` 第一件事是
        #   `shanten(parse(ctx.conc), melds)`，而它只接受 **恰好 13-3M** 张暗牌。真服偶发投递
        #   事务中间态快照（见 `_sync` 的自洽门）会让本地暗牌少一张 ⇒ 直接 ValueError ⇒ 整桌
        #   异常退出 → 重连期间服务端摸切（1006 夜场 5 次，每次都在 `补拉回…（来源=全量快照）` 后）。
        #   这里宁可不吃这一手副露（一次副露的机会成本）也不崩桌，并排重同步把状态拉回来。
        if len(self.hand) + 3 * len(self.melds) != 13:
            log.warning("[%s] %s ⚠副露决策前手牌不自洽：暗 %d + 副露 %d×3 = %d（应 13）"
                        "→ 不打这一手，排重同步",
                        self.cfg.role, self.gid, len(self.hand), len(self.melds),
                        len(self.hand) + 3 * len(self.melds))
            self._needs_resync = True
            return
        ctx = self._claim_ctx(ev, tile)
        act = self.policy.decide_claim(ctx)     # 决策委托策略（默认=旧口径 碰/明杠）
        if not act:
            # ★ 「策略不要」与「压根碰不了」必须分开（Phase 2.2 三结局分计）：
            #   前者是策略判断（可能错、值得复盘），后者是规则不允许（无信息）。
            #   混在一起就永远看不出"策略是不是把该碰的放过了"。
            if self._claim_was_available(tile):
                self._n_claim_skip += 1
                n = self._n_claim_skip
                if n in (1, 50, 100) or n % 200 == 0:
                    self._flush_claim_skip()
            return
        a = act["action"]
        if a == "chi":
            if not ctx.up_player:
                return                          # 只有上家弃牌可吃（服务端同样强制）
            consumes = list(act.get("consumes") or [])
            # 服务端契约（portal.html §API）：action=chi 时顶层 "tiles" = 从手牌付出的两张；
            # 河牌不必列出（由 tile 给出）；缺省不传由服务端取第一组可行顺子。
            action = {"action": "chi", "tile": tile, "tiles": consumes}
            # 吃窗口在碰/杠窗口之后才由服务端开启；事件即回会过早 → 轮询等 response_chi
            # 且本座在 responding_seats 才提交；窗口关/被别人碰走即放弃（不再 409）。
            log.info("[%s] %s want-chi ev_seat=%s myseat=%s up=%s tile=%s consumes=%s "
                     "手=%s 副露=%s",
                     self.cfg.role, self.gid, seat, self.seat, ctx.up_player,
                     tile, consumes,
                     "".join(ids2codes(sorted(parse(self.hand)))),
                     ";".join(f"{m.get('kind')}:{''.join(m.get('tiles') or [])}"
                              for m in self.melds) or "-")
            self._claimed.add(key)
            # 本地等吃窗（碰窗固定走满后自动开）再提交——相位由窗口状态机推导，不拉快照。
            # ★ 2026-10-09 R15：**同一张弃牌被投递两次时要挡住第二次开窗**。
            #   现场（`logs/ab_r14/B_1`）：
            #     13:53:08 chi 8t 窗沿=1.08 试次=0 ok=**True**    ← 已经吃到了
            #     13:53:08 chi 8t 窗沿=1.09 试次=0 ok=False       ← 同窗又开一次（新 _want_chi）
            #     13:53:08 chi 8t 试次=1 / 试次=2 ok=False        ← 补枪又两发
            #   ⇒ 一个吃窗打 4 枪、3 枪必败，**把枪口径失败率灌水 3~4 倍**
            #   （A/B 两臂枪口径都 ~70%，而净丢口径 A 61.4% / B 35.4% —— 差的就是这堆废枪）。
            #   `_claimed` 的键是 `(round_no, seq)`，dup 事件 seq 不同 ⇒ 挡不住；这里用
            #   **（局号, 牌）** 再加一道：刚成功吃过同一张，就别再为同一张重新开窗。
            _done = getattr(self, "_chi_done", None)
            if _done is not None:
                _dkey, _dt = _done
                if _dkey == (self.round_no, tile) and (time.monotonic() - _dt) < _CHI_DUP_GUARD:
                    log.info("[%s] %s %s 刚成功吃过同一张（%.2fs 内）→ 跳过重复开窗（疑似 dup 事件）",
                             self.cfg.role, self.gid, tile, time.monotonic() - _dt)
                    return
            self._want_chi = {"tile": tile, "key": key, "consumes": consumes}
            self._chi_tries = 0            # 新的吃窗机会 → 补枪额度归零
            self._arm_chi_timer()
            return
        elif a == "gang_ming":
            action = {"action": "gang", "tile": tile}
        else:  # peng
            action = {"action": "peng", "tile": tile}
        if (self._claimed_tile[0] == self.round_no and self._claimed_tile[1] == tile):
            return                     # SSE 窗已 claim 过这张 → 事件批迟到，别重复碰/杠
        if not self._claim_budget_ok(a):
            return                     # Phase 2.2 预算闸：窗内已来不及（默认只计数、不拦）
        self._claimed.add(key)
        # 碰要在提交成功后**立刻**本地记账，所以消账位必须占在 await 之前 ——
        # 否则回声可能抢在提交返回前被消费掉，同一次碰被记两遍（见 _reserve_meld_echo）。
        _resv = self._reserve_meld_echo(action) if a == "peng" else None
        t_dec = time.monotonic()
        ok = await self._submit(action)
        log.info("[claim-probe] %s %s %s tile=%s 决策=%.0fms 提交=%.0fms 全程=%.0fms ok=%s",
                 self.cfg.role, self.gid, a, tile, (t_dec - t_claim0) * 1000.0,
                 (time.monotonic() - t_dec) * 1000.0, (time.monotonic() - t_claim0) * 1000.0, ok)
        if ok:
            self._claimed_tile = (self.round_no, tile)
            log.info("[%s] %s claim %s", self.cfg.role, self.gid, action)
            if a == "peng":                    # 碰后必须出牌：提交成功即记账、立刻决策
                self._book_meld_optimistic(action)
                await self._discard_after_meld()
        else:
            # 碰/杠被拒（实测几乎都是"窗口已关/被别家抢走"）：本座并未形成副露，本地手牌
            # 不变 → **不必重同步**。全量 seq=0 会把 cursor 跳到最新、吞掉期间事件（含自家
            # 摸牌），代价大于收益；真漂移由"出牌 409 的重同步"与局界/落后快照兜底。
            # 措辞避开 "claim {…}" 前缀，免得被指标脚本当成成功 claim 统计。
            if _resv is not None:
                self._release_meld_echo(_resv)
            log.info("[%s] %s %s 被服务端拒绝（跳过重同步）", self.cfg.role, self.gid, action)

    # ---- SSE notify + 本地窗口状态机：吃等碰窗走满再提交，全程不拉 seq=0 快照 ----
    async def _notify_loop(self):
        """订阅 /api/games/{id}/notify：每次状态变更收到 seq 即唤醒（摄入 + 判吃窗）。

        SSE 断开无害：短暂等待后自动重连；主轮询仍负责收事件兜底。

        **退避按"这条流活了多久"决定**（2026-09-14 修）：
        旧版 `sleep(1.0)` 只在 `except` 里，而服务端把 SSE **正常关闭**时
        `aiter_lines()` 是正常结束、不抛异常的 → `while True` 立刻重连，
        实测泄漏出去的任务打出 **~75 条 `/notify` 连接/秒**。
        现在：活得够久（或至少收到过一帧）= 正常生命周期的结束 → 立即重连（
        保住 SSE 的低延迟收益）；活得短 = 连不上 → 指数退避。
        **不要**改用"给流加读超时"来治这个 —— 空闲但健康的流畅达数分钟不发帧
        （推帧清单不含"发牌"），读超时会把好流反复掐断（`ccc393e` 实测重连 5.6×、
        随即被 `4137504` 回退）。缺的是退避，不是超时。
        """
        backoff = 0.0
        while not self._closed:
            t_conn = time.monotonic()
            frames = 0
            try:
                async for frame in self.client.sse_frames(f"/api/games/{self.gid}/notify"):
                    frames += 1
                    if isinstance(frame, dict):
                        self._wake_seq = frame.get("seq", self._wake_seq)
                    self._wake_ing.set()          # 唤醒主循环：立刻短拉增量（SSE 驱动摄入）
                    if self._want_chi is not None:
                        self._chi_src = "通知"   # 取证：SSE 帧唤醒时按**本地相位**判窗开的枪
                        await self._window_check()
            except asyncio.CancelledError:
                raise                             # 本桌收摊：不是"重连"，直接出栈
            except Exception as e:  # noqa: BLE001 SSE 断开/网络抖动：退避后重连
                log.info("[%s] %s notify 断开 %r，退避重连", self.cfg.role, self.gid, e)
            self._notify_reconnects += 1
            alive = time.monotonic() - t_conn
            # 判"健康"只看**活了多久**，不看收没收到帧 —— 实测局末服务端是"推一帧就关流"，
            # 若给"收到过帧"开免退避的口子就会变成热重连：0914 14:21 那轮 b9 桌
            # 在 **2 秒内开了 118 条连接**（每局末每桌都来一次）。缺退避才是 bug。
            if alive >= _SSE_HEALTHY_SECS:
                backoff = 0.0                     # 正常生命周期的结束（服务端换局/关流）→ 立刻重连
                continue
            backoff = min(max(backoff * 2, 0.5), 8.0)   # 秒开秒断 → 指数退避，别打连接风暴
            if self._notify_reconnects == 1 or self._notify_reconnects % 20 == 0:
                log.warning("[%s] %s notify 反复短命（本次 %.1fs 收 %d 帧，累计 %d 次）→ 退避 %.1fs",
                            self.cfg.role, self.gid, alive, frames,
                            self._notify_reconnects, backoff)
            await asyncio.sleep(backoff)

    def _claim_budget_ok(self, kind: str) -> bool:
        """提交预算闸（Phase 2.2）：窗内还来得及吗？来不及就**干跑计数**（默认不拦）。

        判据：`remain = 窗关闭时刻 − 现在`（`_win_deadline` 经 Phase 2.1 锚到**事件到达时刻**后
        才代表服务端真实窗），`need = POST_p50 + 50ms`。`remain < need` ⇒ 这一发注定落在窗外。

        ★ **默认 `HZ_CLAIM_BUDGET=0`：只计数、不跳过。** 为什么先不拦：
          ① 收益很小 —— R1 里 peng 35 次失败全部拦下也只省 35 次 POST，而同一轮有 8991 次请求；
          ② 有代价 —— `p50` 是统计量不是保证，拦掉的里面本来会有能赶上的；
          ③ 更危险的是**它会污染判据** —— 跳过的尝试既不进 `[claim-probe]` 的分子也不进分母，
             超窗率会"凭空变好"。所以先把 `would_skip` 量出来（`[claim-budget-dry]`），
             拿 R2 的真实数字决定要不要真拦。
        """
        if len(self._post_rt_ms) < 8:
            return True
        deadline = self._win_deadline
        if kind != "chi" and self._win_phase == "response_chi":
            # 相位已推进到吃窗 ⇒ `_win_deadline` 被 `_win_phase_now` 改成了**吃窗**截止时刻。
            # 碰/杠要的是**碰窗**截止（早一个 chi）—— 不减回来的话闸门会以为还有富余。
            deadline -= self._win_secs()[1]
        if deadline <= 0.0:
            return True                # 本地没开窗（事件驱动路径）⇒ 无预算可算，不拦
        need = _pct(self._post_rt_ms, 0.50) / 1000.0 + 0.05
        remain = deadline - time.monotonic()
        if remain >= need:
            return True
        self._n_claim_budget += 1
        if HZ_CLAIM_BUDGET:
            log.info("[claim-budget] %s %s %s 放弃提交：窗剩 %.0fms < 需要 %.0fms"
                     "（POST p50 %.0fms）", self.cfg.role, self.gid, kind,
                     remain * 1000.0, need * 1000.0, (need - 0.05) * 1000.0)
        else:
            n = self._n_claim_budget
            if n in (1, 50, 100) or n % 200 == 0:
                self._flush_claim_budget(remain=remain, need=need)
        return not HZ_CLAIM_BUDGET

    def _flush_claim_budget(self, *, remain: float | None = None,
                            need: float | None = None) -> None:
        """把「注定超窗」的干跑计数打成**增量**行（`本次 +K（累计 M）`）。"""
        extra = ""
        if remain is not None and need is not None:
            extra = "（本条：窗剩 %.0fms < 需 %.0fms）" % (remain * 1000.0, need * 1000.0)
        self._flush_delta("[claim-budget-dry]", "_n_claim_budget", "_n_claim_budget_logged",
                          "次「注定超窗」%s；HZ_CLAIM_BUDGET=1 可真拦" % extra)

    def _flush_claim_skip(self) -> None:
        """把「有副露机会但策略不要」打成增量行（与 budget 干跑同一套口径）。"""
        self._flush_delta("[claim-skip]", "_n_claim_skip", "_n_claim_skip_logged",
                          "次「本可副露但策略不要」（把策略判断与规则不允许分开）")

    def _flush_delta(self, tag: str, cnt_attr: str, logged_attr: str, tail: str) -> None:
        """按**增量**打计数行（`[tag] <role> <gid> 本次 +K（累计 M）<tail>`）。

        为什么打增量而不是累计值：体检脚本要能**直接累加**各桌的数字。
        累计值跨桌不可加（每桌一个计数器），取 max 又得当心"某桌最后一条离收工还有 199 次"。
        增量行相加 = 精确总数（收工那次 `finally` 会把尾巴补上，见本类收摊处）。
        """
        n = getattr(self, cnt_attr)
        delta = n - getattr(self, logged_attr)
        if delta <= 0:
            return
        setattr(self, logged_attr, n)
        log.info("%s %s %s 本次 +%d（累计 %d）%s",
                 tag, self.cfg.role, self.gid, delta, n, tail)

    def _claim_was_available(self, tile: str) -> bool:
        """本座**本可以**碰/明杠这张牌吗？只用来把「策略不要」与「规则不允许」分开。

        ⚠️ 这**不是**策略判据，是 `legacy_claim` 第一道前置门的复刻（`n >= 2` 且副露位未满）。
        策略若改成"任意手牌都能考虑碰"，这里会与它漂移 —— 所以它**只喂计数**，不参与任何决策；
        喂不到就少算几个数，绝不会让牌打错。
        """
        return len(self.melds) < 4 and self.hand.count(tile) >= 2

    async def _window_check(self):
        """本地判吃窗：碰窗固定走满后进入吃窗，本座为上家且手握可行顺子即提交 chi。

        相位由 `_win_phase`（事件 + 本地时钟）推导，**不 GET 快照**——全量 `seq=0` 探窗会烧掉
        单 token 的 16/s 额度、饿死主摄入（实测 5132 次全量快照 → 429 暴涨）。合法性：chi 组合
        在本座手牌上现算；服务端纯验证，被拒也不重同步（吃没成、本地手牌不变）。协议 §2.1
        「窗口『已响应』状态须客户端本地跟踪」。
        """
        t_claim0 = time.monotonic()      # claim 段探针起点：从"进吃窗判定"到"提交返回"
        if self._window_busy or self._want_chi is None:
            return
        want = self._want_chi
        phase = self._win_phase_now()
        if phase != "response_chi" or self._win_tile != want["tile"]:
            if not phase:
                self._want_chi = None            # 窗口已关 / 被别家接走 → 放弃
            return
        self._window_busy = True
        try:
            from hzbot.strategy.claim import chi_consumes  # noqa: PLC0415
            hand = list(self.hand)
            cons = [c for c in (want.get("consumes") or []) if c in hand]
            if len(cons) != 2:
                opts = chi_consumes(want["tile"], hand)
                cons = list(opts[0]) if opts else []
            if len(cons) != 2:
                self._want_chi = None
                return
            payload = {"action": "chi", "tile": want["tile"], "tiles": cons}
            if not self._claim_budget_ok("chi"):
                self._want_chi = None       # 窗内已来不及：放弃这一手，别在关窗前反复进来
                return
            t_dec = time.monotonic()
            # 消账位占在 await 之前：回声可能抢在提交返回前被消费掉（见 _reserve_meld_echo）。
            _resv = self._reserve_meld_echo(payload)
            _ok = await self._submit(payload)
            # `窗沿` = 按**我方锚**推算的"距服务端那张弃牌已流逝秒数"（锚本身带 ±500ms 噪声，
            # 所以这个数只是估计）。吃窗服务端区间恒为 `[碰窗, 碰窗+吃窗]` ⇒ 它落在区间外
            # 就是必被拒，与 `来源` 联读即可判"兜底抢跑"还是"权威也晚了"。
            _el = (time.monotonic() - self._win_anchor) if self._win_anchor else -1.0
            log.info("[claim-probe] %s %s chi tile=%s 决策=%.0fms 提交=%.0fms 全程=%.0fms "
                     "ok=%s 来源=%s 窗沿=%.2fs 试次=%d",
                     self.cfg.role, self.gid, want["tile"], (t_dec - t_claim0) * 1000.0,
                     (time.monotonic() - t_dec) * 1000.0,
                     (time.monotonic() - t_claim0) * 1000.0, _ok, self._chi_src, _el,
                     self._chi_tries)
            if _ok:
                self._want_chi = None
                self._close_window()             # 已响应 → 关窗，防重复提交
                # ★ R15：记下"这张牌刚吃到"，给 `_try_claim` 挡重复开窗（见那里的注释）。
                self._chi_done = ((self.round_no, want["tile"]), time.monotonic())
                log.info("[%s] %s claim %s", self.cfg.role, self.gid, payload)
                # 提交成功即记账并立刻出牌：不等回声（回声常滞后 1~2s，吃掉 3s 出牌窗）
                self._book_meld_optimistic(payload)
                await self._discard_after_meld()
                return
            # 失败不再重试：实测失败几乎都是「越过吃窗」（本地起点=事件摄入时刻，本就偏晚），
            # 晚 50ms 再交一次救不回来，只是多一条废 POST。也不重同步——吃没成、本地手牌不变，
            # 而 seq=0 会跳 cursor 吞事件。
            self._release_meld_echo(_resv)
            # ★ 2026-10-08 R22：**补枪** —— 它是给"兜底抢跑"兜的安全网，不是主力。
            #   旧口径的"失败即放弃"基于"失败几乎都是越过吃窗"。R18 的 `提交` 取证把它证伪了：
            #   失败行 `提交` 只有 10~114ms（POST 根本没耗时），即不是晚，是**开火早于服务端吃窗开启**。
            #   R22 又定位到"早"的来源：**兜底定时器抢在权威 `timeout{window:"chi"}` 之前开火**
            #   （`_CHI_TARGET_OFFSET` 的长注释里有四臂剂量-反应表）。兜底推后之后，
            #   这条补枪路**一次都没用上**（R22：128 窗口 / 补枪 0）。
            #   保留它是因为锚与摄入延迟都还有尾巴；每枪只花一次 POST，比丢掉整个吃窗便宜。
            #   不重同步这条依然成立（吃没成、本地手牌不变，`seq=0` 会跳 cursor 吞事件）。
            _phase = self._win_phase_now()
            if (_CHI_RETRY_MAX > self._chi_tries and _phase == "response_chi"
                    and self._win_tile == want["tile"]):
                self._chi_tries += 1
                log.info("[%s] %s 吃被拒 → 补第 %d 枪（%.2fs 后；本枪 提交=%.0fms 窗沿=%.2fs）",
                         self.cfg.role, self.gid, self._chi_tries, _CHI_RETRY_GAP,
                         (time.monotonic() - t_dec) * 1000.0, _el)
                self._chi_task = asyncio.create_task(self._chi_after_retry(self._chi_tries))
            else:
                self._want_chi = None
                log.info("[%s] %s 吃被服务端拒绝（跳过重同步；共 %d 枪）",
                         self.cfg.role, self.gid, self._chi_tries + 1)
        finally:
            self._window_busy = False

    # ---- 决策 ----
    def _pending_baotou_now(self) -> bool:
        """**就地重算** `pending_baotou`：摸前的 13-3M 暗牌是否已「摸任意即胡」。

        与 `replay_compare.v3_decide` 的公式**逐字一致**（`hand − 刚摸` 再 `win_any_draw`），
        所以离线重放与真服行为不会再分叉。

        ⚠️ **不要用缓存的 `self._baotou`**：`_on_snapshot` 每次快照都把它刷成服务端的
        `god.baotou`（`self._baotou = bool(board.baotou)` 在 `if begin/else` 之外），
        而真服该字段偶发不给 True → 会把「摸前已爆头」误判成 False →
        `decide_hu` 落到「非爆头态 k=0」那条 → **该胡的没胡**。
        """
        from hzbot.engine.eval_hand import win_any_draw

        try:
            ids = parse(list(self.hand))
        except Exception:                                          # noqa: BLE001
            return False
        pre = 13 - 3 * len(self.melds or ())
        if len(ids) != pre + 1:
            return False                    # 不是「摸后 14-3M」的常规态 → 不判爆头
        drawn = parse([self.last_drawn])[0] if self.last_drawn else None
        if drawn is not None and drawn in ids:
            ids.remove(drawn)
        if len(ids) != pre:
            return False
        return win_any_draw(ids, self.melds)

    def _decide_hu_decline(self):
        """问 decide_hu（V3/V4 财飘+追爆头）：返回要弃的牌码（拒胡）或 None（照常胡）。

        用权威复核后的本地手（self.hand 含刚摸）/副露/baotou/墙余量近似构造 HuCtx。
        """
        fn = getattr(self.policy, "decide_hu", None)
        if fn is None:
            return None
        from hzbot.strategy.base import HuCtx

        try:
            # ⚠️ **就地重算 pending_baotou，不用缓存的 `self._baotou`**（2026-10-02 修）。
            # 缓存值会被 `_on_snapshot` 里的 `self._baotou = bool(board.baotou)` 覆盖 ——
            # 那句在 `if begin/else` **之外**，**每次快照都执行**，而真服的 `god.baotou`
            # 不可靠 → 「摸前已爆头」被刷成 False → 落到「非爆头态 k=0」那条 → **该胡的没胡**。
            # 实测（2026-10-02 自由对战 a_b07234310ba5）：爆头态 + 白≥2 的 20 手里 **16 手
            # 被弃胡**（活墙 11~37，按规则本该胡）。
            local_pb = self._pending_baotou_now()
            if local_pb != self._baotou:
                log.warning(
                    "[baotou-mismatch] %s %s 座%d 缓存(self._baotou)=%s 本地重算=%s "
                    "→ 本次用本地值（手=%s 摸=%s 副露=%d）",
                    self.cfg.role, self.gid, self.seat, self._baotou, local_pb,
                    self.hand, self.last_drawn, len(self.melds or ()))
            ctx = HuCtx(conc14=tuple(parse(self.hand)),
                        melds=tuple(dict(m) for m in self.melds),
                        pending_baotou=local_pb,
                        visible=tuple(self._visible34()),
                        wall_remaining=self._live_wall(), tail=self._tail_for_ev,
                        catch_play=(self.catch_discarder >= 0
                                    and self.catch_discarder != self.seat),
                        drawn_white=(self.last_drawn == _BAI_CODE),
                        is_dealer=(self._dealer == self.seat),
                        opp_melds=tuple(self._meld_cnt[i] for i in range(4)
                                        if i != self.seat),
                        # 未断动作链（快照 `god.chain_count` 权威值 / 本地兜底）
                        chain=self._chain,
                        drawn=(parse([self.last_drawn])[0] if self.last_drawn else None))
            r = fn(ctx)
            if local_pb or isinstance(r, dict):
                # 判胡点探针（只打日志、不改行为）：把决定「胡 / 弃胡」的**全部输入**打出来，
                # 便于与 `free_replay.py` 的离线重放逐手对账。
                # 2026-10-02：修了 pending_baotou 之后仍有一类「我们胡·真服弃胡」没消掉，
                # 靠这行定位到底是哪个量（白数 / 活墙 / tail / 手牌）跟重放不一致。
                # 2026-10-03：**非爆头态的拒胡（k0/k1）也要打** —— b3 第 8 局那次「活墙只剩 2 张
                # 仍弃胡追爆头」正是 pb=False，旧条件（只在 pb 时打）让它一行现场都没留下。
                _w = sum(1 for c in self.hand if c == _BAI_CODE)
                log.info("[hu-probe] %s %s 座%d pb=%s chain=%d 白=%d live=%d(墙=%d tail=%d) "
                         "摸=%s 副露=%d consumed=%d 手=%s → %s",
                         self.cfg.role, self.gid, self.seat, local_pb, self._chain, _w,
                         self._live_wall() - self._tail_for_ev, self._wall_rem,
                         self._tail_for_ev, self.last_drawn, len(self.melds or ()),
                         self._wall_consumed,
                         "".join(self.hand),
                         ("弃胡" + str(r.get("discard"))) if isinstance(r, dict) else r)
        except Exception:  # noqa: BLE001 拒胡异常一律兜底照胡
            return None
        if isinstance(r, dict) and r.get("action") == "pass":
            d = r.get("discard")
            if isinstance(d, int):
                d = ids2codes([d])[0]
            if d in self.hand:
                return d
        return None

    async def _decide(self, turn: _Turn, _retried: bool = False, _force_discard: bool = False):
        # ★ 不变式：决策入口的手牌恒为 14-3M（`_pick_discard` 会先切一张得到 13-3M，
        #   再喂给 `shanten`/`ukeire`）。这条一破，策略深处就抛
        #   `ValueError: conc 张数须为 13-3M`，整张桌当场重启（0914 夜場 5 次、
        #   每次都泄漏一个 notify 任务 —— 见 run() 的说明）。
        #   这里拦下并用权威快照重建本地手，同时把**现场**打出来：报错要响。
        #   （真修在 `_reserve_meld_echo` 的占位顺序 + `_Turn` 构造时复制，本条是护栏。）
        _n_hand, _n_meld = len(turn.my_hand), len(turn.melds)
        if _n_hand != 14 - 3 * _n_meld:
            log.error("[%s] %s 决策入口手牌账对不上：手=%d 副露=%d（应为 14-3M=%d）"
                      " 手=%s 副露=%s → 触发重同步重建本地手",
                      self.cfg.role, self.gid, _n_hand, _n_meld, 14 - 3 * _n_meld,
                      " ".join(turn.my_hand),
                      ";".join(f"{m.get('kind')}:{''.join(m.get('tiles') or [])}"
                               for m in turn.melds) or "-")
            self._needs_resync = True
            return
        if not hasattr(turn, "pub_counts"):
            # 34 维"已亮出"计数（各家打出 + 副露翻出）——策略的绝张判断、听牌剩余张数、
            # 进张存量加权全靠它。**旧写法 `list(self._pub)` 是 Counter 的键列表**（长度 =
            # 已亮出的不同牌种数，不是 34）→ `smart._pub_counts` 的形状校验过不了 →
            # 兜底返回全 0 → **真服每次出牌都在"看不见任何亮牌"的状态下决策**
            # （绝张判不出、平手退化成按 id 排序）。实测 2026-09-12 房 a_731ae118cf52：
            # 手=3w5w5t北白、3 副露、北已现 3，本该弃北（听 8 张 > 弃5t 的 7 张），
            # 全 0 时两者算平（都 10）→ max() 取 id 小的 5t。
            # sim 侧一直是对的（BoardView 传 visible=self.pub），只有 net 这条路径瞎了。
            turn.pub_counts = self._visible34()
        # smart4(mortal)：挂上自视角记录流/局初手牌/庄位（其余策略不读，无开销）
        turn.seat = self.seat
        turn.dealer = self._dealer
        turn.round_no = self.round_no
        if getattr(self.policy, "needs_trace", False):
            turn.mjai_trace = tuple(self._tr) if self._tr_ok else None
            turn.mjai_initial = list(self._initial13) if self._tr_ok else None
        # 出牌决策(可能含 mortal 咨询等阻塞同步逻辑)放线程执行：本桌等待不冻结主循环/其它桌。
        # 探针计时（_plan_start/_plan_ms 此前从未写入，是死字段——这里真正打点）：
        self._plan_start = time.monotonic()
        _t0 = self._plan_start          # ★ 起点必须存局部变量：同一桌可能有**并发**的 _decide
        # ★ 2026-10-02 探针：`_forced_discard` 是 `decide_claim` 预置的「副露后该切哪张」。
        #   副露**没吃成**时它会残留到下一手（`_forced_is_sane` 只校验"仍取最小向听"，
        #   残留值可能通过）→ 下一手会**盲打那张**。离线复现（全新实例 `fd=None`）必然不同，
        #   所以要把这个值打进 `[diag]`，才能把"真分歧"与"fd 残留"分开。
        _fd_before = getattr(self.policy, "_forced_discard", None)
        try:                            #   （吃窗由 notify 任务与吃窗定时器两条路都能触发，成功后
            action = await asyncio.to_thread(self._plan_action, turn, _force_discard)
        finally:                        #   都会经 _discard_after_meld 再进 _decide）。若在 finally 里
            # 读共享的 self._plan_start，另一路已把它清成 None → `float - None` TypeError
            # → 整张桌静默死掉、服务端全程代打（实测 2026-09-12 房 a_7ddc43630682 b1 桌）。
            self._plan_ms = (time.monotonic() - _t0) * 1000.0
            self._plan_start = None
        if action is None:
            return
        if action.get("action") in ("discard", "hu", "gang"):
            vis = self._visible34()
            pub = ",".join(f"{ids2codes([i])[0]}:{n}" for i, n in enumerate(vis) if n)
            # `seq=` = 触发本次决策的事件 seq（自家摸牌/自家副露）。离线对账就按它严格对齐
            # 真值记录（`replay_compare` 的记录同样带 seq），不再靠"手牌+顺序"配对。
            log.info("[diag] %s %s seq=%d 决策=%s 手=%s 副露=%s 可见={%s} fd=%s 决策耗时%.0fms",
                     self.cfg.role, self.gid,
                     getattr(turn, "seq", -1),
                     action, "".join(ids2codes(sorted(parse(turn.my_hand)))),
                     ";".join(f"{m.get('kind')}:{''.join(m.get('tiles') or [])}"
                               for m in turn.melds) or "-", pub, _fd_before,
                     self._plan_ms)
        if action["action"] == "hu":
            # P2：不再每次预拉全量快照复核（那是 1 条 GET，其 429 退避会把“摸到即胡张”拖超窗被代打、
            # 错过胡）。假胡交给服务端 409 → 下方“快照重同步 + 权威重判补交”兜底。
            decline = await asyncio.to_thread(self._decide_hu_decline)
            if decline:
                # 拒胡追爆头/财飘：改弃那张（仍在窗口内），放弃本次胡
                log.info("[%s] %s 拒胡(decide_hu) → 弃 %s", self.cfg.role, self.gid, decline)
                if await self._submit({"action": "discard", "tile": decline}):
                    return
                # 拒胡的弃张也被 409 → 快照兜底按权威手出牌，不反悔回头胡
                b = await self._resync_board()          # ★ R10：cursor 拉，不归零
                if b is None:                            # ★ R17：重同步失败 → 择机重试，别崩
                    self._needs_resync = True
                    return
                self._sync(b)
                if b.phase == "draw" and b.turn == self.seat and self.seat >= 0:
                    catch = bool((b.god or {}).get("catch_play"))
                    await self._decide(_Turn(list(b.my_hand), b.drawn_tile, catch,
                                             b.my_melds or []), _retried=True,
                                       _force_discard=True)
                return
        if await self._submit(action):
            return
        if _retried:
            return
        # ★ R10：409 后的重同步用**当前 cursor**（v10：落后当前局会立即返回全量快照，
        #   语义等价但不把游标归零、不卷走本局已消费的事件），且比 seq=0 小得多。
        b = await self._resync_board()
        if b is None:                                # ★ R17：重同步失败 → 择机重试，别崩
            self._needs_resync = True
            return
        was_new = self._sync(b)
        if was_new:
            if self._is_dealer_turn(b):
                await self._decide(_Turn(self.hand, None, False, self.melds), _retried=True)
            return
        if b.phase == "draw" and b.turn == self.seat and self.seat >= 0:
            catch = bool((b.god or {}).get("catch_play"))
            if action["action"] == "hu":
                # hu 被 409（本地漂移/判胡口径差）：权威手真可胡 → 补交一次避免漏胡
                bh = list(b.my_hand or [])
                if b.drawn_tile in bh and win_from_state(parse(bh), b.my_melds or []):
                    log.warning("[%s] %s hu 409 但权威手成胡 → 补交", self.cfg.role, self.gid)
                    if await self._submit({"action": "hu", "tile": b.drawn_tile}):
                        return
                log.warning("[%s] %s hu 409 权威手非胡 → 按权威手出牌", self.cfg.role, self.gid)
            # hu/gang 被 409（口径/墙尾禁杠等）→ 回退为直接出牌，避免重复提交
            force = action["action"] in ("hu", "gang")
            await self._decide(_Turn(list(b.my_hand), b.drawn_tile, catch, b.my_melds or []),
                               _retried=True, _force_discard=force)

    def _find_gang(self, turn: _Turn) -> str | None:
        """自家回合可杠的牌（暗杠>补杠）；抓打圈内只许暗杠。

        决策委托 policy.decide_gang（默认=旧口径取候选首项；Smart=杠时机）。
        """
        if not getattr(self.policy, "gangs", False):
            return None
        c = Counter(turn.my_hand)
        cands: list[tuple[str, str]] = []
        for tile, n in c.items():                 # 暗杠：手里 4 张（财神不能杠）
            if tile != _BAI_CODE and n >= 4:
                cands.append(("gang_an", tile))
        if not turn.catch_play:                   # 补杠：已有 碰 X 且持第 4 张 X
            for md in turn.melds:
                if md.get("kind") == "peng":
                    x = (md.get("tiles") or [None])[0]
                    if x and x != _BAI_CODE and c.get(x, 0) >= 1:
                        cands.append(("gang_bu", x))
        if not cands:
            return None
        act = self.policy.decide_gang(self._gang_ctx(turn, cands))
        if not act or (act.get("kind"), act.get("tile")) not in cands:
            return None
        return act["tile"]

    def _plan_action(self, turn: _Turn, _force_discard: bool = False) -> dict | None:
        hand_ids = parse(turn.my_hand)
        if not _force_discard:
            # 杠爆先杠：有补杠/暗杠且抽掉后仍任意即胡(补摸必胡=杠上花+爆头) → 先杠，胜于直接胡/拒胡追爆头
            if (turn.drawn_tile is not None and getattr(self.policy, "gangs", False)):
                from hzbot.strategy.ev import find_gang_baotou  # noqa: PLC0415

                g = find_gang_baotou(turn.my_hand, turn.melds, allow_bu=not turn.catch_play)
                if g and (g[0] == "gang_an" or not turn.catch_play):
                    return {"action": "gang", "tile": g[1]}
            # 摸白补成胡是允许的自摸胡（胡张可为白）→ 照常判胡
            if (turn.drawn_tile is not None and getattr(self.policy, "hu_on_win", True)):
                if win_from_state(hand_ids, turn.melds):
                    return {"action": "hu", "tile": turn.drawn_tile}
            if turn.drawn_tile is not None:
                g = self._find_gang(turn)
                if g:
                    return {"action": "gang", "tile": g}
        if turn.catch_play and turn.drawn_tile:
            return {"action": "discard", "tile": turn.drawn_tile}
        if not hand_ids:
            return None
        act = self.policy.decide(turn)
        if act and act.get("action") == "discard":
            tile = act.get("tile")
            if tile not in turn.my_hand:
                tile = turn.my_hand[-1]
            # `HZ_DECIDE_DEBUG=1`：把「这手牌切了哪张」打进日志——线上复核切牌质量用。
            # 默认关（INFO 量级，单桌每局几十行；线上多桌会刷屏）。
            if os.environ.get("HZ_DECIDE_DEBUG"):
                log.info("[%s] 决策 %s | 手牌 %s | 切 %s",
                         self.cfg.role, self.gid, " ".join(turn.my_hand), tile)
            return {"action": "discard", "tile": tile}
        return None

    async def _submit(self, action: dict) -> bool:
        try:
            _post_t0 = time.monotonic()
            # 动作 POST **必须给显式超时**：出牌/吃/碰/杠都在 3s 窗口内，
            # 而"没有超时"的后果不是"慢"而是"整局静默"——半开连接上它既不返回也不抛错，
            # `except ApiError` 永不触发、无日志、不触发监督，只有 heartbeat 60s 才救得回。
            _act = action.get("action")
            if _act == "discard":
                # ★ 2026-10-08 R10：**开火即撤兜底表**（在 POST 之前）。
                #   旧行为是"POST 成功返回后才撤" ⇒ 首枪还在网络上飞（服务端响应尾巴
                #   p99 可以到 2s+）的时候，1 秒后的兜底定时器看到 `_discard_owed` 仍是 True，
                #   就把**同一张**再打一遍 —— 服务端回 `cannot discard in phase 2`
                #   （整轮 27 次，是全部 409 里最大的一类）。而 88% 的中局摸切就发生在
                #   这类 409 之后的重同步窗口里（同一个时钟里既是因也是果）。
                #   失败时由 `_rearm_after_failed_discard` 按剩余预算补挂（见它的 docstring）。
                self._settle_discard()
                # ★★ 2026-10-10 R16（真回归修复）：**"已提交弃牌"这个标志必须在开火前就置位**。
                #   旧位置在 POST **返回之后**（见下方 `self._await_self_discard = True`）——
                #   同步路径下没问题（主循环被 await 挡住，回声必然排在置位之后），
                #   但 R14 把决策放进**后台任务**后主循环继续跑 ⇒ 回声可能先被处理 ⇒
                #   `_apply_events` 里 `seat == self.seat and not self._await_self_discard`
                #   **误判成"服务端代打"**（现场 `logs/free_prod_1009_soak3` 00:18:41：
                #   POST 回 200 OK，却打了一行"疑似服务端代打 9t"，紧跟"回声摘不到牌 → 排重同步"，
                #   而我们自己的 `提交 {...}` 日志排在它们**后面**）。
                #   代价：soak3 十五轮 954 次"中局代打"（11%）里绝大多数是这种**假阳性**，
                #   还连带触发了一批没必要的全量重同步。
                #   失败时由下面两个 except 分支还原（网络/429 那条路确定没落地）。
                self._await_self_discard = True
                if self._lat_draw_ts is None:
                    # 本次出牌没有自家摸牌事件（局初庄家 / 吞牌兜底）⇒ 出牌窗效率**量不了**。
                    # 显式计数（收桌时可见），**绝不**拿上一轮的 ts 硬算 —— 那是假超窗的来源。
                    self._discard_probe_no_ts += 1
                else:
                    self._lat.note_post("discard", self._lat_draw_ts, _post_t0)
                self._lat_draw_ts = None     # 一牌一 ts：用完即清，杜绝跨局复用
            elif _act in ("peng", "gang", "chi"):
                self._lat.note_post(_act, self._lat_win_ts, _post_t0)
            resp = await self.client.post(f"/api/games/{self.gid}/action", action,
                                          timeout=ACT_TIMEOUT)
            _post_ms = (time.monotonic() - _post_t0) * 1000.0
            # Phase 2.3 的 `P` 样本：POST 往返（含桶排队）。它才是"现在发出去还得多久到"的实测。
            self._post_rt_ms.append(_post_ms)
            if action.get("action") == "discard":
                if self._pending_since is not None:
                    _dt = (time.monotonic() - self._pending_since) * 1000.0
                    if _dt > 1000:
                        # 归因三段：`_dt`（摸牌事件处理完 → POST 返回）本身**不含**摄入延迟，
                        # 所以拆成 决策 + POST；摄入延迟单列 `摄入闭环` 供对照。
                        log.warning("[%s] %s 弃牌提交距摸牌 %.0fms(>1s)——"
                                    "归因[决策 %.0fms + POST %.0fms; 摄入闭环 %.0fms]",
                                    self.cfg.role, self.gid, _dt,
                                    self._plan_ms, _post_ms, self._last_closed_ms)
                self._await_self_discard = True   # 我方弃牌已提交，等对应 tile_discarded 事件
                # 可见计数**提交成功即记账**：回声被游标跳号吞掉时不会少算
                # （实测真服 96% 决策点 visible 与真值不符，净少算的正是自家弃牌）。
                self._pub_add_self_discard(action.get("tile"))
                self._pending_since = None        # 已行动，不再计入待行动时长
                self._last_act = f"discard:{action.get('tile')}"
                # 已交出去 → 撤掉兜底表（它只有一个职责：别让服务端替我们摸切）
                self._settle_discard()
            if action.get("action") == "hu":
                log.warning("[%s] %s hu 提交响应: %s", self.cfg.role, self.gid,
                            str(resp)[:200])
                self._record_hu_probe(resp)
            self._submit_fails = 0        # 提交成功 → 连续失败计数清零
            log.info("[%s] %s 提交 %s", self.cfg.role, self.gid, action)
            return True
        except ApiError as e:
            if e.status == 409:
                # ★ 2026-10-07：**必须打 body**。原来只打 `e.code`（恒为 INVALID_ACTION），
                # 于是"窗已关"和"这张牌你根本没有"这两种完全不同的拒绝长得一模一样。
                # 实测 R6：32 次副露失败里 22 次是"窗内被拒"（POST 44ms 就发出去了还被拒），
                # 光看 code 无从判断 —— 服务端的 message 就在 body 里，白丢的证据。
                log.warning("[%s] %s 动作 %s → 409 %s body=%s", self.cfg.role, self.gid, action,
                            e.code, str(e.body)[:300])
                return False
            if e.status in (0, 429):
                # 网络中断 / 429 退避耗尽：当作"没提交上"，交上层重同步/重试。
                # **绝不 raise**——抛出去会穿过 main_free 的 gather 干掉整轮 10 桌
                # （实测：会话里只有一桌 Server disconnected，另外 9 桌陪葬）。
                log.warning("[%s] %s 动作 %s → %s（视为未提交）", self.cfg.role, self.gid, action,
                            "网络中断" if e.status == 0 else "429 退避耗尽")
                if action.get("action") == "discard":
                    self._rearm_after_failed_discard()     # 这一枪确定没落地 → 补兜底
                    self._await_self_discard = False       # R16：开火前置位了，没落地要还原
                return False
            # 其余错误（5xx / 载荷异常…）**一律不抛**：上面的注释写着"绝不 raise"，但旧代码
            # 在这里 raise 了 —— 抛出会穿过 main_free 的 gather 干掉整张桌（实测 2026-09-12
            # 房 a_7ddc43630682 的 b1 桌就这样静默死掉 5 分钟，服务端全程代打 = 一直摸切）。
            # 当作"没提交上"返回 False，由上层重同步/重试兜底。
            log.error("[%s] %s 提交 %s 失败（%d/%d）: %s",
                      self.cfg.role, self.gid, action, self._submit_fails + 1,
                      _SUBMIT_FAIL_LIMIT, e)
            self._note_submit_fail()
            return False
        except Exception as e:  # noqa: BLE001 同上：任何异常都不能打死整张桌
            log.error("[%s] %s 提交 %s 异常（%d/%d）: %r",
                      self.cfg.role, self.gid, action, self._submit_fails + 1,
                      _SUBMIT_FAIL_LIMIT, e)
            if action.get("action") == "discard":
                self._rearm_after_failed_discard()
                self._await_self_discard = False           # R16：同上
            self._note_submit_fail()
            return False

    def _record_hu_probe(self, resp):
        """hu 提交成功 → 记下现场，等本局 round_ended 对账（见 `_hu_reconcile`）。"""
        from hzbot.engine.hu import win_from_state as _wfs  # noqa: PLC0415

        self._hu_probe = {
            "round_no": self.round_no,
            "hand": sorted(self.hand),
            "melds": [f"{m.get('kind')}:{''.join(m.get('tiles') or [])}" for m in self.melds],
            "drawn": self.last_drawn,
            "local_win": bool(_wfs(parse(self.hand), self.melds)),
        }
        log.warning("[hu-probe] %s r%s hu 已提交 ok=%s｜手=%s 副露=%s 摸=%s 本地win_from_state=%s",
                    self.gid, self.round_no, (resp or {}).get("ok"),
                    " ".join(self._hu_probe["hand"]), self._hu_probe["melds"] or "-",
                    self.last_drawn, self._hu_probe["local_win"])

    def _on_round_ended(self, ev):
        """本局结束的统一处理（记账 + hu 探针对账）。

        **必须在 `_apply_events` 之外也能调**：主循环的终局判定（`res["finished"]`）发生在
        `_apply_events` **之前**，一满足就 `return` → 最后那一批 events 里的 `round_ended`
        永远进不来。后果实测：一次 10 桌会话 13 次 hu 提交只对账到 11 —— **差的 2 次正是
        各桌的末轮**；`stats['hu']` 同样会漏记末局的胡。故终局路径也显式兜这一条。
        """
        data = ev.get("data") or {}
        # 一桌多局：本局结束 → 清本地记账并标记“下一快照重建 trace”
        self._reset_kyoku = True
        self._await_new_round = True   # 局间改挂长轮询（等发牌唤醒），见 __init__ 说明
        self._tr = []
        self._tr_ok = False
        self.hand = []
        self.melds = []
        self.catch_discarder = -1
        self._claimed.clear()
        self._pub.clear()
        self._pub_pond.clear()
        self._pub_meld.clear()
        self._pub_self_booked.clear()
        self._meld_cnt = [0, 0, 0, 0]
        self.last_drawn = None
        self._close_window()      # 局间（v31 settled 5s）窗口全关
        self._want_chi = None
        self._booked.clear()
        # 胡家 = **事件自身的 seat**（round_ended 的 data 只有 dealer/detail/draw/
        # fan/round_no/scores，没有 winner 字段——曾按 data["winner"] 判，恒 None
        # 导致 stats['hu'] 永远是 0）。draw=True 时 seat 不是胡家，故仍以 draw 为门。
        winner = ev.get("seat", -1)
        # hu 探针对账：读的是**提交那一刻记下的快照**（_record_hu_probe），
        # 与上面已清空的 self.hand 无关，所以放在清理之后也安全。
        self._hu_reconcile(data, ev)
        if data.get("draw") is False and winner == self.seat:
            det = [str(x) for x in (data.get("detail") or [])]
            st = self.policy.stats
            st["hu"] += 1
            if any("七对" in x for x in det):
                st["seven"] += 1
            if any("爆头" in x for x in det):
                st["baotou"] += 1
            log.info("[%s] %s 我胡 fan=%s detail=%s", self.cfg.role, self.gid,
                     data.get("fan"), det)

    async def _drain_final_tail(self) -> list:
        """终局时按 `cursor` 再拉一次增量，把小尾巴（含末局 `round_ended`）捞回来。

        实测（2026-09-14 房 `a_da573d4789fc`）判终局那次响应 **`seq` 比 `cursor` 高、
        `events` 却是 0** —— 事件存在，只是没随那次响应投递。所以末局 `round_ended`
        不是"服务端没发"，是"没投递给我们"，补拉一次就能拿到。

        补拉失败（超时/429/网络）不影响收尾：返回空，告警兜底照旧打。

        **无论结果如何都打一行「补拉结果=timeout|empty|n条」**（2026-09-14 修）：
        旧版只在拿到事件时打 `终局批次[poll-tail]`，于是"拉取返回 None（超时/429）"与
        "拉取成功但服务端拒绝回放（events 为空）"在日志里长得一模一样 ——
        `终局批次[poll-tail] = 0` 到底是哪一种，无从分辨，补拉也就无法验证/改进。
        """
        _cur = self.cursor
        try:
            res = await self._poll_short(self.cursor)
        except ApiError as e:
            log.warning("[%s] %s 补拉结果=timeout（HTTP %s）cursor=%s",
                        self.cfg.role, self.gid, e.status, _cur)
            return []
        if res is None:
            log.warning("[%s] %s 补拉结果=timeout（短拉无返回）cursor=%s",
                        self.cfg.role, self.gid, _cur)
            return []
        evs = res.get("events") or []
        log.info("[%s] %s 补拉结果=%s cursor=%s seq=%s",
                 self.cfg.role, self.gid,
                 f"{len(evs)}条" if evs else "empty", _cur, res.get("seq"))
        return evs

    def _log_final_batch(self, evs, where: str):
        """终局收尾诊断：末局对账完全依赖这批 events 里有没有 `round_ended`。

        以前这条链是**黑盒**——只在事后数「825 提交 / 723 对账」才发现末局 100% 没对上，
        却看不出是哪一步丢的。把批次的事件类型打出来，一眼就能分辨：
        批次里没有 round_ended（服务端没发/被别处消费掉） vs 有但没走到对账。
        """
        types = [f"{e.get('type')}(seat={e.get('seat', -1)})" for e in (evs or [])]
        log.info("[%s] %s 终局批次[%s] n=%d: %s", self.cfg.role, self.gid, where,
                 len(types), " ".join(types[-10:]) or "-")

    def _log_final_res(self, res, where: str):
        """终局那一刻的**原始响应**——定「末局对账为何拿不到 round_ended」用的。

        实测（2026-09-13 两次运行）末局对账 **0/83、0/102**，而 `终局批次` 一律 `n=0`
        —— 判终局的那批 events 是空的，且全部诊断行都来自 `[poll]`、`apply` 路径从未出现。
        要分辨下面几种可能，就得看原始响应：

        - 服务端**根本没发**末局 round_ended（快照直接翻 phase=finished）；
        - 发了但被别处消费掉 / `cursor` 被 `_full_snapshot`（会把 cursor 跳到最新）
          越过去，事件再也不会增量投递。

        `seq` vs `cursor` 是关键：若 `seq > cursor` 却有 0 个 events，说明事件被服务端
        或本地某条路径吞了；若 `seq == cursor`，说明确实无新事件。
        """
        try:
            evs = res.get("events") or []
            log.info("[%s] %s 终局响应[%s]: keys=%s finished=%s pending=%s seq=%s "
                     "cursor=%s wake_seq=%s events=%d",
                     self.cfg.role, self.gid, where, sorted(res.keys()),
                     res.get("finished"), res.get("pending"), res.get("seq"),
                     self.cursor, self._wake_seq, len(evs))
        except Exception:  # noqa: BLE001 纯诊断，绝不能拖垮终局收尾
            pass

    def _warn_pending_hu_probe(self, where: str):
        """终局收尾时 hu 探针还挂着 → 说明本局 hu 没等到 `round_ended` 对账。

        显式留痕（而不是静默丢弃）：这正是「末局对账 0/102」的现场。
        没有 round_ended 时无法断言是假阳还是真胡，故只 WARNING,不当 ERROR。
        """
        probe = self._hu_probe
        if probe is None:
            return
        log.warning("[hu-probe] %s r%s 末局未对账（%s）——本局 round_ended 没到，"
                    "hu 无法与服务端核对｜手=%s 副露=%s 摸=%s",
                    self.gid, probe["round_no"], where,
                    " ".join(probe["hand"]), probe["melds"] or "-", probe["drawn"])

    def _drain_final_round(self, evs):
        """终局收尾：本批 events 里可能带着**最后一轮的 round_ended**（见 `_on_round_ended`），
        终局判定却抢在 `_apply_events` 之前 return 了。只补 round_ended 这一件事 ——
        局已终，不再做任何本地手牌/决策处理。
        """
        for ev in evs or []:
            if ev.get("type") == "round_ended":
                self._on_round_ended(ev)

    def _hu_reconcile(self, data, ev):
        """本局 round_ended → 与最近一次 hu 提交对账：服务端到底认不认这一胡。

        认 → INFO 一行；**不认 → ERROR 打出完整假阳现场**（手牌/副露/摸张/本地判据 + 服务端
        的 draw 与胡家 seat），照着手过一遍 `POST /portal/api/tools/fan-calc` 就能定性。
        """
        probe = self._hu_probe
        if probe is None:
            return
        self._hu_probe = None
        if data.get("draw") is False and ev.get("seat", -1) == self.seat:
            log.info("[hu-probe] %s r%s hu 对账：服务端确认 ✅（fan=%s detail=%s）",
                     self.gid, probe["round_no"], data.get("fan"),
                     [str(x) for x in (data.get("detail") or [])])
            return
        log.error(
            "[hu-probe] %s r%s **hu 假阳**：本地判胡且提交回 ok，但服务端**未计胡**"
            "（draw=%s 服务端胡家 seat=%s）｜手=%s 副露=%s 摸=%s 本地 win_from_state=%s"
            " → 拿这手 POST /portal/api/tools/fan-calc 定性",
            self.gid, probe["round_no"], data.get("draw"), ev.get("seat"),
            " ".join(probe["hand"]), probe["melds"] or "-", probe["drawn"], probe["local_win"])

    def _note_submit_fail(self):
        """记一次提交失败；连续到阈值就抛 TableUnhealthy 让监督层重连本桌。

        单次失败（含 5xx）仍按"没提交上"返回 False、走上层重同步 —— 不打散正常重试；
        只有**连续**失败才说明这张桌已经废了（例如载荷性 4xx/服务端持续 5xx），
        这时"活着但一直提交不上"比"死掉被重连"更糟（服务端会全程代打）。
        """
        self._submit_fails += 1
        if self._submit_fails >= _SUBMIT_FAIL_LIMIT:
            raise TableUnhealthy(
                f"{self.gid} 连续 {self._submit_fails} 次提交失败 → 交监督层重连")
    def _spawn_decide(self, turn: "_Turn") -> None:
        """把"本批的行动义务"（出牌/副露后补出牌）**放到后台**跑，别堵住批次循环。

        为什么（2026-10-09 R14）：出牌 POST 的往返在繁忙时段 p99 能到 **2~4s**
        （服务端响应尾巴，`apply` p99max 实测 1800~4250ms），而它原先在 `_apply_events`
        **批次尾 `await`** ⇒ **下一批事件的消费被堵在后面**，下一批里可能就有别人的弃牌
        —— 那正是我们的碰/吃机会（1s 窗）。25 轮逐轮相关里 `apply 最大批处理` 与副露失败率
        **r = +0.704**。

        安全性：服务端在我们这张弃牌落地前**不会推进我方回合** ⇒ 不会出现"上一手还在飞、
        新的我方回合又来了"的情形；回执与记账本来就靠**事件回声对账**
        （`_await_self_discard` / `_book_meld_optimistic` / `_settle_discard`）。
        万一真的重叠（理论上不会），退化成旧行为：**等前一个决策结束再起新的**，
        宁可慢一拍也不并发发两手。
        """
        t = getattr(self, "_decide_task", None)
        if t is not None and not t.done():
            # 罕见路径：不并发决策。把新的一手接在旧的后面（保持旧语义）。
            async def _chain(prev, nxt):
                try:
                    await prev
                except Exception:      # noqa: BLE001 旧决策的异常不该吃掉新的这一手
                    pass
                await self._decide(nxt)
            self._decide_task = asyncio.create_task(_chain(t, turn))
            return
        self._decide_task = asyncio.create_task(self._decide(turn))
