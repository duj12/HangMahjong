#!/usr/bin/env bash
# 正式锦标赛参赛守护进程：
#   - 用参赛令牌文件（默认本目录 comp_token.txt；COMP_TOKEN 环境变量可覆盖）
#     以 smart3(v3)策略跑（主推，正式参数整场验证）完整多阶段锦标赛
#   - 崩溃(exit!=0)自动重启；正常终态(exit=0: finished/closed/void/淘汰)退出
#   - 创建 ../STOP 文件可手动停止
# 用法：nohup ./run_comp.sh >/dev/null 2>&1 &
cd "$(dirname "$0")" || exit 1
mkdir -p logs
TOKEN_PATH="${COMP_TOKEN:-comp_token.txt}"
LOG="logs/comp_run.log"
PY=/opt/miniconda3/envs/hzbot/bin/python

if [ ! -f "$TOKEN_PATH" ]; then
  echo "$(date '+%F %T') 找不到令牌文件 $TOKEN_PATH（请把正式赛令牌放进 ai/comp_token.txt）" | tee -a "$LOG"
  exit 1
fi

echo "$(date '+%F %T') ==== 参赛守护启动 (smart3) ====" | tee -a "$LOG"
while true; do
  if [ -f ../STOP ]; then echo "$(date '+%F %T') STOP 标记存在，退出" | tee -a "$LOG"; exit 0; fi
  TOKEN=$(tr -d ' \n' < "$TOKEN_PATH")
  echo "$(date '+%F %T') --- 启动 bot ---" >> "$LOG"
  # caffeinate：运行期间阻止系统空闲睡眠（-i 空闲 -s 系统），避免赛中断线
  /usr/bin/caffeinate -is "$PY" -m hzbot.main tournament --token "$TOKEN" --role 杭麻AI --policy smart3 >> "$LOG" 2>&1
  code=$?
  echo "$(date '+%F %T') --- bot 退出 code=$code ---" >> "$LOG"
  if [ "$code" -eq 0 ]; then
    echo "$(date '+%F %T') 正常终态，守护结束" | tee -a "$LOG"
    exit 0
  fi
  echo "$(date '+%F %T') 异常退出($code)，8 秒后重启" | tee -a "$LOG"
  sleep 8
done
