#!/usr/bin/env bash
# 测试房跑批（受控实验用）——4 个角色各一个进程，全部 smart8。
#
#   ./run_testroom.sh <日志目录> <令牌文件>          例：
#   ./run_testroom.sh logs/m10_r1_baseline tokens_test_m10.json
#
# 环境变量：
#   POLICY=smart8        策略
#   MAX_ROUNDS=1         房间轮次数（**一轮 = M 张桌并行打完 8 局**，不等于局数）
#   ROLES="青龙 白虎 朱雀 玄武"
#   其余 `HZ_*` 原样透传给 bot（用来切探针/双桶/限流等实验臂）
#
# ★ 为什么 `--rounds` 恒为 1：`TestRoomLoop.stop_after_rounds` 数的是**房间轮次**
#   （一轮 = 该轮 M 场并行打完、status 回 finished），桌内几局由**房间配置**决定
#   （本房 8 局）。给 >1 只会让一个进程连打多轮，日志混在一起、轮边界看不清 ——
#   要跑多轮就外层循环，每轮一条清晰的 `==== 第 N 轮 ====` 界线。
#
# ★ 停止只能 **置 STOP 哨兵**：`touch <日志目录>/STOP`，或 `./stop_testroom.sh`。
#   **绝不 kill 进程** —— 掐断 = 该桌剩下几局由服务端摸切代打，平台分数不可挽回地受损。
#   本脚本里所有等待都是 `wait $pid`，收到 TERM 也只置 STOP、不碰子进程。
set -u

D="${1:-}"; TOKEN_FILE="${2:-}"
[ -n "$D" ] && [ -n "$TOKEN_FILE" ] || {
  echo "用法: $0 <日志目录> <令牌文件>" >&2; exit 2; }

AI_DIR=/Users/mac/Code/HangMahjong/ai
PY=/opt/miniconda3/envs/hzbot/bin/python
POLICY="${POLICY:-smart8}"
MAX_ROUNDS="${MAX_ROUNDS:-1}"
ROLES="${ROLES:-青龙 白虎 朱雀 玄武}"

case "$D" in /*) ;; *) D="$AI_DIR/$D" ;; esac
mkdir -p "$D"
D="$(cd "$D" && pwd)"
LOG="$D/run.log"
STOP="$D/STOP"

cd "$AI_DIR" || { echo "找不到 $AI_DIR" >&2; exit 1; }

# 令牌解析成绝对路径（脚本会 cd，相对路径会失准）。**只验存在，绝不读内容**。
TOKEN_FILE="$(cd "$(dirname "$TOKEN_FILE")" && pwd)/$(basename "$TOKEN_FILE")"
[ -f "$TOKEN_FILE" ] || { echo "找不到令牌文件 $TOKEN_FILE" >&2; exit 1; }

if [ -f "$STOP" ]; then
  echo "日志目录里已有 STOP（${STOP}）—— 换个目录，或先删掉它再跑。" >&2
  exit 1
fi

# 只置 STOP，绝不动子进程（与 run_free_forever.sh 同一条纪律）
on_stop() {
  touch "$STOP"
  echo "---- $(date '+%F %T') 收到停止信号 → 已置 STOP：等本轮打完，不杀进程 ----" >> "$LOG"
}
trap on_stop TERM INT

SNAP="$(git -C "$AI_DIR/.." rev-parse --short HEAD 2>/dev/null || echo '?')"
if [ -n "$(git -C "$AI_DIR/.." status --porcelain 2>/dev/null)" ]; then
  SNAP="$SNAP-dirty(工作区)"
fi

{
  echo "================ 测试房跑批 $(date '+%F %T') ================"
  echo "code=${SNAP}  policy=${POLICY}  rounds=${MAX_ROUNDS}  roles=${ROLES}"
  # ⚠️ 变量后面若紧跟**全角字符**，必须写成 ${VAR} —— bash 在 UTF-8 locale 下把
  #    0x80+ 的字节当成标识符的一部分，`$TOKEN_FILE（` 会被解析成变量名
  #    `TOKEN_FILE（`，配 `set -u` 直接 "unbound variable" 崩在这行（踩过）。
  echo "令牌文件=${TOKEN_FILE}（内容不打印）"
  echo "臂参数: $(env | grep '^HZ_' | sort | tr '\n' ' ')"
} >> "$LOG"

# 逐角色跑一轮（4 个进程并行，各占 1 个令牌桶）
round=0
while :; do
  [ -f "$STOP" ] && { echo "==== 检测到 STOP：不再开新轮（已完成 $round 轮）==== " >> "$LOG"; break; }
  [ "$round" -ge "$MAX_ROUNDS" ] && break
  round=$(( round + 1 ))
  echo "==== 第 $round 轮开始 $(date '+%F %T') ====" >> "$LOG"

  pids=""; names=""
  for R in $ROLES; do
    f="$D/role_${R}_r${round}.log"
    # 每个角色一条日志文件（跑完再拼进 run.log）—— 交错写会让 `[diag]`/`[claim-probe]`
    # 的相邻行关系错乱，而体检脚本正是靠相邻行判"单桌沉默"的。
    nice -n 20 "$PY" -m hzbot.main selfplay \
      --tokens "$TOKEN_FILE" --roles "$R" --policy "$POLICY" --rounds 1 \
      > "$f" 2>&1 &
    pids="$pids $!"; names="$names $R"
  done

  # 等本轮 4 个角色**全部**自然退出（它们 `--rounds 1` 会自己退）。绝不主动 kill。
  rc=0
  for p in $pids; do wait "$p" || rc=1; done
  echo "==== 第 $round 轮结束 $(date '+%F %T') rc=$rc ====" >> "$LOG"
  [ "$rc" -ne 0 ] && echo "⚠ 有角色非零退出 —— 先看 role_*_r${round}.log 尾部，别急着进下一轮" >> "$LOG"
done

# 拼成 run.log（体检脚本只吃一个文件）：先记本轮区间，再按角色拼接
for R in $ROLES; do
  for i in $(seq 1 "$round"); do
    f="$D/role_${R}_r${i}.log"
    [ -f "$f" ] || continue
    { echo "---- $R 第 $i 轮 ----"; cat "$f"; } >> "$LOG"
  done
done
echo "================ 跑批结束 $(date '+%F %T')（$round 轮）================" >> "$LOG"
echo "日志：$LOG"
echo "体检：cd $AI_DIR && $PY tools/audit_run.py '$LOG' --out '$D/RESULT.md'"
