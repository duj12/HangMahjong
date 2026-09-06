#!/usr/bin/env python3
"""mortal 推理 worker：长驻子进程，经 stdio JSONL 提供池内弃牌。

为什么：libriichi(编译包) 内部 Rust panic 无法在进程内捕获——某一局状态触到内部边界时
会直接 abort 整个 python。把 obs 编码/前向隔离到子进程后，父进程(bench/对局)永不因模型侧
崩溃而丢数据：worker 死掉 → 父进程记一次回退(smart3)并重启 worker。

协议（stdin/stdout 各一行一 JSON）：
  -> {"id":n, "variant":..., "model_path":..., "seat":int, "events":[...], "pool":[hz ids]}
  <- {"id":n, "top": int|None, "reason": str|None}
异常/panic 时无应答：父进程读 EOF 即判定该次回退。
"""
from __future__ import annotations

import json
import os
import sys


def _silent_imports():
    """预载 torch/riichi（触发 riichi 的 Rust banner 打到 fd1），静默期把 stdout 暂时指向 /dev/null。

    banner 用 Rust println 直写 fd1，Python sys.stdout 重定向拦不住，必须 dup2 掉。
    之后 stdout 归协议专用。
    """
    saved = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, 1)
        from hzbot.mortal.adviser import _rank_inline  # noqa: PLC0415,F401
        from hzbot.mortal.engine import get_engine  # noqa: PLC0415,F401
        from hzbot.mortal import model_paths  # noqa: PLC0415,F401
    finally:
        os.dup2(saved, 1)
        os.close(saved)
        os.close(null)


def _loop():
    from hzbot.mortal import model_paths
    from hzbot.mortal.adviser import _rank_inline  # 直接跑本进程推理（无再递归）
    from hzbot.mortal.engine import get_engine

    eng_cache = {}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        rid = req["id"]
        variant = req.get("variant", "v4")
        mp = req.get("model_path") or model_paths()[variant]
        out = {"id": rid, "top": None, "reason": None}
        try:
            eng = eng_cache.get((mp, variant))
            if eng is None:
                eng = get_engine(mp, variant=variant)
                eng_cache[(mp, variant)] = eng
            top, meta = _rank_inline(eng, req["seat"], req["events"], req["pool"],
                                     variant=variant, model_path=mp)
            out["top"] = top
            if meta and meta.get("reason"):
                out["reason"] = meta["reason"]
        except Exception as ex:  # noqa: BLE001
            out["reason"] = f"{type(ex).__name__}: {ex}"
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    _silent_imports()
    _loop()
