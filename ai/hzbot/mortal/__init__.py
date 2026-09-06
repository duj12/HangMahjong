"""mortal（立直麻将神经网络）作杭麻弃牌顾问的接入包（smart4 的模型侧）。

分层：
- const / subst / encode：纯 python（只依赖 hzbot.engine），可在无 torch/riichi 的
  ``hzbot`` env 里直接单测（牌重映射 / 财神具体化 / 自视角 mjai 事件合成）。
- model / engine / adviser：懒加载 torch + riichi（编译包），进程内单例引擎；
  上游策略在 ``hzbot.mortal.available()`` 为真时才咨询，否则自动回退 smart3。
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

# 模型文件定位（不入库；环境变量可覆盖）
_DIR_ENV = "HZ_MORTAL_DIR"
_V4_ENV = "HZ_MORTAL_V4"
_POLICY_ENV = "HZ_MORTAL_POLICY"


def _default_models_dir() -> Path:
    # 本文件在 <repo>/ai/hzbot/mortal/__init__.py；参考库在 <repo>/../mahjong-refs
    here = Path(__file__).resolve()
    repo_ai = here.parents[2]                      # .../HangMahjong/ai
    return repo_ai.parent.parent / "mahjong-refs" / "mortal_models"


def model_paths() -> dict:
    """返回 {"v4": <v4 best pth>, "policy": <policy mortal.pth>} 绝对路径。"""
    env = os.environ.get(_DIR_ENV)
    base = Path(env).expanduser() if env else _default_models_dir()
    v4 = Path(os.environ.get(_V4_ENV, str(base / "v4" / "model_v4_20240308_best_min.pth")))
    pol = Path(os.environ.get(_POLICY_ENV, str(base / "policy" / "model_policy" / "mortal.pth")))
    return {"v4": str(v4), "policy": str(pol)}


def available() -> bool:
    """torch + riichi/libriichi 都在才算可用（决定 smart4 是否咨询 mortal）。"""
    if importlib.util.find_spec("torch") is None:
        return False
    return (importlib.util.find_spec("riichi") is not None
            or importlib.util.find_spec("libriichi") is not None)
