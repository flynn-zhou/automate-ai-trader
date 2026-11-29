# -*- coding: utf-8 -*-
"""反包K 的口径差多少：振幅止损（现状）vs 公式止损（生产）。

为什么必须先量
--------------
口径自检发现 `bt_engulf_ab.run` 用裸 `PendingParams()`，也就是
`max_stop_pct=0` → 止损落回**振幅规则**。而生产引擎传的是
`PendingParams(max_stop_pct=1.6182)` → 止损是**公式口径**：

    止损距离 = px × (max_stop_pct − 成本占比) / 100

这两种口径算出的 R 长度完全不同，而 `bt_erm_study` 的 1210 笔 ERM
标定样本里，反包K 占了一半（另一半是三引线，它已用生产口径）。
R 的长度决定「MFE 到 1.5R」在多远的价位触发 —— 两半样本用不同的 R，
等于同一个阈值在两组里含义不同。

C 批在同类的三引线问题上量到的差距是 **15 倍**，所以这次不能靠猜。

本工具只读，不改任何默认值。输出
  · 两种口径下的计划数、止损距中位/范围
  · 净 R 总量与均值
  · 结论：ERM 标定该不该跟着重跑

用法
    .venv/bin/python tools/diag_engulf_caliber.py --days 120
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as B                       # noqa: E402
import bt_engulf_ab as EA                   # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402


def describe(tag, rows):
    n = len(rows)
    if not n:
        print("  %-22s n=0" % tag)
        return
    sp = sorted(abs(r["entry"] - r["stop"]) / r["entry"] * 100 for r in rows)
    net = sum(r["r_net"] for r in rows)
    win = sum(1 for r in rows if r["r_net"] > 0)
    print("  %-22s n=%-4d 胜率%5.1f%%  总R净%+8.2f  均R净%+.3f"
          % (tag, n, win / n * 100, net, net / n))
    print("  %-22s 止损距%%  中位 %.3f  最小 %.3f  最大 %.3f"
          % ("", sp[n // 2], sp[0], sp[-1]))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--days", type=int, default=120)
    args = ap.parse_args(argv)

    bars = EA.load_bars(args.db, args.days)
    if not bars:
        print("没有行情")
        return 2

    prod = B.prod_pending_params()
    bare = P.PendingParams()
    print("行情 %d 根 15m | 窗口 %d 天" % (len(bars), args.days))
    print("  裸 PendingParams()      max_stop_pct = %r" % (bare.max_stop_pct,))
    print("  生产 prod_pending_params max_stop_pct = %r" % (prod.max_stop_pct,))
    print()

    for tag, params in (("振幅口径(现状)", bare), ("公式口径(生产)", prod)):
        print("[%s]" % tag)
        rows = []
        for direction in ("UP", "DOWN"):
            rows.extend(EA.run(bars, direction, params=params))
        describe(tag, rows)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
