# 杭州麻将 AI —— 程序使用说明

> 面向：参赛评审 / 复现者。程序只使用**平台公开的 HTTP 接口**与本地计算，不含任何外挂、
> 不改客户端、不读取他人私有信息（平台事件流本身只下发本方视角）。
>
> 本文只讲**怎么装、怎么跑、怎么验**。策略设计与规则口径见
> [STRATEGY.md](STRATEGY.md)（唯一真相源）与 [SIMULATOR.md](SIMULATOR.md)（离线 vs 真服差异）。

---

## 1. 这是什么

一个杭州麻将（杭麻）自动对战程序，对接杭麻对战平台：

- **正式比赛**：单令牌跑完整多阶段锦标赛（`run_comp.sh`）；
- **自由对战**：连续跑批、无人值守（`run_free_forever.sh`）；
- **离线复现**：自带本地规则引擎与评测器，**不需要联网**即可跑整局、做 A/B、复现结论
  （`hzbot/sim` + `hzbot/eval/bench.py`）。

默认策略：**`smart8`**。

---

## 2. 运行环境

| 项 | 要求 |
| --- | --- |
| Python | **3.12**（建议 conda 环境取名 `hzbot`） |
| 第三方依赖 | **仅 `httpx`**（见 `requirements.txt`） |
| torch / numpy | **参赛路径不需要**。只有实验臂 `smart4`（mortal 顾问）需要，另建 `hzbot-mortal` 环境；不参赛可完全不装 |
| 网络 | 能访问平台地址（默认 `https://10.240.169.190:18080`，可用 `HZ_SERVER` 覆盖） |

安装与自检：

```bash
conda create -n hzbot python=3.12 -y
conda install -n hzbot -c conda-forge httpx -y     # 或 pip install -r requirements.txt

python -m unittest discover -s tests               # 594 项，约 65s 全绿
```

`run_comp.sh` / `run_free_forever.sh` 内部写死了 `/opt/miniconda3/envs/hzbot/bin/python`，
**不需要手动 activate**；换环境改这两个脚本里的 `PY=` 一行即可
（`run_comp_at.sh` 只是"到点再叫 `run_comp.sh`"的壳，自身不设 `PY`）。

---

## 3. 目录结构（要点）

| 路径 | 作用 |
| --- | --- |
| `hzbot/net/` | 与平台对接：协议、吃碰窗口状态机、限频/重试/断线恢复 |
| `hzbot/strategy/` | 策略族（`smart.py` 弃牌/副露/杠/判胡；`ev.py` 判胡与追番；`claim.py` 副露纪律） |
| `hzbot/engine/` | 规则内核：牌码、判胡、向听、牌效、番型结算（**与离线引擎共用同一份**） |
| `hzbot/sim/` | 离线整局引擎 + 连庄整场（本地对局、A/B 的地基） |
| `hzbot/eval/bench.py` | 离线评测 CLI（复式/座位轮换/场级 CI） |
| `tools/` | 诊断与对拍工具（见 §10） |
| `tests/` | 单元测试（594 项） |
| `docs/` | 策略、模拟器差异、进度、对齐研究（见 §11） |
| `run_comp.sh` | **正式比赛**守护脚本 |
| `run_free_forever.sh` / `stop_free.sh` | **自由对战**连续跑批 / 软停 |
| `logs/` | 运行日志（不入库） |

---

## 4. 快速开始

```bash
cd ai

# ① 单元测试
python -m unittest discover -s tests

# ② 离线自评（不联网）：4 家都是 smart8，跑 20 场 × 每场 16 局
python -m hzbot.eval.bench --n 20 --rounds 16 --seats smart8 smart8 smart8 smart8 --jobs 8

# ③ 正式比赛（令牌见 §5）
nohup ./run_comp.sh >/dev/null 2>&1 &
```

---

## 5. 正式比赛（锦标赛）

### 5.1 令牌

令牌文件默认 `ai/comp_token.txt`（一行纯文本；可用 `COMP_TOKEN=xxx.txt` 换文件）。

> ⚠️ **每场赛事需在平台"领取令牌"**，赛事之间通常**不通用**。领取后覆盖该文件即可。

自检（`tournament_id` 应为你本次要参加的赛事）：

```bash
curl -sk -H "Authorization: Bearer $(tr -d ' \n' < comp_token.txt)" \
  https://10.240.169.190:18080/api/me
# → {"active_count":0,"active_games":[],"tournament_id":"t_xxxxxxxxxxxx","user_id":"u_xxxx"}
```

### 5.2 启动 / 停止 / 观察

```bash
cd ai

# 启动（默认策略 smart8；需要换臂时用 COMP_POLICY）
nohup ./run_comp.sh >/dev/null 2>&1 &

# 确认在跑
pgrep -fl "hzbot.main tournament"

# 看日志（进程日志 + 平台交互）
tail -f logs/comp_run.log

# 停止：脚本每轮开头检查 ../STOP
touch ../STOP
```

脚本做的事：校验策略名 → `caffeinate -is`（防系统睡眠）包住
`python -m hzbot.main tournament --token <TOKEN> --role 杭麻AI --policy smart8` →
异常退出自动重启，正常终态（finished/closed/void/淘汰）退出。

### 5.3 入场时机

平台 `OnlineConfirm=True`：**开赛时刻只有"已确认 ∧ 在线"的选手才会被分桌**。
本程序在 `status=registering` 阶段会反复 register/ready 并轮询，
所以**提前启动是安全的**（不会空转退出）——建议**提前 30 分钟**。

---

## 6. 自由对战（连续跑批）

```bash
cd ai
POLICY=smart8 nohup ./run_free_forever.sh logs/free_mysession >/dev/null 2>&1 &
./stop_free.sh logs/free_mysession          # 软停：只停循环，绝不掐断正在打的那一局
```

常用环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `POLICY` | `smart8` | 策略名 |
| `TOKEN_FILE` | `tokens_free.json` | 令牌文件（`role→token` 映射） |
| `MAX_ROUNDS` | `0`（不限） | 跑满 N 轮在**轮边界**停 |
| `MAX_HOURS` | `12` | 兜底时长上限 |
| `STALL_SECS` | `180` | 看门狗：日志多久无增长判定卡死并重开会话 |

---

## 7. 常用配置（环境变量）

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `HZ_SERVER` | `https://10.240.169.190:18080` | 平台地址 |
| `HZ_MAX_CONC` / `HZ_TOTAL_RPS` | 已按平台配额调好 | 并发槽位 / 每秒请求上限（**别随意调大**，会打出大量 429） |
| `HZ_SSE_INGEST` | 开 | 用 SSE 摄入事件；关闭则退回长轮询 |
| `HZ_NO_CHI=1` | 关 | 不吃（消融对照用） |
| `HZ_NO_CHASE=1` | 关 | 判胡点恒胡，不做财飘/追爆头 |
| `HZ_NO_BAOTOU=1` | 关 | 只保留财飘，关掉 k0/k1 两条追爆头路 |
| `HZ_CLAIM_LIMITS=1` | 关 | 恢复旧的副露门控（消融对照） |
| `HZ_K1=1` | 关 | 打开 v3 时代的 k1 投机门（消融对照） |
| `HZ_V8_BAND` | `0` | smart8 弃牌主键链的容差带宽（单位=张；见 DISCARD_CHAIN.md） |
| `HZ_V8_SHAPE` / `HZ_V8_BLOCKS` / `HZ_V8_CONNECT` / `HZ_V8_BAOTOU` | 均开 | smart8 链上各维度开关（消融对照） |
| `HZ_NET_TAIL` | `20` | 覆盖牌底死牌数（规则恒为 20，仅对拍/回滚用） |

---

## 8. 策略一览

| 名称 | 说明 |
| --- | --- |
| `smart3` | v3：存量化进张弃牌 + 副露/杠（早期主推） |
| `smart5` | v3 + 五条 v5 策略（七对保护/存量弃牌/单骑转化/k1 分档/飘财副露） |
| `smart6` | v3 + 九条复盘结论（每条一个开关，可单独消融） |
| **`smart8`** | **默认**：v6 的副露/杠/判胡 + 全新的弃牌**主键链**（ΔE=`HZ_V8_BAND`） |
| `smart1/2`、`smart4` | 历史基线 / mortal 顾问实验臂（`smart4` 需 torch，不参赛） |
| `baseline`/`random`/`tsumogiri` | 无策略基线（对照与链路自检用） |
| `smart5n7`、`smart6n1`…等 | 各条特性的**消融臂**（关掉某一维，用于 A/B 归因） |

设计文档：[STRATEGY.md](STRATEGY.md)（规则口径与策略全文）、
[DISCARD_CHAIN.md](DISCARD_CHAIN.md)（smart8 弃牌链）。

---

## 9. 离线评测与复现（不联网）

```bash
# 单局口径：--rounds 1 时 --n = 局数
python -m hzbot.eval.bench --n 1000 --rounds 1 --seats smart8 smart6 smart6 smart3 --jobs 8

# 连庄整场口径：--rounds 16 时 --n = 场数（每场 16 局，庄位跨局流转）
python -m hzbot.eval.bench --n 100 --rounds 16 --seats smart8 smart8 smart3 smart3 \
  --dealer-rule winner --jobs 8
```

口径要点：

- **座位与起庄按场次轮换**，消除座/庄偏；**CI 按"场"聚合**（同场各局因连庄相关）。
- 4 个不同策略同台时，`--seats` 的**前后顺序 = 桌上"谁是谁上家"的循环序**，
  单臂只覆盖一种环序；**要换环序再跑一臂并等权合并**（工具见 §10）。
- 分数零和，单臂 CI 较宽，**结论优先看指标方向**（胡率/爆头率/均番/庄位），不要只看总分。

---

## 10. 诊断与对拍工具

| 工具 | 用途 |
| --- | --- |
| `tools/replay_compare.py` | 把平台牌谱里某选手的**每一手决策**回放给指定策略对拍（弃牌/副露/判胡/杠），打印分歧与四家盘面 |
| `tools/xuanwu_diff_docs.py` | 把上述分歧按**副露 / 判胡·杠 / 摸牌后切牌**三类拆成 markdown 子文档（含切后进张与已现数） |
| `tools/audit_run.py` | 跑批日志体检（断响应 / 沉默桌 / 代打 / 记账漂移），输出 Markdown |
| `tools/probe_live.py`、`tools/probe_ratelimit.py` | 平台限频与链路探测 |
| `tools/fan_calc_probe.py` | 用平台 `fan-calc` 神谕对拍本地番型/判胡 |
| `tools/verify_smart7_port.py` | 移植臂 smart7 的逐位保真核对 |
| `tools/order_matrix.py`、`tools/pool_bench.py` | 多臂合并与环序均衡（4 方对比用） |

---

## 11. 文档索引

| 文档 | 内容 |
| --- | --- |
| [STRATEGY.md](STRATEGY.md) | **规则口径与策略设计的唯一真相源** |
| [SIMULATOR.md](SIMULATOR.md) | 离线模拟器与真服的**已知差异**清单 |
| [PROGRESS.md](PROGRESS.md) | 进度、决策记录、跑法速查 |
| [DISCARD_CHAIN.md](DISCARD_CHAIN.md) | smart8 弃牌主键链（ΔE）设计 |
| [XUANWU_ALIGN.md](XUANWU_ALIGN.md) + `xuanwu/` | 与高手牌谱的对齐研究（三类分歧明细） |

---

## 12. 运行纪律（踩过的坑）

1. **绝不 `kill -9` 正在跑的会话进程** —— 掐断会让该桌剩下几局由服务端代打摸切，直接掉分。
   要停就 `touch ../STOP`（比赛）或 `./stop_free.sh`（自由对战），**只停循环、等当前局打完**。
2. **同一令牌不要两套排程并存**（例如 crontab 与手起脚本同时挂），会在同点起两个 bot 抢令牌。
3. 机器**不要睡眠/断网**；脚本已用 `caffeinate` 兜住睡眠，但网络断了没救。
4. 平台限速**只约束 `state` 轮询**；`POST /action` 不在其内 —— 多桌并发时不要对动作提交节流，
   否则会错过 1 秒的碰/吃窗口。
5. 日志里看到 `429 RATE_LIMITED`、`409 INVALID_ACTION` 属常见噪声（并发/窗口竞态），
   但**「超时摸切/代打」计数**是真正的掉分信号，值得盯（`tools/audit_run.py`）。

---

## 13. 合规说明

- 只调用平台**公开 HTTP 接口**（`/portal/*`、`/api/games/*`），不注入、不篡改客户端；
- 平台事件流本身**只下发本方视角**，程序不尝试获取他人暗牌或私有信息；
- 所有决策均为本地计算（规则引擎 + 策略），**禁止联网咨询任何外部模型/服务**；
- 离线评测与对拍工具只读**赛后公开牌谱**，不影响任何对局。
