# 杭麻 AI 两套策略总览（hz / smart）

> 面向杭州麻将平台的两套可参赛策略。判胡/副露/杠/结算**共享同一套引擎**与纪律，
> 差异只在"决策层怎么选"。离线以 `hzbot.eval.bench` duplicate 为唯一评测真源，
> 线上经 `Policy.decide / decide_claim / decide_gang` 由 `net/game_loop` 驱动
> （engine 只负责提交/记账/抓打圈纪律/409 重同步）。
>
> 更新：2026-09-05。规则口径与 hz 细节另见 `docs/STRATEGY.md`；里程碑见 `docs/PROGRESS.md`。

## 0. 两者共同地基

- 引擎判胡唯一真源 `engine/hu.py`（`win_from_state`/`partition_ids`/`is_baotou`），
  只自摸、白板=财神不吃碰杠、爆头/七对/吃≤2摊/牌底禁杠/抓打圈按平台口径。
- 向听/进张牌效 `engine/eval_hand.py`（权威普通胡向听 + 七对 + ukeire/任意胡/听牌张，
  与官方 fan-calc 对拍一致）；本地计分 `engine/scoring.py`。
- 离线整局引擎 `sim/game.py` 可中途快照续跑（MC rollout 用地基）。

### 决策接入点（两套共用接口）

| 时机 | 引擎询问 | 返回值 |
|---|---|---|
| 自家回合出牌 | `Policy.decide(board)` | `{action:discard,tile}`（摸后可胡由引擎先判） |
| 他人出牌窗口 | `Policy.decide_claim(ctx)` | peng/chi/过；`gang_ming` 仅 hz 走 legacy |
| 自家回合杠 | `Policy.decide_gang(ctx)` | `{kind:gang_an/gang_bu, tile}` 或 None |

`base.Policy` 默认实现 = 旧口径（`strategy/claim.py` 的 `legacy_*`），故 hz 与
smart 未覆盖的通道行为与旧代码逐字节一致；`strategy/claim.py` 提供两套共用的
纪律谓词（绝张/护七对/碰例外）与 Smart 的 `value_*` 决策。

---

## 1. hz —— 旧 MVP 启发式（基线/对照，速度优先）

类：`HzPolicy`（`strategy/hz.py`）。定位：稳、快、可作离线对照臂与历史战绩基准。

- **判胡即胡**：摸后 14 张结构性成胡就 `hu`（不赌弃胡/财飘/杠链）。
- **出牌** `strategy/discard.py::pick_discard`（启发式）：
  优先打某张能成爆头听 → 成听且听张面广；否则保财神、按"结构价值"排序：
  孤张字牌最该先切，一九孤张次之，中张单张/邻牌保留（2026-09-05 修正：字牌单张价值不再高估）。
  承诺七对（`strategy/seven.py::seven_committed`，门清阈值形态）时改走
  `pick_discard_seven` 保对子、丢孤张。
- **副露/杠**：走 base 默认 legacy —— 他人弃牌 **明杠遇即杠 / 碰(绝张不碰 + 护七对) / 不吃**；
  自家回合暗杠>补杠即杠（暗杠抓打圈内也允许，补杠限非抓打圈）。
- 代价：不做"进张数/5-block"与换听转爆头的精细决策；强在确定性快。

---

## 2. smart —— 统一牌效策略（推荐参赛，主 AI）

类：`SmartPolicy`（`strategy/smart.py` + `strategy/claim.py`）。定位：向听最小化 +
**进张数最大化** + 用户口径的副露/杠时机。分层：

### 2.1 出牌（`_pick_discard`）
对每张候选算"弃后 13-3M 手的向听"，取最优（普通胡/七对取 min，自动权衡）；
同向听时：
- **已听(S0=0)**：优先能成爆头(任意摸即胡)的弃法 → 否则听牌张剩余最多；
- **非听态**：同向听候选改按"弃后**有效进张数**"取最大（`_advance_sum`：摸 t 能降向听
  的剩余张数；门控：候选≤6 且弃后无财神才跑，否则结构分兜底）——这是 5-block 理论的
  计算化（参考 white0dew/majiang `evaluator.ts getEffectiveTileInfo` 口径）。
- 硬约束：永不出财神；抓打圈只打刚摸；`protected_tiles` 保证不打"捏着等杠"的第 4 张。

### 2.2 副露 `decide_claim` → `value_claim`（P3b，用户口径）
纪律先行：财神不可碰吃 / 抓打圈不 claim / 吃只上家且 ≤2 摊 / 承诺七对不 open。
- **永不明杠（明杠→先碰）**：对手打出第 4 张而手有 3 张时，不主动 `gang_ming`，
  评估碰成明刻、**手里留第 4 张捏着**，等窗口补杠博杠上花。
- **碰/吃接受判据**（`_accept_open`）：开后"任意摸即胡"(爆头必胡) 无条件收；
  已听只收"不破听且质量不降/转爆头"的换听；未听只收向听严格下降且从浅态开
  （普通碰 s0≤2、chi s0≤2 且推进）——远态不吃碰、不杀好型。

### 2.3 杠时机 `decide_gang` → `value_gang`（P3b）
- **暗杠分情况**：承诺七对不杠（4 张可当两对）；已听(S0=0) 杠（杠上花博滚）；
  1 向听且第 4 张是"死重"才杠；远态捏着（保留拆张灵活性）。
- **补杠等窗口**：仅"不补杠已能听"(S0=0) 才补杠去博杠上花/×2；否则把第 4 张捏着，
  由 `protected_tiles` 保证弃牌不打出；抓打圈/牌底禁杠由引擎纪律挡。

### 2.4 对照臂（A/B 用）
`SmartPolicyControl`（`smartctl`）= smart 弃牌 + 旧口径副露/杠（无 chi、明杠遇即杠），
bench 里用于隔离"副露决策 + 杠时机"本身的收益。

---

## 3. 两套差异速览

| 维度 | hz | smart |
|---|---|---|
| 出牌判据 | 结构启发式 + 听张 | 向听最小 + 有效进张最大 |
| 七对 | 硬阈值承诺走专用出牌 | 向听(普通/七对取 min)自动权衡 |
| 明杠 | 遇即杠 | 不主动（先碰、捏第 4 张待补杠） |
| 补杠 | 摸到即补（非抓打圈） | 等窗口（已听才补杠） |
| 暗杠 | 凑 4 即杠 | 分情况（七对/远态捏，近听/已听才杠） |
| 吃 chi | 不吃 | 保守吃（上家、≤2 摊、明确推进） |
| 速度 | 快 | 略慢（进张/牌效评估，已带门控） |

## 4. 评测与使用

```bash
# 离线 duplicate A/B（在 ai/，conda env hzbot）
python -m hzbot.eval.bench --n 2000 --seats smart smartctl hz hz --jobs 4
# 全量单测
python -m unittest discover -s tests
# 线上测试房对练（tokens_test.json 持令牌）
python -m hzbot.main selfplay --tokens tokens_test.json \
  --roles 青龙 白虎 朱雀 玄武 \
  --policies "青龙=smart,白虎=smart,朱雀=hz,玄武=hz" --rounds 3
```

代表性结果：
- P3a（弃牌升级）：smart vs hz 400 局均分 +0.98，CI 不重叠 → 显著。
- P3b（副露/杠/chi）：A/B n=2000 smart +0.84 vs smartctl +0.03 vs hz −0.43。
- 线上 4-bot 小样本：smart(+11.75/局，4 桌 3 胜) vs hz(−3.1) vs random(−5.5)（方向性）。

## 5. 已知缺口
- 真服 chi 提交载荷格式未校准 → smart 的吃在线上被 409 拒绝（判断逻辑就绪，payload 待接入指南对拍）。
- MC 层（`strategy/mc.py`）naive 版消融未胜出，默认关闭，留待提速/对手模型后启用。
- `round_ended` 事件在测试房不推送 → 线上战绩统计走 GamePlayer 终局"我净"日志。
