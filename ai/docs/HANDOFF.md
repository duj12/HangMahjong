# HangMahjong AI — 迭代交接文档（Agent 续作用）

> 面向后续 Agent：怎么继续迭代、怎么离线/真服验证、最近改了什么、对战结论、
> 已知坑与待办。深度进度见 `PROGRESS.md`，规则口径见 `STRATEGY.md`，sim 差异见 `SIMULATOR.md`。
> 工作目录 `ai/`；conda：牌效/多数用 `hzbot`，smart4(mortal) 需 `hzbot-mortal`（带 torch/riichi）。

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
- **sim 无“多局串联连庄”bench**：现 bench 每 seed 单局（含庄×8 赔付但不含跨局连庄/上庄动态）。可加多局串联驱动器（RoundResult.next_dealer 已有）。
- **v3/v4 对七对零意图**：出牌纯普通牌效，不保对/刻为七对；保七对只阻止副露破门清。若要“保七对出牌路线”可参照 `pick_discard_seven`（smart1 在用）加开关并 A/B。
- smart4(mortal)：真服已能咨询；仍需大样本验证收益；libriichi 副露/杠态 panic 待跟版本。
- 之前观察的“net 本地手漂移”（吞牌/摄入/补杠等）已逐一修复并共享记账；若再遇“离线对、线上乱打”，先怀疑 net 事件层并加“自摸未判胡/本地可疑”审计探针。
- 计分/番型为本地近似，关键改动用平台 `fan-calc` 或赛果 detail 对拍。

## 6. 文档指针
- 深度进度+跑法速查：`PROGRESS.md`（含全部 bench 命令）。
- 规则口径（财飘/爆头/杠爆/庄闲/副露改听）：`STRATEGY.md` §4。
- sim 与平台差异：`SIMULATOR.md`。
