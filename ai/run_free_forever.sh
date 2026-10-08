#!/usr/bin/env bash
# 自由对战·连续轮（无人值守）——带看门狗。
#
#   ./run_free_forever.sh [日志目录]     日志目录默认 logs/free_forever_<日期>_<时分>
#   POLICY=<策略> 切换（默认 smart8，2026-10-04 起）
#
# 停止（**只停循环，不动正在跑的那一局**）——三种都行，效果一样：
#   1) ./stop_free.sh [日志目录]                 ← 推荐，最不容易出错
#   2) touch <日志目录>/STOP
#   3) kill <本脚本 pid>                          ← 脚本内 trap 会把它转成"置 STOP + 退循环"
#
#   ★ 正在跑的会话进程**忽略 SIGTERM**（PROTECT_SESSION=0 可关）⇒ 就算误敲
#     `pkill -f hzbot.main_free` 也打不到它，那一轮一定打到底。
#     只有 SIGKILL 能立刻掐断（`kill -9` / `pkill -9`）——**请别这么干**：
#     掐断 = 该桌剩下几局由服务端摸切代打，直接损害平台分数且不可挽回。
#
#   ★ 定轮数跑批用 `MAX_ROUNDS=50`：跑满 50 轮后**在轮边界**停（和 STOP 同一条路径），
#     同样不碰正在跑的那一轮。
#
# 三层保护：
#   1) 开局前探 /api/me —— 不通就指数退避（30→600s 封顶），**不烧轮次**；
#      令牌无效(401/403) 直接退出，不空转整夜。
#   2) 单轮 <MIN_ROUND_SEC 视为无效（未开赛 / 网络不可达）→ 不计轮 + 退避。
#      依据：2026-09-12 03:32 断网，17 轮各 ~5s 全烧光（日志只有 GET=1 POST=0）。
#   3) 看门狗：会话日志 STALL_SECS 秒无增长 → 判定卡死 → 杀掉本会话重开。
#      依据：2026-09-13 通宵轮，10 桌打完终局后客户端静默挂住——进程活着、%CPU 0、
#      日志一行不出（socket 停在代理的 CLOSED 连接上，整晚 NETWORK 错误 0 次）。
#      没有这层，脚本会一直 wait 到天亮。
set -u

D="${1:-logs/free_forever_$(date '+%m%d_%H%M')}"
AI_DIR=/Users/mac/Code/HangMahjong/ai
PY=/opt/miniconda3/envs/hzbot/bin/python
TOKEN_FILE="${TOKEN_FILE:-comp_token.txt}"      # 与锦标赛共用（平台一号一令牌）
POLICY="${POLICY:-smart8}"
SERVER="${HZ_SERVER:-https://10.240.169.190:18080}"

# ---- 冻结代码（默认开）----------------------------------------------------
# 为什么：脚本每轮会重开会话，而会话 `import` 的是**当时工作区**的代码 —— 跑批期间改工作区
# （调策略/修 bug/切分支）会从**下一轮**起悄悄改变行为，事后没法对账。
# 故默认把 HEAD 打成一个**只读快照**再跑；令牌仍读工作区那份（轮换令牌要生效）。
#   NO_FREEZE=1            → 旧行为：直接跑工作区（调试用）
#   CODE_DIR=<目录>        → 复用已有目录（默认 dist/prod-<包日期>）
#   默认优先用 dist/ 里**打好的包**（解压即跑）；没有包才现场从 HEAD 打一个
NO_FREEZE="${NO_FREEZE:-0}"
CODE_DIR="${CODE_DIR:-}"

# 相对日志路径按 **ai/** 解析（文档里的用法都是 `cd ai && ./run_free_forever.sh logs/x`）；
# 不这么写的话，从仓库根调用会把日志落在 `<仓库根>/logs/` 而不是 `ai/logs/`，
# `stop_free.sh` 的"自动挑最近 free_* 目录"就会找不到它。
case "$D" in /*) ;; *) D="$AI_DIR/$D" ;; esac
mkdir -p "$D"
D="$(cd "$D" && pwd)"                 # 转绝对路径：脚本会 cd 到 ai/
LOG="$D/run.log"
STOP="$D/STOP"

MAX_HOURS="${MAX_HOURS:-12}"          # 兜底上限，防止忘了停
MAX_ROUNDS="${MAX_ROUNDS:-0}"         # 轮数上限（0=不限）。到点**在轮边界**停，不碰会话进程
MAX_FAIL="${MAX_FAIL:-30}"            # 连续失败上限（网络长时间不通就放弃）
MIN_ROUND_SEC="${MIN_ROUND_SEC:-90}"  # 单轮最短有效时长
STALL_SECS="${STALL_SECS:-180}"       # 看门狗：日志多久无增长算卡死
POLL_SECS="${POLL_SECS:-30}"          # 看门狗巡检间隔
# 轮间节奏（按上一轮结算净分，用户 2026-09-16）：赢了**不额外等**、输了等满 1 分钟。
WIN_GAP_SECS="${WIN_GAP_SECS:-0}"     # 上一轮净分 > 0 时的轮间间隔（0 = 不额外等，直接进下一桌）
PENALTY_SECS="${PENALTY_SECS:-60}"    # 上一轮净分 ≤ 0 时的等待（取代上面那个间隔；=0 关闭该逻辑）

cd "$AI_DIR" || { echo "找不到 $AI_DIR" >&2; exit 1; }
ROOT="$(cd "$AI_DIR/.." && pwd)"

# 令牌解析成**绝对路径**：快照里没有令牌（gitignore 排除），且会话 cwd 会切到快照里
TOKEN_FILE="$(cd "$(dirname "$TOKEN_FILE")" && pwd)/$(basename "$TOKEN_FILE")"
[ -f "$TOKEN_FILE" ] || { echo "找不到令牌文件 $TOKEN_FILE" >&2; exit 1; }

if [ "$NO_FREEZE" = "1" ]; then
  CODE_DIR="$AI_DIR"
  SNAP_COMMIT="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo '?')-dirty(工作区)"
else
  if [ -z "$CODE_DIR" ]; then
    # ★ 优先解压 dist/ 里**已打包过的**代码（用户 2026-10-05 口径：跑批别用工作区最新代码，
    #   用打过包、可复现的那一份）。只有一个 dist 目录：包与解压出来的快照都放这儿。
    # 生产用**带 .git 的那份包**（用户 2026-10-05 指定）：快照里自带版本历史，
    # 于是能直接报出精确 commit，也能在快照里 diff/查历史。没有才退到不带 git 的包。
    PKG="$(ls -t "$ROOT"/dist/HangMahjong-AI-src-*-withgit.zip 2>/dev/null | head -1)"
    [ -n "$PKG" ] || PKG="$(ls -t "$ROOT"/dist/HangMahjong-AI-src-*.zip 2>/dev/null | head -1)"
    if [ -n "$PKG" ]; then
      _pkg="$(basename "$PKG")"
      CODE_DIR="$ROOT/dist/prod-$(echo "$_pkg" | sed 's/^HangMahjong-AI-src-//; s/\.zip$//')"
      # 同名的 prod 目录若已存在且来源就是这份包 → 直接复用（不重复解压，也保住你在里面放的东西）
      if [ ! -f "$CODE_DIR/.from_pkg" ] || [ "$(cat "$CODE_DIR/.from_pkg" 2>/dev/null)" != "$_pkg" ]; then
        chmod -R u+w "$CODE_DIR" 2>/dev/null      # 包内 .git 的对象是只读，先放开再删
        rm -rf "$CODE_DIR" && mkdir -p "$CODE_DIR"
        unzip -q "$PKG" -d "$CODE_DIR" || { echo "解压 $PKG 失败" >&2; exit 1; }
        echo "$_pkg" > "$CODE_DIR/.from_pkg"
      fi
      # ★ 取 commit 必须在**解压之后**（先前写在解压前，目录还不存在 → 恒退回包名）
      SNAP_COMMIT="$(git -C "$CODE_DIR" rev-parse --short HEAD 2>/dev/null || echo "pkg:${_pkg}")"
    else
      # 没有现成包 → 现场从 HEAD 打一个（同样不含工作区未提交改动）
      SNAP_COMMIT="$(git -C "$ROOT" rev-parse --short HEAD)"
      CODE_DIR="$ROOT/dist/frozen_${SNAP_COMMIT}_$(date '+%m%d_%H%M')"
      if ! "$ROOT/package.sh" --extract "$CODE_DIR" >/dev/null; then
        echo "⚠️  快照失败 → 退回工作区代码（${AI_DIR}）" >&2
        CODE_DIR="$AI_DIR"
        SNAP_COMMIT="${SNAP_COMMIT}-snapfail"
      fi
    fi
  else
    CODE_DIR="$(cd "$CODE_DIR" && pwd)"
    SNAP_COMMIT="$(cat "$CODE_DIR/COMMIT" 2>/dev/null || echo '?')"
  fi
  [ -d "$CODE_DIR/ai/hzbot" ] || { echo "快照目录不对（缺 ai/hzbot）: $CODE_DIR" >&2; exit 1; }
fi

if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "=== DRY_RUN 计划 ==="
  echo "  代码（冻结）: $CODE_DIR"
  echo "  快照 commit : $SNAP_COMMIT"
  echo "  令牌        : $TOKEN_FILE"
  echo "  策略        : $POLICY   日志: $LOG"
  echo "  （未启动任何会话）"
  exit 0
fi

# 兼容两种令牌文件：JSON 的 {role: token}，或**纯文本单令牌**（comp_token.txt 那种一行）
_token() {
  python3 -c "
import json, sys
raw = open('$TOKEN_FILE', encoding='utf-8').read().strip()
try:
    print(list(json.loads(raw).values())[0])
except Exception:
    print(raw)
"
}

# 返回 0=可开局；1=网络不通（退避重试）；2=令牌无效（该退出）
#
# ★ 除了 401/403，还要拦「**已绑定赛事**的令牌」。`/api/me` 对它是 **200**，只看状态码会放行，
#   但 `main_free.py` 会 SystemExit（"这是报名令牌…自由对战需全局 token"）⇒ 外层 forever
#   循环每轮重启一次、日志刷满，还和正赛共用一个 16/s 桶（见 [[feedback-no-leftover-runner]]）。
#   2026-10-08 晚：`comp_token.txt` 已换成 10-10 正赛令牌（绑定 `t_48e77f5778b7`），
#   这个坑从"理论"变成了"**默认路径**"—— 自由对战请显式给全局令牌：
#     TOKEN_FILE=comp_token.txt.bak.global_20261008 ./run_free_forever.sh <logdir>
probe() {
  local code body rc
  body=$(mktemp)
  code=$(curl -sk -m 10 -o "$body" -w '%{http_code}' \
          -H "Authorization: Bearer $(_token)" "$SERVER/api/me" 2>/dev/null)
  case "$code" in
    200)
      # 令牌绑了赛事 ⇒ 不是自由对战用的令牌（判据与 hzbot/main_free.py:48 一致）。
      #   python 退出 0 = **未绑定**（可用）；非 0 = 已绑定（不可用）。
      if /usr/bin/python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(1 if (d.get("tournament_id") or "") else 0)
' "$body" 2>/dev/null; then
        rc=0
      else
        echo "令牌已绑定赛事（$TOKEN_FILE 是正赛令牌）——自由对战需全局令牌" >&2
        rc=2
      fi
      ;;
    401|403) echo "令牌无效（HTTP ${code}）——请更新 $TOKEN_FILE" >&2; rc=2 ;;
    *) rc=1 ;;
  esac
  rm -f "$body"
  return "$rc"
}

# 跑一轮会话，带看门狗。日志超过 STALL_SECS 秒没增长就杀掉重开。
run_one_session() {
  # ★ 会话进程**忽略 SIGTERM**（PROTECT_SESSION=0 可关）：外层的 `kill`、
  #   甚至误用 `pkill -f hzbot.main_free`，都**打不到正在跑的这一轮** —— 它一定打到底。
  #   要真停只能 SIGKILL（`kill -9` / `pkill -9`）；看门狗本来就 TERM 后 5s 补 KILL，不受影响。
  #   理由：掐断会话 = 该桌剩下几局由**服务端摸切代打**，直接损害平台分数且不可挽回
  #   （2026-09-15 两次踩过）。
  if [ "${PROTECT_SESSION:-1}" = "1" ]; then
    ( trap '' TERM
      cd "$CODE_DIR/ai" && exec /usr/bin/caffeinate -dims "$PY" -m hzbot.main_free \
        --tokens "$TOKEN_FILE" --policy "$POLICY" ) >> "$LOG" 2>&1 &
  else
    ( cd "$CODE_DIR/ai" && exec /usr/bin/caffeinate -dims "$PY" -m hzbot.main_free \
        --tokens "$TOKEN_FILE" --policy "$POLICY" ) >> "$LOG" 2>&1 &
  fi
  local pid=$! last=0 stall=0 size
  while kill -0 "$pid" 2>/dev/null; do
    sleep "$POLL_SECS"
    kill -0 "$pid" 2>/dev/null || break
    size=$(wc -c < "$LOG" | tr -d ' ')
    if [ "$size" -le "$last" ]; then
      stall=$(( stall + POLL_SECS ))
      if [ "$stall" -ge "$STALL_SECS" ]; then
        echo "  ⚠ 看门狗：会话日志 ${stall}s 无增长 → 判定卡死，杀掉本会话重开" >> "$LOG"
        pkill -KILL -P "$pid" 2>/dev/null     # 子进程忽略 TERM → 直接 KILL
        kill -KILL "$pid" 2>/dev/null
        break
      fi
    else
      stall=0; last=$size
    fi
  done
  wait "$pid" 2>/dev/null
}

START_TS=$(date +%s)
round=0; fails=0; backoff=30

# ★ 收到 TERM/INT（别人 `kill` 本脚本）→ **只置 STOP、只退循环**，绝不动正在跑的会话进程。
#   这样"停外层的循环脚本"与"停正在跑的那一局"彻底解耦：前者随时可停，后者一定打到底。
on_stop() {
  touch "$STOP"
  echo "---- $(date '+%F %T') 收到停止信号 → 已置 STOP：只停循环，等当前轮打完（不动会话进程）----" >> "$LOG"
}
trap on_stop TERM INT

echo "================ 连续对战启动 $(date '+%F %T') · commit=${SNAP_COMMIT} · code=${CODE_DIR} · policy=$POLICY · 上限 ${MAX_HOURS}h ================" >> "$LOG"

while :; do
  [ -f "$STOP" ] && { echo "================ 检测到 STOP：不再开新轮（已完成 $round 轮）$(date '+%F %T') ================" >> "$LOG"; break; }
  if [ "$MAX_ROUNDS" -gt 0 ] && [ "$round" -ge "$MAX_ROUNDS" ]; then
    echo "================ 已达 ${MAX_ROUNDS} 轮上限，收工（已完成 $round 轮）$(date '+%F %T') ================" >> "$LOG"; break
  fi
  if [ $(( ($(date +%s) - START_TS) / 3600 )) -ge "$MAX_HOURS" ]; then
    echo "================ 已达 ${MAX_HOURS}h 上限，收工（已完成 $round 轮）$(date '+%F %T') ================" >> "$LOG"; break
  fi

  probe; rc=$?                      # 0=可开局 / 1=网络不通 / 2=令牌无效
  if [ "$rc" -ne 0 ]; then
    if [ "$rc" -eq 2 ]; then
      echo "================ 令牌无效，退出 $(date '+%F %T') ================" >> "$LOG"; break
    fi
    fails=$(( fails + 1 ))
    echo "---- $(date '+%F %T') 平台探测失败（连续第 $fails 次），退避 ${backoff}s ----" >> "$LOG"
    [ "$fails" -ge "$MAX_FAIL" ] && { echo "================ 连续 $MAX_FAIL 次探测失败，放弃 $(date '+%F %T') ================" >> "$LOG"; break; }
    sleep "$backoff"; backoff=$(( backoff * 2 )); [ "$backoff" -gt 600 ] && backoff=600
    continue
  fi
  fails=0; backoff=30

  round=$(( round + 1 ))
  t0=$(date +%s)
  echo "================ 第 $round 轮开始 $(date '+%F %T') ================" >> "$LOG"
  before=$(wc -l < "$LOG" 2>/dev/null | tr -d ' ' || echo 0)   # ★ 必须数**行号**（tail -n 用的是行号，
                                                               #   用 grep -c 数"终局条数"会切错位置）
  run_one_session
  code=$?
  dt=$(( $(date +%s) - t0 ))
  # 本轮 10 桌的结算净分之和（只看本轮开始之后新增的那几行）
  net=$(tail -n +$((before + 1)) "$LOG" 2>/dev/null \
        | awk '/终局 seat=/ { for (i=1; i<=NF; i++) if ($i ~ /^我净=/) { sub("我净=", "", $i); s += $i } }
               END { print s + 0 }')
  { echo "================ 第 $round 轮结束 $(date '+%F %T') exit=$code 耗时=${dt}s 本轮净分=${net}"; } >> "$LOG"

  if [ "$dt" -lt "$MIN_ROUND_SEC" ]; then
    round=$(( round - 1 ))
    fails=$(( fails + 1 ))
    echo "  ⚠ 本轮仅 ${dt}s（疑似网络不可达/未开赛）——不计入完成轮数，退避 ${backoff}s" >> "$LOG"
    [ "$fails" -ge "$MAX_FAIL" ] && { echo "  连续无效轮过多，放弃" >> "$LOG"; break; }
    sleep "$backoff"; backoff=$(( backoff * 2 )); [ "$backoff" -gt 600 ] && backoff=600
  else
    fails=0; backoff=30
    # 按上一轮结算决定下一轮的入席时机（用户 2026-09-16 口径）：
    #   本轮净分 > 0 → **不额外等**（WIN_GAP_SECS，默认 0）= 直接进下一桌
    #   本轮净分 ≤ 0 → 等 PENALTY_SECS（默认 60s）再匹配，错开刚赢我们的那批人
    # 注：两条是**取代**关系，不是叠加 —— 负分只等 60s，不再叠那 0s/20s。
    # ⚠️ 匹配是**排队凑满 4 人**、看起来不按实力分档 ⇒ 这条改的是"排到谁"，
    #    不是"对手强弱分布"。跑一段对照 `本轮净分=` 的日志能看出到底有没有用。
    #    `PENALTY_SECS=0` 关掉（退化成固定 WIN_GAP_SECS）。
    if [ "$net" -gt 0 ]; then
      echo "  本轮净分 +${net} > 0 → 不额外等（${WIN_GAP_SECS}s），直接进下一桌" >> "$LOG"
      sleep "$WIN_GAP_SECS"
    else
      echo "  本轮净分 ${net} ≤ 0 → 等 ${PENALTY_SECS}s 再匹配（错开对手）" >> "$LOG"
      sleep "$PENALTY_SECS"
    fi
  fi
done

echo "================ 连续对战结束：有效 $round 轮，历时 $(( ($(date +%s) - START_TS) / 60 )) 分钟 $(date '+%F %T') ================" >> "$LOG"
