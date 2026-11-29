# -*- coding: utf-8 -*-
"""A/B：settle 用「时间戳定位起点」vs「bar_index+1」，到底动了什么。

为什么要这个
------------
修掉跨时钟索引之后，必须在**同一批计划**上对比新旧起点，
而不是拿两个不同工具的数字互相比 —— 那两个工具的 sizing 参数
来源不同（`bt_lev_ab` 里写死了 capital=101/risk_pct=8），
比出来的差异无法归因。

本工具只切换一个函数，其余全部相同：

    旧：start = int(plan.bar_index) + 1
    新：start = bt_wicks_ab._start_index(bars, plan)   （按 ts 二分）

输出
  · 三种形态各自：起点不一致的计划条数、R 变化
  · **三引线必须 0 条不一致**（它本来就对齐）——
    这是「只修错位、没动对的」的硬证据。

用法
    .venv/bin/python tools/diag_settle_ab.py --days 60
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


def _old_start(bars, plan):
    return int(plan.bar_index) + 1


def collect(bars, ctx, kind, params):
    """收集计划（不做结算），供两种起点分别结算。"""
    det = P.DETECTORS[kind]
    out = []
    for i in range(1, len(bars)):
        for direction in (P.UP, P.DOWN):
            plan, _why = det(i, ctx, params, direction)
            if plan is not None:
                out.append(plan)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--kinds", default="wicks,inverse_v,ema_reject")
    args = ap.parse_args(argv)

    bars = W.load_bars(args.db, args.days, interval=300_000)
    bars15 = W.aggregate(bars, 3)
    bars1h = W.aggregate_h1(bars, 12)
    ctx = W.make_ctx(bars, bars15=bars15, bars1h=bars1h)
    params = B.prod_pending_params()
    print("5m %d 根 | 窗口 %d 天" % (len(bars), args.days))

    real_start = W._start_index
    for name in [k.strip() for k in args.kinds.split(",") if k.strip()]:
        kind = KIND_MAP[name]
        plans = collect(bars, ctx, kind, params)
        diff_idx = 0
        # 旧
        W._start_index = _old_start
        old = [W.settle(bars, p) for p in plans]
        # 新
        W._start_index = real_start
        new = [W.settle(bars, p) for p in plans]
        for p in plans:
            if W._start_index(bars, p) != _old_start(bars, p):
                diff_idx += 1
        pair = [(o, n) for o, n in zip(old, new) if o is not None and n is not None]
        o_sum = sum(o for o, _ in pair)
        n_sum = sum(n for _, n in pair)
        print("\n=== %s ===" % name)
        print("  计划 %d 条 | 起点不一致 %d 条 (%.0f%%)"
              % (len(plans), diff_idx,
                 diff_idx * 100.0 / len(plans) if plans else 0))
        print("  两版都结算成功 %d 条" % len(pair))
        print("  旧(bar_index+1) 总R %+9.2f  均R %+.3f"
              % (o_sum, o_sum / len(pair) if pair else 0))
        print("  新(ts 二分)     总R %+9.2f  均R %+.3f"
              % (n_sum, n_sum / len(pair) if pair else 0))
        changed = sum(1 for o, n in pair if abs(o - n) > 1e-9)
        print("  R 有变化的 %d 条" % changed)
        if name == "wicks" and (diff_idx or changed):
            print("  ★★ 三引线本应完全不变 —— 说明改动越界了，要查")
        if name != "wicks" and not diff_idx:
            print("  ★ 这个形态本应 100% 不一致 —— 说明修复没生效")
    W._start_index = real_start
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
