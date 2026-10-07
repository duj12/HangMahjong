#!/usr/bin/env bash
# 停测试房跑批 —— **只置 STOP 哨兵**，绝不杀进程。
#
#   ./stop_testroom.sh [日志目录]      缺省=自动挑 ai/logs/ 下最新的 m10_* / testroom_* 目录
#
# 为什么不能 kill：掐断进程 = 该桌剩下几局由服务端摸切代打，平台分数不可挽回地受损。
# 置 STOP 后 `run_testroom.sh` 会在**本轮打完**再退出（它每个角色都是 `--rounds 1`，
# 本来也会自然退；STOP 只是让它别再开下一轮）。
set -u

AI_DIR=/Users/mac/Code/HangMahjong/ai
D="${1:-}"
if [ -z "$D" ]; then
  D="$(ls -dt "$AI_DIR"/logs/m10_* "$AI_DIR"/logs/testroom_* 2>/dev/null | head -1)"
  [ -n "$D" ] || { echo "猜不到日志目录，请显式给：$0 <日志目录>" >&2; exit 2; }
fi
case "$D" in /*) ;; *) D="$AI_DIR/$D" ;; esac
[ -d "$D" ] || { echo "没有这个目录：$D" >&2; exit 2; }

touch "$D/STOP"
echo "已置 STOP：$D/STOP"
echo "当前轮会**打完**（绝不杀进程）。看进度： tail -f $D/run.log"
