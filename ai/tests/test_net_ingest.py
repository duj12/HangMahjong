"""摄入延迟治理（2026-10-03）：开局错峰 + 决策关键短拉优先。

真服探针（房 a_ccf3d2cfa7f7 / a_8e6c8edc8854）把瓶颈指得很清楚：

    GET_conc  = 0                                    ← 并发槽从不是瓶颈
    GET_bucket p50 42~145ms  p90 300~1100ms  p99 600~2100ms   ← **令牌桶排队**
    GET_net    p50 129~348ms p90 ~1s         max ~5s

而且开局几分钟明显更差（p90 1.1s / p99 2.1s）、越往后越顺 —— 因为 10 桌在同一个瞬间
各拉一次全量快照（`seq=0`，最贵的一发）+ 建 SSE 连接，而桶容量只有 1（`TOTAL_BURST`）。
排队把"开局第一手"的摄入闭环拉到 ~2.1s，3s 出牌窗被吃掉 → 服务端代打（两轮各 1 次）。

两个对策：
① `supervise_tables` 开局**每桌之间**错峰 `HZ_TABLE_STAGGER`（默认 0.15s）再起下一桌；
② 本桌"马上要动作"时的短拉可置 `urgent`（走令牌桶 0.10s 优先口子）—— **默认关**
   （`HZ_INGEST_URGENT=0`）：实测 2026-10-03 房 `a_805565323eb1` 用它之后 429 从 193
   涨到 348、代打从 1 涨到 5（绕过令牌桶 → 总速率顶穿服务端上限 → 429 反噬摄入、
   自家摸牌事件被吞 → 服务端代打）。能力保留，只为将来 A/B。
"""
from __future__ import annotations

import asyncio
import importlib
import os
import time
import unittest


class IngestUrgentTest(unittest.TestCase):
    """`_ingest_urgent`：只有"本桌马上要动作"才插队。"""

    def _mk(self, pending_draw=False, need_discard=False, win_phase="", awaiting=False):
        from hzbot.net.game_loop import GamePlayer

        class _S:
            pass

        s = _S()
        s._pending_draw = pending_draw
        s._need_discard = need_discard
        s._win_phase = win_phase
        s._await_self_discard = awaiting
        return GamePlayer._ingest_urgent(s)

    def test_urgent_only_when_about_to_act(self):
        self.assertFalse(self._mk())
        self.assertTrue(self._mk(pending_draw=True))          # 刚摸到牌
        self.assertTrue(self._mk(need_discard=True))          # 副露后必须出牌
        self.assertTrue(self._mk(win_phase="response_peng"))  # 响应窗内
        self.assertTrue(self._mk(awaiting=True))              # 等自家弃牌回执


class StartStaggerTest(unittest.TestCase):
    """`supervise_tables` 开局错峰：相邻两桌之间隔 `HZ_TABLE_STAGGER`。"""

    def _run(self, n=5, stagger="0.03"):
        old = os.environ.get("HZ_TABLE_STAGGER")
        os.environ["HZ_TABLE_STAGGER"] = stagger
        try:
            import hzbot.net.supervise as sup

            importlib.reload(sup)
            starts: dict[str, float] = {}
            t0 = time.monotonic()

            class _P:
                _last_seen = time.monotonic()

            def spawn(gid):
                starts[gid] = time.monotonic() - t0

                async def _r():
                    await asyncio.sleep(0.05)

                return asyncio.create_task(_r()), _P()

            done, aband = asyncio.run(sup.supervise_tables(
                spawn, [f"g{i}" for i in range(n)], role="t", fails={},
                poll_secs=0.02, heartbeat=999))
            self.assertEqual(len(done), n)
            self.assertFalse(aband)
            return sorted(starts.values())
        finally:
            if old is None:
                os.environ.pop("HZ_TABLE_STAGGER", None)
            else:
                os.environ["HZ_TABLE_STAGGER"] = old
            importlib.reload(sup)

    def test_stagger_spreads_starts(self):
        starts = self._run()
        gaps = [round(b - a, 3) for a, b in zip(starts, starts[1:])]
        for g in gaps:
            self.assertGreaterEqual(g, 0.02)          # 相邻两桌至少隔 ~stagger
        self.assertLessEqual(starts[-1], 0.5)          # 5 桌 ×0.03 ≈ 0.12s，别写成累加（那会到 0.3s+）

    def test_stagger_can_be_disabled(self):
        starts = self._run(stagger="0")
        self.assertLess(starts[-1], 0.15)              # 关掉后 5 桌几乎同拍


if __name__ == "__main__":
    unittest.main()
