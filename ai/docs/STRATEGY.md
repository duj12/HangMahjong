# 杭麻 AI 策略说明（策略族：smart1(原hz) / smart2(原smart) / smart3(v3) / smart4(v4+mortal) / smartctl）

> **当前主推：smart3(v3)**（2026-09-08 起）。在正式参数房（出牌3s/碰1s/吃1s · M=10）整场验证：
> 无异常退出、代打≈0、吃窗 1s 命中（SSE 事件驱动）。smart2 保留为 A/B 基线；smart4(mortal) 为实验臂。
> comp/正式参赛已切 `--policy smart3`。

> 本文梳理当前打法定调：规则口径、牌效地基、判胡、弃牌、副露/杠决策分层与代码入口。
> 面向"杭麻竞技"（M=10、每场 16 局、底分 1、YouCaiBiKao=false；只自摸）。

## 0. 规则速览（平台口径，指南 §1）

- 136 张；**白板=财神=百搭**：不能被吃/碰/杠作副露；在手里可留、可打、可作百搭补牌。
  **摸到白板补成胡是允许的自摸胡（胡张可为白）**；恰好 4 白不算爆头。
- **只能自摸胡**（无点炮、禁抢杠胡）。
- 胡 = 4 面子+1 将；**七对仅门清**；吃最多 2 摊、碰/杠不限。
- **爆头**：摸牌前暗牌处"摸任意 1 张即胡"态（本质 = 完整面子 + 富余财神，或 6 对+财神）；
  **不要求门清**——含副露时同样可能（暗牌 = 面子+财神富余即任意摸即胡）。恰好 4 白不算爆头。
- 抓打圈：打出财神后一圈，其余不能吃/碰/明杠（可暗杠与自摸胡）；出牌只能打刚摸的。
- 牌底最后 10 墩不摸且禁杠；流局庄连庄。
- 计分(待 fan-calc 校准)：总番 = 1 × 分支(平胡/七对) × 2^动作链(每杠/**飘**) ×(4白×2)×(爆头×2)；
  庄胡三家付×8、闲胡庄×8/闲×1。财飘/双财飘/杠上花/七对爆头番位见 §7(未校准，配置在 scoring.FanFactors)。
- **财飘(飘)**：判胡点(摸牌后可胡)不强制自动胡，可弃胡切白进入财飘——每飘 = 本局再胡 ×2
  (可连飘)；**飘的前提 = 切白后暗牌仍"摸任意即胡"**（否则打白下一张未必胡=白搭）。超时未响应
  才由服务端自动胡兜底(net/P5)。sim 引擎记 `_Seat.drift`，smart3 走 decide_hu/ev.py 判断。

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
- 判胡不强制自动胡（指南口径）：摸牌后可 hu 也可弃胡——**smart3 走 decide_hu EV 追番门**
  （能胡且"切白后仍任意即胡"、墙深 → 弃胡切白进财飘，`drift`×2/飘）；smart2/smartctl/smart1 保持"能胡就胡"（decide_hu 默认 hu）。net 侧接线在 P5 真服（超时服务端自动胡兜底）。

## 3. 策略族与选择（弃牌三档：v2 / v3 / v4）

| 名称 | 代码 | 弃牌 | 副露/杠 |
|---|---|---|---|
| smart1(原 hz) | `strategy/hz.py`(+discard/seven 旧启发式) | 结构分（旧 MVP，锦标赛兜底） | 旧口径 |
| smart2(原 smart) | `strategy/smart.py::SmartPolicy`(efficiency=v2) | **v2**：min 向听 → 门控进张(候选≤6 且无白) → 旧结构分 | P3b `value_claim/value_gang` |
| smart3 | `strategy/smart.py::SmartV3Policy`(v3) | **v3**：min 向听 → 精确存量加权 ukeire 最大（带白也走，候选多时结构预筛封顶） | P3b 同上 |
| smart4 | `strategy/smart.py::SmartV4Policy`(v4) | **v4 = v3 池 + mortal 顾问重排**（见下） | P3b 同上（=smart3） |
| smart4p | `SmartV4PolicyNet` | 同 v4，但咨询 policy/mortal.pth（AWR policy 小网） | P3b 同上 |
| smartctl | `SmartPolicyControl` | v2 同 smart2 | **旧口径**（A/B 对照臂，隔离副露收益） |

弃牌硬约束：永不出财神；抓打圈只打刚摸；`protected_tiles` 保护"捏着的杠张"，无其它可打才解禁。

### 三档弃牌判定的差别（同为"先求 min 向听，再在 同向听 候选里取舍"）

- **v2（smart2，原 smart）＝旧口径平手**：非听态同向听 → `_advance_sum`（门控）＋旧结构分
  `_struct_score_v2`（只算**自持邻牌**、不含牌山存量）。候选>6 或含白时退回结构分。
  它不对"路线（普通/七对）"做系统取舍，平手结果随门控/结构分漂移——可能落到**保七对支线**。
- **v3（smart3）＝纯最大进张**：非听态同向听一律用 `_eff_total`＝精确存量加权 ukeire
  （`ukeire` 的 win+advance 权重，扣除可见/自持），`_struct_score` 计入邻牌**存量**（4-可见-自持）。
  候选过多先用含存量结构分预筛封顶（无白 8/有白 3）再取 eff 最大。**倾向"面子手一向听"**
  ——当一手"面子 1 向听 vs 七对 1 向听"并存时，v3 无脑倒向有效张多的面子路（七对路常因
  摸牌更窄而输给面子路，见下例；需要"好七对优先"时可另配取向，目前没有）。
- **v4（smart4）＝v3 池 + mortal 顾问**：弃牌骨架与 v3 **逐字一致**（含 tenpai 分支、
  保护张、财神排除），唯一分歧在**非听态同向听池内的最终弃张**：先把当前手按财神具体化
  成真牌、合成自视角 mjai 事件流喂 mortal（v4 网 / smart4p 为 policy 网），在池内取模型
  argmax；任何异常/无依赖/脏局 → 回退 = v3。**门控**：只在"全场尚无副露/杠的干净局面"
  （`HZ_MORTAL_GATE=loose` 放开）咨询——那是立直 obs 最标准、弃牌顾问最适用的位置。
  net 路径（game_loop）已接 trace，真服可真正咨询；sim 与 net 行为同源。无 torch/riichi 的
  环境（hzbot）smart4 恒 = smart3。

**v2 vs v3 的典型分歧（例，334456699b + 567t + 南南，14 张门清）**
所有弃张 best 都是 1（两条路线并存）：v2 弃 5t（保七对 1 向听，面子退 2），v3 弃 3b/9b
（保面子 1 向听，七对退 2）。按有效张数：弃 3b/9b 路 = 17 张(6 种) > 弃 5t 七对路 = 13 张
(4 种) → v3 的面子路更强，v2 的"保七对"是旧平手副作用而非策略意图。

- 决策对拍：v3 在 180+ 随机手上 **0 次劣于 v2**（按弃后手真实 ukeire 计）；离线 A/B 方向
  smart3≥smart2（CI 未显著分开）；**真服测试房多次复现 smart2>smart4>smart3**（CI 宽、样本小），
  疑与白板判胡假阴性（已修，见 hu 白补顺子低位）、决策耗时/代打、真服计分口径有关，待更多验证。

## 4. 判胡点 财飘/追爆头/杠爆（V3/V4 已实现并多轮真服拍板）

> 仅 V3/V4 走 `decide_hu`（smart1/smart2 恒胡，不动）。sim 与 net 共用 `hzbot.strategy.ev` /
> `claim` 纯函数。真服超时仍由服务端自动胡兜底。

**财神口径**：平台认摸白可胡；白板不能被吃/碰/杠作副露，可切可飘。
**爆头(听)** = 摸前暗牌处 `win_any_draw`（任意 34 张即胡），不要求门清，恰 4 白除外。
net 侧 `pending_baotou` **本地**按摸前手算（不再依赖服务端 god.baotou，避免真服未置位把爆头当普通听误拒）。

### 自家摸牌回合的决策序
1. **杠爆先杠**（`ev.find_gang_baotou`）：存在 补杠/暗杠 且“抽掉杠张后手仍 `win_any_draw`（补摸必胡=杠上花+爆头）”→ 先杠，补摸后自摸。抓打圈里禁补杠、只许暗杠。非此形不杠。
2. **判胡点** `decide_hu`（能胡时问拒不拒）：
   - **抓打圈**（别家打白后、本座被圈）→ **必须胡（护）**：飘家财飘×2 危险，别放它跑；自己打白(在飘)不受限。
   - **爆头听(pending)**：**摸白 → 财飘**（切白记一飘、保持爆头听）；**摸真牌成胡 → 直接爆头自摸胡**（不再拒胡追/飘）。
   - **非爆头听**：
     - **无脑飘**（`ev.chase`）：能切白且切后仍 `win_any_draw` → **弃胡切白记飘**（×2^飘，可连飘）；**EV/fan 门已去**，只留墙深(还有摸牌机会)守卫。**庄闲都追**（确定性）。
     - **有爆必爆**（`ev.chase_baotou`）：任意牌型(含七对/单白七对)若能“弃一张非白 → **立即** `win_any_draw`”→ 弃胡追爆头（**k0，庄闲都追**）；普通平胡双白的“**再摸一把收紧(k1)**”投机**仅闲家**——庄家(×8)自摸能胡就胡，不为两白拆搭赌后面摸到（`allow_k1=not is_dealer`）。**弃张用 `_most_expendable`（字牌/孤张/边张先切、保留两面活搭）**，不再按 id 乱拆。
   - 都不满足 → 直接胡。
   - 副露窗口/弃牌侧追爆头不区分庄闲（别家打胡牌能副露仍副露）。

### 副露窗口（他人出牌，`claim_reform`）
- **副露白富余飘**：碰/吃后若能“弃 1 张白仍 `win_any_draw`”→ 副露并**切白记飘**。
- **副露后进爆头听**：碰/吃后若能“弃一张非白 → 立即 `win_any_draw`”→ 弃那张进爆头听（下巡摸任意即胡）。
- 否则按 **进张面最窄**切（对子 < 坎/边 < 两面），保持听牌、留 ≥1 白（§E 副露改听）。
- 守卫：好七对不拆；`HZ_NO_CHI=1` 禁吃；抓打圈不 claim。

### 弃牌侧（非判胡点）
- 手中 ≥2 白 → 出牌优先朝「单调 + 富余白 / 吃碰后爆头」结构做、拆差搭（副露/摸面子后继续收紧）。

### 判据与实现
- 任意即胡 = `engine.win_any_draw`（含白补顺子低位、4 白除外）。
- 杠爆 = `find_gang_baotou`；飘记账统一在 sim `_discard`/平台（爆头圈切白=飘，任意回合）。
- badcase 样例回归集：`tests/test_badcases.py`（正常胡/财飘/追爆头/追七对爆头/单白/副露白飘/副露进爆头/k1保两面/杠爆/抓打圈护/爆头摸真牌胡）。

## 5. P3b 副露/杠（strategy/claim.py，sim 与 net 共用 decide_claim/decide_gang）

- 暗刻(手 3 张)+对手打第 4 张（`value_claim` 顶层，V3 先于 claim_reform）：
  - **听牌圈(0 向听)：直接明杠** —— 非抓打圈、墙深够、杠后(手 3 张全上+1 组杠面子)**仍听**才杠
    （`_ming_gang_ok`）。爆头/财飘圈杠后仍任意即胡 → 杠上补摸必胡（杠上花×爆头）。
  - **未听(≥1 向听)：先碰** —— 收成明刻、多出的那张留手当普通浮张（先留着不丢），
    **碰后不退向听(不劣)** 才碰。跨"顺+对"复用的假刻（456+55 的三张 5b）杠/碰都拆 → 过。
  - 记账走共享 `engine.state.apply_gang(kind=ming)`（删手 3 + 只挂 1 副 gang_ming），无重复计副。
- 对子(2 张)+对手打第 3 张：**远态也碰**（不再限 ≤2 向听浅态）——碰成明刻=“补杠种子”，之后
  自摸第 4 张可补杠 ×2+补摸；碰后不劣即可收；绝张不碰（第 4 张已亮/死，补不了杠）。
- 暗杠分情况：承诺七对不杠；弃张即"任意摸即胡"不杠；已听 → 杠；1 向听死重（拆第 4 张不比捏差）→ 杠；
  其余捏。
- 补杠等窗口：仅已听才补杠博杠上花，**且须"抽掉第 4 张仍听"**（不拆听，判据在 value_gang）；否则捏，
  弃牌侧 protected_tiles 保证不打第 4 张。
- chi：只上家、≤2 摊、**严格推进向听(向听-1)才吃**；**两面好型(23~78)远态(≥2向听)不吃**
  （好型留着自摸/日后吃，别拆死），**愚形(坎张/边张 46/79/12/89)远态也能吃**——已听态(0向听)的
  吃非爆头一律不吃（禁同级换听）。碰/吃后能成爆头(任意摸即胡 `win_any_draw`) 的**必吃/必碰**
  （绝张启发式不作废，判据看"是否存在一条弃法到爆头" `_reaches_baotou`）。真服载荷未对拍 → 线上可
  `HZ_NO_CHI=1` 关闭。
- 纪律谓词共用：绝张不碰、护七对、碰例外刻+无白、抓打圈不 claim。

## 6. 纪律/引擎挂点

### 决策接入点（两套/多套策略共用接口，base 默认=旧口径 → 未覆盖通道与旧代码一致）

| 时机 | 引擎询问 | 返回值 |
|---|---|---|
| 自家回合出牌 | `Policy.decide(board)` | `{action:discard, tile}`（摸后可胡由引擎先判） |
| 他人出牌窗口 | `Policy.decide_claim(ctx)` | 明杠（已听+杠后仍听，=补杠口径）/ peng/chi/过；legacy 无条件明杠 |
| 自家回合杠 | `Policy.decide_gang(ctx)` | `{kind:gang_an/gang_bu, tile}` 或 None |

- sim：`sim/game.py` 副露窗口 gather+优先级(碰/杠>吃、座序最近先)；杠链走 decide_gang；快照续跑可用。
- net：`net/game_loop.py` `_try_claim/_find_gang` 委托 decide_*（保留纪律 + 409 重同步）；
  线上对决策传 `_Turn.pub_counts`，sim 传 `visible_counts`，`smart._pub_counts` 统一桥接。
- 存量/进张权重：4 − 可见 − 自持（可见=各家打出+副露翻出，不含自手暗牌）。

## 7. 回归与跑法（conda env hzbot，`cd ai`）

- 全量单测：`python -m unittest discover -s tests`（约 164 项）。
- 三方 A/B：`python -m hzbot.eval.bench --n 1000 --seats smart3 smart2 smart2 smart1 --jobs 8`。
- 结算离线自检：`python -m tools.fan_calc_probe --offline`。
- 真服测试房：`tokens_test.json`（已 gitignore）；`selfplay --tokens tokens_test.json --policies 青龙=smart3 ...`。

## 8. 已知缺口 / 待办（→ 新会话：P5 真服 / 热启动）

- **D（已完成 2026-09-05）**：爆头含副露（`pending_baotou`= `win_any_draw(暗牌,副露)`）
  + 杠后补摸重算（杠上花×爆头叠加，`gang_draw` 随快照往返）+ scoring 杠上花位
  （`FanFactors.gang_win_coef`，默认 ×1 仅记账待校准）。详见 PROGRESS。
- **E（已完成 sim 侧 2026-09-05，149 单测绿）**：判胡点 EV 追番门——指南口径"摸牌后可胡
  不强制自动胡，可弃胡切白进入财飘"；smart3 走 `decide_hu`→`strategy/ev.py`，仅当**切白后仍
  任意即胡**(飘的前提)且墙深才弃胡切白，`drift`×2/飘（`FanFactors.drift_coef`，可连飘）。
  详见 PROGRESS"E 追番门"。**net 侧 decide_hu 接线留 P5 真服**（超时服务端自动胡兜底）。
- **热启动/手牌记忆**：上一手最佳拆块+白角色缓存，邻近手只增量重验，减少"每手全搜"与相邻回合抖动。
- P4 蒙特卡罗提速/消融、P5 真服验收（net decide_hu 接线、chi 载荷、杠上花/财飘 fan 对拍）、P6 RL（GPU）。

> 参考库：/Users/mac/Code/mahjong-refs/（非 git 仓库）——MahjongRepository(已 vendored 向听)、
> white0dew(majiang, 进张/癞子思路)、esrrhs(majiang_algorithm, 判胡/听牌)、CommitHu(Hangzhou-Mahjong-AI,
> 通用 RL 脚手架/敲响状态机；其 fan 模型无 爆头/杠上花/财飘，判胡/副露用财神口径也与平台不同)。
