"""探测服务端 per-user 限频真实口径（只打 /api/me，只读无副作用）。

输出：各目标速率的 429 比例（判断是否 16/s 滑窗）、突发承受量、429 响应头/体。
用你的全局 token：
  python probe_ratelimit.py <token>
"""
import sys, time, threading, json
import httpx

TOK = sys.argv[1]
BASE = "https://10.240.169.190:18080"
H = {"Authorization": f"Bearer {TOK}"}
C = httpx.Client(verify=False, timeout=10.0, headers=H)


def hit(path="/api/me"):
    try:
        r = C.get(BASE + path)
        return r.status_code, dict(r.headers), r.text[:200]
    except Exception as e:  # noqa: BLE001
        return -1, {}, repr(e)[:120]


def sweep(rate, secs=3.0):
    n = int(rate * secs)
    gap = 1.0 / rate
    ok = bad = 0
    t0 = time.monotonic()
    last_hdr = None
    for i in range(n):
        st, hdr, body = hit()
        if st == 429:
            bad += 1; last_hdr = (hdr, body)
        else:
            ok += 1
        nxt = t0 + (i + 1) * gap
        d = nxt - time.monotonic()
        if d > 0:
            time.sleep(d)
    el = time.monotonic() - t0
    print(f"  rate={rate:>4}/s  实发{ok+bad} 用时{el:.2f}s  成功{ok} 429={bad}")
    if last_hdr:
        h, b = last_hdr
        ras = {k: v for k, v in h.items() if "rate" in k.lower() or "retry" in k.lower()}
        print(f"        429 头={ras} 体={b}")


def burst(k):
    res = []
    lock = threading.Lock()

    def w():
        st, hdr, body = hit()
        with lock:
            res.append((st, hdr))

    ths = [threading.Thread(target=w) for _ in range(k)]
    t0 = time.monotonic()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    bad = sum(1 for st, _ in res if st == 429)
    print(f"  并发突发 k={k:>3}  {time.monotonic()-t0:.2f}s  429={bad}/{k}")


if __name__ == "__main__":
    print("== 1) 稳速扫描（找持续 0-429 的最高速率）==")
    for rate in (8, 10, 12, 14, 16, 18, 20):
        sweep(rate, secs=3.0)
        time.sleep(1.0)
    print("== 2) 并发突发（找同时挂起/瞬时上限）==")
    for k in (5, 10, 16, 24, 32, 40):
        burst(k)
        time.sleep(1.5)
