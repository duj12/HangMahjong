#!/usr/bin/env python3
"""对拍平台 "fan-calc" 的离线探针 CLI（里程碑 P2）。

两种模式（都**不在 import 时连网**）：
- ``--offline``（默认）：平台服务器可不可达都不依赖。用内置样例集在本地跑一遍
  ``compute_fan_tally`` vs 手写预期（fan 数字 + 来源清单），再把每条样例的请求输入、
  本地预期与"官方返回=null / uncalibrated"占位写进 ``ai/tools/fan_calc_fixtures.json``
  供日后离线回归与真服对拍。
- ``--probe``（可选）：尝试向平台 ``POST /portal/api/tools/fan-calc`` 提交样例并和本地
  对拍，结果一并写入 fixtures。服务器不可达/响应格式未知时**不阻塞**：降级为离线占位
  （official=null、uncalibrated），退出码仍为 0。

用法（在 ai/ 下）：
    python -m tools.fan_calc_probe --offline
    python -m tools.fan_calc_probe --probe --server https://10.240.169.190:18080
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_AI = Path(__file__).resolve().parent.parent
if str(_AI) not in sys.path:
    sys.path.insert(0, str(_AI))

from hzbot.engine.hu import win_ids  # noqa: E402
from hzbot.engine.scoring import FanFactors, compute_fan_tally  # noqa: E402
from hzbot.engine.tiles import ids2codes, parse  # noqa: E402

FIXTURES = _AI / "tools" / "fan_calc_fixtures.json"
ENDPOINT = "/portal/api/tools/fan-calc"

# 结构等价 14 张公共暗牌（3 顺 + 将），给副露样例复用
_CONC11 = "2w3w4w5t6t7t2b3b4b东东"
_CONC11B = "1w2w3w4w5w6w7t8t9t发发"

# 覆盖 平胡/七对/爆头/4白/含杠(暗补明)/含碰副露/杠连乘 的样例集。
# conc 为暗牌（含自摸后那张）的**拼接牌码串**；expected_* 为默认 FanFactors 下手算的
# "本地预期"，离线自检即对照它。
SAMPLES = [
    {
        "name": "pinghu",
        "conc": "1w2w3w4w5w6w7w8w9w1b2b3b1t1t",
        "melds": [],
        "baotou": False,
        "note": "平胡×1（无副露无七对无爆头无4白）",
        "expected_fan": 1,
        "expected_breakdown": ["底1"],
    },
    {
        "name": "seven_pairs",
        "conc": "1w1w2w2w3w3w4w4w5w5w6w6w7w7w",
        "melds": [],
        "baotou": False,
        "note": "门清七对 → 分支 ×2（待校准：×1 还是 ×2）",
        "expected_fan": 2,
        "expected_breakdown": ["底1", "七对×2"],
    },
    {
        "name": "baotou",
        "conc": "1w2w3w4w5w6w7w8w9w1b2b3b白1w",
        "melds": [],
        "baotou": True,
        "note": "爆头自摸 → ×2（指南默认例）",
        "expected_fan": 2,
        "expected_breakdown": ["底1", "爆头×2"],
    },
    {
        "name": "four_white",
        "conc": "白白白白1w2w3w4w5w6w7w8w9w1t",
        "melds": [],
        "baotou": False,
        "note": "恰好 4 张财神 → ×2；4白不算爆头（baotou 保持 False）",
        "expected_fan": 2,
        "expected_breakdown": ["底1", "4白×2"],
    },
    {
        "name": "seven_baotou",
        "conc": "1w1w2w2w3w3w4w4w5w5w6w6w白白",
        "melds": [],
        "baotou": True,
        "note": "七对 + 爆头 连乘 2×2=4",
        "expected_fan": 4,
        "expected_breakdown": ["底1", "七对×2", "爆头×2"],
    },
    {
        "name": "gang_an_meld",
        "conc": _CONC11,
        "melds": [{"kind": "gang_an", "tiles": ["1w"] * 4}],
        "baotou": False,
        "note": "暗杠 1 个动作 → ×2（暗/明/补是否各计待校准）",
        "expected_fan": 2,
        "expected_breakdown": ["底1", "杠1×2"],
    },
    {
        "name": "gang_bu_meld",
        "conc": _CONC11,
        "melds": [{"kind": "gang_bu", "tiles": ["5b"] * 4}],
        "baotou": False,
        "note": "补杠也记一个杠动作 → ×2",
        "expected_fan": 2,
        "expected_breakdown": ["底1", "杠1×2"],
    },
    {
        "name": "peng_meld",
        "conc": _CONC11B,
        "melds": [{"kind": "peng", "tiles": ["中"] * 3}],
        "baotou": False,
        "note": "碰（非杠动作）不乘番 → 平胡×1",
        "expected_fan": 1,
        "expected_breakdown": ["底1"],
    },
    {
        "name": "two_gangs",
        "conc": "2w3w4w6b7b8b东东",
        "melds": [
            {"kind": "gang_an", "tiles": ["1w"] * 4},
            {"kind": "gang_ming", "tiles": ["5b"] * 4},
        ],
        "baotou": False,
        "note": "两杠 → 2^2=4",
        "expected_fan": 4,
        "expected_breakdown": ["底1", "杠2×2"],
    },
]


def _conc_codes(sample) -> list[str]:
    """暗牌拼接串 -> 牌码列表（JSON/日志用）。"""
    return ids2codes(parse(sample["conc"]))


def _struct14(sample) -> list[str]:
    """结构等价 14 张（副露各取面子 3 张、杠去第 4 张），串成官方常见 "hand" 输入。"""
    tiles = _conc_codes(sample)
    for md in sample["melds"]:
        tiles += (md.get("tiles") or [])[:3]
    return tiles


def _local_tally(sample):
    return compute_fan_tally(
        parse(sample["conc"]),
        sample["melds"],
        seat_baotou=bool(sample.get("baotou", False)),
        seat_is_dealer=False,
        factors=FanFactors(),
    )


def _request_payload(sample) -> dict:
    """尽量贴近真服 fan-calc 的请求猜测；契约未固定，字段以 sample 原始输入保底。"""
    ids14 = parse(_struct14(sample))
    return {
        "hand": "".join(ids2codes(ids14)),
        "conc": _conc_codes(sample),
        "melds": sample["melds"],
        "baotou": bool(sample.get("baotou", False)),
        "four_white": ids14.count(33) == 4,
    }


def _fixture_entry(sample, official):
    t = _local_tally(sample)
    return {
        "name": sample["name"],
        "note": sample.get("note", ""),
        "request": _request_payload(sample),
        "local": {
            "fan": t.fan,
            "breakdown": t.breakdown,
            "seven": t.seven,
            "gangs": t.gangs,
            "four_white": t.four_white,
            "baotou": t.baotou,
        },
        "official": official,
        "uncalibrated": official is None,
    }


def _write_fixtures(entries):
    doc = {
        "meta": {
            "endpoint": ENDPOINT,
            "server": "平台 10.240.169.190:18080",
            "default_factors": {
                "seven_coef": 2,
                "gang_coef": 2,
                "four_white_coef": 2,
                "baotou_coef": 2,
                "dealer_loser_mult": 8,
                "normal_loser_mult": 1,
            },
            "note": "uncalibrated=true 表示官方返回缺位（离线占位或服务器不可达），"
                    "待真服 fan-calc 校准后回填 official 并把 uncalibrated 置 false。",
        },
        "samples": entries,
    }
    FIXTURES.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[fixtures] 已写 {len(entries)} 条 -> {FIXTURES}")


def offline_selfcheck(entries):
    """本地 fan_tally vs 预期 自检；全部通过返回 0。同时填离线占位 fixtures。"""
    fails = 0
    for s in SAMPLES:
        t = _local_tally(s)
        ok = t.fan == s["expected_fan"] and t.breakdown == s["expected_breakdown"]
        ids14 = parse(_struct14(s))
        valid = win_ids(ids14)
        flag = "PASS" if ok else "FAIL"
        if not ok:
            fails += 1
        print(f"[{flag}] {s['name']:16} fan={t.fan}(exp {s['expected_fan']}) "
              f"valid_win={valid} | {s.get('note','')}")
        entries.append(_fixture_entry(s, None))  # 离线：official 占位 null
    if fails:
        print(f"!! 离线自检失败 {fails} 条")
        return 1
    print(f"离线自检全部通过（{len(SAMPLES)} 条）。fixtures 内 official 标记为 uncalibrated 占位。")
    return 0


def probe_server(entries, server: str):
    """尝试真服对拍（不阻塞）。httpx 仅在 --probe 路径内懒加载。"""
    import httpx  # noqa: PLC0415

    base = server.rstrip("/")
    print(f"[probe] 尝试真服 {base + ENDPOINT} ...")
    try:
        cl = httpx.Client(base_url=base, verify=False, timeout=(5, 15))
        for s in SAMPLES:
            resp = cl.post(ENDPOINT, json=_request_payload(s), timeout=15)
            payload = resp.json()
            official = _parse_official(payload)
            entry = _fixture_entry(s, official)
            # 尽力对拍：仅当能解析出整数番值才比较
            if official is not None:
                local = entry["local"]["fan"]
                tag = "MATCH" if official == local else "MISMATCH"
                print(f"[{tag}] {s['name']:16} official_fan={official} local_fan={local}")
                if official != local:
                    print("        ^ 待校准（七对系数/庄闲倍率等，勿手改数值）")
            else:
                print(f"[?? ] {s['name']:16} 无法从响应解析番值 -> 存 official=null")
            entries.append(entry)
        cl.close()
    except Exception as e:  # 网络错误 / 自签 / 超时 / 响应解析失败 —— 一律降级不阻塞
        print(f"[probe] 服务器不可达或异常（{e}），降级为离线占位，不阻塞。")
        for s in SAMPLES:
            entries.append(_fixture_entry(s, None))
    return 0


def _parse_official(payload) -> int | None:
    """尽力从未知响应结构里抠出官方番值；拿不到返回 None（标 uncalibrated）。"""
    if isinstance(payload, dict):
        for k in ("fan", "total_fan", "fan_value", "points", "score", "detail"):
            v = payload.get(k)
            if isinstance(v, int):
                return v
            if isinstance(v, dict):  # 嵌套 detail.fan 之类
                for kk in ("fan", "total_fan", "value"):
                    vv = v.get(kk)
                    if isinstance(vv, int):
                        return vv
    return None


def main():
    ap = argparse.ArgumentParser(description="fan-calc 离线/在线对拍探针（不阻塞）")
    ap.add_argument("--offline", action="store_true", help="只用本地样例自检（默认行为）")
    ap.add_argument("--probe", action="store_true", help="额外向真服 POST /portal/api/tools/fan-calc 对拍")
    ap.add_argument("--server", default="https://10.240.169.190:18080",
                    help="平台地址（可能不可达；失败自动降级）")
    args = ap.parse_args()

    entries: list[dict] = []
    code = offline_selfcheck(entries) if not args.probe else 0
    if args.probe:
        code = probe_server(entries, args.server)
        if code == 0:
            code = offline_selfcheck(entries)  # 即便在线对拍，离线基线仍须全过
    _write_fixtures(entries)
    return code


if __name__ == "__main__":
    sys.exit(main())
