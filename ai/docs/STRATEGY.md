# 杭麻 AI 策略说明（策略族：hz 旧 MVP / smart / smart3 / smartctl）

> 本文梳理当前打法定调：规则口径、牌效地基、判胡、弃牌、副露/杠决策分层与代码入口。
> 面向"杭麻竞技"（M=10、每场 16 局、底分 1、YouCaiBiKao=false；只自摸）。

## 0. 规则速览（平台口径，指南 §1）

- 136 张；**白板=财神=百搭**：不能吃/碰/杠/胡白，只能留、打、作百搭补牌（**可以打出**）。
- **只能自摸胡**（无点炮、禁抢杠胡）。
- 胡 = 4 面子+1 将；**七对仅门清**；吃最多 2 摊、碰/杠不限。
- **爆头**：摸牌前暗牌处"摸任意 1 张即胡"态（本质 = 完整面子 + 富余财神，或 6 对+财神）；
  **不要求门清**——含副露时同样可能（暗牌 = 面子+财神富余即任意摸即胡）。恰好 4 白不算爆头。
- 抓打圈：打出财神后一圈，其余不能吃/碰/明杠（可暗杠与自摸胡）；出牌只能打刚摸的。
- 牌底最后 10 墩不摸且禁杠；流局庄连庄。
- 计分(待 fan-calc 校准)：总番 = 1 × 分支(平胡/七对) × 2^动作链(每杠/飘) ×(4白×2)×(爆头×2)；
  庄胡三家付×8、闲胡庄×8/闲×1。财飘/双财飘/杠上花/七对爆头番位见 §7(未校准，配置在 scoring.FanFactors)。

## 1. 牌效地基（engine/eval_hand.py）——正确性为要

- 34 编码/白板 BAI=33；评估态 concealed = 13-3M（M=副露数）。
- **普通胡向听**：j=0（无白）→ vendored 权威 `engine/_shanten_ref.py`（MahjongRepository，MIT）；
  j>0 → `_regular_wild` **万能预算块分解 DFS**（白只补真牌块缺口、全局白用量≤j、未用白按可打出浮张，
  不枚举全 34 化身）——已验收：j=1..4 边界 2.1 万手 0 偏差、白手 shanten ~0.3–0.6ms。
- **七对向听**：`_seven_wild`（财神最优补对公式，仅 m=0）。
- **听张/任意胡/进张**：`tenpai_waits`/`win_any_draw`(含副露的"任意摸即胡")/`ukeire`(存量加权
  win+advance；advance 只对"相关摸张"做 摸+最优弃，win 全 34 判)。成听边界由 shanten() 内结构判定兜底。
- 对外 API：`shanten/tenpai_waits/win_any_draw/ukeire/hand_key`（勿改签名）。

## 2. 判胡层（结构性）

- sim `_can_win` 与 `hu.win_from_state` 已统一为**结构性口径**：杠=1 组面子，杠后补摸 concealed=14-3M，
  不再补"虚拟白"→ **杠上花/补杠胡能判出**。
- 判胡时机：仅本座刚摸牌后（自摸制）；兜底 409 → 快照重同步回退出牌。
- **能胡就胡是当前默认**；"择机弃胡/打白追番"的 EV 门（decide_hu 钩子）在 §7 待办。

## 3. 策略族与选择

| 名称 | 代码 | 弃牌 | 副露/杠 |
|---|---|---|---|
| hz | `strategy/hz.py`(+discard/seven 旧启发式) | 结构分（旧 MVP，锦标赛兜底） | 旧口径 |
| smart | `strategy/smart.py::SmartPolicy`(efficiency=v2) | v2：min 向听 → 门控进张(候选≤6 且无白) → 结构分 | P3b `value_claim/value_gang` |
| smart3 | `strategy/smart.py::SmartV3Policy`(v3) | **v3：min 向听 → 精确存量加权 ukeire 最大**（带白也走，候选多时结构预筛封顶） | P3b 同上 |
| smartctl | `SmartPolicyControl` | v2 同 smart | **旧口径**（A/B 对照臂，隔离副露收益） |

弃牌硬约束：永不出财神；抓打圈只打刚摸；`protected_tiles` 保护"捏着的杠张"，无其它可打才解禁。

- v2 与 v3 主排序差异只在"非听态同向听候选"的取舍：v2 门控（含白/候选>6 就退回结构分），
  v3 一律用精确 ukeire(存量加权 win+advance) 选进张最大者，`_struct_score` 计入邻牌存量(4-可见-自持)。
- 决策对拍：v3 在 180+ 随机手上 **0 次劣于 v2**（按弃后手真实 ukeire 计）；大样本 A/B 方向 smart3>smart，
  但 CI 尚未显著分开（见 PROGRESS），待继续堆样本。

## 4. P3b 副露/杠（strategy/claim.py，sim 与 net 共用 decide_claim/decide_gang）

- 明杠 → **先碰**：对手打第 4 张而手有 3 张时碰成明刻、捏第 4 张待补杠，**永不明杠**。
- 暗杠分情况：承诺七对不杠；弃张即"任意摸即胡"不杠；已听 → 杠；1 向听死重（拆第 4 张不比捏差）→ 杠；
  其余捏。
- 补杠等窗口：仅已听才补杠博杠上花，**且须"抽掉第 4 张仍听"**（不拆听，判据在 value_gang）；否则捏，
  弃牌侧 protected_tiles 保证不打第 4 张。
- chi 保守（用户 2026-09-05 收紧）：只上家、≤2 摊、**不推进向听的一律不吃**——
  已听态(0向听)的吃非爆头一律不吃（禁同级换听），未听态须严格向听-1 且浅态(≤2)才吃；
  碰/吃后能成爆头(任意摸即胡 `win_any_draw`) 的**必吃/必碰**（绝张启发式不作废，判据
  看"是否存在一条弃法到爆头" `_reaches_baotou`）。真服载荷未对拍 → 线上可 `HZ_NO_CHI=1` 关闭。
- 纪律谓词共用：绝张不碰、护七对、碰例外刻+无白、抓打圈不 claim。

## 5. 纪律/引擎挂点

### 决策接入点（两套/多套策略共用接口，base 默认=旧口径 → 未覆盖通道与旧代码一致）

| 时机 | 引擎询问 | 返回值 |
|---|---|---|
| 自家回合出牌 | `Policy.decide(board)` | `{action:discard, tile}`（摸后可胡由引擎先判） |
| 他人出牌窗口 | `Policy.decide_claim(ctx)` | peng/chi/过；`gang_ming` 仅旧口径走 legacy |
| 自家回合杠 | `Policy.decide_gang(ctx)` | `{kind:gang_an/gang_bu, tile}` 或 None |

- sim：`sim/game.py` 副露窗口 gather+优先级(碰/杠>吃、座序最近先)；杠链走 decide_gang；快照续跑可用。
- net：`net/game_loop.py` `_try_claim/_find_gang` 委托 decide_*（保留纪律 + 409 重同步）；
  线上对决策传 `_Turn.pub_counts`，sim 传 `visible_counts`，`smart._pub_counts` 统一桥接。
- 存量/进张权重：4 − 可见 − 自持（可见=各家打出+副露翻出，不含自手暗牌）。

## 6. 回归与跑法（conda env hzbot，`cd ai`）

- 全量单测：`python -m unittest discover -s tests`（约 129 项）。
- 三方 A/B：`python -m hzbot.eval.bench --n 1000 --seats smart3 smart smart hz --jobs 8`。
- 结算离线自检：`python -m tools.fan_calc_probe --offline`。
- 真服测试房：`tokens_test.json`（已 gitignore）；`selfplay --tokens tokens_test.json --policies 青龙=smart3 ...`。

## 7. 已知缺口 / 待办（→ 新会话：E 追番门 / P5 真服）

- **D（已完成 2026-09-05，129 单测绿）**：爆头含副露（`pending_baotou`= `win_any_draw(暗牌,副露)`）
  + 杠后补摸重算（杠上花×爆头叠加，`gang_draw` 随快照往返）+ scoring 杠上花位
  （`FanFactors.gang_win_coef`，默认 ×1 仅记账待校准）。详见 PROGRESS"待办 D"。
- **E 完整 EV 追番门**：`base.Policy.decide_hu` 钩子（允许"可胡不胡/打白追番"）+ `strategy/ev.py`
  （fan_now vs 追 爆头×2/财飘×4/两白转形 的 EV，保守阈值，`HZ_NO_CHASE` 开关）+ scoring 财飘/双财飘/
  七对爆头 番位（杠上花位已就绪；fan-calc 校准）。
- **热启动/手牌记忆**：上一手最佳拆块+白角色缓存，邻近手只增量重验，减少"每手全搜"与相邻回合抖动。
- P4 蒙特卡罗提速/消融、P5 真服验收（chi 载荷、杠上花/财飘 fan）、P6 RL（GPU）。

> 参考库：/Users/mac/Code/mahjong-refs/（非 git 仓库）——MahjongRepository(已 vendored 向听)、
> white0dew(majiang, 进张/癞子思路)、esrrhs(majiang_algorithm, 判胡/听牌)、CommitHu(Hangzhou-Mahjong-AI,
> 通用 RL 脚手架/敲响状态机；其 fan 模型无 爆头/杠上花/财飘，判胡/副露用财神口径也与平台不同)。
