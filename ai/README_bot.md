# 杭麻 AI（hzbot）

杭州麻将对战平台（`https://10.240.169.190:18080`，接入指南 v10）的参赛 AI。
- 协议：REST 长轮询 `/api/games/{id}/state?seq=N` + `POST /action`；只自摸胡、白板=财神、爆头/飘/杠链计番。
- 引擎：带财神的胡/爆头/七对判定、向听/进张、动作合法性（口径与对局/官方 fan-calc 对齐，用 `tools/parity.py` 对拍）。
- 策略：MVP = 最小向听 + 加权进张启发式（出牌目标 <300ms）。

## 运行

```bash
conda create -n hzbot python=3.12 && conda install -n hzbot -c conda-forge httpx
conda activate hzbot
cd ai

# 单令牌跑完整（多阶段）锦标赛，直到 finished/closed/void
python -m hzbot.main tournament --token <TOKEN> --role 青龙 --policy hz

# 测试房对练：tokens.json 里 4 个令牌各打 N 局（finished 后自动再 ready 开下一轮）
python -m hzbot.main selfplay --roles 青龙 白虎 朱雀 玄武 \
    --policies 青龙=hz 白虎=baseline 朱雀=baseline 玄武=random --rounds 5
```

令牌：`tokens.json`（`{角色: token}`）或 `--token`，**不进 git**。服务器改 `HZ_SERVER` 环境变量。
策略选项：`baseline`（打第一张/窗口过）、`random`、`hz`（规则引擎 MVP）。

## 目录

```
hzbot/
  net/       协议：http 客户端、快照 Board、单场长轮询、锦标赛生命周期
  engine/    规则引擎：hu(白百搭)/爆头/七对/向听/番型/合法动作
  strategy/  出牌/吃碰杠/胡 决策
tools/       parity 对拍、复盘统计、selfplay 编排
tests/       单元测试
```

## 口径与验证

- 胡/番型权威来源：官方 `POST /portal/api/tools/fan-calc`（免认证、10/s/IP，仅离线用）。
- `tools/parity.py`：拉测试房已完局事件流，把每个胡局结算态喂本地引擎 vs fan-calc，0 差异才算对。
- 指南版本自检：启动 GET `/portal/api/guide/version`，服务器 > 本 bot 已知 v10 且有 BREAKING 会告警。
