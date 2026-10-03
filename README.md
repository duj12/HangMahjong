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
│   ├── tests/              单测（593 项，全绿）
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
├── smart_bot.py            单文件独立 bot（**纯标准库零依赖**，可直接跑）
└── token.txt               参赛令牌（不入库）
```

## 快速开始

```bash
# 环境（主工程只需 httpx）
conda create -n hzbot python=3.12 && conda install -n hzbot -c conda-forge httpx
# smart4 / smart4p（mortal 顾问，实验臂）另需：conda create -n hzbot-mortal ... + torch + riichi
```

四种跑法（都在 `ai/` 下）。**策略一律可切**：参赛用 `COMP_POLICY=`、自由对战用 `POLICY=`，
脚本默认 `smart3`，**当前主力验证臂是 `smart8`**（弃牌主键链 + 判胡单一真源 + 保爆头期权，
见 [ai/docs/DISCARD_CHAIN.md](ai/docs/DISCARD_CHAIN.md)）：

```bash
cd ai

# ① 正式锦标赛（单令牌，守护进程跑到底；读 comp_token.txt）
printf '<正式赛令牌>' > comp_token.txt && ./run_comp.sh

# ② 测试房对练（tokens_test.json 里 4 个令牌同场；`--rounds` 恒 1，桌内局数由房间配置决定）
python -m hzbot.main selfplay --tokens tokens_test.json --roles 青龙 白虎 朱雀 玄武 \
    --policies 青龙=smart3 白虎=smart2 朱雀=smart2 玄武=smart1 --rounds 1

# ③ 自由对战（自动匹配，用**全局 token**）
python -m hzbot.main_free --token <全局token> --policy smart8   # 或 --tokens tokens_free.json
POLICY=smart8 ./run_free_forever.sh logs/free_smart8_$(date '+%m%d_%H%M')

# ➃ 零依赖替代：单文件 bot（不需要 conda/httpx）
cd .. && python smart_bot.py <参赛令牌>
```

**限额（门户 §2.3 权威配额，别用旧的经验推断）**：`state` 轮询 **16 次/秒**、
每用户**并发挂起轮询 ≤32**、`/notify` SSE **不占 state 额度**且 ≤32 并发、自动匹配 10 次/分。
客户端默认 `TOTAL_RPS=15` + `MAX_CONC=10` + **SSE 摄入（默认开）**；要关掉长轮询回退，设 `HZ_SSE_INGEST=0`。

> 早前 README/注释里写的"稳速 ≤12/s、并发 >~8 即 429"是**旧架构下的经验推断**，不是门户规定；
> **M10 的正解是 SSE**：每桌一条长轮询会同时顶破并发与额度，导致持续落后、吃碰丢窗。
> 详见 [ai/docs/PROGRESS.md](ai/docs/PROGRESS.md)「M10 吃碰窗口攻坚」。

## 策略族

| 名称 | 定位 |
|---|---|
| **smart8**（v8） | **当前主力验证臂**。前三面（副露/杠/判胡）同 v6，弃牌换成**显式主键链 + ΔE 容差带**，另加「无白·愚形保摸白转爆头」期权。见 [DISCARD_CHAIN.md](ai/docs/DISCARD_CHAIN.md) |
| smart6（v6） | v3 + Astra-0 复盘的九条（每条一个独立开关），判胡走单一真源 |
| smart5（v5） | v3 + 五条：七对保护/存量弃牌、转单骑、k1 分档、爆头听飘财副露（§9） |
| **smart3**（v3） | 生产兜底臂（`run_comp.sh` / `run_free_forever.sh` 默认）。精确进张弃牌 + 全牌效副露 + 财飘/追爆头判胡门 |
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

## 文档导航

| 文档 | 内容 |
|---|---|
| [ai/docs/STRATEGY.md](ai/docs/STRATEGY.md) | **口径权威**：规则速览、牌效地基、判胡/副露/杠分层与代码入口 |
| [ai/docs/PROGRESS.md](ai/docs/PROGRESS.md) | 进度与交接：当前状态、下一步、决策记录、真服踩坑、里程碑索引、跑法 |
| [ai/docs/SIMULATOR.md](ai/docs/SIMULATOR.md) | 离线模拟器 vs 真服的口径差异（**务必知晓**） |
| [ai/docs/DISCARD_CHAIN.md](ai/docs/DISCARD_CHAIN.md) | v6/v8 弃牌**主键链**设计、开关与真服实测 |
| [ai/docs/XUANWU_ALIGN.md](ai/docs/XUANWU_ALIGN.md) | 对齐玄武-2346 的分歧点研究（判胡/杠/弃张） |
| `portal.html` / `rule.html` / `demo.html` | 平台指南 v35 / 规则 / 演示的快照（免认证原文） |

## 状态

- 单测 **593 绿**：`cd ai && python -m unittest discover -s tests`
- **判胡已收敛为单一真源**（`ev.hu_decision`，v3/v5/v6/v8 与 sim/net 同链）；
  net 活墙/可见计数按 2026-10-03 修正后与离线口径对齐
- 真服最近一轮（2026-10-03，80 小局）：净分 −98；与离线重放对拍 **2614 手 10 处分歧、其中 0 处是策略分歧**
  （判胡 17/17 一致）；剩余损失主要来自**链路抖动引发的服务端代打**（6 次，其中 5 次挤在同一次
  ConnectTimeout 窗口）
- 待办与悬置见 [ai/docs/PROGRESS.md](ai/docs/PROGRESS.md) 的「当前交接」与「未决 / 悬置」

参考库（非本仓库）：`/Users/mac/Code/mahjong-refs/`（MahjongRepository、white0dew/majiang、
CommitHu/Hangzhou-Mahjong-AI、mortal_models、Akagi、MahjongCopilot 等 13 项）。
