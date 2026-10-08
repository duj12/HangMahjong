"""`run_free_forever.sh` 的令牌门禁测试（`probe()`）。

背景：2026-10-08 晚把 10-10 正赛令牌（绑定 `t_48e77f5778b7`）粘进了 `comp_token.txt`。
`/api/me` 对**已绑定赛事的令牌**返回的是 **200**（不是 401/403），所以只看状态码的 `probe()`
会放行 ⇒ `main_free.py` 随即 SystemExit（"这是报名令牌…"）⇒ 外层 forever 循环每轮重启一次、
日志刷满，还和正赛共用同一个 16/s 桶（[[feedback-no-leftover-runner]]）。
⇒ `probe()` 现在必须把「令牌绑了赛事」也判成 rc=2（干净退出），而不是 rc=0（开局）。

判据与 `hzbot/main_free.py:48` 保持一致：`/api/me` 的 `tournament_id` 非空即不合格。
"""
from __future__ import annotations

import http.server
import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

AI = Path(__file__).resolve().parent.parent
SCRIPT = AI / "run_free_forever.sh"


class _Handler(http.server.BaseHTTPRequestHandler):
    tournament_id = ""
    status = 200

    def do_GET(self):  # noqa: N802
        if self.path != "/api/me":
            self.send_response(404)
            self.end_headers()
            return
        if self.status != 200:
            self.send_response(self.status)
            self.end_headers()
            return
        body = json.dumps({"tournament_id": self.tournament_id,
                           "active_count": 0, "active_games": [],
                           "user_id": "u_fake"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class _FakeServer:
    def __enter__(self):
        # ⚠️ 这两个是**类属性**，会被各测试改；unittest 按字母序跑，不在这里复位的话
        #    5xx 那条会把后面几条全污染成 500（实测踩过）。
        _Handler.tournament_id = ""
        _Handler.status = 200
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()
        return False


def _extract_probe() -> str:
    """把 `probe()` 的定义原样抠出来（从 `probe() {` 到行首的 `}`）。"""
    src = SCRIPT.read_text(encoding="utf-8").splitlines()
    start = next(i for i, l in enumerate(src) if l.startswith("probe() {"))
    end = next(i for i in range(start + 1, len(src)) if src[i] == "}")
    return "\n".join(src[start:end + 1])


def _run_probe(server: str) -> tuple[int, str]:
    """在只有 `probe()` 的干净 bash 里跑一次，返回 (rc, stderr)。"""
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "t.sh"
        script.write_text(
            f'{_extract_probe()}\n'
            f'SERVER="{server}"\n'
            '_token() { printf %s "faketoken"; }\n'
            'TOKEN_FILE="comp_token.txt"\n'
            'probe\n'
            'echo "RC=$?"\n', encoding="utf-8")
        r = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                           timeout=30)
    m = re.search(r"^RC=(\d+)$", r.stdout, re.M)
    return (int(m.group(1)) if m else -1), r.stderr


class FreeProbeTokenGateTest(unittest.TestCase):
    def test_unbound_token_is_ok(self):
        with _FakeServer() as s:
            _Handler.tournament_id = ""
            rc, err = _run_probe(s.base)
        self.assertEqual(rc, 0, err)

    def test_tournament_bound_token_exits_cleanly(self):
        """正赛令牌 ⇒ rc=2（脚本据此 break，不空转），并给出可操作的提示。"""
        with _FakeServer() as s:
            _Handler.tournament_id = "t_48e77f5778b7"
            rc, err = _run_probe(s.base)
        self.assertEqual(rc, 2, err)
        self.assertIn("令牌已绑定赛事", err)
        self.assertIn("自由对战需全局令牌", err)

    def test_401_keeps_old_behaviour(self):
        with _FakeServer() as s:
            _Handler.tournament_id = ""
            _Handler.status = 401
            rc, err = _run_probe(s.base)
        self.assertEqual(rc, 2, err)
        self.assertIn("令牌无效", err)

    def test_network_error_is_retryable_not_fatal(self):
        rc, err = _run_probe("http://127.0.0.1:1")
        self.assertEqual(rc, 1, err)

    def test_server_5xx_is_retryable(self):
        with _FakeServer() as s:
            _Handler.tournament_id = ""
            _Handler.status = 500
            rc, err = _run_probe(s.base)
        self.assertEqual(rc, 1, err)


class FreeRunnerWiringTest(unittest.TestCase):
    def test_probe_still_guards_the_loop(self):
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("probe; rc=$?", src)
        self.assertIn('if [ "$rc" -eq 2 ]', src)

    def test_syntax_is_valid_bash(self):
        r = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
