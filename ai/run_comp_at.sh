#!/usr/bin/env bash
# 定时自动参赛：等到目标时刻再启动 run_comp.sh（只启动一次，不循环）。
#
#   ./run_comp_at.sh [HH:MM]        # 默认 19:00
#
# 为什么需要它：赛事 `OnlineConfirm=True` —— 开赛时刻只有「已确认 ∧ 在线」者才被分桌
#（指南 v13）。所以 bot 必须在 20:00 前连上并完成 register+ready。`TournamentBot.run()`
# 在 status=registering 时会反复 register/ready 并轮询，**提前启动是安全的**，不会空转退出。
#
# 行为：
#   - 目标时刻**已过**则按「明天」算（不会一启动就冲进去）
#   - 到点后用 `caffeinate -dims` **包着** run_comp.sh 跑，全程阻止机器睡眠
#   - 到点若已有 run_comp.sh 在跑 → 跳过，不重复起
#   - DRY_RUN=1 只打印计划、不真启动（自测用）
set -u
cd "$(dirname "$0")" || exit 1

AT="${1:-19:00}"
LOG="logs/comp_auto_$(date '+%m%d_%H%M').log"
mkdir -p logs

target_epoch=$(python3 - "$AT" <<'PY'
import sys, datetime
hh, mm = (int(x) for x in sys.argv[1].split(":"))
now = datetime.datetime.now()
t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
if t <= now:                      # 已过 → 算明天
    t += datetime.timedelta(days=1)
print(int(t.timestamp()))
PY
)
now_epoch=$(date +%s)
secs=$(( target_epoch - now_epoch ))

if [ ! -f comp_token.txt ]; then
  echo "✗ 找不到 ai/comp_token.txt —— 没有参赛令牌，拒绝排程" >&2; exit 1
fi

echo "现在        : $(date '+%F %T %a')"
echo "目标启动时刻: $(date -r "$target_epoch" '+%F %T %a')   （${secs}s 后，≈ $(( secs / 3600 ))h$(( secs % 3600 / 60 ))m）"
echo "参赛令牌    : comp_token.txt（$(wc -c < comp_token.txt | tr -d ' ') 字节）"
echo "日志        : $LOG"

if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "[DRY_RUN] 到此为止，不真启动。"
  exit 0
fi

nohup /usr/bin/caffeinate -dims bash -c "
  sleep $secs
  cd '$PWD' || exit 1
  if pgrep -f run_comp.sh >/dev/null 2>&1; then
    echo \"\$(date '+%F %T') 到点，但 run_comp.sh 已在跑 → 跳过（不重复起）\" >> '$LOG'
    exit 0
  fi
  echo \"\$(date '+%F %T') 到点 → 启动参赛：./run_comp.sh（COMP_POLICY=\${COMP_POLICY:-smart3}）\" >> '$LOG'
  exec ./run_comp.sh >> '$LOG' 2>&1
" >/dev/null 2>&1 &

echo "✅ 已排程。到点会自动启动；本会话不在也不影响（纯 shell，不依赖 Claude）。"
echo "   查看进度: tail -f $LOG"
echo "   取消排程: pkill -f 'run_comp_at.sh'  （或找到那个 sleep 进程）"
