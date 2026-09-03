"""配置与令牌管理。

令牌只经 tokens.json / 环境变量注入，不提交 git。
服务器地址默认指真服；本地调试改 HZ_SERVER。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

# 接入指南版本自检：本 bot 开发时对应的服务器指南版本（2026-09-03 = v10）。
# 启动时 GET /portal/api/guide/version 与服务器比对，发现 BREAKING 即告警。
KNOWN_GUIDE_VERSION = 10

DEFAULT_SERVER = os.environ.get("HZ_SERVER", "https://10.240.169.190:18080")
AI_DIR = Path(__file__).resolve().parent.parent
TOKENS_FILE = AI_DIR / "tokens.json"


def server() -> str:
    return DEFAULT_SERVER


def load_tokens(path: Path | str | None = None) -> dict[str, str]:
    """从 tokens.json 读 {role: token}；顶层也可直接是 {token} 数组。"""
    p = Path(path) if path else TOKENS_FILE
    data = json.loads(p.read_text(encoding="utf-8"))
    out: dict[str, str] = {}
    if isinstance(data, dict):
        # 允许 {"青龙": "tok...", ...} 或 {"tokens": ["..."]}
        for k, v in data.items():
            if isinstance(v, str) and len(v) > 16:
                out[k] = v
            elif isinstance(v, list):
                for i, t in enumerate(v):
                    if isinstance(t, str) and len(t) > 16:
                        out[f"{k}#{i}"] = t
        # 顶层裸数组
        if not out:
            for i, t in enumerate(data.get("tokens") or []):
                if isinstance(t, str) and len(t) > 16:
                    out[f"tok#{i}"] = t
    elif isinstance(data, list):
        for i, t in enumerate(data):
            if isinstance(t, str) and len(t) > 16:
                out[f"tok#{i}"] = t
    return out


class PlayerConfig:
    """单个令牌(一个参赛用户)的配置。"""

    def __init__(self, token: str, role: str = "", server: str = DEFAULT_SERVER):
        self.token = token
        self.role = role or token[:8]
        self.server = server.rstrip("/")
        self.tournament_id: str | None = None
        self.scoped: bool = True
        self.rules: dict | None = None

    def name(self) -> str:
        return self.role
