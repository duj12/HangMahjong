# 杭州麻将 AI（HangMahjong）

杭州麻将（杭麻竞技）对战平台的 AI 项目。平台 `https://10.240.169.190:18080`，
**接入指南 v35**（仓库根的 `portal.html` 是门户/接入指南快照，`rule.html` 是规则全文、
`demo.html` 是演示说明）。

**玩法口径**：只自摸胡（无点炮、禁抢杠）；**白板 = 财神 = 百搭**（不能吃碰杠作副露，可留/可打/可补牌）；
有**爆头**（摸任意张即胡）、**财飘**（弃胡切白，每飘 ×2）、**杠上花**、七对/豪华七对。
胜负按 **total_score** 排名（名次分只做同分 tiebreak）。完整规则见 [ai/docs/STRATEGY.md §0](ai/docs/STRATEGY.md)。

## 仓库结构

```
.
├── ai/                     主工程（hzbot）—— 离线模拟器 + 真服客户端
│   ├── hzbot/
│   │   ├── engine/         纯函数引擎：牌效(向听/进张) · 判胡 · 番型得点 · 手牌记账 · 牌形词典
│   │   ├── strategy/       决策层：smart1/2/3/4/5/6/7/8 · 判胡追番(ev) · 副露杠(claim) · 七对(seven)
│   │   ├── sim/            离线整局模拟器（含连庄）+ 多轮驱动器
│   │   ├── eval/           A/B 评测 bench（含多环序对拍工具）
│   │   ├── net/            真服客户端：HTTP 节流 · 事件摄入 · 吃碰杠窗口 · 多阶段赛程
│   │   ├── mortal/         smart4 的 mortal 顾问接入（需 torch/riichi，实验臂）
│   │   ├── main.py         锦标赛 / 测试房对练入口
│   │   └── main_free.py    自由对战入口（kind=auto 自动匹配）
│   ├── tests/              单测（598 项，全绿）
│   ├── tools/              真服探针/对拍脚本（replay_compare 逐手对账、限频、fan-calc、离线审计）
│   ├── docs/               ★ 文档（见下「文档导航」）
│   ├── logs/               跑批日志 + 赛后牌谱缓存（不入库）
│   ├── run_comp.sh         正式赛参赛守护（崩溃自动重启）
│   ├── run_free_forever.sh 自由对战连续轮守护（含看门狗；停止用 stop_free.sh）
│   └── requirements.txt    httpx（其余为 Python 标准库）
├── portal.html             门户/接入指南快照（v35）
├── rule.html               平台规则全文快照
├── demo.html               演示说明快照
├── bugs/                   用户逐手指出的反例与策略计划（**本地复盘素材，未入库**）
└── token.txt               参赛令牌（不入库）
```

## 快速开始

```bash
# 环境（主工程只需 httpx）
conda create -n hzbot python=3.12 && conda install -n hzbot -c conda-forge httpx
# smart4 / smart4p（mortal 顾问，实验臂）另需：conda create -n hzbot-mortal ... + torch + riichi
```

四种跑法（都在 `ai/` 下）。**策略一律可切**：参赛用 `COMP_POLICY=`、自由对战用 `POLICY=`，
**脚本默认 `smart8`**（2026-10-04 起；弃牌主键链 + 判胡单一真源 + 保爆头期权，
见 [ai/docs/DISCARD_CHAIN.md](ai/docs/DISCARD_CHAIN.md)）：

```bash
cd ai

# ① 正式锦标赛（单令牌，守护进程跑到底；读 comp_token.txt）
printf '<正式赛令牌>' > comp_token.txt && ./run_comp.sh

# ② 测试房对练（tokens_test.json 里 4 个令牌同场；`--rounds` 恒 1，桌内局数由房间配置决定）
python -m hzbot.main selfplay --tokens tokens_test.json --roles 青龙 白虎 朱雀 玄武 \
    --policies 青龙=smart3 白虎=smart2 朱雀=smart2 玄武=smart1 --rounds 1

# ③ 自由对战（自动匹配，用**全局 token**）
python -m hzbot.main_free --token <令牌> --policy smart8        # 或 --tokens comp_token.txt
POLICY=smart8 ./run_free_forever.sh logs/free_smart8_$(date '+%m%d_%H%M')
```

**限额（门户 §2.3 权威配额，别用旧的经验推断）**：`state` 轮询 **16 次/秒**、
每用户**并发挂起轮询 ≤32**、`/notify` SSE **不占 state 额度**且 ≤32 并发、自动匹配 10 次/分。
客户端默认 `TOTAL_RPS=15` + `MAX_CONC=10` + **SSE 摄入（默认开）**；要关掉长轮询回退，设 `HZ_SSE_INGEST=0`。

> 早前 README/注释里写的"稳速 ≤12/s、并发 >~8 即 429"是**旧架构下的经验推断**，不是门户规定；
> **M10 的正解是 SSE**：每桌一条长轮询会同时顶破并发与额度，导致持续落后、吃碰丢窗。
> 详见 [ai/docs/PROGRESS.md](ai/docs/PROGRESS.md)「M10 吃碰窗口攻坚」。

### 正式比赛（逐条操作）

令牌文件 `ai/comp_token.txt`（`COMP_TOKEN=xxx.txt` 可换文件）。**每场赛事需在平台"领取令牌"，
赛事之间不通用**；领取后覆盖该文件。自检（`tournament_id` 应指向本次赛事，否则就是旧令牌）：

```bash
cd ai
curl -sk -H "Authorization: Bearer $(tr -d ' \n' < comp_token.txt)" \
  https://10.240.169.190:18080/api/me
```

```bash
nohup ./run_comp.sh >/dev/null 2>&1 &     # 启动（默认 smart8；换臂用 COMP_POLICY=smart6）
pgrep -fl "hzbot.main tournament"         # 确认在跑
tail -f logs/comp_run.log                 # 进程日志 + 平台交互
touch ../STOP                             # 停止：只停循环，等当前局打完（**别 kill -9**）
```

脚本做的事：校验策略名 → `caffeinate -is`（防系统睡眠）包住
`python -m hzbot.main tournament --token … --role 杭麻AI --policy smart8` → 异常退出自动重启、
正常终态（finished/closed/void/淘汰）退出。

**入场时机**：平台 `OnlineConfirm=True` —— 开赛时刻只有"已确认 ∧ 在线"者才被分桌。
程序在 `registering` 阶段会反复 register/ready 并轮询，**提前启动是安全的**，建议**提前 30 分钟**。

### 自由对战（无人值守）

```bash
cd ai
POLICY=smart8 nohup ./run_free_forever.sh logs/free_mysession >/dev/null 2>&1 &
./stop_free.sh logs/free_mysession       # 软停：只停循环，绝不掐断正在打的那局
```

| 变量 | 默认 | 说明 |
|---|---|---|
| `POLICY` | `smart8` | 策略名 |
| `TOKEN_FILE` | `comp_token.txt` | 令牌文件（**与锦标赛共用**；纯文本单令牌，也兼容 `role→token` 的 JSON） |
| `MAX_ROUNDS` | `0`（不限） | 跑满 N 轮后**在轮边界**停 |
| `MAX_HOURS` | `12` | 兜底时长上限 |
| `STALL_SECS` | `180` | 看门狗：日志多久无增长即判卡死、重开会话 |

**打包与冻结运行**（跑批改代码不再影响正在跑的那一轮）：

```bash
cd .. && ./package.sh          # 出 dist/HangMahjong-AI-src-<日期>-<commit>-withgit.zip（默认带 .git）
                               #   --no-git 只要干净源码；--extract <目录> 只解压
```

`run_free_forever.sh` **默认就跑 dist 里最新那份包解压出来的代码**
（`dist/prod-<日期>-<commit>-withgit/`，同包已解压则复用），工作区的未提交改动**不会**影响它；
令牌仍读工作区 `ai/comp_token.txt`（轮换令牌照常生效）。启动日志首行会记
`commit=<sha> · code=<快照目录>`，事后可对账。要跑工作区代码（调试）加 `NO_FREEZE=1`；
指定别的快照用 `CODE_DIR=<目录>`；只看计划不启动用 `DRY_RUN=1`。

### 策略开关（环境变量，全部可选）

| 变量 | 默认 | 作用 |
|---|---|---|
| `HZ_NO_CHI=1` | 关 | 不吃 |
| `HZ_NO_CHASE=1` | 关 | 判胡点恒胡，不做财飘/追爆头 |
| `HZ_NO_BAOTOU=1` | 关 | 只保留财飘，关掉 k0/k1 两条追爆头路 |
| `HZ_CLAIM_LIMITS=1` / `HZ_K1=1` | 关 | 恢复旧副露门控 / 旧 k1 投机门（消融对照） |
| `HZ_V8_BAND` | `0` | v8 弃牌主键链的容差带宽（单位=张） |
| `HZ_V8_KEEP_PAIR` / `HZ_V8_KEEP_PAIR_TOL` | 开 / `1` | §18「保对二择」：切浮张保对子优先于拆对换边/坎搭，容差=肯为保对让出几张进张 |
| `HZ_V8_SHAPE`/`HZ_V8_BLOCKS`/`HZ_V8_CONNECT`/`HZ_V8_BAOTOU` | 均开 | v8 链上各维度（消融用） |
| `HZ_NET_TAIL` | `20` | 覆盖牌底死牌数（规则恒为 20，仅对拍/回滚用） |
| `HZ_WALL_RESYNC_DRAWS` | `40` | 每消耗这么多张牌拉一次全量快照重锚。**一局最多消耗 63 张** ⇒ 40 = 每局恰好一次；调小会更频繁地打 `seq=0` 全量快照（20 时实测 10 桌 45 分钟 505 次 → 612 个 429 → 出牌 POST 排队 1.1s → 超窗代打）；≥64 等价于关掉（局内丢事件就带错到本局结束） |

### 运行纪律（踩过的坑）

1. **绝不 `kill -9` 正在跑的会话进程** —— 掐断会让该桌剩下几局由服务端代打摸切，直接掉分。
   要停就 `touch ../STOP`（比赛）/ `./stop_free.sh`（自由对战）：只停循环、等当前局打完。
2. **同一令牌不要两套排程并存**（例如 crontab 与手起脚本同时挂），会在同点起两个 bot 抢令牌。
3. 机器**不要睡眠/断网**（脚本已用 `caffeinate` 兜睡眠，网络断了没救）。
4. 限速**只约束 `state` 轮询**，`POST /action` 不在其内 —— 多桌并发时不要对动作提交节流，
   否则会错过 1 秒的碰/吃窗口。
5. 日志里的 `429 RATE_LIMITED`、`409 INVALID_ACTION` 属常见噪声（并发/窗口竞态）；
   **真正的掉分信号是「超时摸切 / 服务端代打」**，用 `tools/audit_run.py` 体检。

**合规**：只调用平台公开 HTTP 接口，不注入、不篡改客户端；平台事件流本身只下发本方视角，
不尝试获取他人暗牌或私有信息；所有决策均为本地计算（规则引擎 + 策略），不联网咨询任何
外部模型/服务；离线评测与对拍工具只读**赛后公开牌谱**，不影响任何对局。

## 策略族

| 名称 | 定位 |
|---|---|
| smart8（v8） | **当前默认臂（参赛/自由对战脚本默认）**。前三面（副露/杠/判胡）同 v6，弃牌换成**显式主键链 + ΔE 容差带**，另加「无白·愚形保摸白转爆头」期权（§17）与「**保对二择**」（§18）。见 [DISCARD_CHAIN.md](ai/docs/DISCARD_CHAIN.md) |
| smart8np | v8 关 §18 保对二择的**消融臂**（对拍/bench 用；同进程可对跑，见 §18.4） |
| smart6（v6） | v3 + Astra-0 复盘的九条（每条一个独立开关），判胡走单一真源 |
| smart5（v5） | v3 + 五条：七对保护/存量弃牌、转单骑、k1 分档、爆头听飘财副露（§9） |
| smart3（v3） | 历史主力（2026-10-04 前是脚本默认）。精确进张弃牌 + 全牌效副露 + 财飘/追爆头判胡门 |
| smart2（v2） | A/B 基线。旧门控进张弃牌，判胡恒「能胡就胡」 |
| smart7 | 移植臂：别人杭麻 bot 的规则+策略原样照搬（**自带第二套口径，只服务对拍**，仅 `eval/bench` 注册） |
| smart4 / smart4p | 实验臂：smart3 + mortal 顾问（需 torch/riichi，当前未跑赢 v3） |
| smart1（原 hz） | 旧启发式，锦标赛兜底 |
| smart5n*/smart6n* | v5/v6 的逐条消融臂（关 §1…§5 / §1…§9），用于定位每条改动的贡献 |
| baseline / random / tsumogiri / mc | 基准、占位与 MC 消融臂 |

口径与取舍理由见 [ai/docs/STRATEGY.md](ai/docs/STRATEGY.md)；判胡点的**唯一入口**是
`strategy/ev.py::hu_decision`（顺序与阈值表见 STRATEGY §4.F）。

## 离线评测

```bash
cd ai
# 单局 A/B（--n = 局数；**必须显式 --rounds 1**，否则走连庄模式、--n 变成场数）
python -m hzbot.eval.bench --n 1000 --rounds 1 --seats smart3 smart2 smart2 smart1 --jobs 8
# 连庄整场 A/B（--rounds 默认 8 = 开连庄；此时 --n 是场数）
python -m hzbot.eval.bench --n 200 --seats smart2 smart3 smart2 smart3 --dealer-rule winner
```

⚠️ **四方对拍必须换环序再平均**：2026-10-01 实测「谁是谁上家」的顺序效应
（跨环序摆幅 11.5~22.6 分/场）是四家棋力差（7.07）的 1.6~3.2 倍 ⇒ 单环序结论不可信。
跑法见 [ai/docs/PROGRESS.md](ai/docs/PROGRESS.md)「跑法速查」的多环序协议（`tools/order_matrix.py`）。

**真服逐手对账**（复盘强手 / 复盘自己）：把真服牌谱离线重放给指定策略，逐手列出分歧与
四家盘面。牌谱走平台赛后事件流（免认证），缓存到 `logs/_replay_cache/` 后**重跑不打网**：

```bash
cd ai
python tools/replay_compare.py --rooms a_573794da2329 --name "<对手或自己昵称>" --policy smart8
# 判胡靶子（玄武-2346 的 652 个判胡点）：
python tools/xuanwu_hu_fixture.py --eval     # 复跑秒级；--build 才需要重新扫牌谱
```

## 诊断工具（`ai/tools/`）

| 工具 | 用途 |
|---|---|
| `replay_compare.py` | 把平台牌谱里某选手的**每一手决策**回放给指定策略对拍（弃牌/副露/判胡/杠），打印分歧与四家盘面；同一批牌谱缓存后**重跑不打网** |
| `xuanwu_diff_docs.py` | 把上述分歧按**副露 / 判胡·杠 / 摸牌后切牌**三类拆成 markdown 子文档（含**切后进张**与候选张**已现数**） |
| `audit_run.py` | 跑批日志体检（断响应 / 沉默桌 / 服务端代打 / 记账漂移），输出 Markdown |
| `probe_live.py`、`probe_ratelimit.py` | 平台链路与限频探测 |
| `fan_calc_probe.py` | 用平台 `fan-calc` 神谕对拍本地番型/判胡 |
| `verify_smart7_port.py` | 移植臂 smart7 的逐位保真核对 |
| `order_matrix.py`、`pool_bench.py` | 多臂等权合并与环序均衡（四方对比用） |

## 文档导航

| 文档 | 内容 |
|---|---|
| [ai/docs/STRATEGY.md](ai/docs/STRATEGY.md) | **口径权威**：规则速览、牌效地基、判胡/副露/杠分层与代码入口 |
| [ai/docs/PROGRESS.md](ai/docs/PROGRESS.md) | 进度与交接：当前状态、下一步、决策记录、真服踩坑、里程碑索引、跑法 |
| [ai/docs/SIMULATOR.md](ai/docs/SIMULATOR.md) | 离线模拟器 vs 真服的口径差异（**务必知晓**） |
| [ai/docs/DISCARD_CHAIN.md](ai/docs/DISCARD_CHAIN.md) | v6/v8 弃牌**主键链**设计、开关与真服实测 |
| [ai/docs/XUANWU_ALIGN.md](ai/docs/XUANWU_ALIGN.md) 及 `ai/docs/xuanwu/` | 对齐玄武-2346 的分歧点研究；三类明细见子文档 `xuanwu/1_claim.md`（副露，含切后进张）/ `2_hu_gang.md`（判胡·杠）/ `3_discard.md`（摸牌后切牌） |
| `portal.html` / `rule.html` / `demo.html` | 平台指南 v35 / 规则 / 演示的快照（免认证原文） |

## 状态

- 单测 **598 绿**：`cd ai && python -m unittest discover -s tests`
- **判胡已收敛为单一真源**（`ev.hu_decision`，v3/v5/v6/v8 与 sim/net 同链）；
  net 活墙/可见计数按 2026-10-03 修正后与离线口径对齐
- 真服最近一轮（2026-10-03，80 小局）：净分 −98；与离线重放对拍 **2614 手 10 处分歧、其中 0 处是策略分歧**
  （判胡 17/17 一致）；剩余损失主要来自**链路抖动引发的服务端代打**（6 次，其中 5 次挤在同一次
  ConnectTimeout 窗口）
- 待办与悬置见 [ai/docs/PROGRESS.md](ai/docs/PROGRESS.md) 的「当前交接」与「未决 / 悬置」

参考库（非本仓库）：`/Users/mac/Code/mahjong-refs/`（MahjongRepository、white0dew/majiang、
CommitHu/Hangzhou-Mahjong-AI、mortal_models、Akagi、MahjongCopilot 等 13 项）。
