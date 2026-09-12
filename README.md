# 杭州麻将 AI（HangMahjong）

杭州麻将（杭麻竞技）对战平台的 AI 项目。平台 `https://10.240.169.190:18080`（接入指南 v12）。

**玩法口径**：只自摸胡（无点炮、禁抢杠）；**白板 = 财神 = 百搭**（不能吃碰杠作副露，可留/可打/可补牌）；
有**爆头**（摸任意张即胡）、**财飘**（弃胡切白，每飘 ×2）、**杠上花**、七对/豪华七对。
胜负按 **total_score** 排名（名次分只做同分 tiebreak）。完整规则见 [ai/docs/STRATEGY.md §0](ai/docs/STRATEGY.md)。

## 仓库结构

```
.
├── ai/                     主工程（hzbot）—— 离线模拟器 + 真服客户端
│   ├── hzbot/
│   │   ├── engine/         纯函数引擎：牌效(向听/进张) · 判胡 · 番型得点 · 手牌记账
│   │   ├── strategy/       决策层：smart1/2/3/4 · 判胡追番(ev) · 副露杠(claim) · 七对(seven)
│   │   ├── sim/            离线整局模拟器（含连庄）+ 多轮驱动器
│   │   ├── eval/           A/B 评测 bench
│   │   ├── net/            真服客户端：HTTP 节流 · 事件摄入 · 吃碰杠窗口 · 多阶段赛程
│   │   ├── mortal/         smart4 的 mortal 顾问接入（需 torch/riichi，实验臂）
│   │   ├── main.py         锦标赛 / 测试房对练入口
│   │   └── main_free.py    自由对战入口（kind=auto 自动匹配）
│   ├── tests/              单测（267 项，全绿）
│   ├── tools/              真服探针/对拍脚本（限频、fan-calc、离线审计）
│   ├── docs/               ★ 文档（见下「文档导航」）
│   ├── run_comp.sh         正式赛参赛守护（崩溃自动重启）
│   └── requirements.txt    httpx（其余为 Python 标准库）
├── smart_bot.py            单文件独立 bot（804 行，**纯标准库零依赖**，可直接跑）
├── schedule.html           赛事流程说明（平台赛制快照）
└── token.txt               参赛令牌（不入库）
```

## 快速开始

```bash
# 环境（主工程只需 httpx）
conda create -n hzbot python=3.12 && conda install -n hzbot -c conda-forge httpx
# smart4 / smart4p（mortal 顾问，实验臂）另需：conda create -n hzbot-mortal ... + torch + riichi
```

三种跑法（都在 `ai/` 下）：

```bash
cd ai

# ① 正式锦标赛（单令牌，守护进程跑到底；读 comp_token.txt）
printf '<正式赛令牌>' > comp_token.txt && ./run_comp.sh

# ② 测试房对练（tokens_test.json 里 4 个令牌同场；`--rounds` 恒 1，桌内局数由房间配置决定）
python -m hzbot.main selfplay --tokens tokens_test.json --roles 青龙 白虎 朱雀 玄武 \
    --policies 青龙=smart3 白虎=smart2 朱雀=smart2 玄武=smart1 --rounds 1

# ③ 自由对战（自动匹配，用**全局 token**，默认策略 smart3）
python -m hzbot.main_free --token <全局token>          # 或 --tokens tokens_free.json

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
| **smart3**（v3） | **当前主推**（`run_comp.sh` 已切）。精确进张弃牌 + 全牌效副露 + 财飘/追爆头判胡门 |
| smart2（v2） | A/B 基线。旧门控进张弃牌，判胡恒"能胡就胡" |
| smart4 / smart4p | 实验臂：smart3 + mortal 顾问（需 torch/riichi，当前未跑赢 v3） |
| smart1（原 hz） | 旧启发式，锦标赛兜底 |
| baseline / random / tsumogiri | 基准与占位臂 |

口径与取舍理由见 [ai/docs/STRATEGY.md](ai/docs/STRATEGY.md)。

## 离线评测

```bash
cd ai
# 单局 A/B（--n = 局数；**必须显式 --rounds 1**，否则走连庄模式、--n 变成场数）
python -m hzbot.eval.bench --n 1000 --rounds 1 --seats smart3 smart2 smart2 smart1 --jobs 8
# 连庄整场 A/B（--rounds 默认 8 = 开连庄；此时 --n 是场数）
python -m hzbot.eval.bench --n 200 --seats smart2 smart3 smart2 smart3 --dealer-rule winner
```

## 文档导航

| 文档 | 内容 |
|---|---|
| [ai/docs/STRATEGY.md](ai/docs/STRATEGY.md) | **口径权威**：规则速览、牌效地基、判胡/副露/杠分层与代码入口 |
| [ai/docs/PROGRESS.md](ai/docs/PROGRESS.md) | 进度与交接：当前状态、下一步、决策记录、真服踩坑、里程碑索引、跑法 |
| [ai/docs/SIMULATOR.md](ai/docs/SIMULATOR.md) | 离线模拟器 vs 真服的口径差异（**务必知晓**） |

## 状态

- 单测 **267 绿**：`cd ai && python -m unittest discover -s tests`
- 主推 smart3 已在正式参数房整场验证（异常 0、代打≈0、chi 达成率 84%）
- 待办见 [ai/docs/PROGRESS.md](ai/docs/PROGRESS.md) 的「下一步」

参考库（非本仓库）：`/Users/mac/Code/mahjong-refs/`（MahjongRepository、white0dew/majiang、
CommitHu/Hangzhou-Mahjong-AI、mortal_models、Akagi、MahjongCopilot 等 13 项）。
