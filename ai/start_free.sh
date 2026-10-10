#!/usr/bin/env bash
# 后台**安全**启动自由对战连续跑批。
#
# 为什么需要它（2026-10-10 实测踩坑）：
#   Codex / 普通终端里直接 `nohup ./run_free_forever.sh logs/x &` 起不来 —— macOS **没有
#   `setsid`**，而 `nohup` 只挡 SIGHUP；调用方的 shell 一退出，**整个进程组被连带回收**，
#   跑批在第 10 秒就死了。后果不是"少跑几轮"：那一轮的窗口**已经在平台开好了**，
#   客户端一死，**服务端就替我们摸切**（每张牌都摸切），分数白送，而且日志里**什么都不打**
#   （客户端不在，没人观察到"自己被代打"）—— 排查时看起来像"没有代打"。
#   实测：16:50:25 开局 → 16:50:50 进程消失 → 17:01:18 手动重起才恢复，中间 10 分半
#   整整一桌（10 张台）由服务端代打。
#
# 做法：用 python 的 `start_new_session=True`（= 真正的 setsid）把外层脚本放进**新会话**，
#   于是它被 launchd 收养（ps 里 PPID=1），调用方怎么退出都不影响它。
#
# 用法：
#   ./start_free.sh                                   # 日志目录 logs/free_forever_<日期>_<时分>
#   ./start_free.sh logs/free_prod_1010_precomp       # 指定日志目录
#   TOKEN_FILE=xxx POLICY=smart8 ./start_free.sh ...  # 令牌/策略照旧走环境变量
#
# 停止照旧用 `./stop_free.sh <日志目录>`（只置 STOP、等当前轮打完，绝不 kill）。
set -u
cd "$(dirname "$0")" || exit 1

D="${1:-logs/free_forever_$(date '+%m%d_%H%M')}"

exec /usr/bin/python3 - "$D" <<'PY'
import os, subprocess, sys

d = sys.argv[1]
cwd = os.getcwd()                      # 外层已经 cd 到 ai/
env = dict(os.environ)
p = subprocess.Popen(["./run_free_forever.sh", d], cwd=cwd, env=env,
                     stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
print(f"已启动 run_free_forever.sh pid={p.pid}（新会话，ps 里 PPID=1 才算真的脱离）")
PY
