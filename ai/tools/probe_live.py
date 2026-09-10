"""在**活跃**对局上压测 /state 的真实限频（唯一可信口径）。

流程：POST /api/match 入席 → 等 my_games 出现 → 对某桌 /state 做稳速扫描 + 并发突发，
记录各速率/并发下的 429 数与响应时延。
注意：本脚本只压测、不挂 bot，故本席由服务端代打（仅用于测量）。

用法：python tools/probe_live.py <全局token>
"""
import sys, time, threading, json
import httpx

TOK = sys.argv[1]
BASE = "https://10.240.169.190:18080"
C = httpx.Client(verify=False, timeout=30.0, headers={"Authorization": f"Bearer {TOK}"})


def j(r):
    try:
        return r.json()
    except Exception:
        return {}


def match_and_wait():
    r = j(C.post(BASE + "/api/match"))
    rid = r.get("room_id")
    print("match room=", rid)
    for _ in range(90):
        me = j(C.get(BASE + "/api/me"))
        gs = [g.get("game_id") if isinstance(g, dict) else g
              for g in (me.get("active_games") or [])]
        if gs:
            print("活跃对局:", len(gs), "例", gs[0])
            return rid, gs[0]
        time.sleep(2)
    raise SystemExit("等待开局超时（房间未满 4 人）")


def sweep(gid, rate, secs=2.0):
    n = int(rate * secs); gap = 1.0 / rate
    ok = bad = 0; lat = []
    t0 = time.monotonic()
    for i in range(n):
        a = time.monotonic()
        try:
            st = C.get(f"{BASE}/api/games/{gid}/state?seq=0").status_code
        except Exception:
            st = -1
        lat.append((time.monotonic() - a) * 1000)
        ok += (st != 429); bad += (st == 429)
        d = t0 + (i + 1) * gap - time.monotonic()
        if d > 0:
            time.sleep(d)
    p50 = sorted(lat)[len(lat) // 2]
    print(f"  rate={rate:>4}/s  成功{ok:>3} 429={bad:>3}  中位延迟 {p50:.0f}ms")


def burst(gid, k):
    res = []; lock = threading.Lock()

    def w():
        try:
            st = C.get(f"{BASE}/api/games/{gid}/state?seq=0").status_code
        except Exception:
            st = -1
        with lock:
            res.append(st)
    th = [threading.Thread(target=w) for _ in range(k)]
    t0 = time.monotonic()
    [t.start() for t in th]; [t.join() for t in th]
    print(f"  并发 k={k:>3}  {time.monotonic()-t0:.2f}s  429={sum(1 for s in res if s==429)}/{k}")


if __name__ == "__main__":
    rid, gid = match_and_wait()
    print("== /state 稳速扫描 ==")
    for r in (4, 6, 8, 10, 12, 16, 20, 30):
        sweep(gid, r, 2.0); time.sleep(0.8)
    print("== /state 并发突发 ==")
    for k in (8, 16, 24, 32):
        burst(gid, k); time.sleep(0.8)
