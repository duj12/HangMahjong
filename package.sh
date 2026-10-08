#!/usr/bin/env bash
# 打包"完整可运行源码"（易网提交物 / 跑批冻结快照，两用）。
#
#   ./package.sh                                # 出带 git 的包（默认，用户 2026-10-05 口径：
#                                               #   易网提交与生产跑批**都用带 git 的那份**）
#   ./package.sh --no-git                       # 只要干净源码（不带 .git；一般用不到）
#   ./package.sh --extract <目录>                # 只解压快照到 <目录>（供 run_free_forever.sh 冻结运行）
#   ./package.sh --out <目录>                    # 指定 zip 输出目录（默认 dist/）
#
# 三条设计要点：
#   1. **只打 git 已跟踪文件** ⇒ 令牌(`comp_token.txt`)/`tokens_*.json`/`logs/`/`bugs/`
#      天然不进包（`git archive` 不碰未跟踪/被忽略项），不需要黑名单维护。
#   2. **包内文件名全 ASCII** ⇒ 中文名在不同系统解压会乱码（macOS 自带 unzip 实测
#      `�ɻ��ջ����޻����.html`，还会误报 "disk full?"）。中文内容照旧。
#   3. 打完**自查**：敏感/垃圾文件、关键入口、解压是否乱码 —— 任一不过就退出码非 0。
set -u
cd "$(dirname "$0")" || exit 1
ROOT="$(pwd)"

EXTRACT=""
OUT_DIR="dist"
WITH_GIT="${WITH_GIT:-1}"      # 默认**带 git**（提交与生产共用同一份）
while [ $# -gt 0 ]; do
  case "$1" in
    --with-git) WITH_GIT=1; shift ;;
    --no-git)   WITH_GIT=0; shift ;;
    --extract) EXTRACT="${2:-}"; shift 2 ;;
    --out)     OUT_DIR="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "未知参数: $1（见 --help）" >&2; exit 2 ;;
  esac
done

COMMIT="$(git rev-parse --short HEAD)"
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "⚠️  工作区有未提交改动 —— 包内是 **HEAD(${COMMIT})** 的内容，不含这些改动。" >&2
fi

# ---- 只解压（冻结跑批用）：把同一个快照摊到目标目录 ----
if [ -n "$EXTRACT" ]; then
  rm -rf "$EXTRACT" && mkdir -p "$EXTRACT"
  git archive HEAD | tar -x -C "$EXTRACT" || exit 1
  printf '%s\n' "$COMMIT" > "$EXTRACT/COMMIT"
  [ -d "$EXTRACT/ai/hzbot" ] || { echo "✗ 解压结果不像本仓（缺 ai/hzbot）" >&2; exit 1; }
  echo "✓ 快照已解压: $EXTRACT （commit ${COMMIT}）"
  exit 0
fi

# ---- 出 zip ----
mkdir -p "$OUT_DIR"
# 包名带 commit id（用户 2026-10-05）：一眼能看出是哪个提交打的
ZIP="$OUT_DIR/HangMahjong-AI-src-$(date +%Y%m%d)-${COMMIT}$([ "$WITH_GIT" = "1" ] && echo -withgit).zip"
rm -f "$ZIP"                                  # ⚠️ 必须删：`zip` 对已存在的包是**追加**不是重建
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
git archive HEAD | tar -x -C "$TMP" || exit 1
# 包内文件名全 ASCII（仓库里保持原名）
for pair in "项目介绍.txt:PROJECT_INTRO.txt" "启动对战说明.md:HOW_TO_START.md" \
            "启动对战说明.html:HOW_TO_START.html"; do
  s="${pair%%:*}"; d="${pair##*:}"
  [ -f "$TMP/$s" ] && mv "$TMP/$s" "$TMP/$d"
done
if [ "$WITH_GIT" = "1" ]; then
  # 带版本历史（有些主办方要看开发过程）。**安全性已核**：
  #   ① 历史上从未提交过 token/key 文件；② 所有 diff 里无 64 位十六进制串（令牌长相）；
  #   ③ .git/config 的 remote 是纯 URL、无内嵌凭据。.git 仅 ~19MB。
  cp -R "$ROOT/.git" "$TMP/.git" || exit 1
fi
( cd "$TMP" && zip -qr "$ROOT/$ZIP" . ) || exit 1

# ---- 自查（任一不过就失败）----
bad=0
chk() { printf "  %s %s\n" "$1" "$2"; [ "$1" = "❌" ] && bad=$((bad + 1)); return 0; }
echo "== 自查 $ZIP （commit ${COMMIT}）=="
# ⚠️ 2026-10-08 修假阳性：原来用一条 `grep -qiE '…|token|…'` 扫**任意位置**的 "token"，
#   于是 `ai/tests/test_free_token_guard.py`（**源码**，只是文件名里有 token）把自查打成 ❌，
#   打包被自己的守卫挡住。分成两条：
#     · 垃圾/目录类：照旧按路径扫；
#     · 令牌类：只看**非 .py** 的条目（数据文件才可能是令牌；源码文件名带 token 是正常的）。
_LIST="$(unzip -l "$ZIP" | awk 'NR>3{print $4}' | grep -v '^\.git/')"
if printf '%s\n' "$_LIST" | grep -qiE '__pycache__|\.pyc$|(^|/)logs/|(^|/)bugs/|\.DS_Store|^dist/'; then
  chk ❌ "包内混入敏感/垃圾文件"
elif printf '%s\n' "$_LIST" | grep -viE '\.py$' | grep -qiE '(^|/)comp_token|(^|/)tokens?[._-]|token\.txt$'; then
  chk ❌ "包内混入敏感/垃圾文件"
else
  chk ✅ "无敏感/垃圾文件（token*/logs/bugs/pycache）"
fi
miss=""
for f in README.md ai/requirements.txt ai/run_comp.sh ai/run_free_forever.sh \
         ai/precomp_check.sh ai/hzbot/main.py ai/hzbot/main_free.py; do
  unzip -l "$ZIP" | grep -q " ${f}$" || miss="$miss $f"
done
[ -z "$miss" ] && chk ✅ "关键入口齐全" || chk ❌ "缺入口:$miss"
if unzip -l "$ZIP" | grep -q "�"; then chk ❌ "包内有乱码文件名"; else chk ✅ "文件名无乱码"; fi
chk ✅ "条目/大小: $(unzip -l "$ZIP" | tail -1 | awk '{print $2" 文件"}') / $(du -h "$ZIP" | cut -f1)"
if [ "$WITH_GIT" = "1" ]; then
  unzip -l "$ZIP" | grep -q " \.git/" && chk ✅ "含 .git 版本历史" || chk ❌ "声明 --with-git 但包里没有 .git"
fi
echo "== $([ "$bad" -eq 0 ] && echo '✅ 包可用于提交' || echo '❌ 自查未过') =="
exit "$bad"
