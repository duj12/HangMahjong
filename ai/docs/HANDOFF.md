# HangMahjong AI — 迭代交接文档（Agent 续作用）

> 面向后续 Agent：怎么继续迭代、怎么离线/真服验证、最近改了什么、对战结论、
> 已知坑与待办。深度进度见 `PROGRESS.md`，规则口径见 `STRATEGY.md`，sim 差异见 `SIMULATOR.md`。
> 工作目录 `ai/`；conda：牌效/多数用 `hzbot`，smart4(mortal) 需 `hzbot-mortal`（带 torch/riichi）。

## ⭐ 最新交接（2026-09-11/12，main 上 9 个提交，工作区干净）

**主题：真服 net 收敛——吃碰窗口改协议原生 + 10 桌等待归零。** 详细数据与归因见
`PROGRESS.md`「真服 net 收敛」一节。

**提交链**：`0193bb6` 窗口本地状态机 → `6a09d6a` 吃窗失败不重试 → `bfe0a65` 吃窗挂权威信号 →
`9b195da` 吃/碰成立立刻出牌 → `e1e95d6` 去等待（**其中"去 jitter/退避"后来被实测推翻**）→
`91cdca5` 修 SSE 摄入 + 并发回 6 → `ddaacef` 速率回 10 → `4cb8e0c` 恢复 jitter → `1385abe` 恢复 pending 退避。

**核心改动（4 件）**
1. **窗口判定改协议原生**：协议 §2.1 说「窗口『已响应』状态须客户端本地跟踪」、§1.6 说窗口「固定走满」
   且时长取房间 config。据此删掉"每帧拉全量 `seq=0` 快照探碰窗"（`_peek_claim_peng_gang`/`HZ_SSE_CLAIM`），
   新增 `_win_phase` 本地窗口状态机。
2. **吃窗挂服务端权威信号**：事件流 `timeout{data:{kind:"response",window:"peng"}}` 一到即开吃窗并提交
   （本地时钟从"事件摄入时刻"起算会把窗口整体推后）。chi 达成率 44%→84%，chi 409 归零。
3. **吃/碰成立立刻出牌**（`_book_meld_optimistic`）：**回声常滞后 1~2s**，等它就把 3s 出牌窗耗光 →
   服务端代打。改为提交返回 200 即本地记账并立刻出牌，回声按 `_booked` 计数消账。
   超时摸切 14→0。
4. **参数定案**：`MAX_CONC=6`、`TOTAL_RPS=10`、**jitter 与 pending 退避都保留**、ingest 保持长轮询。
   实测开到 10/16 只换来上千次 429（每次退避 sleep 1s）反拖慢摄入。

**吃碰杠零漏**：8 轮同口径自由对战（各 10 局 M=10），每轮本地成功提交数与权威副露事件数**逐项一致**。

**回归口径（踩过的坑）**
- 本机时钟比服务器**慢约 3s**（`curl -I` 看 `Date` 头可复核）→ "本地日志时刻 − 事件 ts" 的 dt 偏小 3s。
- 日志措辞：**"被拒"的行不能以 `claim {…}` 开头**，否则会被按前缀统计成功数的脚本误计（已改）。
- `timeout{kind:"response",window:peng/chi}` 是每座每次弃牌的窗口流逝标记，**不是**我方漏吃碰。
- 权威数据 `/api/test-rooms/{room}/games/{batch}/events` 免认证，但 auto 房结束后会被回收，趁早拉。

**下一步（可选）**：① 多轮重复同一配置，压下"超时摸切 0~14"的单轮噪声；② 若将来 M>10 或大量空闲桌，
再评估 SSE 驱动摄入（它不占并发槽，现在这负载下不划算）。

## 上一轮交接（2026-09-10 晚，main 上 7 个提交）

**本轮做了什么（按优先级）**

1. **副露/杠策略放开**（`3295464` + `2b979d6`，策略共享层 `strategy/claim.py`）：
   - 暗刻(手 3 张)+别家打第 4 张：**听牌圈(0 向听)→直接明杠**；**未听→先碰**（收明刻、多出那张留手当浮张）；
     假刻(跨顺+对复用)杠/碰都拆 → 过。
   - 对子(2 张)+别家打第 3 张：**远态也碰**（去掉了旧"≤2 向听浅态"上限）——明刻=补杠种子。
   - chi 按牌型分档：**两面好型(23~78)远态(≥2 向听)不吃**；愚形(坎张/边张)远态可吃；仍须严格向听-1。
   - 记账走共享 `engine.state.apply_gang(kind='ming')`（删手 3+挂 1 副），sim/net 同源。
   - 未提交但**未验证收益**：只跑了离线 400 局 A/B（smart3 点估计 +1.09 最高、smart1 −1.65 垫底），
     **没有**对新副露规则做消融 A/B。→ **待办：离线 A/B 消融这轮副露规则的实际收益**。

2. **真服 net 限频/漏碰杠攻坚**（`ba5d548`/`70d1945`/`a2c0d79`/`3890b53`）——**结论已定，别再来回试**：
   - **429 的真因 = 服务端掐"并发在飞请求"，不是速率**：`tools/probe_live.py` 在活跃房实测
     稳速 **≤12/s 无害**、**并发 >~8 即 429**（429≈k−8）。文档写的"16/s"是速率口径，会误导。
   - 我们旧代码「每桌一条长轮询」= 10 桌长期 10 并发 → 必超 → 429。
   - 已加：全请求令牌桶(默认 **10/s+burst1**)、**并发闸 `HZ_MAX_CONC=6`**、429 不打断会话、
     长轮询错峰 jitter。→ 429 由 263 降到 ~30。
   - **429 与吃碰丢无关**：M=10 单账号 6 轮对照，run2(263×429) 与 run3(30×429) 的吃碰丢失几乎一样。
   - 试过并**回退**（默认关，保留开关）：SSE 全量 `seq=0` peek（`HZ_SSE_CLAIM`）、SSE-notify 驱动
     短拉摄入（`HZ_SSE_INGEST`）、urgent 严格排队——**都让 claim 更晚、丢更多**。
   - **吃碰丢的真瓶颈 = 10 桌窗口争抢/时序**（1 个账号单通道串行处理 10 桌）：**M=4 时实测 0 丢**，
     **M=10 时 ~20% 丢（碰多、吃少）**。→ 要零丢：**单账号别跑 10 桌（M≤4~6）**。

3. **自由对战接入**（`3890b53`）：`hzbot/main_free.py` —— **默认 smart3**，用**全局 token**
   （`POST /api/users` 得，`/api/me` 的 tournament_id 为空串）`POST /api/match` 入席(kind=auto)，
   满 4 人开 M=10 场并发 × Rounds=8，打完自动退。令牌 `tokens_free.json`（gitignore）。

**关键文件**：`hzbot/strategy/claim.py`(副露策略)、`hzbot/net/http.py`(令牌桶/并发闸)、
`hzbot/net/game_loop.py`(事件摄入/窗口/限频韧性)、`hzbot/main_free.py`(自由对战)、
`tools/probe_live.py`+`probe_ratelimit.py`(限频探测)、`docs/STRATEGY.md §5`、`docs/PROGRESS.md`(6 轮实测表)。

**未决/下一步（交接给新 Agent 从这里接）**

> 注：**A 已由 2026-09-11/12 那轮完成** —— 结论是吃碰 409 全部为「窗口已关/提交迟到」，
> **不是**本地记账错误（20/20 次重建权威手牌都持有该张 ≥2 张），也不是"被别家抢走"（0 例）。
> 详见本轮交接与 `PROGRESS.md`「真服 net 收敛」。B（多进程分摊桌数）未做。

- **A. 先把"吃碰丢"定性**：M=10 那几轮的 `peng/chi 409` 逐条对服务端权威事件
  （`/api/test-rooms/{room}/games/{batch}/events`，auto/test 房可拉）分类为 **"被别家先碰走(公平竞争)"**
  vs **"我方窗超时(真漏)"**。很可能 20% 里相当部分是四家抢同一张、座序靠后抢输——**先量清真漏比例**
  再决定要不要改架构。（用户明确要这一项。）
- **B. 若确有大比例真漏**：用户提出"多进程管多桌"。注意**服务端限的是账号(token)，不是进程**——
  同 token 多进程共享额度、预期更糟；真要增额度得**多账号分摊桌数**，或多进程 + **共享协调器**
  （本地令牌/并发闸跨进程）。先做 A 再动 B。
- **C. `discard` 409 偏多**（每轮 17~30 次，独立问题，与吃碰无关）——未排查，怀疑本地漂移/窗口相位。
- **D. chi 在 M=10 成功率仍低**（want 多、成少）——同属窗口争抢，M 小则正常。
- **E. 离线 A/B 消融**本轮副露规则（明杠/未听先碰/远态碰/chi 分档）的实际收益。

**真服/离线跑法（本环境要点）**
- 单测：`cd ai && python -m unittest discover -s tests`（现 221 绿）。
- 自由对战：`python -m hzbot.main_free --token <全局token>`（默认 smart3；`--policy`/`--policies` 可覆盖）。
- 限频探测：`python tools/probe_live.py <全局token>`（会 `match` 占一席，仅测量）。
- 注意：`--rounds` 恒 1（测试房别重开多轮，见既有约定）；macOS 无 `timeout` 命令。


## 0. 项目速览
- 杭州麻将真服 AI（平台 10.240.169.190:18080）。只自摸胡；**白板=财神百搭**；有爆头/财飘/杠上花/七对。
- 策略族：smart1(hz) / smart2(v2) / **smart3(v3，主推，线上主用)** / smart4(v4，+mortal 顾问，实验)。comp 用 smart3。
- 决策层 `hzbot/strategy/{ev,claim,smart,seven,base}` 与引擎 `hzbot/engine/*` 是 sim/net 共享的纯函数；
  **手/副露记账已收敛到 `hzbot/engine/state.py` 一套**（net `_book_meld` 与 sim `_apply_*` 同源）。
- 两类运行：**离线 sim**（`hzbot/sim/game.py` + `hzbot.eval.bench`）与 **net 真服客户端**（`hzbot/net/{game_loop,http,lifecycle,state}`）。

## 1. 继续迭代的标准流程（务必照做，别只改一处）
1. **改前先想它属于哪一层**：
   - 判胡点/财飘/追爆头/杠爆/副露改听 → `strategy/ev.py`、`claim.py`、`smart.py`（共享，改一处两处生效）；
   - 手牌/吃碰杠记账 → `engine/state.py`（sim/net 同源）；sim 另包 pub/trace/补摸在外层；
   - net 特有（事件摄入/吞牌/快照重同步/本地 pending） → `net/game_loop.py`，注意和 sim 语义对齐。
2. **加 badcase**：把真服复盘出的“不该错的手”写进 `tests/test_badcases.py`（命名化，断言明确动作）；
   记账类进 `tests/test_state.py`；跑 `python -m unittest tests.test_badcases tests.test_state`。
3. **全量单测**：`cd ai && python -m unittest discover -s tests`（现约 200，须全绿）。
4. **离线 A/B**：`/opt/miniconda3/envs/hzbot-mortal/bin/python -m hzbot.eval.bench --n 1000 --seats smart1 smart2 smart3 smart4 --jobs 8`
   （v4 需 mortal env；n≥1000 CI 才有点分辨率）。消融臂 `smart3nb`=关 有爆必爆。
5. **真服验证**：换入新测试房令牌 `ai/tokens_test.json` → 探房(`/api/me`/tournament config，注意 **M/Rounds**，M 大=并发高易自压限频) →
   每臂一个进程：`python -m hzbot.main selfplay --tokens tokens_test.json --roles <角色> --policy <策略> --rounds 1`（single-role 一进程）。
   外部 bot 用仓库根 `smart_bot.py`（`BOT_NAME=xx python smart_bot.py <token> <tid>`）。
6. **权威数据拉取**：免认证 `/api/test-rooms/{tid}/games` 列出各 batch；`/api/test-rooms/{tid}/games/{batch}/events` 返回
   `blocks[].events`（含 round_ended `data.detail/fan/winner seat`）与 `seats` 名字→座位。
   ⚠️ **每房 5/s 限流 + 大 payload 会返回空**：逐张抓、**加 1.2s 间隔 + 空则重试**，否则会“少了几十局”。
   从 `round_ended` 聚合 `胡/爆头/七对/杠开/fan` 即可得到权威战绩（之前“只有 58 局”就是没隔开抓被截断）。

## 2. 最近修复/迭代（2026-09-08→09，按时间，均在 main）
| commit | 内容 | 对应真服 badcase/原因 |
|---|---|---|
| 3911250 | 追爆头弃张判据(_most_expendable 切字牌/孤张保两面) + 副露后弃孤张进爆头听(②) + badcase 集 | 弃 6t/67 两面被拆；吃5w 后弃 2b 拆 123b |
| 2b4ea52 | 别家飘财后的**抓打圈必须护胡**（不追爆头/无脑飘） | 飘家危险 |
| 6dbfb5b | **杠爆先杠**：可补杠/暗杠且抽掉后仍任意即胡 → 先杠(补摸必胡) | b1：能补杠 8b 拿杠爆却直接胡/弃 |
| 50356eb | badcase：吃 5w(567w) 弃 8t 进爆头听（② 覆盖，旧弃 2b） | b1 第19局 |
| f0062cf | **爆头听摸真牌必须胡**：net 本地算 pending；pending 且摸非白 → 直接胡（只摸白才财飘） | t_f079 b0：爆头听连弃 4b/北/6b…，真服爆头≈0 |
| 41c003f | STRATEGY §4 重写为最终口径 | 文档 |
| fb2a38b | **net 补杠记账漏删 peng**（peng+gang_bu 重复计一副→手/听全错→乱拆对） | t_ba94 b0 第24局：补杠后拆 2w |
| abff58c | **手/副露记账共享化** engine.state（sim/net 同源） | 防“两套实现漂移”整类 |
| d8a5888 | **庄家不赌 k1 投机追爆头**（庄胡×8 求稳直接胡；k0/财飘仍追；副露/弃牌不区分） | 判胡点庄闲策略 |

累计单测 167→**200 绿**。

## 3. 真服对战记录与结论（权威统计，注意拉取防截断）
- **爆头修复前**：t_3ffbc65dbed1(M4/R40) smart3/4 **爆头=0**（net 爆头 bug：每爆头听弃胡）；t_f0799435ec50 同样 smart3/4 爆头=0、胡垫底。
- **修复后**：
  - t_ba94cc85e578(M4/R40，latest 含 f0062cf)：朱雀 v3 胡40/爆头10/七对3、玄武 v4 胡42/爆头16/七对4 —— 爆头恢复。
  - t_ddc947dec6ec(160局，v3 vs smart_bot)：朱雀 v3 胡41/爆头16、玄武 v3 胡48/爆头15；外部 smart_bot 爆头 0、胡 25/29 —— **v3 明显更强**。
  - t_62bbf574af1a(160局，v3 vs 更强外部)：朱雀 胡38/爆头10/fan≥3×4、玄武 胡37/爆头11；外部(青龙/白虎)也有爆头 —— v3 稳定有大番。
- **离线 400/1000 局 A/B**：smart3 点估计最高（1000 局 +0.83，爆头 96）；smart4≈smart2（mortal 未跑赢，libriichi calc.rs:492 panic 被 worker 隔离）；smart1 最弱。

## 4. 关键结论 / 决策记录（别来回推翻）
- **有爆必爆 / 无脑飘**：判胡点“切白仍任意即胡→飘”“弃一张立即任意即胡→追”，**不加 EV 门**（用户口径）。离线看 k1 投机为负 EV，但用户保留 k1（闲家）。庄家不做 k1（d8a5888）。
- 爆头判定：`win_any_draw`；net 侧 **pending 本地算**，别信服务端 god.baotou。
- 429/代打：M=10×多进程会自压平台限频 → 真服多臂自测建议 **M≤6~7 或单进程**；正式赛单账号无碍。
- **跑对局要多臂同进 4 座**，外部 bot 要坐满 M 桌（否则 6/10 桌 0 局）。

## 5. 已知问题 / 待办（继续从这里）
- ~~**sim 无“多局串联连庄”bench**~~ **已做（2026-09-12）**：`eval/bench.py --rounds N`（默认 8=开连庄）+
  `--dealer-rule {winner,classic}`；驱动 `sim/runner.run_match`，庄位口径单一真源在 `sim/game.next_dealer_seat`。
  详见 `SIMULATOR.md` #3/#3b。**连庄不额外翻倍**（用户口径，赔付仍固定 ×8）。
- **v3/v4 对七对零意图**：出牌纯普通牌效，不保对/刻为七对；保七对只阻止副露破门清。若要“保七对出牌路线”可参照 `pick_discard_seven`（smart1 在用）加开关并 A/B。
- smart4(mortal)：真服已能咨询；仍需大样本验证收益；libriichi 副露/杠态 panic 待跟版本。
- 之前观察的“net 本地手漂移”（吞牌/摄入/补杠等）已逐一修复并共享记账；若再遇“离线对、线上乱打”，先怀疑 net 事件层并加“自摸未判胡/本地可疑”审计探针。
- 计分/番型为本地近似，关键改动用平台 `fan-calc` 或赛果 detail 对拍。

## 6. 文档指针
- 深度进度+跑法速查：`PROGRESS.md`（含全部 bench 命令）。
- 规则口径（财飘/爆头/杠爆/庄闲/副露改听）：`STRATEGY.md` §4。
- sim 与平台差异：`SIMULATOR.md`。
