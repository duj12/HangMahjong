#!/usr/bin/env bash
# 正赛自动入场（crontab 用）。三步，全部**只读或软停**，绝不 kill 任何进程：
#
#   ① 软停自由对战：找出在跑的 `run_free_forever.sh`，只 `touch` 它日志目录里的 STOP，
#      然后等它本轮收工。为什么必须先停：两者共用 `comp_token.txt`，且服务端 16/s 墙是
#      **per-user 聚合**，并存会互相挤额度（2026-10-08 R6 实测两个进程同轮 = 整轮数字作废）。
#   ② 等令牌就位：轮询 `comp_token.txt`，直到里面的令牌**被服务端绑到赛事**（查 `/api/me`
#      的 `tournament_id`；只看格式不够 —— 全局令牌格式一模一样，见 `token_not_scoped`）。
#      拿到令牌**粘进去即可**，不用再碰排程、也不用重开定时器。
#   ③ 起 `run_comp.sh`（先查 `[r]un_comp.sh`，避免重复起）。
#
# 环境变量（都有默认，cron 不设也能跑）：
#   COMP_TOKEN    令牌文件，默认 comp_token.txt
#   COMP_POLICY   策略，默认 smart8（透传给 run_comp.sh）
#   FREE_WAIT_S   等自由对战退场的上限秒，默认 1800（超时**带告警继续**，宁可两张桌也不缺席）
#   WAIT_LIMIT_S  等令牌的上限秒，默认 21600（6h，超时**放弃入场**并写日志）
#   DRY_RUN=1     只打印计划，不置 STOP、不起 bot
#
# 为什么需要它（两条都是 2026-10-08 实测踩出来的）：
#   ① `run_comp_at.sh` 的 `pgrep -f run_comp.sh` **匹配到了自己的命令行** ⇒ 到点写
#      「已在跑 → 跳过」而实际没有任何 bot（现场见 `logs/comp_auto_1008_1019.log`）⇒
#      本脚本一律用 `[r]un_...` 括号写法，正则不匹配自身那份字面文本。
#   ② 到点才发现令牌还没换成正式赛令牌 ⇒ 入场窗口已过。本脚本把「粘令牌」与「入场」解耦：
#      先粘，脚本自己接上（等令牌最长 6h）。
set -u
cd "$(dirname "$0")" || exit 1

TOKEN_PATH="${COMP_TOKEN:-comp_token.txt}"
SERVER_BASE="${HZ_SERVER:-https://10.240.169.190:18080}"
POLICY_NAME="${COMP_POLICY:-smart8}"
FREE_WAIT_S="${FREE_WAIT_S:-1800}"
WAIT_LIMIT_S="${WAIT_LIMIT_S:-21600}"
DRY_RUN="${DRY_RUN:-0}"
LOG="logs/comp_enter_$(date '+%m%d_%H%M').log"
mkdir -p logs

say() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }

# ---- 互斥锁：crontab 挂了**两条错开的定时点**（防机器睡眠漏掉其中一条），
#      必须保证同时只有一个实例在等令牌；`mkdir` 是原子操作，可当锁用。
#      ★ 不要用 `exec` 起 run_comp.sh —— 那样 EXIT trap 不触发、锁会永久残留；
#      这里改成前台运行，比赛结束（或异常退出）时 trap 自动解锁。
LOCK="$PWD/logs/.precomp_enter.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  say "已有另一个 precomp_enter.sh 在跑（锁 $LOCK 存在）→ 本实例直接退出"
  exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT INT TERM

# 令牌是否可用：**无输出 = 可用**，有输出 = 还不能用的原因（内容一律不打印）
token_problem() {
  if [ ! -f "$TOKEN_PATH" ]; then echo "找不到 $TOKEN_PATH"; return; fi
  local t
  t="$(tr -d ' \t\n\r' < "$TOKEN_PATH" 2>/dev/null || true)"
  if [ -z "$t" ]; then echo "文件是空的（把平台领到的正式令牌粘进去）"; return; fi
  if printf '%s' "$t" | LC_ALL=C /usr/bin/grep -q '[^!-~]'; then
    echo "含非 ASCII 字符（像是把中文说明也一起粘进来了）"; return
  fi
  if [ "${#t}" -lt 20 ]; then echo "长度只有 ${#t}，不像令牌"; return; fi
  return 0
}

# 令牌是否**已被服务端绑到赛事**：无输出 = 已绑定（可以进场），有输出 = 还不能用的原因。
#
# ★ 为什么必须单查一次（2026-10-08 自查发现的缺口）：`token_problem` **只看格式**，
#   而「全局令牌」与「赛令牌」**格式完全一样**（都是 64 字节纯 ASCII）⇒ 若到点时文件里
#   还是全局令牌，脚本会照样起 `run_comp.sh`，bot 拿着错令牌每 30s 打一次
#   「令牌未绑定锦标赛」**永久空转**（`lifecycle.run` 是故意不退出、原地等的）。
#   更要命的是：此后往文件里粘正式令牌**接不上** —— `run_comp.sh` 把令牌作为 `--token`
#   传进内层进程，**只有内层进程退出才会重读文件**（run_comp.sh:51-54），而它在空转时
#   压根不退出 ⇒ **可能整场缺席**。
#   ⇒ 「等令牌」必须以**服务端亲口说绑上了**为准，不能只看格式。
token_not_scoped() {
  local t
  t="$(tr -d ' \t\n\r' < "$TOKEN_PATH" 2>/dev/null || true)"
  if [ -z "$t" ]; then echo "令牌文件为空"; return; fi
  TOKEN="$t" SERVER_BASE="$SERVER_BASE" /usr/bin/python3 - <<'PY'
import json, os, ssl, sys, urllib.request
req = urllib.request.Request(
    os.environ["SERVER_BASE"].rstrip("/") + "/api/me",
    headers={"Authorization": "Bearer " + os.environ["TOKEN"]})
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
try:
    with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
        d = json.load(r)
except Exception as e:                      # noqa: BLE001
    print(f"查 /api/me 失败（{type(e).__name__}）")
    sys.exit(1)
if d.get("tournament_id"):
    sys.exit(0)                             # 已绑定 ⇒ 不输出任何东西
print("令牌未绑定赛事（/api/me 的 tournament_id 为空 ⇒ 这还是自由对战用的全局令牌）")
sys.exit(1)
PY
}

# 在跑的 run_free_forever.sh 的日志目录（绝对路径，一行一个）。用 python 解析 `ps`，
# 因为脚本正文里含 "run_free_forever.sh" 这串字，`pgrep -f` 会命中自己。
#
# ★ 2026-10-08 修：光"命令行里有这串字"**远远不够** —— 任何**别的**进程只要命令行里带上
#   `run_free_forever.sh <某个词>`（grep 它、tail 日志、编辑器、我自己的 shell），就会被当成
#   "在跑的跑批"，然后被 `touch <乱路径>/STOP`；更糟的是等待循环 `while [ -n "$(list_free_dirs)" ]`
#   会一直看见这个幽灵，白等满 FREE_WAIT_S 才带告警进场。这就是本脚本开头说的
#   `run_comp_at.sh` 那个"匹配到自己"的老毛病，只是换了一处。
#   两道判据（都要）：
#     ① 那个 token 必须是一次**真实调用**而不是"被提到"：它在命令行首位，或前一个 token
#        是 shell / env 类（`bash`/`sh`/`zsh`/`env`/`nohup`/`caffeinate`/`sudo`/`setsid`）
#        或形如 `K=V` 的环境赋值（`nohup env CODE_DIR=… ./run_free_forever.sh …` 这种写法）；
#        并且 realpath 能落到我们自己身上。
#        ⇒ `grep STOP run_free_forever.sh X`、`echo run_free_forever.sh X`、`tail -f …` 全被挡掉。
#     ② 后面的日志目录必须**真实存在**（`run_free_forever.sh` 开机第一件事就是 `mkdir -p`）。
#   测试钩子：`PRECOMP_PS_FILE=<文件>` 时改从该文件读 ps 输出（供单测注入）。正常路径不设它。
list_free_dirs() {
  /usr/bin/python3 - "$PWD" "${PRECOMP_PS_FILE:-}" <<'PY'
import os, subprocess, sys
ai = sys.argv[1]
me = os.path.realpath(os.path.join(ai, "run_free_forever.sh"))
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "env", "nohup", "sudo",
          "caffeinate", "setsid", "time"}
inject = sys.argv[2] if len(sys.argv) > 2 else ""
if inject:
    try:
        out = open(inject, encoding="utf-8", errors="replace").read()
    except Exception:
        out = ""
else:
    try:
        out = subprocess.run(["/bin/ps", "-ax", "-o", "command="],
                             text=True, capture_output=True).stdout
    except Exception:
        out = ""
seen = set()
for line in out.splitlines():
    toks = line.split()
    idx = next((i for i, t in enumerate(toks)
                if os.path.basename(t) == "run_free_forever.sh"), None)
    if idx is None or idx + 1 >= len(toks):
        continue
    # ① 必须像"调用"而不是"提到"
    if idx > 0:
        prev = toks[idx - 1]
        if os.path.basename(prev) not in SHELLS and "=" not in prev:
            continue
    cand = toks[idx]
    if not (os.path.realpath(cand) == me
            or os.path.realpath(os.path.join(ai, cand)) == me):
        continue
    d = toks[idx + 1]
    d = d if os.path.isabs(d) else os.path.join(ai, d)
    d = os.path.normpath(d)
    # ② 必须是真实存在的目录
    if not os.path.isdir(d):
        continue
    if d not in seen:
        seen.add(d)
        print(d)
PY
}

say "================ 正赛自动入场 $(date '+%F %T') ================"
# ⚠️ 变量后面紧跟**全角字符**时必须写 `${VAR}`：bash 在 UTF-8 locale 下会把全角括号的
#    字节当成标识符的一部分，`$TOKEN_PATH（` 会被解析成变量名 `TOKEN_PATH（`。
say "令牌文件=${TOKEN_PATH}（内容不打印）  策略=$POLICY_NAME  DRY_RUN=$DRY_RUN"

# 代码快照（赛后对账用）。⚠️ `run_comp.sh` 跑的是**工作区**代码、不打包 ⇒ 参赛期间
# 工作区若有别的东西在改，比赛跑的就是"改到一半的代码"。这里把 commit 与是否脏写进日志，
# 出问题时一眼能看出当时跑的是哪份代码。`</dev/null` 防止 cron 里 git 卡在交互提示上。
_GIT=/usr/bin/git
if [ -x "$_GIT" ]; then
  _sha="$(GIT_OPTIONAL_LOCKS=0 GIT_TERMINAL_PROMPT=0 "$_GIT" -C "$PWD/.." \
          rev-parse --short HEAD 2>/dev/null </dev/null || true)"
  _dirt="$(GIT_OPTIONAL_LOCKS=0 GIT_TERMINAL_PROMPT=0 "$_GIT" -C "$PWD/.." \
          status --porcelain 2>/dev/null </dev/null || true)"
  say "代码快照：commit=${_sha:-?}  工作区$([ -n "$_dirt" ] && echo '**脏**（有未提交改动）' || echo '干净')"
  [ -n "$_dirt" ] && say "   ⚠️ 工作区不干净 —— 跑的是「改到一半」的代码，赛前请先 commit 或切到已知快照"
fi

# ---- ① 软停自由对战 ----
dirs="$(list_free_dirs)"
if [ -z "$dirs" ]; then
  say "① 自由对战：无在跑的 run_free_forever.sh → 无需软停"
else
  for d in $dirs; do
    if [ "$DRY_RUN" = "1" ]; then
      say "① [DRY_RUN] 自由对战在跑：$d → 本应置 STOP 哨兵（只停循环、等本轮打完，绝不 kill）"
    else
      say "① 自由对战在跑：$d → 置 STOP 哨兵（只停循环、等本轮打完，绝不 kill）"
      touch "$d/STOP"
    fi
  done
  # DRY_RUN 不进等待循环（否则会空等 FREE_WAIT_S）。
  if [ "$DRY_RUN" = "1" ]; then
    say "   [DRY_RUN] 不等待自由对战收工"
  else
    waited=0
    while [ -n "$(list_free_dirs)" ] && [ "$waited" -lt "$FREE_WAIT_S" ]; do
      sleep 10
      waited=$(( waited + 10 ))
      [ $(( waited % 120 )) -eq 0 ] && say "   仍在等自由对战收工：已等 ${waited}s"
    done
  fi
  if [ "$DRY_RUN" != "1" ] && [ -n "$(list_free_dirs)" ]; then
    say "   ⚠️ 等满 ${FREE_WAIT_S}s 自由对战仍未退场 → 带告警继续入场" \
        "（两个 bot 会共享同一令牌的 16/s 桶）"
  elif [ "$DRY_RUN" != "1" ]; then
    say "   ✅ 自由对战已收工（等了 ${waited}s）"
  fi
fi

# ---- ② 等令牌 ----
say "② 等令牌就位：把正式令牌粘进 $TOKEN_PATH 即可（本脚本自己会接上）"
waited=0
while :; do
  # 两道：先看格式（本地、快），再看**服务端是否已把令牌绑到赛事**（见 token_not_scoped 的说明）。
  reason="$(token_problem)"
  [ -z "$reason" ] && reason="$(token_not_scoped)"
  [ -z "$reason" ] && break
  say "   还没好：${reason}（已等 ${waited}s）"
  if [ "$waited" -ge "$WAIT_LIMIT_S" ]; then
    say "❌ 等令牌超时（${WAIT_LIMIT_S}s）→ 放弃入场，请手动检查令牌"
    exit 1
  fi
  if [ "$DRY_RUN" = "1" ]; then say "[DRY_RUN] 到此为止，不等待、不启动"; exit 0; fi
  sleep 30
  waited=$(( waited + 30 ))
done
say "   ✅ 令牌就位：已绑定赛事（长度 $(tr -d ' \t\n\r' < "$TOKEN_PATH" | wc -c | tr -d ' ') 字节）"

# ---- ③ 起比赛 ----
if [ "$DRY_RUN" = "1" ]; then say "[DRY_RUN] 到这里才会启动 ./run_comp.sh"; exit 0; fi
if /usr/bin/pgrep -f '[r]un_comp.sh' >/dev/null 2>&1; then
  say "③ 已有 run_comp.sh 在跑 → 不重复起"
  exit 0
fi
say "③ 启动参赛：./run_comp.sh（COMP_POLICY=${POLICY_NAME}）"
./run_comp.sh
