#!/usr/bin/env bash
# 交错 A/B：把两个臂**交替**跑单轮，抵消"平台投递延迟随时段漂移"这个**已被证实**的混淆。
#
# 为什么必须交错（2026-10-09 实测，25 轮长跑 `logs/free_prod_1009_soak2`）：
#   · 副露失败率与"开窗事件摄入 p90"相关 **r = 0.911**；
#   · 同一份代码在同一段长跑里，第 1~10 轮 0.0~5.7%，第 18~25 轮 7.5~23.4% —— **单调漂移**；
#   · 因此"先跑 A 再跑 B"比较的是**时段**，不是臂（我前两轮正是在这里栽的：
#     3 轮样本给了 3.9%/1.6%，25 轮的真值是 7.5%）。
#
# 用法：
#   ./ab_hang_rates.sh [日志根目录] [每臂轮数]
#   TOKEN_FILE=comp_token.txt.bak.1008_1010 ./ab_hang_rates.sh logs/ab_hang 3
#
# 臂定义：
#   A = `HZ_HANG_STRICT=1` —— 挂起长轮询**严格等令牌**（本轮改动前的默认行为）
#   B = 默认 —— 挂起长轮询**有界超发**（`HOT_WAIT` 封顶 0.15s，429 退一个令牌间隔重挂）
# 判据：out 目录里每个臂各 N 轮的 `[claim-probe]` 合并失败率（用 tools/audit_run.py）。
set -u
cd "$(dirname "$0")" || exit 1
ROOT="${1:-logs/ab_hang_$(date '+%m%d_%H%M')}"
N="${2:-3}"
TOKEN_FILE="${TOKEN_FILE:-comp_token.txt.bak.1008_1010}"
mkdir -p "$ROOT"

echo "==== 交错 A/B 开始 $(date '+%F %T')  每臂 $N 轮  日志根=$ROOT ====" | tee -a "$ROOT/driver.log"
for i in $(seq 1 "$N"); do
  for arm in A B; do
    D="$ROOT/${arm}_${i}"
    if [ "$arm" = "A" ]; then
      echo "---- $(date '+%T') 第 $i 对 · 臂 A（严格档）→ $D" | tee -a "$ROOT/driver.log"
      MAX_ROUNDS=1 TOKEN_FILE="$TOKEN_FILE" HZ_HANG_STRICT=1 \
        ./run_free_forever.sh "$D" >>"$ROOT/driver.log" 2>&1
    else
      echo "---- $(date '+%T') 第 $i 对 · 臂 B（有界超发）→ $D" | tee -a "$ROOT/driver.log"
      MAX_ROUNDS=1 TOKEN_FILE="$TOKEN_FILE" \
        ./run_free_forever.sh "$D" >>"$ROOT/driver.log" 2>&1
    fi
  done
done
echo "==== 交错 A/B 结束 $(date '+%F %T') ====" | tee -a "$ROOT/driver.log"
