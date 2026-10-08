#!/usr/bin/env bash
# R8 正式 A/B：两臂**逐字节同码**（冻结包 4777626），只差 HZ_INGEST_KNOWN_NEWS。
# 本脚本只**启动两轮跑批并等待**，绝不 kill 任何会话进程（停跑批只能置 STOP）。
set -u
cd /Users/mac/Code/HangMahjong/ai

BASE=logs/free_prod_1008_r8_instr_base
KNOWN=logs/free_prod_1008_r8_instr_known
SNAP=/Users/mac/Code/HangMahjong/dist/frozen_4777626_r8

wait_arm () {   # $1=logdir  等到 runner 自己退出
  local d="$1" i
  for i in $(seq 1 120); do
    pgrep -f "run_free_forever.sh $d" >/dev/null || break
    sleep 20
  done
}

healthy () {    # $1=logdir  收摊桌数 ≥8 才算这一臂有效
  local n
  n=$(grep -c "摄入端拉取" "$1/run.log" 2>/dev/null || echo 0)
  echo "[chain] $1 收摊桌数=$n" >&2
  [ "$n" -ge 8 ]
}

echo "[chain] 等 A'(开关关) 跑完 …" >&2
wait_arm "$BASE"
if ! healthy "$BASE"; then
  echo "[chain] ✗ A' 不健康，**不开 B'**，避免把坏的一臂当成对照" >&2
  exit 1
fi

echo "[chain] A' 完成 → 启动 B'(HZ_INGEST_KNOWN_NEWS=1) …" >&2
CODE_DIR="$SNAP" MAX_ROUNDS=1 HZ_INGEST_KNOWN_NEWS=1 \
  nohup ./run_free_forever.sh "$KNOWN" >/dev/null 2>&1 &
sleep 30

wait_arm "$KNOWN"
healthy "$KNOWN" || echo "[chain] ⚠ B' 桌数偏少，结果要打折看" >&2

echo "[chain] 两臂结束" >&2
/opt/miniconda3/envs/hzbot/bin/python tools/arm_probe_compare.py \
  "$BASE/run.log" "$KNOWN/run.log"
