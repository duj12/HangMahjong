# 杭州麻将 AI 提升 — 项目进度 (PROGRESS)

> 更新：2026-09-08。目标：先补基础牌效 → 蒙特卡罗 → 多 AI 对战 RL（开发计划见
> `/Users/mac/.claude/plans/immutable-snuggling-seahorse.md`）。

## 已完成里程碑（均有单测；`hzbot` 环境全绿 + 模型项需 `hzbot-mortal` env）

### 真服 net 收敛：吃碰窗口改协议原生 + 10 桌等待归零（2026-09-11/12）

**背景**：旧结论"10 桌必丢、零丢需 M≤4~6"出自旧架构——吃碰窗靠**每帧拉全量 `seq=0` 快照**判相位
（实测一轮烧 5132 次全量快照）。本轮把窗口判定改成**协议原生的客户端本地跟踪**，再以同口径自由对战
（M=10 × Rounds=8，smart3，每臂 10 局）逐项 A/B 定位。

**改了 4 件事**（提交链 `0193bb6` → `6a09d6a` → `bfe0a65` → `9b195da` → `e1e95d6` → `91cdca5` →
`ddaacef` → `4cb8e0c` → `1385abe`）：

1. **窗口改本地状态机**（`0193bb6`）：协议 §2.1 明写「窗口『已响应』状态须客户端本地跟踪」，
   §1.6 写窗口「固定走满」、时长取房间 config。据此删掉 `_peek_claim_peng_gang`（SSE 每帧
   `GET /state?seq=0` 全量快照探碰窗）与 `HZ_SSE_CLAIM`；碰/明杠改为"收到他人弃牌事件即判即交"，
   吃由 `_win_phase` 本地窗口驱动。→ 全量快照 `seq=0` 从 102/轮 降到 23~50。
2. **吃窗挂服务端权威信号**（`bfe0a65`）：吃窗**不能用本地时钟猜**（起点是"事件摄入时刻"，摄入
   滞后会把整个窗口推后）。改用事件流里的 `timeout{data:{kind:"response",window:"peng"}}`——服务端
   在碰窗走满那一刻发出，一到即开吃窗并提交；本地定时器只作兜底。→ chi 达成率 44%→84%，
   且"本地定时版"冒出来的 24 条 chi 409 **归零**。
3. **吃/碰成立后立刻出牌**（`9b195da`）：见下「代打根因」。
4. **net 参数收敛**（`91cdca5`/`ddaacef`/`4cb8e0c`/`1385abe`）：见下「参数结论」。

**代打根因（`9b195da`）**：房 `a_178f3b7fe06a` b0 第 3 局——20:55:33 吃 2w 成功，**吃的回声
20:55:35 才被摄入**（滞后 2s），此时才决策弃 4w → POST 正撞在 `DiscardTimeoutSec=3s` 截止点 →
409 → 服务端按超时代打，替我们打出**白板**（权威：seq505 chi@ts333 → seq506 tile_discarded
白@ts336，恰好 3s）。本地手牌当时**是正确的吃后状态**（4w 仍在手、弃它合法），**不是记账漂移**。
**碰同理**（三个旧房共 3 例"刚碰完就出牌超时"）。修法 `_book_meld_optimistic`：吃/碰提交返回 200
即本地记账（走同一份 `engine.state`）并**立刻出牌，不回等回声**；回声到达时按 `_booked` 计数消账。
→ 超时摸切 14→0，"吃碰后立刻超时" 3 例→0。

**参数结论**（8 轮同口径自由对战，各 10 局 M=10；④=D 的参照，⑤/A/B/C/D 见下）：

| 配置 | ④ | ⑤ | A | B | C | **D（现默认）** |
|---|---|---|---|---|---|---|
| MAX_CONC / TOTAL_RPS / jitter / ingest | 6/10/有/长轮询 | 10/16/无/长轮询 | 6/16/无/长轮询 | 6/16/无/SSE | 6/10/无/长轮询 | **6/10/有/长轮询** |
| 超时摸切（权威 `timeout{kind:"discard"}`） | 0 | 7 | 6 | 14 | 8 | **2** |
| 429 | 47 | 1056 | 1216 | 409 | 111 | **45** |
| 摄入闭环 >1.2s | 31 | 47 | 30 | 38 | 32 | **22** |
| 弃牌窗口吃紧 >1s | 51 | 69 | 50 | 50 | 49 | **41** |
| chi 达成率 | 84% | 81% | 89% | 89% | 87% | **96%** |
| **吃碰杠漏没漏** | 不漏 | 不漏 | 不漏 | 不漏 | 不漏 | **不漏** |

- **并发闸 6、令牌桶 10/s**：开到 10/16 只换来上千次 429（每次退避 `sleep 1s`）→ 摄入反被拖慢
  （超时摸切 0→7）。顶到文档上限 16/s 并不划算——**速率不是并发那条约束，别顶满**。
- **jitter 与 pending 退避都要留**：删掉后同配置（C vs D）**五项指标同时变差**（超时摸切 8 vs 2、
  429 111 vs 45、摄入闭环 32 vs 22、弃牌窗口吃紧 49 vs 41、chi 87% vs 96%）。它们是**预防同拍**
  （重挂前 0~0.38s 错峰；30s 空等后 0.15~0.9s 错峰），与 http.py 的 **429 退避（兜底）互补**，
  不是一回事。
- **ingest 保持长轮询**：SSE（`HZ_SSE_INGEST=1`）只赢 429（少 3 倍），但长轮询是"事件发生瞬间服务端
  把已挂着的响应还给你"（0 往返），SSE 是"收到信号再拉一次"（+1 往返）→ 超时摸切 6→14 反而更差。
  它**不占并发槽**的价值要等"大量空闲桌/更大 M"的场景才体现；开关保留。

**验证口径（踩过的坑，务必照做）**：
- 权威数据：`/api/test-rooms/{room}/games` → `/api/test-rooms/{room}/games/{batch}/events`
  （免认证，auto/test 房可拉；auto 房会话结束后会被回收，要趁早拉）。
- **计数陷阱**：日志里"被拒"的行**不要以 `claim {…}` 开头**——会被"按前缀统计成功数"的脚本误计
  （实测把 8 次被拒算成成功，造出 peng "46 vs 权威 40" 的假差异）。已改为
  `{action} 被服务端拒绝（跳过重同步）`。
- **时钟**：本机比服务器**慢约 3s**（`curl -I` 看 `Date` 响应头即可复核）。凡"本地日志时刻 − 事件 ts"
  的 dt 都**偏小 ~3s**；服务端内部的事件间 delta（如 chi→代打 = 3s）不受影响。
- `timeout{kind:"response", window:peng/chi}` 是**每个座位每次弃牌**都发的"窗口流逝"标记
  （≈3×弃牌数），**不等于我方漏吃碰**，别当指标用。
- 参考：`ai/logs/free_smart3_*/RESULT.md`（每轮的完整指标与归因）。

### 自由对战接入 + 真服限频/吃碰丢实测（2026-09-10 晚）
- **自由对战工具**：`hzbot/main_free.py` —— 用**全局 token**（`POST /api/users` 得，`/api/me` 的
  tournament_id 为空串）`POST /api/match` 入席(kind=auto)，满 4 人开 M=10 场并发 × Rounds=8，打完自动退。
  **默认策略 smart3**（`--policy` 不传即 smart3）。令牌放 `tokens_free.json`（gitignore）。
  一个 auto 房占该用户 M=10 格（同用户同时上限 16 场）→ 一个全局 token 基本只能同时在 1 个 auto 房。
- **限频真因（重要）**：服务端掐的是**并发在飞请求**——实测稳速 ≤12/s 无害，**并发 >~8 即 429**
  （`tools/probe_live.py` 在活跃房压测：稳速 12/s 0 个 429、16/s 起 429；并发 k 的 429≈k−8）。
  故「10 桌各挂一条长轮询」= 长期 10 并发 → 必超。**不是**每用户 16/s 速率墙的问题（旧 README/注释写
  8/s、16/s 都是速率口径，会误导）。据此加了 http 全请求令牌桶(默认 10/s+burst1) + 并发闸 MAX_CONC=6。
- **429 与吃碰丢不相关**：M=10 单账号 6 轮对照——run2(桶12/3，263×429) 与 run3(桶10/1，30×429) 的吃碰
  丢失几乎一样（碰12/吃2 vs 碰13/吃2）。**把 429 压到 0 也不会让吃碰零丢**。
- **吃碰丢的真正瓶颈 = 10 桌窗口争抢/时序**（4 个 bot 抢同一 1s 窗）；反证 **M=4 时实测 0 丢**
  （r3：claim 全成功、409/429/代打 全 0）。**结论：要零丢 → 单账号别跑 10 桌，M≤4~6。**
- 途中两次"帮倒忙"已回退（默认关，保留开关）：① SSE 全量 `seq=0` peek（自烧 GET，263→更差）；
  ② SSE-notify 驱动短拉摄入 `_poll_short`(HZ_SSE_INGEST=1)（短拉拖慢 claim）；③ urgent 严格排队
  （claim 误窗）。最终保留：长轮询为主 + 令牌桶 + 并发闸 + 429 不打断会话 + 错峰 jitter。

### claim 副露放开：暗刻听圈明杠/未听先碰、远态对子也碰、吃推进不限深（2026-09-10，用户拍板）
- 暗刻(手 3 张)+别家打第 4 张：**听牌圈(0 向听)→直接明杠**（杠后仍听才杠，博 ×2/杠上花，爆头/飘圈杠后
  补摸必胡）；**未听(≥1 向听)→先碰**——收成明刻、多出的那张留手当普通浮张（先留着不丢），碰后不退向听
  (不劣)才碰；跨"顺+对"复用的假刻（456+55 的三张 5b）杠/碰都拆 → 过。`value_claim` 顶层 + V3 `decide_claim`
  先于 `claim_reform`。
- **对子(2 张)+别家打第 3 张：远态也碰**（去掉旧 ≤2 向听浅态上限）——明刻=“补杠种子”，之后自摸第 4 张可
  补杠 ×2+补摸；碰后不劣即可收；绝张不碰。
- **吃：严格推进向听(向听-1)才吃**（`_accept_open` 去掉浅态上限），但**两面好型(23~78)远态(≥2向听)
  不吃**（好型留着自摸/日后吃，别拆死）；**愚形(坎张/边张 46/79/12/89)远态也能吃**。已听态(0)非爆头仍不吃。
- 记账走共享 `engine.state.apply_gang(kind=ming)`（删手 3 + 只挂 1 副 gang_ming），sim/net 同源，
  不重蹈 fb2a38b 补杠“重复计一副”覆辙。
- 用例：A 已听独立刻→gang_ming；E′1向听/G2向听死刻→peng(留浮张)；D 听但假刻拆听→过；远态对子(3/4向听)
  →peng；远态吃(3向听)推进→chi。**205 单测绿**。待离线 A/B 验证收益。

### 七对追爆头（2026-09-08 晚；真服复盘发现）
- 现场 t_37ac5dd0310d b0：玄武 `7788w8b1t1t6t7t9t9t白白` 摸 6t → 白补两单的**七对 fan=2**（平台
  fan-calc 确认 2 番）直接胡；其实弃 `8b`/`7t` 剩 `5自然对+单7t+白白` = **win_any_draw(摸任意34/34即胡)**，
  下巡自摸即爆头，番远高 → 本应弃胡追爆头。
- 根因：`ev.py chase_baotou` 硬编码 `is_chiitoi_ids → return None`（七对一律不弃胡追爆头）。
- 修（**有爆必爆**，任意牌型统一）：判胡点若能“弃一张非白 → **立即** win_any_draw(任意即胡)”
  就弃胡追爆头，不设牌型/番/白数限制（七对含单白/双白均适用）；唯一不追 = 墙浅无摸牌机会
  (wall-tail<min)；非立即的旧“双白拆搭退听”扩展仅保留给普通平胡。现场 `7788w8b116t799t白白`
  摸 6t 现在会弃 8b 等下巡爆头，而非直接胡 2 番七对。
- 用例 4 个（现场 8b、单白七对 7t、豪华无立即不追、墙浅不追）；171 单测绿。待离线 A/B 消融验证收益。

### 爆头圈出白 = 财飘 + 副露白富余飘（2026-09-08 晚，用户口径确认后实现）
- **口径（用户）**：爆头圈(任意即胡)内切出白板 = 财飘 ×2（切白后仍任意即胡才成立）；不论回合。
- ① sim 记账统一：`game._discard` 里任何“打白且切后仍 win_any_draw”都 `drift+=1`（判胡点弃胡切白/
  副露切白/普通打白统一），移除 `_ask_hu` 里仅判胡点的旧记账 → 平台“爆头圈出白=飘”离线一致。
- ② `claim.py claim_reform` 加**白富余飘优先**：吃/碰某待牌后若**弃 1 白仍任意即胡** → 强制弃白
  记飘（如 `234w12334567b白白` 上家打 2/5/8b → 吃并弃白，而非弃 3w）。
- 单测 +2（claim_reform 弃白优先 2b/5b/8b、sim 吃后切白记 1 飘）；173 全绿。
  真服待验：SSE 吃窗后强制弃白能否稳定生效 + 平台 detail `飘` 计数。
- **无脑飘（追平 有爆必爆）**：`ev.chase` 去掉 EV/fan 门——判胡点只要“切一张白后仍任意即胡
  (win_any_draw)”且墙够(还有摸牌机会) → 无条件弃胡切白飘（不再比 fan×margin；`drift_coef/
  baotou_coef/p_anywin/hu_margin` 不再参与判胡点，仅墙深保留）。sim `_discard` 统一记账因此
  天然覆盖。全量 173 绿。
- **追爆头两缺陷修复（真服复盘 t_3ffbc65dbed1 b0 第8局）**：
  - ① 拒胡弃张判据：`chase_baotou` 弃张平手不再按 id(曾拆 67t 两面)，改 `_most_expendable`：
    字牌/孤张/边张先切、保留两面活搭（§4 E 口径）。
  - ② 副露后弃孤张进爆头听：`claim_reform` 加“弃一张非白→立即任意即胡(爆头听)”分支（碰后
    该弃 7t 留西西白白=任意即胡，原来切西西守听）。
  - **badcase 回归集 `tests/test_badcases.py`**：正常胡/财飘(切白)/有爆必爆/七对追爆头/单白七对/
    k1 保两面/副露白富余飘/副露后进爆头听 —— 每轮全量 unittest 自动回归。全量 181 绿。
- **抓打圈护胡规则（2026-09-08 更晚）**：别家飘财/打白后的抓打圈里（`catch_discarder` 为他座、
  本座被圈），摸到能胡**必须护（胡）**，不许无脑飘/追爆头放飘家继续跑（输大）。若本座自己是
  打白方（自己在飘）则不受限、照常追连飘。实现：`HuCtx.catch_play` 字段 → sim `_hu_ctx` / net
  `_decide_hu_decline` 传入 → V3 `decide_hu` 开头 `catch_play` 即返回 "hu"。全量 184 绿。
- **杠爆先杠（2026-09-08 更晚；真服复盘 b1）**：判胡点/自家摸牌回合，若存在 补杠/暗杠 使“抽掉
  杠张后手仍任意即胡(win_any_draw)”→ **先杠**（补摸必胡 = 杠上花+爆头，比直接胡/拒胡追爆头都大）。
  例：南南南+8b8b8b(碰)、手里第 4 张 8b，摸白成胡但 补杠8b→杠爆 34/34 必成——旧代码 能胡先 hu/
  拒胡追爆头弃 5b，从没先杠。实现 `ev.find_gang_baotou`（补杠把碰升格 gang_bu；抓打圈禁补杠只许
  暗杠；畸形/无候选不误触）+ net `_plan_action` + sim `_draw_and_check` 接“杠爆先杠”。全量 187 绿。
- **爆头听摸真牌必须胡（2026-09-09，真服 t_f079 b0 第4局）**：朱雀在爆头听连续摸 4b/北/6b/7t/5w/5b
  每张都 `拒胡→弃<该张>`——net `self._baotou` 只信服务端 `god.baotou`，该局未置 True → `decide_hu`
  把爆头听当普通听跑 chase_baotou，“弃掉刚摸的牌仍任意即胡”→误拒爆头。修：
  ① net 每次自摸**本地**用 `win_any_draw(摸前手)` 重算 `_baotou`；
  ② `HuCtx.drawn_white` 字段 + V3 `decide_hu`：`pending_baotou 且 摸非白 → 直接 hu`（§4A：只有摸白
  才财飘）。sim `_hu_ctx` 同步。全量 190 绿。
- **net 补杠记账漏删 peng（2026-09-09，真服 t_ba94 b0 第24局）**：碰1t→暗杠1w→补杠1t 后本地留
  peng+gang_bu 两副 → 面子数虚高 → 手/听全错 → 乱拆 2w。修 `_book_meld`(gang_bu 升格删 peng)。
- **sim/net 记账共享化（2026-09-09）**：新建 `hzbot/engine/state.py`（peng/chi/an/ming/bu 对
  hand+melds 的纯变更，含补杠升格）——net `_book_meld` 与 sim `_apply_peng/_apply_chi/_do_gang`
  **都改调它**，消除“同一规则两套实现漂移”这一整类 net bug 的温床。新增 `tests/test_state.py`
  （5 项共享记账用例）。全量 196 绿。
- **庄家不赌 k1 投机追爆头（2026-09-09）**：判胡点，庄家(×8)自摸能胡就胡，**不再做“双白拆搭、
  再摸一把(k1)”的投机追爆头**；确定性机会（财飘切白 / 弃一张立即任意即胡 k0）庄闲都追。
  副露窗口/弃牌侧追爆头不区分庄闲。`HuCtx.is_dealer` + `chase_baotou(allow_k1)`，sim/net 传庄位。
  +4 badcase；全量 200 绿。

### net 代打根治（2026-09-08 午后，双房真服定位；进行中）
- **问题**：真服 M10 并发下周期出现“服务端代打”（出牌 3s 窗没交上动作）。
  `t_718f9099af5d`(34min) 62 次；`t_c4eb280c1fe2`(10min，smart1/2/3/4 臂) 13 次。
- **探针死字段修正（P1）**：`_plan_start/_plan_ms` 此前从未写入（“决策 0ms/线程没跑”恒假）；
  在 `_decide` 真实打点 + 决策行带耗时；新增「摄入闭环」(轮询返回→处理完→再武装 >1.2s 告警)
  与「弃牌提交距摸牌 >1s」探针。
- **P2（已实现，净收益但未压住代打）**：hu 提交去「每次预拉全量快照复核」→ 直交 + 409 才
  权威复核补交（真服 hu 37/37 ok、0 hu-409）；长轮询 pending 后随机退避；清 `_window_check`
  尾部误粘贴死代码。
- **根因（探针定位，非常决策慢）**：出牌决策只被 `tile_drawn(自己)` 事件触发。① 批内 `seq=0`
  全量快照（吃窗 `_window_check`/409 恢复）把轮询 cursor 跳到最新 → 自己摸牌事件被吞、
  永不再投递 → 快照路径只认庄家开牌(`_is_dealer_turn`)不认普通“轮到我”→ 3s 代打（本轮 8/13，
  余为摄入空窗 1.2~3.1s）。② 429 突发（10 桌/账号同秒回满长轮询 + 429 重试不走节流二次齐射）
  是放大器。决策耗时全程 <100ms，与策略无关。
- **根治组合（已实现，等下一房验证）**：
  ① 吞牌兜底——`_peek_snapshot`（只读快照，查窗不再推进 cursor）+ `_decide_snapshot_turn`
  （任何权威快照揭示“轮到我出牌/庄家开牌”且未走 tile_drawn 事件即补决策，防重复用
  `_await_self_discard` 守卫）；
  ② 吃窗挪 SSE/notify 侧——主循环批处理尾部不再 `_window_check`（摄入闭环不再被吃窗快照占用），
  `_window_check` 改只读快照 + 不 `_sync` 本地手 + 120ms 节流；
  ③ http.py 每 5s 打一行每秒请求剖面（rps1s/GET/seq0/POST/429），429 计数并入——下房直接看
  真实到达率，别再推断。
- **验证 r2（t_c4eb280c1fe2 下一轮，smart1/2/3/4，~8min/40 桌）**：
  - 代打 12（≈8.2‰，与 r1 的 7.9‰ 量级持平），但**类型反转**：r1 全 nan(13/13) → r2 nan 仅 2、
    **0ms 占 9**；「快照揭示轮到我→补决策」触发 39 次（否则会是 39 次 nan 代打）→ **① 吞牌型已根除**；
    摄入闭环 53→32（② 处理停顿减半）。
  - **残留代打 = 服务端/网络级停顿**：四个独立进程**同一秒一起爆**（16:00:55/16:01:01/16:01:57-59），
    各日志同点出现 2-4s 静默、rps 掉到 ~1 —— 服务端持住事件 >3s，窗口过期自动代打；非客户端
    单桌逻辑可解。请求剖面：GET 持续 ~7-9/s（贴近 pace 10/s 顶）+ POST，4 账号合计 ~35-44/s。
  - 附带修复：`TestRoomLoop.run` registering 分支**无 sleep 死循环打 register/ready POST**（开房
    每秒几十条）→ 已加 1s 节流（main.py）。
  - 待定：若服务端停顿含自身负载成分，降客户端请求率（PACE 10→~6.7/s，即指南“旧 bot 8/s 自限”）
    或改 SSE 驱动摄入，可再压一档；否则属平台侧，需加长 DiscardTimeoutSec。
- **验证 r3（t_c4eb280c1fe2 再一轮：朱雀 smart3 + 青龙/白虎/玄武 = tsumogiri 摸切占位）**：
  - 新增极简 `tsumogiri` 策略（摸啥打啥、不吃碰杠胡，决策 <1ms）作占位，隔离“智能决策数量/复杂度”。
  - **结果：13 代打、全 0ms(nan=0)；摸切占位席同样被代打（青龙4/白虎1/玄武4）**——
    **停顿与牌技决策无关**，纯事件迟到。时刻上：1 个四进程齐爆(16:19:57) + 其余为单账号零散停顿。
  - 决策 2341、代打 13 ≈5.5‰（比 r1/r2 的 ~8‰ 略低但同量级）。GET 持续 ~9/s(顶到 pace)、429 ~2.5%。
  - 结论：客户端逻辑已清零；残留=事件迟到 >3s（服务端整机停顿 或 单账号连接级停顿）。
    `tsumogiri` 策略保留作后续对照/占位。
- **验证 r4（同 r3 配置，仅 HZ_PACE=0.10→0.15，账号 ~11→~7.5/s，总量 ~44→~27/s）**：
  - **代打 13→0、429 ~140→~3/账号（掉 40 倍）、决策量不降**（决策 589-608 反略多）——
    **那“每分钟一次的服务端停顿”= 我们 4 账号 ~44/s 自压出来的**，非平台固有。
  - 代价：**吃/碰 1s 窗命中略降**（朱雀 claim 27→12、peng 14→9）——查窗快照 GET 也在限速里。
  - **收口（r4 后修订）**：PACE 环境可调但**默认保持 0.10 不改**；A/B 不用拖慢 PACE。
    - 正式赛=单账号：默认 0.10 天然安全（~10/s < 16/s 上限），吃窗命中好，官方验证 代打≈0。
    - **4 个真 AI 同机跑测试房 A/B：建房 M 降到 6~7**（4×~7 ≈ 28/s < 服务端可扛 ~30/s）
      → 吃碰全保、代打≈0。不降 M 则 4×M10 ≈ 44/s 会自压服务端停顿（r3 证据）；
      拖慢 PACE 到 0.15 虽 0 代打但掉吃碰命中（已否决）。
    - `HZ_PACE` 仅留诊断/特殊场景开关。
- **验证 r5（t_37ac5dd0310d，M=6/Rounds10，4 真 AI smart1/2/3/4，PACE 默认 0.10）**：
  - 2273 决策，**代打 1（0.44‰）、429 全房仅 2**；吃碰 claim 31-50/角色、hu 11-17 全被接受。
  - 对照 M10×4（r2/r3 代打 5.5-8‰、429 上百）：**M6+默认 PACE → 代打/429 基本归零且吃碰全保**。
    操作口径实证有效。残 1 次代打为 nan 孤立事件（429≈0、决策 6ms、可胡=False），非系统性。### smart3 = 官方主推 + net 稳定性系列（2026-09-08，正式参数整场验证）
- 主推：**smart3(v3)** 上正式（comp `run_comp.sh` 已 `--policy smart3`）；smart2 作 A/B 基线，
  smart4(mortal) 实验臂。正式参数房验证（出牌3s/碰1s/吃1s · M=10 · 10 场/角色）：**异常 0、
  代打≈0、吃窗 1s SSE 命中、chi409≈0**；方向 smart3 领先。
- 高分/稳定性修复链（main）：
  `6dc1c0c` 每桌决策进线程（互不阻塞）→ `f6f67e6` mortal worker 池(10)+MPS →
  `dc81b17` 吃窗轮询降频 → `a1f16ff` 动作提交(POST)跳过共享节流 → `20a50f5` SSE(/notify)
  事件驱动吃窗（等 response_chi 才提交，不主动轮询撞窗）→ `b1dc4c4` 恢复被误删 _hu_verify。
- 策略：`860a82e` v3 去掉 struct 预筛 cap，非听态同向听直接按总 `_eff_total` 全局取最大
  （修复“带白多候选预筛裁掉 max-eff 弃法”）；`1d6ee16` 双白普通胡追爆头；`c215c83` 持白听牌
  副露改听（claim_reform）；`b5fe47d` 判胡点追爆头 + 代打/可见探针；`471cf75` hu 白补顺子低位。
- 遗留：net decide_hu 已接（真服拒胡生效）；smart4 真服咨询覆盖已修好（每局重建+仅漂移停用 trace）；
  v4 相对 v3 收益待大样本确认。


### smart4 · mortal 弃牌顾问（2026-09-06，离线 A/B 初评）
- 目标：立直 mortal 模型作「同向听池内弃牌顾问」接入 → 新策略 **smart4**（v4 网）/ **smart4p**
  （policy/mortal.pth 网）。规则层（胡/杠/副露/财神/财飘 EV）原样；只替换 smart3 非听态同向听
  final pick 的 `(_eff_total,_struct_score)` tie-break（`smart.py` `_pick_discard_v4`）。
- 新包 `hzbot/mortal/`：`const`（HZ↔mjai 牌重映射，中/白换轴）、`subst`（财神→最优替身具体化）、
  `encode`（自视角 mjai 事件合成）、`model/engine/adviser`（网络/加载/顾问）、`worker`（长驻子进程
  推理，隔离 libriichi Rust panic）。运行 env `hzbot-mortal`（py3.12 clone + torch/numpy/
  riichi-0.1.1 cp312-arm64 wheel）。sim `_Game` 录 trace（只增不改规则路径），needs_trace 策略的
  view 挂 mjai_trace/initial。spike `tools/mortal_spike.py` 已过：两网加载、obs(1012,34)、池内含
  top1、字牌映射（中→C/33、白→P/31、发→F/32）。
- **离线 A/B（n=140，mortal 双臂 vs smart3，1 局/s）**：
  `smart4 −0.11(CI −2.06~1.83)`、`smart4p −0.22(−1.40~0.96)`、`smart3 +0.17(−1.06~1.39)`。
  **当前近似下 mortal 未跑赢 smart3**；CI 全宽、方向略负，样本不够下结论。
- **四方 A/B（n=400，2026-09-06 更晚，含 hu 假阳修复 1de9e57）**：
  `smart4 +0.81(−0.59~2.21)` > `smart +0.58(−0.77~1.93)` > `smart3 −0.39(−1.20~0.42)` > `hz −0.99(−1.77~−0.22)`。
  hz 明确垫底；smart4/smart/smart3 之间 CI 重叠，点估计随样本翻动（上把 n=140 smart3 反超）——
  **家族内差距需 n≥1000 或换判别指标才能定论**（8 次 libriichi panic 已由 worker 隔离不影响结果）。
- 门控：默认只咨询「全场尚无副露/杠」的干净局面（HZ_MORTAL_GATE=loose 放开）——libriichi 0.1.1
  对该合成流在副露/杠态偶发 Rust panic（calc.rs:492），已用 worker 子进程隔离 + 死亡重启，对局不崩。
- 单测：`tests/test_mortal_encode.py`（纯）+ `test_mortal_smart4.py`（smart4==smart3 回退等价 +
  模型可选项）。149→161 全绿（hzbot env），2 模型项在 hzbot-mortal env 跑。

### smart4 · net(真服) 接线 + 胡/吃判定核查（2026-09-06，live 待续）
- **net 已能真正用 mortal**：`GamePlayer` 录自视角记录流（局初 13 张且无中途重同步才启用，
  中途快照/409 → 降级 smart3），`_decide` 给 needs_trace 策略挂 mjai_trace/initial/dealer；
  `main.POLICIES` 惰性注册 smart4/smart4p。真服验证：1 局内 smart4 rank 13 次、0 panic、
  正常出/碰/胡。
- **真服胡 bug（已修，未提交）**：服务器快照 `melds` 是**按座序 list**，`Board` 只解析 dict
  → `my_melds` 恒 []：副露后 `_hu_verify` 误判"权威手非胡"→ 副露后自摸胡全漏。
  修 = `state.Board` list/dict 双形态解析。真服 hu 提交服务器回 `{'ok':True}` 且能真正收分
  （diag 桌 +70），但仍有**引擎假阳**：ok:True 但服务器不结束本局（引擎认胡/服务器不认）——
  下一步：给 hu 提交记手牌/melds，收集这些手离线 diff。
- 吃(chi)：真服 409 INVALID_ACTION 仍频（~55% 命中，架构性；无新逻辑回归；recorder 只增不改）。
- 单测 164 绿。


### E 追番门（判胡点弃胡切白=财飘）+ chi 纪律收紧（2026-09-05）
- **chi 纪律收紧**（claim.py）：不推进向听的吃一律不吃——听牌态(0向听)非爆头不吃（去掉原
  同级换听通道，`_accept_open(...allow_tenpai_retune=False)`）；碰/吃后能成爆头(任意即胡)
  的**必吃/必碰**，判据 `_reaches_baotou`(看"是否存在一条弃法到任意即胡")，绝张启发式不作废。
- **判胡钩子**：`base.Policy.decide_hu(HuCtx)`（默认恒 `"hu"`，旧策略逐字节不变）；
  smart3 覆盖为 EV 追番门（`enable_chase`，`HZ_NO_CHASE=1` 关；smart/smartctl/hz 恒胡）。
- **sim 判胡点接线**：摸牌后可胡不强制自动胡（指南口径），`_ask_hu` 问 decide_hu——
  pass+切白 → 若"切白后仍任意即胡"(win_any_draw，用户强调的飘前提) 记一次飘
  `_Seat.drift+=1`、打白入河(触发抓打圈)、本局继续（"claim" 态）；pass 不切张 → 进杠链/弃牌。
  `drift` 随 SeatSnap 快照往返，胡时按 `FanFactors.drift_coef=2` ×2^drift 计（可连飘）。
- **ev.py**（纯函数）：仅当"切白后 13-3M 仍任意即胡"才可能飘；target = 结构底番 ×爆头2×
  飘2，P≈0.9(扛一轮别家)，墙浅/切后退听一律不追，EV_pass > 现番×margin 才切。
- 新增 `tests/test_ev_chase.py`(10 项)；scoring 飘位/decide_hu 默认/漂随快照等。**149 单测绿**。
- A/B n=500：smart3 +0.40 vs smart +0.20 vs hz −0.80（无回退；飘事件稀，需大样本/真服观率）。

### 待办 D：爆头含副露 + 杠后重算 + 杠上花位（2026-09-05）
- sim/game.py：`pending_baotou` 从"只认门清 13 张 `is_baotou`"改用
  `eval_hand.win_any_draw(暗牌, 副露)` —— **爆头不要求门清**（碰/杠副露后暗牌仍处
  "完整面子+富余财神"摸任意即胡也记爆头；4 白除外门清镜像语义保留）。杠后补摸一律清
  False 改为**按补摸前 13-3M 暗牌态重算** → 杠上花(补摸胡)可叠加爆头。新增
  `_Seat.gang_draw`（本张是否补摸胡）随 `SeatSnap` 快照往返；暗杠/明杠/补杠三路径一致。
- scoring.py：`FanTally.gang_win`（杠上花）位 + `FanFactors.gang_win_coef`（默认 **×1
  仅记账**，STRATEGY §0 公式未列、待 fan-calc 校准是否与每杠×2 叠加）；breakdown 增
  "杠上花×N"。
- `winner_detail` 增 `gang_win`；runner/bench 增杠花统计（bench 报表新"杠花"列）。
- 新增 `tests/test_baotou_meld.py`（13 项）：副露(碰/杠)爆头手、杠上花×爆头端到端
  （fan=4 `底1·杠1×2·杠上花×1·爆头×2`）、杠后非爆头正常出牌、普通自摸清 gang_draw、
  快照往返、scoring 杠上花位/系数可配。**129 单测绿**。
- A/B 记录：hz n=1500 → 爆头 92、杠花 42，两列不再为 0；吞吐 hz 20 局/s（jobs1）无回退。

### P3b 吃碰杠统一决策 + 杠时机 + 启 chi
- 新增 `strategy/claim.py`（纯决策层：ClaimCtx/GangCtx + 纪律谓词 + legacy 旧口径 +
  value_claim/value_gang/protected_tiles）；`base.Policy` 增 `decide_claim/decide_gang`
  （默认=旧口径 → hz/baseline/random 行为逐字节不变）。
- sim/game.py 副露窗口改 gather+优先级（碰/杠 > 吃，座序最近先；chi 只上家 ≤2 摊）；
  自家杠链走 `decide_gang`；`_apply_chi` 落地。
- SmartPolicy 覆盖（用户口径）：**明杠→先碰**（对手打第 4 张、手有 3 张时碰成明刻、
  留第 4 张捏手待补杠，永不明杠）；**暗杠分情况**（承诺七对/远态捏，已听或 1 向听死刻才杠）；
  **补杠等窗口**（已听才补杠博杠上花，弃牌侧 protected_tiles 保证不打第 4 张）；
  chi 保守（只上家、≤2 摊、明确推进）。`SmartPolicyControl` = smart 弃牌 + 旧口径（A/B 对照）。
- net/game_loop.py `_try_claim/_find_gang` 委托（保留纪律门控 + 409 重同步）；SmartPolicy
  net-safe（`visible_counts`/`pub_counts` 兼容）。服务端 chi 载荷无 log 佐证 → 镜像事件结构
  实现，P5 真服对拍校准。
- 验收：91 单测绿；A/B n=2000 `smart +0.84(CI 0.25~1.42)` vs `smartctl +0.03` vs `hz -0.43`
  → 新副露/杠时机显著优于旧口径与旧 hz。

### P4 前置：模拟器中途续跑
- sim/game.py 回合推进方法化（`_draw_and_check/_finish_turn/_resolve_discard/_one_iteration`），
  `Wall.from_tiles` 支持固定墙序；新增 `GameSnapshot/SeatSnap` + `_Game.snapshot/from_snapshot/
  play_full/play_after(seat, post_draw=True)`。整局直跑 vs 中途快照续跑逐字节一致
  （tests/test_resume.py，含 MC 用的 post_draw 形态）。

### P4 蒙特卡罗决策层（scoped）
- 新增 `strategy/mc.py`：离线 lab 用；从本座可见态采样他家暗牌+墙（只用到 4-visible-own），
  `play_after(post_draw=True)` rollout 到局终，统计各候选弃张 E(净得点)。
  `MCPolicy` = 触发态（已听/将听 + 墙浅 ≤60 + sim BoardView）包装 SmartPolicy，候选=同最优
  向听集；非触发/无 sim 信息回退解析。默认**未启用**。
  tests/test_mc.py 覆盖候选自洽 + 安全回退。
- **P4 消融（2026-09-05，n=240 duplicate）**：`mc −0.21(CI −1.07~0.64) vs smart +0.21(CI
  −0.68~1.10)` —— naive 覆盖层（全廉价“只判胡+打第一张”对手、不副露不杠）尚未胜出纯解析，
  且 ~12 局/s（jobs4）比 smart 慢一个量级。结论：**保持默认关闭**；下一步要上真 MC 先解决
  引擎/rollout 提速与对手模型（放弃“全廉价不碰杠”假设）再消融，或改在更稀的高杠杆态触发。
  bench 里 `mc` 保留供后续消融。

### P0 本地模拟器 + 离线评测 lab
- 新增 `ai/hzbot/sim/{wall,game,board_view,runner}.py`、`ai/hzbot/eval/bench.py`。
- 与真服零耦合的整局引擎：自摸制/白板=财神不吃碰杠/抓打圈/牌底禁杠/流局连庄/旧口径副露(碰+明杠)。
- 旧策略不改一行即可在本地对局；确定性（同 seed 逐字节一致）。
- 用法：`python -m hzbot.eval.bench --n 400 --seats hz hz baseline random --jobs 4`
- 关键差异记录：`ai/docs/SIMULATOR.md`（含"杠上花/杠后补摸胡"在 `hu.win_from_state`
  默认 `gang_extra_credit=True` 下判不出的客户端 bug；离线引擎取正确结构口径，真服侧修复留待后续）。

### P2 本地番型×得点
- 新增 `ai/hzbot/engine/scoring.py`（`FanFactors` 集中待校准因子 / `compute_fan_tally` / `score_round`）
  + `ai/tools/fan_calc_probe.py`（离线自检；在线对拍需平台可达）+ `fan_calc_fixtures.json`。
- 模拟器结算已切换到本模块（替换 P0 近似占位）。数值待真服 fan-calc 校准（字段集中、可配）。

### P1 牌效引擎（重点，含一次方向修正）
- 新增 `ai/hzbot/engine/eval_hand.py` + vendored 权威实现 `ai/hzbot/engine/_shanten_ref.py`
  （来源：MahjongRepository/mahjong `mahjong/shanten.py`，MIT）。
- **方向修正**：用户要求"能复用就复用"，遂直接搬权威向听，弃用从零自研；
  途中发现旧/首版牌效把"孤张多的高向听手"向听系统性低估（孤张13应=8 报成4）——已 v2 修掉并加回归断言。
- v2 保证：无财神普通胡向听与权威实现**逐手一致**（5000 手 0 差异）；成听边界 best==0⟺存在胡张
  在 0..4 张财神下一致；财神路径用"枚举化身+结构判定回正"（性能：0白0.02ms/1白0.6ms/2白6ms/3白43ms）。
- 公开 API：`shanten / tenpai_waits / win_any_draw / ukeire / hand_key`（P3/P4 依赖，勿改签名）。

### P3a 统一弃牌决策 SmartPolicy
- 新增 `ai/hzbot/strategy/smart.py`（`SmartPolicy`）：逐候选比较弃后向听（普通胡/七对取 min，
  天然含七对 vs 普通胡权衡）、听牌态比加权听牌张+爆头/任意胡；永不出财神。
- **A/B 结果**（同吃碰口径，仅弃牌不同）：`smart` vs 旧 `hz` 400 局 → smart 均分 +0.98
  （CI −0.15~2.11）vs hz −0.98（CI −1.59~−0.36），区间不重叠，弃牌升级显著有效。

### 迭代 v3：smart3 + 引擎提速（2026-09-05）
- 判胡/杠（线上 7 问题之 5）：
  - `hu.win_from_state` 改**结构性口径**（杠=1 面子、不再补虚拟白）→ 线上杠上花/补杠胡能判出（与 sim 一致）；
  - `claim.value_gang` 补杠加"抽掉第 4 张仍听才杠"判据，防补杠拆听（tests/test_iter_v3）。
- 牌效（7 问题之 1–4）：
  - `eval_hand` 财神向听改 **`_regular_wild` 万能预算块分解 DFS**（白只补真牌块缺口，不枚举全 34 化身）
    + `_seven_wild` 财神七对公式；j=0 仍直连权威 `_shanten_ref`。验收：j=1..4 边界 2.1 万手 0 偏差、
    j=0 2000 手 0 差异、单调 0 违例；白手 shanten ~0.3–0.6ms（旧 j2 3.9ms）、ukesire 带白 ~145ms。
  - `smart` 拆版：`SmartPolicy`(efficiency=v2，旧门控基线) vs **`SmartV3Policy`(smart3, v3)**——
    v3 非听态同向听一律用**精确存量加权 ukeire** 选最大进张（带白也走，候选多结构预筛封顶），
    `_struct_score` 计入邻牌存量。决策对拍 180+ 手 **v3 0 次劣于 v2**。
  - 注册 `smart3` 到 bench/main 三方对比。
- A/B：n=300 smart3 −0.15 vs smart +0.40（v3 初版近似进张不好）；**改精确 ukeire 后** n=1000
  `smart3 +0.60(CI −0.18~1.38) vs smart +0.13(CI −0.34~0.59) vs hz −0.85(CI −1.30~−0.40)`——
  方向 smart3>smart 但 CI 未显著分开，待继续堆样本或换更判别指标。
- 提交：`cf09d3a`（v3 弃牌/判胡/补杠修复）、`5b91dba`（万能预算 DFS 引擎提速）。
- 注意：A/B 中爆头=0、杠上花没影 → 疑 `sim.pending_baotou` 只认门清 13 张（见待办 D）。

## 待办
- **smart4 改进方向**：libriichi calc.rs:492 panic 根因（源码未本地，需对版本/对照）；只对
  **无财神手** 单独评测（去掉替身噪声后 mortal 牌效是否上风）；更大 n（≥600）再下结论；
  副露/杠态若 panic 解决可放开 gate；真服 net 接线仍留后续。
- **热启动/手牌记忆**：上一手最佳拆块+白角色缓存，邻近手增量重验（省每手全搜 + 减少相邻抖动）。
- P4 续：MC rollout 提速 + 触发态 + 消融（默认关）。
- P5 真服验收：`tokens_test.json`；**net 侧 decide_hu 接线**（可胡时客户端自行判胡/切白，超时
  由服务端自动胡兜底）+ 待校准 chi 载荷(409)、杠上花/财飘(每飘×2) fan、自摸胡/fan detail 对拍。
- P6 MC教师→BC→对手池（需 GPU/torch；依赖 P4 产数据）。

## 跑法速查（在 `ai/` 下，conda env `hzbot`）
- 全量单测：`python -m unittest discover -s tests`（约 149 项）
- 牌效回归：`python -m unittest tests.test_eval_hand tests.test_eval_wild`
- A/B 评测：`python -m hzbot.eval.bench --n 1000 --seats smart3 smart smart hz --jobs 8`
- mortal A/B（`hzbot-mortal` env）：`python -m hzbot.eval.bench --n 600 --seats smart4 smart3 smart3 smart3 --jobs 1`
- mortal 分歧研究：`python -m hzbot.mortal.probe --n 20 --variant v4`
- mortal spike：`python -m tools.mortal_spike --model both`
- 结算离线自检：`python -m tools.fan_calc_probe --offline`

## 参考库（放 `/Users/mac/Code/mahjong-refs/`，非仓库内）
- `mahjong/` = MahjongRepository/mahjong（MIT，shanten 已 vendored 进引擎）
- `majiang/` = white0dew/majiang（TS，癞子向听思路参考）
- `Hangzhou-Mahjong-AI/` = CommitHu（GPL，RL 工程范式参考）
