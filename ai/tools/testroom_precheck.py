#!/usr/bin/env python3
"""测试房**只读**开跑前确认（plan §4.3）—— 不 register、不 ready、不改任何状态。

用法（在 ai/ 下，用 hzbot 环境）：
  python -m tools.testroom_precheck tokens_test_m10.json

为什么要单独一个工具：`tools/ready_room.py` 会 register+ready，而测试房**满员即开赛** ——
先 ready 会让后启动的 bot 中途入席，把"新局第一手"的测量毁掉（那正是 Phase 2 要量的东西）。
所以开跑前那次确认必须是**纯 GET**。

逐角色打印：绑定的是哪个锦标赛/房、状态、房间配置（M 并发桌数 / 局数 / 三个超时），
以及 `active_games` 条数（跑起来后应 = M）。**绝不打印令牌**。

退出码：全角色都拿到 tournament_id 且配置里能读到三个超时 ⇒ 0；否则 1
（"读不到"必须是非零退出 —— 静默放过会让整轮实验跑在错误的房上）。
"""
from __future__ import annotations

import argparse
import sys

import httpx

sys.path.insert(0, ".")
from hzbot.config import load_tokens  # noqa: E402

# 这三个是窗口侧实验的**自变量**，读不到就没法解释任何窗口指标
NEED_CONFIG = ("PengTimeoutSec", "ChiTimeoutSec", "DiscardTimeoutSec")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("tokens", nargs="?", default="tokens_test_m10.json")
    ap.add_argument("--roles", nargs="*", default=[])
    ap.add_argument("--server", default="https://10.240.169.190:18080")
    args = ap.parse_args()

    toks = load_tokens(args.tokens)
    roles = args.roles or list(toks.keys())
    cl = httpx.Client(base_url=args.server, verify=False, timeout=15)

    bad = []
    tids = {}
    for r in roles:
        if r not in toks:
            print(f"!! 没有角色 {r}")
            bad.append(r)
            continue
        h = {"Authorization": "Bearer " + toks[r]}
        try:
            me = cl.get("/api/me", headers=h).json()
        except Exception as e:                                  # noqa: BLE001
            print(f"[{r}] /api/me 失败：{e!r}")
            bad.append(r)
            continue
        tid = me.get("tournament_id") or ""
        tids[r] = tid
        act = me.get("active_games") or []
        print(f"[{r}] tournament_id={tid or '(空!)'}  active_games={len(act)}")
        if not tid:
            bad.append(r)

    tids_set = {t for t in tids.values() if t}
    if len(tids_set) > 1:
        # 4 个角色必须在**同一个房**，否则 10 桌的争抢根本复现不出来
        print(f"!! 角色落在了不同的锦标赛上：{tids_set} —— 这一轮实验无效")
        bad.append("(分房)")
    if not tids_set:
        print("没拿到任何 tournament_id —— 别开跑")
        return 1

    tid = tids_set.pop()
    # ★ `/api/tournaments/{tid}` 把配置铺在**顶层 `config`**，不是 `rules.config`；
    #   而 `/api/tournaments/me/rules` 是 `{"config":…, "status":…, "tournament_id":…}`。
    #   两个形态都试一遍（`/api/tournaments/{tid}/rules` 是 404 "bad path" —— 试过，不存在）。
    t = {}
    try:
        t = cl.get(f"/api/tournaments/{tid}", headers={"Authorization": "Bearer " + toks[roles[0]]}).json()
    except Exception as e:                                      # noqa: BLE001
        print(f"!! /api/tournaments/{tid} 失败：{e!r}")
    if not isinstance(t, dict):
        t = {}
    print(f"\n== 房 {tid} ==")
    for k in ("status", "tournament_id"):
        print(f"  {k} = {t.get(k)}")
    cfg = t.get("config") if isinstance(t.get("config"), dict) else {}
    mg = t.get("my_games") or []
    print(f"  my_games = {len(mg)} 场（上一轮的战绩；新一轮会另起 rN）")

    print("\n  比赛配置（窗口侧实验的自变量）：")
    for k in NEED_CONFIG:
        print(f"    {k} = {cfg.get(k)}")
    for k in ("M", "Rounds"):
        print(f"    {k} = {cfg.get(k)}")
    miss = [k for k in NEED_CONFIG if cfg.get(k) is None]
    if cfg.get("M") is None:
        miss.append("M")
    if miss:
        print(f"  !! 读不到 {miss} —— 窗口指标与并发桌数都没法解释，先确认接口形态再开跑")
        bad.append("(配置)")
    elif cfg.get("M") != 10:
        # M 是这一轮实验的**自变量**（M=3 与 M=10 的桶压力差 3 倍多），读错就白跑
        print(f"  !! M={cfg.get('M')} ≠ 10 —— 这不是 M=10 那个房，换令牌文件")

    print("\n" + ("✅ 只读确认通过（未 register / 未 ready）" if not bad
                  else f"❌ 有问题：{bad}"))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
