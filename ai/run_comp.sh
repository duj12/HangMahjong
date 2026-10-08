#!/usr/bin/env bash
# 正式锦标赛参赛守护进程：
#   - 用参赛令牌文件（默认本目录 comp_token.txt；COMP_TOKEN 环境变量可覆盖）
#     跑（主推 **smart8**，正式参数整场验证）完整多阶段锦标赛
#   - **策略用 COMP_POLICY 环境变量切**（默认 smart8）。换 smart6 参赛只要：
#         COMP_POLICY=smart6 nohup ./run_comp.sh >/dev/null 2>&1 &
#     （2026-10-04 用户口径：smart3「已经不太行了」→ 默认由 smart3 改为 smart8）
#     启动时会先校验策略名在注册表里 —— 名字写错立刻退出，不会陷入崩溃重启循环。
#   - 崩溃(exit!=0)自动重启；正常终态(exit=0: finished/closed/void/淘汰)退出
#   - 创建 ../STOP 文件可手动停止
# 用法：nohup ./run_comp.sh >/dev/null 2>&1 &
cd "$(dirname "$0")" || exit 1
mkdir -p logs
TOKEN_PATH="${COMP_TOKEN:-comp_token.txt}"
POLICY="${COMP_POLICY:-smart8}"
LOG="logs/comp_run.log"
PY=/opt/miniconda3/envs/hzbot/bin/python

if [ ! -f "$TOKEN_PATH" ]; then
  echo "$(date '+%F %T') 找不到令牌文件 ${TOKEN_PATH}（请把正式赛令牌放进 ai/comp_token.txt）" | tee -a "$LOG"
  exit 1
fi

# 令牌**内容**先过一道闸（2026-10-08）：空文件/占位说明会让 bot 401 后被守护每 8s 重起，
# 开赛时安静地空转一整轮 —— 一律**只报错退出**，不进入重启循环，让 cron 日志一眼看出病因。
_TOK="$(tr -d ' \t\n\r' < "$TOKEN_PATH" 2>/dev/null || true)"
if [ -z "$_TOK" ]; then
  echo "$(date '+%F %T') 令牌文件 $TOKEN_PATH 是空的 —— 把平台领到的正式令牌粘进去再启动（本次不重启）" | tee -a "$LOG"
  exit 1
fi
if printf '%s' "$_TOK" | LC_ALL=C grep -q '[^!-~]'; then
  echo "$(date '+%F %T') 令牌文件 $TOKEN_PATH 含非 ASCII 字符 —— 只粘令牌本身（本次不重启）" | tee -a "$LOG"
  exit 1
fi
unset _TOK

# 策略名先校验：写错就立刻退出——否则 bot 每次 SystemExit(非 0) 都会被下面的守护重启，
# 开赛时安静地空转一整轮。
if ! "$PY" -c "
import sys
import hzbot.main as m
sys.exit(0 if '$POLICY' in list(m.POLICIES) + ['smart4', 'smart4p'] else 1)
" 2>>"$LOG"; then
  echo "$(date '+%F %T') 未知策略 COMP_POLICY=${POLICY}（可用：见 hzbot/main.py POLICIES）" | tee -a "$LOG"
  exit 1
fi

echo "$(date '+%F %T') ==== 参赛守护启动 (policy=$POLICY) ====" | tee -a "$LOG"
while true; do
  if [ -f ../STOP ]; then echo "$(date '+%F %T') STOP 标记存在，退出" | tee -a "$LOG"; exit 0; fi
  TOKEN=$(tr -d ' \n' < "$TOKEN_PATH")
  echo "$(date '+%F %T') --- 启动 bot (policy=$POLICY) ---" >> "$LOG"
  # caffeinate：运行期间阻止系统空闲睡眠（-i 空闲 -s 系统），避免赛中断线
  /usr/bin/caffeinate -is "$PY" -m hzbot.main tournament --token "$TOKEN" --role 杭麻AI --policy "$POLICY" >> "$LOG" 2>&1
  code=$?
  echo "$(date '+%F %T') --- bot 退出 code=$code ---" >> "$LOG"
  if [ "$code" -eq 0 ]; then
    echo "$(date '+%F %T') 正常终态，守护结束" | tee -a "$LOG"
    exit 0
  fi
  echo "$(date '+%F %T') 异常退出($code)，8 秒后重启" | tee -a "$LOG"
  sleep 8
done
