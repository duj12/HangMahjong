#!/usr/bin/env bash
# 软停连续跑批：**只让循环不再开新轮，绝不碰正在跑的那一局。**
#
#   ./stop_free.sh [日志目录]
#
# 日志目录省略时，自动挑 `<本目录>/logs/` 下最近修改的那个 free_* 目录。
# 想确认退干净了：`pgrep -fl "run_free_forever|hzbot.main_free"` —— 会话进程自己消失
# 才算这一轮打完（一轮 = 10 桌 × 8 局，约 10~15 分钟）。
#
# ★ 本脚本**不做任何 kill**，这是刻意的：掐断会话 = 该桌剩下几局由服务端摸切代打，
#   直接损害平台分数且不可挽回（2026-09-15 踩过两次）。
set -u
cd "$(dirname "$0")" || exit 1

D="${1:-}"
if [ -z "$D" ]; then
  D=$(ls -dt logs/free_* 2>/dev/null | head -1)
  [ -z "$D" ] && { echo "logs/ 下没有 free_* 目录，请手动指定：./stop_free.sh logs/xxx" >&2; exit 1; }
  echo "（未指定目录，自动选中最近改动的：${D}）"
fi
[ -d "$D" ] || { echo "目录不存在：$D" >&2; exit 1; }

if ! pgrep -f run_free_forever.sh >/dev/null; then
  echo "⚠ 没有在跑的 run_free_forever.sh —— 可能已经停了，或进程名不同。"
  pgrep -fl "hzbot.main_free" || echo "  也没有 hzbot.main_free 在跑。"
fi

touch "$D/STOP" || { echo "写 STOP 失败：$D/STOP" >&2; exit 1; }
echo "✅ 已置 $D/STOP"
echo "   → 循环不再开新轮；**正在跑的这一轮不受影响**，会打到底（约 10~15 分钟）。"
echo "   → 确认退干净：pgrep -fl \"run_free_forever|hzbot.main_free\""
