# -*- coding: utf-8 -*-
"""诊断：倒V / EMA拒绝 的 settle 是不是用错了序列（时钟错位）。

怀疑点
------
`bt_wicks_ab.settle(bars, plan)` 里 `start = plan.bar_index + 1`，
而调用方**永远**传 5m 序列。

但三个形态的 `bar_index` 不是同一个时钟：

    三引线   _build(i=i,    bar_space=space)   space = "5m"   → 5m 索引   ✓
    倒V      _build(i=i15,  bar_space="15m")                 → 15m 索引  ✗
    EMA拒绝  _build(i=i,    bar_space=space)   space = "15m"  → 15m 索引  ✗

所以后两个形态的 `bar_index` 被拿去索引 5m 序列时，起点会**提前约 3 倍**。

判据（客观、不依赖推理）
------------------------
每个 Plan 都带 `bar_ts`（它是 `bars15[i]` 或 `series[i]` 的 ts，绝对时间）。
若索引正确，`bars[plan.bar_index].ts` 应该 == `plan.bar_ts`。
若错位，`bars[plan.bar_index].ts` 会**早于** `plan.bar_ts` 一大截。

用法（服务器上）
----------------
    .venv/bin/python tools/diag_settle_clock.py --kind inverse_v --sample 8
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as B                       # noqa: E402
import bt_wicks_ab as W                     # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402

KIND_MAP = {
    "wicks": P.KIND_WICKS,
    "inverse_v": P.KIND_INVERSE_V,
    "ema_reject": P.KIND_EMA_REJECT,
}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--kind", default="inverse_v", choices=list(KIND_MAP))
    ap.add_argument("--sample", type=int, default=8)
    args = ap.parse_args(argv)

    kind = KIND_MAP[args.kind]
    bars = W.load_bars(args.db, args.days, interval=300_000)
    bars15 = W.aggregate(bars, 3)
    bars1h = W.aggregate_h1(bars, 12)
    ctx = W.make_ctx(bars, bars15=bars15, bars1h=bars1h)

    print("5m %d 根 / 15m %d 根 | 形态=%s | BAR_SPACE=%r"
          % (len(bars), len(bars15), args.kind, P.BAR_SPACE[kind]))
    print()

    ts5 = [int(b.ts) for b in bars]
    params = B.prod_pending_params()
    det = P.DETECTORS[kind]

    shown = 0
    total = 0
    misaligned = 0
    for i in range(1, len(bars)):
        for direction in (P.UP, P.DOWN):
            plan, why = det(i, ctx, params, direction)
            if plan is None:
                continue
            total += 1
            idx = int(plan.bar_index)
            plan_ts = int(plan.bar_ts)
            # 用索引取到的 ts（settle 实际会从这里开始）
            got = ts5[idx] if 0 <= idx < len(ts5) else None
            # 用 ts 做二分，得到"应该"的下标
            import bisect
            want = bisect.bisect_right(ts5, plan_ts) - 1
            bad = (got != plan_ts)
            if bad:
                misaligned += 1
            if shown < args.sample and bad:
                shown += 1
                print("Plan bar_space=%-4s idx=%-6d plan_ts=%d"
                      % (plan.bar_space, idx, plan_ts))
                print("   settle 会从 bars[%d] 开始 → ts=%s  %s"
                      % (idx, got,
                         "★ 不是 plan_ts，错位" if bad else "对齐"))
                print("   正确下标应是 %d（差 %d 根 5m ≈ %.1f 小时）"
                      % (want, want - idx, (plan_ts - (got or 0)) / 3600000.0))
            break   # 每个 i 只看第一个方向，避免重复计数
    print()
    print("共 %d 条计划，其中 %d 条索引与 bar_ts 不对齐（%.0f%%）"
          % (total, misaligned, (misaligned * 100.0 / total) if total else 0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
