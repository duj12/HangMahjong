# 杭州麻将 AI — 进度与交接

> 工作目录 `ai/`。conda：牌效与多数用 `hzbot`；smart4(mortal) 需 `hzbot-mortal`（带 torch/riichi）。
> **口径变更写 [STRATEGY.md](STRATEGY.md)**（唯一真相源）；**离线 vs 真服差异写 [SIMULATOR.md](SIMULATOR.md)**；
> 本文件只放**进度、交接、决策记录、踩坑、跑法**。

## 当前交接（滚动覆盖，只留最新）

**截至 2026-09-12，单测 267 绿。**

### 现在的主推与状态
- **主推 smart3(v3)**，`run_comp.sh` 已切；smart2 = A/B 基线；smart4(mortal) = 实验臂。
- 近期四块已落地：**v3 全牌效改造**（`66e9617`）、**连庄机制 + 整场 bench**（`a4928b9`）、
  **net 吃碰窗口协议原生**（`0193bb6`…`1385abe` 九个提交）、
  **豪七建模 + 4白爆头纠偏 + 豪七番 + 七对闸门开关**（本轮）。
- 真服正式参数房整场验证：**异常 0、代打≈0、吃窗 1s SSE 命中、chi 达成率 84%+、chi 409≈0**。

### 下一步（从这里接）
> 完整缺口清单见 [STRATEGY.md §8](STRATEGY.md)。优先级从高到低：
1. **`scoring.py` 4 白板口径**：门户是「手留 **+ 链内飘出的白** = 4」，代码只数手牌 → 飘过白的漏算。
2. `_wait_value` 精度（`own` 只数暗牌不含副露）。
3. `FanFactors` 在线对拍（`tools/fan_calc_probe`；四白/豪七已对拍，其余系数未逐条核）。
4. 真服对拍：`wall_remaining` 语义、连庄（`round_ended.dealer`）。
5. 热启动/手牌记忆；P4 MC 提速；P6 RL（见 STRATEGY §8）。

### M10 碰窗（未解，2026-09-12 在查）
- **现象**：`a_*` 自由对战 9 会话/10 房，**碰成率 71.9%（135 次 409）vs 吃 91.9%（41 次）**，
  10 个房高度一致（碰 65–82% / 吃 82–100%）。
- **已排除**：不是被别家抢走（409 后 6 秒可见计数 `发:1` = 那张只进了河，没人副露）；
  不是本地记账错误（既有结论 20/20 持牌合法）。**是提交越过 1s 碰窗**。
- **为什么吃能救、碰不能**：`timeout{response,window:"peng"}` 是**碰窗走满那一刻**发的，
  而吃窗恰在那一刻开始 → 它是**吃窗的起点信号**。碰窗前面**没有更早的信号**，
  门户 §1.6 又写明窗口「固定走满」→ 碰**没有"等服务端信号再提交"的捷径**，只能抢。
- **第一轮数据（会话 11，改动后首跑）**：
  - `[claim-probe]` 112 次：碰 51 次成 76.5%、吃 61 次成 93.4%。
  - **决策只要 4ms、正常 POST 往返 ~120ms** —— 我们这条路径总共 ~125ms，远小于 1s。
  - **但 16 次失败里 14 次的全程是 123–588ms（都在窗内！）却仍然 409**
    → 说明**我们收到事件时窗早就关了**，瓶颈在「服务端 → 我们」那一段。
  - 另有 3 次提交被拖到 **587 / 1202 / 2336ms**。
- 🔴 **根因（2026-09-12 定位）**：`http.py` 的并发信号量 `MAX_CONC=6`（长轮询与动作**共用**、
  且无旁路无超时）。M10 要 10 条长轮询同时挂着 → **6 个槽位被长轮询占死**：
  ① 动作 POST 排在长轮询后面（→ 上面那 587/1202/2336ms）；
  ② **同一时刻最多只有 6 桌挂着长轮询，其余 4 桌是瞎的**。
  → 已修①（`_send`：动作只等 0.15s，拿不到就超发，`HZ_ACT_CONC_WAIT` 可调）。
- **第二轮（会话 13-18，带①②）**：碰成率**没改善**（72% vs 基线 71.9%）；但 `poll_gap`
  34200 样本**全 0**（流水线重武装确实消除了盲窗）、动作 POST max 2336→1517ms。
  **75% 的失败是在 300ms 内提交的却仍 409** → 我们提交快，是**读到事件太晚**。
  `apply`（批次处理）p50=0/p90=118ms，但 **p99 中位 764ms、max 4790ms，29% 桌段 p99>1s**。
- 🔴 **当前主疑点（2026-09-12 晚，待测）**：`poll_gap` 量的是"返回→下次发出"，
  **不能证明轮询真的挂在服务器上**——发出去后可能卡在 `_conc` 排队。M10 要 10 个并发槽而
  `MAX_CONC=6` → 任意时刻总有多桌在排队；且实测 `rps1s` 中位 = 10 正好顶满 `TOTAL_RPS=10`，
  **零余量**。→ 本轮把 `MAX_CONC` 6→10、`TOTAL_RPS` 10→12，并加分段探针
  （`poll_rt` / `GET_bucket` / `GET_conc` / `GET_net`）以直接定位卡在哪一层。
  **② 仍是结构性的**：要 10 桌都挂着，就不能用 10 条长轮询（服务端 ~8 并发上限），
  只能走 `/notify` SSE（门户 §2.3：不占 /state 额度、每用户 32 并发）——待评估。
- 门户相关原文：§2.1 快照有 `phase`(`response_peng`/`response_chi`)/`responding_seats`，
  「窗口『已响应』状态须客户端本地跟踪 —— 重复提交 pass/动作返回 409 INVALID_ACTION」；
  §1.6「碰窗口（默认 1s，**固定走满防时间侧信道**）」；§2.5「409 INVALID_ACTION = 阶段/座位/手牌自检失败」。

### 关键决策记录（别来回推翻）
- **k1 已停用**（2026-09-12）：非爆头的自摸**直接胡掉**，不再拆牌等下一手。代码保留在
  `chase_baotou(allow_k1=)`，`HZ_K1=1` 可恢复。（曾定"庄家不做 k1、闲家可做"，已被整体停用取代。）
- **k0 / 财飘不设 EV 门**：判胡点"弃一张立即任意即胡→追(k0)""切白仍任意即胡→飘"，**不加 EV/fan 门**
  （用户口径），只留墙深守卫。两者都是确定性收益，庄闲都追。
- **庄闲**：抓打圈（别家飘财后本座被圈）→ **必须胡护**，不许追番放跑飘家。
- **爆头判定本地算**（`win_any_draw`），**别信服务端 `god.baotou`**（未置位会导致误拒爆头）。
- **连庄不额外翻倍**：赔付固定 ×8/×1；庄位口径 `winner`(胡家上庄+流局连庄，默认) / `classic`。
- **429 的真因是"并发在飞"，不是速率**（见下踩坑）；**4 个真 AI 同机 A/B 必须降 M 到 6~7**。
- **跑对局要多臂同进 4 座**；外部 bot 要坐满 M 桌（否则部分桌 0 局）。

### 真服踩坑（血泪，勿重复踩）
1. **限频口径**：服务端掐**并发在飞请求**——稳速 ≤12/s 无害、**并发 >~8 即 429（429≈k−8）**。
   旧 README/注释写的 8/s、16/s 都是**速率口径，会误导**。故 `MAX_CONC=6` + 令牌桶 10/s。
2. **429 与吃碰丢不相关**：M=10 单账号 6 轮对照，`263×429` 与 `30×429` 两轮的吃碰丢失几乎一样
   （碰12/吃2 vs 碰13/吃2）。**把 429 压到 0 也不会让吃碰零丢**；瓶颈是 10 桌窗口争抢（单账号串行
   处理 10 桌），**M=4 实测 0 丢**。
3. **本机时钟比服务器慢约 3s**（`curl -I` 看 `Date` 头复核）→ 凡"本地日志时刻 − 事件 ts"的 dt
   都**偏小 ~3s**；服务端内部事件间的 delta（如 chi→代打 = 3s）不受影响。
4. **日志里"被拒"的行不要以 `claim {…}` 开头**——会被"按前缀统计成功数"的脚本误计（曾把 8 次
   被拒算成成功，造出 peng "46 vs 权威 40" 的假差异）。已改为 `{action} 被服务端拒绝（跳过重同步）`。
5. **`timeout{kind:"response", window:peng/chi}` 是每个座位每次弃牌都发的"窗口流逝"标记**
   （≈3×弃牌数），**不等于我方漏吃碰**，别当指标用。
6. **权威数据**：`/api/test-rooms/{room}/games` → `/api/test-rooms/{room}/games/{batch}/events`
   （免认证；auto 房会话结束会被回收，**趁早拉**）。⚠️ 每房 5/s 限流 + 大 payload 返回空 →
   **逐张抓 + 1.2s 间隔 + 空则重试**，否则会"少了几十局"。
7. **房号是一次性快照**（`t_*` 会被回收），文档里记结论即可、别依赖房号复现。
8. **net 的“可见计数”曾是坏的（2026-09-12 修）**：`game_loop._decide` 里 `turn.pub_counts = list(self._pub)` —— `Counter` 的 `list()` 是**键列表**（长度 = 已亮出的牌种数），不是 34 维计数，`smart._pub_counts` 的形状校验过不了 → 兜底全 0 → **真服出牌全在“看不见亮牌”下决策**。症状极具迷惑性：不是崩溃、不是乱打，而是**平手时按 id 排序**（如该弃北却弃了 5t）。**sim 侧一直是对的**（`BoardView` 传 `visible=self.pub`）——所以“离线对、线上乱打”先查这里。

### 标准迭代流程（务必照做，别只改一处）
1. **改前先定层**：判胡/财飘/追爆头/杠爆/副露 → `strategy/{ev,claim,smart}.py`（sim/net 共享，改一处两处生效）；
   手牌/吃碰杠记账 → `engine/state.py`（sim/net 同源）；net 特有（事件摄入/吞牌/快照重同步）→ `net/game_loop.py`。
2. **加 badcase**：真服复盘出的"不该错的手"写进 `tests/test_badcases.py`（命名化、断言明确动作）；
   记账类进 `tests/test_state.py`。
3. **全量单测**：`cd ai && python -m unittest discover -s tests`（**267，须全绿**）。
   ⚠️ 后台跑 bench 时 `test_eval_wild.PerfSmokeTest` 会因 CPU 争抢**计时假失败**（阈值 0.9ms，
   平时 0.72ms）——先确认 bench 停了再跑，或直接放宽该阈值。
4. **离线 A/B**：见「跑法速查」。**新增/改动策略务必跑消融**（本仓多次因"改了没验"返工）。
5. **真服验证**：换入新测试房令牌 → 探房（注意 M/Rounds，M 大 = 并发高易自压限频）→
   每臂一个进程 `python -m hzbot.main selfplay --tokens tokens_test.json --roles <角色> --policy <策略> --rounds 1`
   （`--rounds` 恒 1：桌内局数由房间配置决定）。macOS **无** `timeout` 命令。
6. **口径变更同步 `STRATEGY.md`**；sim/new 差异同步 `SIMULATOR.md`。

### 关键文件清单
`strategy/claim.py`(副露/杠) · `strategy/ev.py`(判胡追番) · `strategy/smart.py`(弃牌三档+策略族) ·
`sim/game.py`(离线整局引擎) · `eval/bench.py`(A/B) · `net/game_loop.py`(真服事件/窗口/限频韧性) ·
`net/http.py`(令牌桶/并发闸) · `main_free.py`(自由对战) · `tools/probe_live.py`+`probe_ratelimit.py`(限频探测) ·
`engine/state.py`(手牌/副露记账单一实现) · `engine/scoring.py`(番型得点)

---

## 里程碑索引（倒序，一行一条）

| 日期 | commit | 内容与关键结论 |
|---|---|---|
| 2026-09-12 | *(本轮)* | **M10 碰窗专项**：① 亚秒探针（`poll_gap`/`apply`/`[claim-probe]` 分位数）；② **流水线重武装**——用本批水位**先挂下一次长轮询、再处理本批事件**，消除"处理+ jitter" 期间的盲窗；③ 429/断网退避 `sleep 1.5s` → `0.2s`（不再把这桌多瞎 1.5s）。背景：碰成率 **71.9%** vs 吃 **91.9%**（10 房一致）——吃有权威信号、碰没有，只能抢 1s 窗 |
| 2026-09-12 | *(本轮)* | **net 出牌可见计数修复**：`_decide` 原写 `turn.pub_counts = list(self._pub)`（Counter 的**键列表**，非 34 维）→ 形状校验失败 → 兜底全 0 → **真服每次出牌都"看不见任何亮牌"**（绝张/听牌张数/进张存量全错、平手退化成按 id 排）。改成 `self._visible34()`。sim 侧一直正确，**smart1/2/3/4 全受影响** |
| 2026-09-12 | `66e9617` | **v3 全牌效改造**：吃碰去向听门控（只留退向听/听牌严格变宽/听牌保摸牌）；k1 开关关掉；墙深闸门 10→4；net 墙值接真实值+自校准 |
| 2026-09-12 | *(本轮)* | **豪七建模 + 4白爆头纠偏 + 豪七番 + 七对闸门开关**：七对向听改 `6 - sum(x//2)`（去掉日麻 kinds 罚项；4张=2对）；删 4 白爆头硬特判（神谕 `baotou=1`）；`FanFactors` 加豪华七对 ×4/×8/×16（四档已对拍）；`HZ_SEVEN_GUARD` 开关关掉护七对闸门（默认纯牌效） |
| 2026-09-12 | `a4928b9` | **连庄机制 + 整场 bench**：`next_dealer_seat` 单一真源；`bench --rounds N`(默认8) + `--dealer-rule`；连庄不额外翻倍 |
| 2026-09-11/12 | `0193bb6`→`1385abe` | **net 吃碰窗口协议原生**（9 提交）：窗口改本地状态机 + 吃窗挂权威信号 + 吃碰成立立刻出牌 + 参数定案。chi 44%→84%，chi 409 归零，超时摸切 14→0 |
| 2026-09-10 晚 | `3890b53` 等 | **自由对战接入 + 限频真因**：429=并发在飞（非速率）；429 与吃碰丢无关；**M≤4~6 零丢** |
| 2026-09-10 | `3295464`/`2b979d6` | claim 副露放开（暗刻听圈明杠/未听先碰、远态对子也碰） |
| 2026-09-08~09 | `3911250`…`d8a5888` | 判胡点策略大爆发：七对追爆头 / 爆头圈出白=财飘 / 无脑飘去 EV 门 / 抓打圈护胡 / 杠爆先杠 / 爆头听摸真牌胡 / 补杠漏删 peng / 记账共享化 `engine/state.py` |
| 2026-09-08 | `6dc1c0c`…`b1dc4c4` | **net 代打根治**：每桌决策进线程 / SSE 事件驱动吃窗 / 恢复 `_hu_verify`。r1–r5 五轮验证：吞牌型根除；残留=服务端停顿；**M=6 + 默认 PACE → 代打/429 基本归零且吃碰全保** |
| 2026-09-08 | `860a82e` 等 | smart3 定为官方主推；v3 去掉 struct 预筛 cap（改总 `_eff_total` 全局最大） |
| 2026-09-06 | 多提交 | **smart4 · mortal 顾问**：离线 A/B n=140/400 **未跑赢 smart3**；libriichi panic 用 worker 子进程隔离；net 接线完成 |
| 2026-09-05 | `cf09d3a`/`5b91dba` | E 追番门 / chi 纪律收紧 / 待办 D 爆头含副露+杠上花位 / P3b 副露 / P4 续跑+MC / P0 模拟器 / P2 番型 / P1 牌效 / P3a SmartPolicy / **v3 提速**（财神向听 DFS，白手 0.3–0.6ms） |

**历代 A/B 点估计**（CI 常重叠，仅作方向）：P3a `smart vs hz` n=400 **+0.98 vs −0.98**（区间不重叠，
弃牌升级显著）；P3b `smart vs smartctl vs hz` n=2000 **+0.84 vs +0.03 vs −0.43**（新副露口径显著）；
`smart3/smart2/hz` n=1000 **+0.60 vs +0.13 vs −0.85**；smart4 家族内差距**需 n≥1000** 才定论。
**真服战绩**：爆头 bug 修复前后对比明确（修复前 smart3/4 爆头=0，修复后恢复正常）；
`t_ddc947dec6ec`/`t_62bbf574af1a` 显示 **v3 强于外部 smart_bot 且稳定有大番**。

---

## 跑法速查（在 `ai/` 下，conda env `hzbot`）

```bash
# 单测（267）
python -m unittest discover -s tests

# 单局 A/B（n = 局数）
python -m hzbot.eval.bench --n 1000 --rounds 1 --seats smart3 smart2 smart2 smart1 --jobs 8

# 连庄整场 A/B（--rounds 默认 8 → 此时 --n 是【场数】，每场 8 局）
python -m hzbot.eval.bench --n 200 --seats smart2 smart3 smart2 smart3 --dealer-rule winner

# 消融开关（进程级 env，见 STRATEGY §4B/§4D/§3）
HZ_CLAIM_LIMITS=1 python -m hzbot.eval.bench ...   # 回旧副露门控
HZ_K1=1           python -m hzbot.eval.bench ...   # 恢复 k1 投机
HZ_SEVEN_GUARD=1  python -m hzbot.eval.bench ...   # 恢复护七对闸门（默认关）

# mortal A/B（hzbot-mortal env）
/opt/miniconda3/envs/hzbot-mortal/bin/python -m hzbot.eval.bench --n 600 --seats smart4 smart3 smart3 smart3 --jobs 1

# 自由对战（全局 token；默认 smart3）
python -m hzbot.main_free --token <全局token>

# 真服限频探测 / 结算离线自检
python tools/probe_live.py <全局token>
python -m tools.fan_calc_probe --offline

# 平台权威规则全文（免认证）
curl -sk https://10.240.169.190:18080/portal/api/guide
```

## 参考库（`/Users/mac/Code/mahjong-refs/`，非仓库内，13 项）

- `mahjong/` = MahjongRepository/mahjong（MIT，**shanten 已 vendored 进引擎**）
- `majiang/` = white0dew/majiang（TS，癞子向听/进张思路）
- `majiang_algorithm/` = esrrhs（判胡/听牌）
- `Hangzhou-Mahjong-AI/` = CommitHu（RL 工程范式；其 fan 模型无 爆头/杠上花/财飘，口径与平台不同）
- `mortal_models/` `Akagi/` `MahjongCopilot/` `mjai-manue/` `mjx/` `q_algorithm/` 等（立直 AI / mjai 生态）

## 未决 / 悬置

- **待办 B（多进程分摊桌数）未做**：服务端限的是**账号(token)**不是进程，同 token 多进程共享额度
  预期更糟；真要增额度得多账号分摊。前提是先确认存在大比例"真漏"（当前结论是**留给别家抢走或窗超时**，
  非本地记账错误）。
- **热启动/手牌记忆、P6 RL** 未启动（见 STRATEGY §8）。
