"""`precomp_enter.sh` 的「等令牌」判据测试。

背景（2026-10-08 自查发现的缺口）：脚本原来只用 `token_problem` 判令牌，而它**只看格式**
（纯 ASCII、长度 ≥20）—— 「全局令牌」与「赛令牌」格式**完全一样**，所以到点时文件里若还是
自由对战用的全局令牌，脚本会照样起 `run_comp.sh`，bot 拿着错令牌每 30s 打一次
「令牌未绑定锦标赛」**永久空转**（`lifecycle.run` 故意不退出），且此后粘正式令牌**接不上**
（`run_comp.sh` 只在**内层进程退出时**才重读文件）⇒ 可能整场缺席。

⇒ 现在必须在**服务端亲口说绑上了**（`/api/me` 的 `tournament_id` 非空）之后才起比赛。
本测试用一个只会返回 `{"tournament_id": ...}` 的本地假服务端，把两条分支都跑到。
"""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

AI = Path(__file__).resolve().parent.parent
SCRIPT = AI / "precomp_enter.sh"
# 任意 64 字节纯 ASCII —— 只需满足 `token_problem` 的格式判据
FAKE_TOKEN = "f" * 64


class _Handler(http.server.BaseHTTPRequestHandler):
    """只认 `/api/me`；返回体由 `tournament_id` 类属性决定。"""

    tournament_id = ""

    def do_GET(self):  # noqa: N802
        if self.path != "/api/me":
            self.send_response(404)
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

    def log_message(self, *a):  # 静音
        pass


class _FakeServer:
    def __enter__(self):
        _Handler.tournament_id = ""   # 类属性会被各测试改，这里复位，免得上一条污染下一条
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()
        return False


def _run(server_base: str, token: str = FAKE_TOKEN) -> subprocess.CompletedProcess:
    """DRY_RUN 跑一次：它会做 ① 软停检查与 ② 令牌判据，然后**在起比赛前**停下。"""
    with tempfile.TemporaryDirectory() as td:
        tf = Path(td) / "tok"
        tf.write_text(token, encoding="utf-8")
        env = dict(os.environ)
        env.update({"COMP_TOKEN": str(tf), "HZ_SERVER": server_base,
                    "DRY_RUN": "1", "LOGNAME": "test"})
        # 日志会写进 ai/logs/（gitignore），跑完删掉，别污染目录
        before = set((AI / "logs").glob("comp_enter_*.log")) if (AI / "logs").is_dir() else set()
        try:
            return subprocess.run(["bash", str(SCRIPT)], cwd=str(AI), env=env,
                                  capture_output=True, text=True, timeout=60)
        finally:
            if (AI / "logs").is_dir():
                for f in set((AI / "logs").glob("comp_enter_*.log")) - before:
                    f.unlink(missing_ok=True)


class TokenScopingGateTest(unittest.TestCase):
    def test_unbound_token_is_rejected_before_starting_the_match(self):
        """全局令牌（tournament_id 为空）⇒ 必须判「还没好」，绝不往下起 run_comp.sh。"""
        with _FakeServer() as s:
            _Handler.tournament_id = ""
            r = _run(s.base)
        self.assertIn("还没好", r.stdout, r.stdout)
        self.assertIn("令牌未绑定赛事", r.stdout, r.stdout)
        self.assertNotIn("③ 启动参赛", r.stdout, r.stdout)

    def test_bound_token_passes(self):
        """已被服务端绑到赛事 ⇒ 判「就位」，这时才允许起比赛。"""
        with _FakeServer() as s:
            _Handler.tournament_id = "t_fake0001"
            r = _run(s.base)
        self.assertIn("✅ 令牌就位：已绑定赛事", r.stdout, r.stdout)
        self.assertNotIn("令牌未绑定赛事", r.stdout, r.stdout)
        self.assertNotIn("③ 启动参赛", r.stdout, r.stdout)  # DRY_RUN 仍在起点前停

    def test_server_unreachable_is_not_treated_as_ready(self):
        """服务端打不通 ⇒ 也算「还没好」（fail-closed），不能当成绑定成功。"""
        r = _run("http://127.0.0.1:1")  # 必拒连
        self.assertIn("还没好", r.stdout, r.stdout)
        self.assertIn("查 /api/me 失败", r.stdout, r.stdout)

    def test_empty_token_file_reported(self):
        with _FakeServer() as s:
            r = _run(s.base, token="")
        self.assertIn("还没好", r.stdout, r.stdout)
        self.assertNotIn("✅ 令牌就位", r.stdout, r.stdout)


class ScriptWiringTest(unittest.TestCase):
    """判据必须**真的**接在等待循环上，而不是只定义了一个没人调的函数。"""

    def setUp(self):
        self.src = SCRIPT.read_text(encoding="utf-8")

    def test_wait_loop_consults_both_checks(self):
        i = self.src.index("# ---- ② 等令牌 ----")
        loop = self.src[i:i + 900]
        self.assertIn("token_problem", loop)
        self.assertIn("token_not_scoped", loop)

    def test_scoping_check_reads_tournament_id_from_api_me(self):
        i = self.src.index("token_not_scoped()")
        body = self.src[i:i + 1600]
        self.assertIn("/api/me", body)
        self.assertIn("tournament_id", body)
        self.assertIn("CERT_NONE", body)  # 真服是自签证书

    def test_syntax_is_valid_bash(self):
        r = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


def _extract(pyfunc_marker: str) -> str:
    """抠出脚本里内嵌的那段 python（从 marker 到 heredoc 结束符 `PY`）。"""
    src = SCRIPT.read_text(encoding="utf-8")
    start = src.index(pyfunc_marker, src.index("list_free_dirs() {"))
    end = src.index("\nPY\n", start)
    return src[start:end]


class ListFreeDirsTest(unittest.TestCase):
    """「哪张桌在跑跑批」的识别器 —— 别把**提到**脚本名的进程当成**在跑**它。

    2026-10-08 实测踩到：`grep STOP run_free_forever.sh 从哪读` 这种命令行会被抓成"在跑的
    跑批"，于是 ① 往乱路径 touch STOP，② 等待循环一直看见幽灵、白等满 30 分钟才带告警进场。
    这正是脚本开头记的 `run_comp_at.sh`「匹配到自己」的老毛病换了个地方。
    """

    @classmethod
    def setUpClass(cls):
        cls.code = _extract("import os, subprocess, sys")

    def _run(self, ps_lines, tmpdir):
        psf = Path(tmpdir) / "ps.txt"
        psf.write_text("\n".join(ps_lines) + "\n", encoding="utf-8")
        r = subprocess.run([sys.executable, "-c", self.code, str(AI), str(psf)],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return [l for l in r.stdout.splitlines() if l.strip()]

    def test_real_invocations_are_reported(self):
        with tempfile.TemporaryDirectory() as td:
            a, b, c = (Path(td) / n for n in ("dA", "dB", "dC"))
            for p in (a, b, c):
                p.mkdir()
            got = self._run([
                f"bash ./run_free_forever.sh {a}",
                f"nohup env MAX_HOURS=48 CODE_DIR=/x ./run_free_forever.sh {b}",
                f"{AI}/run_free_forever.sh {c}",
            ], td)
        self.assertEqual(sorted(got), sorted([str(a), str(b), str(c)]))

    def test_mere_mentions_are_not_runners(self):
        """命令行里只是**提到**脚本名的进程，一概不算在跑。"""
        with tempfile.TemporaryDirectory() as td:
            dirs = []
            for n in ("dD", "dE", "dF"):
                p = Path(td) / n
                p.mkdir()
                dirs.append(str(p))
            got = self._run([
                f"grep STOP run_free_forever.sh {dirs[0]}",
                f"echo run_free_forever.sh {dirs[1]}",
                f"tail -n 20 run_free_forever.sh {dirs[2]}",
            ], td)
        self.assertEqual(got, [])

    def test_different_script_with_same_basename_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "dG"
            d.mkdir()
            other = Path(td) / "other" / "run_free_forever.sh"
            other.parent.mkdir()
            other.write_text("#!/bin/sh\n", encoding="utf-8")
            got = self._run([f"bash {other} {d}"], td)
        self.assertEqual(got, [])

    def test_nonexistent_log_dir_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            got = self._run(["bash ./run_free_forever.sh logs/没有这个目录"], td)
        self.assertEqual(got, [])

    def test_duplicate_dirs_collapse(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "dH"
            d.mkdir()
            got = self._run([f"bash ./run_free_forever.sh {d}",
                             f"nohup ./run_free_forever.sh {d}"], td)
        self.assertEqual(got, [str(d)])


if __name__ == "__main__":
    unittest.main()
