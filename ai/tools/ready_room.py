#!/usr/bin/env python3
"""测试房就绪 + 开赛探针。

用法（在 ai/ 下，用 hzbot 环境）：
  python -m tools.ready_room tokens.json --roles 青龙 白虎 朱雀 玄武 --probe 青龙 --wait 120
读 tokens.json 里角色令牌：先幂等 register+ready（4 个都 ready 即开新一轮），
然后轮询锦标赛状态直到 running，打印 probe 角色的 active_games 数量（应=该令牌并行桌数 M）。
"""
from __future__ import annotations

import argparse
import sys
import time

import httpx

sys.path.insert(0, ".")
from hzbot.config import load_tokens  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tokens", nargs="?", default="tokens.json")
    ap.add_argument("--roles", nargs="*", default=[])
    ap.add_argument("--probe", default="", help="探针角色（看它被分到几桌）")
    ap.add_argument("--wait", type=int, default=180, help="最多等 running 的秒数")
    ap.add_argument("--server", default="https://10.240.169.190:18080")
    args = ap.parse_args()
    toks = load_tokens(args.tokens)
    roles = args.roles or list(toks.keys())
    cl = httpx.Client(base_url=args.server, verify=False, timeout=15)

    tid = None
    ids = {}
    for r in roles:
        if r not in toks:
            print(f"!! 没有角色 {r}")
            continue
        me = cl.get("/api/me", headers={"Authorization": "Bearer " + toks[r]}).json()
        ids[r] = me.get("tournament_id")
        tid = ids[r]
        if not tid:
            print(f"!! {r} 未绑定锦标赛"); continue
        h = {"Authorization": "Bearer " + toks[r]}
        for p in (f"/api/tournaments/{tid}/register", f"/api/tournaments/{tid}/ready"):
            rsp = cl.post(p, headers=h)
            print(f"[{r}] POST {p} -> {rsp.status_code}")
    if not tid:
        print("没拿到 tournament_id"); return
    print("tournament:", tid)

    deadline = time.time() + args.wait
    last = ""
    while time.time() < deadline:
        d = cl.get(f"/api/tournaments/{tid}").json()
        st = d.get("status")
        if st != last:
            print(f"[{time.strftime('%H:%M:%S')}] status={st} registered={d.get('registered_users')} ready={d.get('ready_users')}")
            last = st
        if st in ("running", "finished", "closed", "void"):
            break
        time.sleep(2)
    if args.probe and args.probe in toks:
        me = cl.get("/api/me", headers={"Authorization": "Bearer " + toks[args.probe]}).json()
        act = me.get("active_games") or []
        print(f"probe {args.probe}: active_games={len(act)}")
        for g in act[:12]:
            print("   ", g if isinstance(g, str) else g.get("game_id"))
    print("done")


if __name__ == "__main__":
    main()
