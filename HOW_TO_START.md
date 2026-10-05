# 如何启动 smart 进行对战

> 本文说明**三种启动方式**（正式锦标赛 / 自由对战 / 测试房对练）与**离线自评**，
> 以及赛前自检与排障。所有命令都在 **`ai/` 目录**下执行。

---

## 一、环境准备

| 项 | 要求 |
| --- | --- |
| Python | **3.12**（建议 conda 环境取名 `hzbot`） |
| 依赖 | **仅 `httpx`**（`ai/requirements.txt`）；参赛路径不需要 torch |
| 网络 | 能访问平台地址（默认 `https://10.240.169.190:18080`，内网） |

```bash
conda create -n hzbot python=3.12 -y
conda install -n hzbot -c conda-forge httpx -y

cd ai
python -m unittest discover -s tests     # 594 项，约 65 秒全绿即为可用
```

`run_comp.sh` / `run_free_forever.sh` 内部已写死 `/opt/miniconda3/envs/hzbot/bin/python`，
**不需要手动 activate**；换环境改脚本里的 `PY=` 一行即可。

---

## 二、令牌准备

平台**一个账号只发一个令牌**，锦标赛与自由对战**共用**同一个文件：

```bash
cd ai
printf '<平台领到的令牌>' > comp_token.txt      # 一行纯文本即可
```

自检（返回里 `tournament_id` 应是**本次赛事**的 id；为空表示尚未绑定，进不了场）：

```bash
curl -sk -H "Authorization: Bearer $(tr -d ' \n' < comp_token.txt)" \
  https://10.240.169.190:18080/api/me
```

---

## 三、启动方式

### ① 正式锦标赛（推荐用排程自动入场）

```bash
cd ai
nohup ./run_comp.sh >/dev/null 2>&1 &     # 默认策略 smart8
tail -f logs/comp_run.log                 # 观察：应看到 status=registering → running
touch ../STOP                             # 停止（只停循环，等当前局打完）
```

- 脚本做的事：校验策略名 → `caffeinate` 防睡眠 → `python -m hzbot.main tournament
  --token … --role 杭麻AI --policy smart8` → 崩溃自动重启，正常终态退出。
- **入场时机**：平台要求开赛时"已确认 ∧ 在线"。程序在 `registering` 阶段会自动
  **报名 + 到位**，每个阶段开始还会自动**资格确认**，所以**提前启动即完成确认**，
  建议**提前 30 分钟**。
- 自动排程（crontab，已按赛程挂好）：

  ```
  0 19 10 10 * /Users/mac/Code/HangMahjong/ai/run_comp.sh >> .../logs/comp_cron.log 2>&1
  30 14 12 10 * /Users/mac/Code/HangMahjong/ai/run_comp.sh >> .../logs/comp_cron.log 2>&1
  ```

### ② 自由对战（无人值守连续跑批）

> **跑的是打包好的代码，不是工作区**：脚本默认解压 `../dist/` 里最新那份
> `HangMahjong-AI-src-<日期>-<commit>-withgit.zip` 到 `dist/prod-<日期>-<commit>-withgit/` 再跑
> ⇒ 跑批期间改工作区**不会**影响正在跑的那一轮。打包用 `cd .. && ./package.sh`。
> 想看/改这一行为：`DRY_RUN=1 ./run_free_forever.sh`（只打印计划）、`NO_FREEZE=1`（跑工作区，调试）、
> `CODE_DIR=<目录>`（指定快照）。令牌始终读工作区 `comp_token.txt`（轮换生效）。

```bash
cd ai
POLICY=smart8 nohup ./run_free_forever.sh logs/free_mysession >/dev/null 2>&1 &
./stop_free.sh logs/free_mysession        # 软停：只停循环，绝不掐断正在打的那局
```

常用参数：`POLICY`（默认 `smart8`）、`TOKEN_FILE`（默认 `comp_token.txt`）、
`MAX_ROUNDS`（跑满 N 轮在轮边界停）、`MAX_HOURS`（兜底时长）、`STALL_SECS`（看门狗）。

### ③ 测试房对练（多令牌同场）

```bash
cd ai
python -m hzbot.main selfplay --tokens tokens_test.json --roles 青龙 白虎 朱雀 玄武 \
    --policies 青龙=smart8 白虎=smart6 朱雀=smart3 玄武=smart2 --rounds 1
```

`--rounds` 恒为 1（桌内局数由房间配置决定）。

> 该方式需要**自备** `tokens_test.json`（`{"角色名": "令牌", …}` 的 JSON，每个令牌一个测试房席位）；
> 单令牌试跑可直接 `--token <令牌>`。注意平台一号一令牌，多席位需要多个账号的令牌。

### ④ 离线自评（不联网、秒级复现）

```bash
cd ai
python -m hzbot.eval.bench --n 100 --rounds 16 \
    --seats smart8 smart8 smart3 smart3 --dealer-rule winner --jobs 8
```

---

## 四、赛前自检（go / no-go）

```bash
cd ai && ./precomp_check.sh
```

逐项检查：令牌文件 → 平台可达与**令牌是否已绑定赛事** → 账号有无进行中对局 →
策略名是否在注册表 → 有无别的 bot 在跑（别两套并存）→ `../STOP` 残留 → crontab 是否已挂。
**退出码 0 = 可以进场**，1 = 有阻塞项。

---

## 五、常用开关（环境变量，均可选）

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `COMP_POLICY` / `POLICY` | `smart8` | 参赛 / 自由对战的策略 |
| `HZ_NO_CHI=1` | 关 | 不吃 |
| `HZ_NO_CHASE=1` | 关 | 判胡点恒胡，不做财飘/追爆头 |
| `HZ_NO_BAOTOU=1` | 关 | 只保留财飘，关掉 k0/k1 追爆头 |
| `HZ_V8_BAND` | `0` | smart8 弃牌主键链的容差带宽（单位=张） |
| `HZ_SSE_INGEST=0` | 开 | 关掉 SSE 摄入、退回长轮询 |

---

## 六、排障与运行纪律

1. **绝不 `kill -9` 正在跑的会话进程** —— 掐断会让该桌剩下几局由服务端代打摸切，直接掉分；
   要停就 `touch ../STOP`（比赛）/ `./stop_free.sh`（自由对战），只停循环、等当前局打完。
2. **同一账号不要两套并存** —— 会在同点起两个 bot 抢令牌与限频额度。**比赛期间建议只跑比赛**。
3. 机器**不要睡眠/断网**（脚本已用 `caffeinate` 兜睡眠，网络断了没救）。
4. 限速只约束 `state` 轮询，`POST /action` 不在其内 —— 多桌并发时别对动作提交节流，
   否则会错过 1 秒的碰/吃窗口。
5. 日志里的 `429 RATE_LIMITED`、`409 INVALID_ACTION` 属常见噪声；
   **真正的掉分信号是「超时摸切 / 服务端代打」**，可用 `python tools/audit_run.py <run.log>` 体检。
6. 令牌报 `401 invalid token`：说明令牌已被新令牌顶替或撤销 —— 重新领取并覆盖 `comp_token.txt`。
