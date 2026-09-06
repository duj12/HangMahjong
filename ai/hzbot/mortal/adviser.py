"""MortalAdviser：把合成好的 mjai 事件流送给 mortal 推理端，取池内最优弃牌。

推理侧两种模式（env HZ_MORTAL_ENGINE）：
  - "subprocess"（默认）：长驻子进程 ``hzbot.mortal.worker`` 负责 libriichi obs 编码+前向。
    libriichi 内部 Rust panic 会 abort 进程，隔离在 worker 后父进程可捕获“worker 死亡”并回退
    smart3、自动重启，对局/bench 永不因模型崩溃丢数据。
  - "inline"：本进程直接推理（调试/无对手历史的简单场景用；遇到 panic 仍会崩整个进程）。

rank 输入 events 已含触发本座决策的最后一条；pool 为本座 HZ 候选牌 id（同向听池）。返回
(top_hz_id|None, meta)。任何异常/worker 死亡 → top=None，上层回退 smart3。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from hzbot.mortal import const as _C  # noqa: PLC2701  (type: ignore)
from hzbot.mortal import model_paths
from hzbot.mortal.engine import get_engine

_AI_DIR = str(Path(__file__).resolve().parents[2])   # .../ai（-m hzbot.* 的 cwd）
_lock = threading.Lock()
_ENG_CACHE: dict = {}
_WORKER = None                                       # subprocess.Popen | None


def _dbg(msg: str) -> None:
    sys.stderr.write(f"[mortal] {msg}\n")
    sys.stderr.flush()


def _brief(ev: dict) -> str:
    keep = {k: ev.get(k) for k in ("type", "actor", "target", "pai", "tsumogiri", "consumed")}
    if keep.get("consumed") is not None:
        keep["consumed"] = list(keep["consumed"])
    return json.dumps(keep, ensure_ascii=False)


def _engine_for(model_path: str, variant: str):
    key = (os.path.abspath(model_path), variant)
    with _lock:
        eng = _ENG_CACHE.get(key)
        if eng is None:
            eng = get_engine(model_path, variant=variant)
            _ENG_CACHE[key] = eng
        return eng


def _libriichi():
    try:
        import libriichi  # noqa: PLC0415
        return libriichi
    except Exception:  # noqa: BLE001
        import riichi  # noqa: PLC0415
        return riichi


def _rank_inline(eng, seat: int, events: list, pool: list, *, variant: str,
                 model_path: str):
    """本进程内一次推理：新 Bot replay 事件流 → 记录 obs/Q → 池内 argmax。"""
    try:
        libriichi = _libriichi()
        C = _C
        pool_axes = sorted({C.hz_id_to_axis(t) for t in pool})
        if os.environ.get("HZ_MORTAL_DEBUG"):
            _dbg(f"rank seat={seat} n_ev={len(events)} pool_axes={pool_axes}")
            if events and events[0].get("type") == "start_kyoku":
                _dbg("   self_tehai=" + json.dumps(events[0]["tehais"][seat]))
            for ev in events:
                _dbg("   " + _brief(ev))
        bot = libriichi.mjai.Bot(eng, int(seat))
        for ev in events[:-1]:
            d = dict(ev)
            d["can_act"] = False
            bot.react(json.dumps(d))
        eng.pool_axes = pool_axes
        try:
            reaction = bot.react(json.dumps(events[-1]))
        finally:
            eng.pool_axes = None
        if reaction is None or eng.last_q is None:
            return None, {"q": None, "mask": None, "reason": "no_reaction"}
        q = eng.last_q
        mask = eng.last_mask
        pool_q = [(a, float(q[a])) for a in pool_axes if float(mask[a]) > 0]
        if not pool_q:
            return None, {"q": q, "mask": mask, "reason": "empty_pool"}
        best_axis, best_q = max(pool_q, key=lambda x: (x[1], -x[0]))
        top = C.axis_to_hz_id(best_axis)
        return top, {"q": q, "mask": mask, "axis": best_axis, "q_top": best_q}
    except Exception as ex:  # noqa: BLE001
        return None, {"q": None, "mask": None, "reason": f"{type(ex).__name__}: {ex}"}


# ---- worker 子进程管理 ----
class _WorkerHandle:
    __slots__ = ("proc",)

    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "hzbot.mortal.worker"],
            cwd=_AI_DIR,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
            text=True, bufsize=1)


def _ensure_worker():
    global _WORKER
    if _WORKER is None or _WORKER.proc.poll() is not None:
        _WORKER = _WorkerHandle()
    return _WORKER


def _ask_worker(model_path: str, variant: str, seat: int, events: list, pool: list):
    """向 worker 发一次请求；worker 死亡/异常 → (None, reason)。"""
    req = {"id": 0, "variant": variant, "model_path": model_path, "seat": int(seat),
           "events": events, "pool": list(pool)}
    for attempt in range(2):
        w = _ensure_worker()
        try:
            w.proc.stdin.write(json.dumps(req) + "\n")
            w.proc.stdin.flush()
            line = w.proc.stdout.readline()
            if not line:
                raise BrokenPipeError("worker died")
            resp = json.loads(line)
            return resp.get("top"), {"reason": resp.get("reason")}
        except Exception as ex:  # noqa: BLE001
            # 尝试重启一次再给一次机会；仍失败则回退
            try:
                w.proc.kill()
            except Exception:  # noqa: BLE001
                pass
            _WORKER = None
            if attempt == 1:
                return None, {"reason": f"worker_fail: {ex}"}
    return None, {"reason": "worker_unavailable"}


class MortalAdviser:
    """按 (model_path, variant) 定位；rank 负责一次 obs 并取池内 argmax。"""

    def __init__(self, model_path=None, variant="v4", device=None, mode=None):
        self.variant = variant
        self.model_path = model_path or model_paths()[variant]
        mp = model_path or model_paths()[variant]
        self.model_path = mp
        self.mode = mode or os.environ.get("HZ_MORTAL_ENGINE", "subprocess")
        self._engine = None

    def _ensure(self):
        if self._engine is None and self.mode == "inline":
            self._engine = _engine_for(self.model_path, self.variant)

    def rank(self, events: list, seat: int, pool: list):
        if not events:
            return None, {"reason": "no_events"}
        if self.mode == "subprocess":
            return _ask_worker(self.model_path, self.variant, seat, events, pool)
        # inline：需要 torch/riichi 可用
        try:
            import hzbot.mortal  # noqa: PLC0415, F401
        except Exception:  # noqa: BLE001
            pass
        if not _available():
            return None, {"reason": "unavailable"}
        try:
            self._ensure()
            return _rank_inline(self._engine, seat, events, pool,
                                variant=self.variant, model_path=self.model_path)
        except Exception as ex:  # noqa: BLE001
            return None, {"reason": f"{type(ex).__name__}: {ex}"}


def _available() -> bool:
    import importlib.util  # noqa: PLC0415

    if importlib.util.find_spec("torch") is None:
        return False
    return (importlib.util.find_spec("riichi") is not None
            or importlib.util.find_spec("libriichi") is not None)
