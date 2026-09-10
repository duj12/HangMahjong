# 杭麻 AI（hzbot）

杭州麻将对战平台（`https://10.240.169.190:18080`，接入指南 v10）的参赛 AI。
纯 HTTP 长轮询对局；只自摸胡、白板=财神、爆头/吃碰杠/杠上花链计番。

**一句话**：令牌 → 报名/到位 → 多阶段锦标赛（海选→…→决赛/加赛）自动打到终态。

## 运行

环境（conda）：
```bash
conda create -n hzbot python=3.12 && conda install -n hzbot -c conda-forge httpx
```

```bash
cd ai
# ① 正式锦标赛参赛（单令牌，跑到底）：
printf '<正式赛令牌>' > comp_token.txt   # 一次
./run_comp.sh                            # 守护：崩溃自动重启；读 comp_token.txt
#   crontab 已设 18:45 自启：crontab -l 查看

# ② 测试房对练（tokens.json 里 4 个令牌，M 越小越好；finished 后自动开下一轮）：
python -m hzbot.main selfplay --roles 青龙 白虎 朱雀 玄武 \
    --policies 青龙=hz 白虎=baseline 朱雀=baseline 玄武=baseline --rounds 3

# ③ 自由对战（自动匹配 kind=auto；用**全局 token**，非报名令牌）：
#    POST /api/match 入席 → 满 4 人开 M=10 场并发 × 每场 Rounds=8 → 打完自动退出；再打重跑。
python -m hzbot.main_free --token <全局token>            # 策略默认 smart3
python -m hzbot.main_free --tokens tokens_free.json      # 多全局 token 各起一路（凑 4 人同场）
#   全局 token = POST /api/users 注册所得（/api/me 的 tournament_id 为空串）；
#   报名令牌(t_...) 会 400 TOKEN_NOT_SCOPED。令牌放 tokens_free.json（`tokens_*.json` 已 gitignore）。
```

**自由对战 = 默认 smart3**（`--policy` 不传即 smart3；`--policies role=smartX` 可覆盖）。
注意 **一个 auto 房占该用户 M=10 格**（同用户同时上限 16 场）→ 一个全局 token 基本只能同时在 1 个 auto 房。

令牌：`tokens.json`（`{角色: token}`）或 `../token.txt`（参赛令牌），**均不入 git**。
服务器改 `HZ_SERVER` 环境变量。

## 策略选项（`--policy`）

- `smart1`（原 `hz`，旧名仍作别名）：判胡即胡 + 保财神启发式出牌 + 他人出牌吃/碰/明杠 + 自家回合暗杠/补杠
- `baseline`：打手牌第一张、永不胡（基准）
- `random`：随机出牌（基准）

## 模块

```
hzbot/
  net/       http(节流/Bearer/自签/429退避) · state(Board) ·
             game_loop v3(事件即回+本地记手牌/副露/抓打圈+吃碰明杠) · lifecycle(多阶段)
  engine/    胡(白百搭)/爆头/七对/听牌集/番型  —— 与官方 fan-calc 对拍一致
  strategy/  hz 主策略 · discard 启发式 · baseline/random
tests/       单测（引擎判胡/出牌/本地记账/抓打圈/杠）
run_comp.sh  参赛守护（caffeinate 防休眠；../STOP 可停）
```

## 策略文档

完整打法定调见 [docs/STRATEGY.md](docs/STRATEGY.md)：判胡/出牌/吃碰杠(护七对·绝张)/暗补杠/抓打圈纪律与后续可加项。

## 关键机制与口径

- **配额**：服务端 per-user 请求 ≤16/s（state 轮询与 action 同桶、跨对局聚合；`/notify` SSE 不占额度、
  并发挂起 ≤32）。Client 全请求令牌桶默认 ≤15/s 留余量防 429；单进程可并行 M≤10+ 桌。
  game_loop 事件即回 + 长轮询常驻，窗口吃碰杠可实时响应。
- **自研动作判定**：快照无 allowed_actions；客户端本地判胡/可杠/吃碰窗口，
  409(竞态/墙尾禁杠/口径差) → 快照重同步并回退为出牌。
- **胡/爆头口径**：白板百搭、普通胡=4面子+将、七对仅门清；多 case + 90 手
  随机对拍与 `POST /portal/api/tools/fan-calc` 完全一致。
- **抓打圈**：打出财神后直到该家再次出牌，其余玩家只能打刚摸的牌/暗杠/自摸胡。

## 正式赛运维清单（2026-09-04，20:00 开赛 / 12:00 报名截止）

1. `crontab -l` 应有：`45 18 4 9 * ...run_comp.sh...`（18:45 自启）。
2. 确保本机 18:45–赛程结束 开机联网、别进休眠（脚本已 caffeinate）。
3. 开赛前查看 `ai/logs/comp_run.log`：应见 `status=running` 与“进入比赛”。
4. 异常会自动重启；`finished/closed/void/淘汰` 正常退出守护。
5. 手动停：`touch ../STOP`。

## TODO（后续迭代）

- 轮次完成瞬间拉取复盘事件，离线校验本地引擎 fan/detail + 指标聚合
- 出牌向听/进张加权、爆头/财飘/杠 EV 赌博、尾盘防守等进阶策略
