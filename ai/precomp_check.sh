#!/usr/bin/env bash
# 赛前自检（go / no-go）：开赛前跑一次，逐项确认"能不能进场"。
#
#   ./precomp_check.sh [令牌文件]        默认 comp_token.txt
#   FINAL_MATCH=t_xxxxxxxx ./precomp_check.sh    顺带比对期望的赛事 id
#
# 退出码：0 = 可以进场（可能有提醒）；1 = 有阻塞项。
set -u
cd "$(dirname "$0")" || exit 1

TOKEN_FILE="${1:-${COMP_TOKEN:-comp_token.txt}}"
POLICY_NAME="${COMP_POLICY:-smart8}"
PY=/opt/miniconda3/envs/hzbot/bin/python
SERVER="${HZ_SERVER:-https://10.240.169.190:18080}"
FINAL_MATCH="${FINAL_MATCH:-}"

bad=0; warn=0
ok() { printf "  ✅ %s\n" "$1"; }
ng() { printf "  ❌ %s\n" "$1"; bad=$((bad + 1)); }
wa() { printf "  ⚠️  %s\n" "$1"; warn=$((warn + 1)); }

echo "== 杭麻赛前自检 $(date '+%F %T') ==  令牌文件=$TOKEN_FILE 策略=$POLICY_NAME"

# 1) 令牌文件
if [ ! -f "$TOKEN_FILE" ]; then
  ng "找不到令牌文件 $TOKEN_FILE —— 把平台领到的令牌写进去"
  echo "== ❌ 不能进场 =="; exit 1
fi
TOKEN=$(tr -d ' \n' < "$TOKEN_FILE")
if [ -n "$TOKEN" ]; then ok "令牌文件存在（长度 ${#TOKEN}）"; else ng "令牌文件为空"; fi

# 2) 平台可达 + 令牌绑定赛事
me=$(curl -sk -m 12 -H "Authorization: Bearer $TOKEN" "$SERVER/api/me" || true)
if [ -z "$me" ]; then
  ng "平台不可达（${SERVER}）—— 检查网络是否在内网/平台是否在跑"
else
  tid=$(printf '%s' "$me" | "$PY" -c "import json,sys;print(json.load(sys.stdin).get('tournament_id') or '')" 2>/dev/null || echo '?')
  ac=$(printf '%s' "$me" | "$PY" -c "import json,sys;print(json.load(sys.stdin).get('active_count') or 0)" 2>/dev/null || echo 0)
  case "$tid" in
    "")  ng "令牌**未绑定赛事**（tournament_id 为空）→ 现在起 bot 只会原地等待、进不了场；
        请先在平台领取/绑定**本次**赛事的令牌（赛事之间不通用）。" ;;
    "?") ng "平台返回无法解析：$me" ;;
    *)   ok "令牌已绑定赛事 $tid"
         if [ -n "$FINAL_MATCH" ] && [ "$tid" != "$FINAL_MATCH" ]; then
           ng "但它不是期望的 $FINAL_MATCH —— 可能是旧赛事的令牌"
         fi ;;
  esac
  if [ "$ac" -gt 0 ] 2>/dev/null; then
    wa "该账号当前有 $ac 桌在打（多半是自由对战跑批）—— **开赛前务必停掉**：
        同账号会抢同一份限频额度，且开局时可能已被占住"
  else
    ok "账号当前无进行中对局"
  fi
fi

# 3) 策略名在注册表里（run_comp.sh 启动时会做同样校验）
if "$PY" -c "
import sys
import hzbot.main as m
sys.exit(0 if '$POLICY_NAME' in list(m.POLICIES) + ['smart4', 'smart4p'] else 1)" 2>/dev/null; then
  ok "策略 $POLICY_NAME 已注册"
else
  ng "策略 $POLICY_NAME 不在注册表（run_comp.sh 会直接拒绝启动）"
fi

# 4) 别两套并存
running=$(pgrep -fl "hzbot.main (tournament|free)" 2>/dev/null; pgrep -fl run_free_forever 2>/dev/null)
if [ -n "$running" ]; then
  wa "已有 bot 在跑：$(printf '%s' "$running" | head -2 | tr '\n' '；')"
  wa "别两套并存（同令牌会在同点起两个 bot 抢令牌）"
else
  ok "无其他 bot 进程"
fi

# 5) ../STOP 残留（有它 run_comp.sh 一起就退）
if [ -f ../STOP ]; then
  ng "存在 ../STOP —— run_comp.sh 每轮开头都会退出。删掉它：rm ../STOP"
else
  ok "无 ../STOP 残留标记"
fi

# 6) 排程。⚠️ 2026-10-08 起正赛入口改为 `precomp_enter.sh`（它自己会软停自由对战、等令牌
#    就位再起 run_comp.sh），所以两种入口都算"已挂"，否则比赛当天会误报"没挂 cron"。
SCHED="$(crontab -l 2>/dev/null | grep -v '^[[:space:]]*#' \
         | grep -E 'run_comp\.sh|precomp_enter\.sh' | head -1 | tr -s ' ')"
if [ -n "$SCHED" ]; then
  ok "crontab 已挂：${SCHED}"
else
  wa "crontab 里没有 run_comp.sh / precomp_enter.sh（打算手起就别关终端；打算自动进场请挂 cron）"
fi

echo
if [ "$bad" -gt 0 ]; then
  echo "== ❌ 不能进场：$bad 项阻塞 / $warn 项提醒 =="
  exit 1
fi
echo "== ✅ 可以进场（$warn 项提醒）=="
