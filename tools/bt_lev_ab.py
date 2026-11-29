# -*- coding: utf-8 -*-
"""杠杆 → 止损上限 → 还能不能出计划？ENG-LEV55 的前置测量。

为什么要有这个工具
------------------
`ENG-LEV55` 板上写着「平仓后把 leverage 提到 55×」，理由只有一条：
55× 下爆仓距 1.318% 短于 1.618% 的止损距 → 先爆后止。

但那条理由假设「止损距不变」。实际上生产里止损距上限是**算出来的**：

    max_stop_distance_pct = (1/L − mmr) × 100 / safety

    22× → 4.045% / 2.5 = 1.6182%
    55× → 1.318% / 2.5 = 0.5273%

也就是说「先爆后止」不会发生（安全倍数 2.5 兜着）。
**真正的问题是另一件**：上限从 1.618% 压到 0.527% 之后，
止损被夹紧到上限、离入场太近，于是被噪音打出去。

★ 扫描循环**必须复用 `bt_wicks_ab.scan`**，不许自己再写一遍。
  第一版我在这里重写了循环，结果三引线算出 −23.69，而
  `bt_wicks_ab` 自己算 −23.688 —— 同形态两个数，差 0.61。
  查了很久才定位到是「同一判定两个来源」（本项目的老毛病）。
  现在只改一个变量：把要测的 params 传进去，其余与基准工具逐条一致。

用法
----
    .venv/bin/python tools/bt_lev_ab.py --days 60
    .venv/bin/python tools/bt_lev_ab.py --days 60 --kinds all
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as B                      # noqa: E402
import bt_wicks_ab as W                    # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading.sizing import SizingConfig, derive  # noqa: E402

MMR = 0.005
SAFETY = 2.5

KIND_MAP = {
    "wicks": P.KIND_WICKS,
    "inverse_v": P.KIND_INVERSE_V,
    "ema_reject": P.KIND_EMA_REJECT,
}


def max_stop_for(leverage: float) -> float:
    """按生产同一条公式算止损上限（不写死，改杠杆就跟着变）。"""
    c = SizingConfig(capital=101.0, risk_pct=8.0, leverage=leverage)
    return float(derive(c).max_stop_distance_pct)


def with_max_stop(params, msp: float):
    """复制一份 PendingParams，只换 max_stop_pct。"""
    if dataclasses.is_dataclass(params):
        return dataclasses.replace(params, max_stop_pct=float(msp))
    import copy
    p = copy.deepcopy(params)
    p.max_stop_pct = float(msp)
    return p


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--kinds", default="wicks",
                    help="wicks / inverse_v / ema_reject / all")
    ap.add_argument("--levers", default="22,55")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("找不到 %s" % args.db)
        return 2

    levers = [float(x) for x in args.levers.split(",") if x.strip()]
    kinds = list(KIND_MAP) if args.kinds == "all" else [args.kinds]

    print("杠杆 → 止损上限：")
    for lv in levers:
        print("  %5.1f×  爆仓距 %6.3f%%  止损上限 %6.4f%%"
              % (lv, (1.0 / lv - MMR) * 100, max_stop_for(lv)))

    bars = W.load_bars(args.db, args.days, interval=300_000)
    if not bars:
        print("没有行情")
        return 2
    bars15 = W.aggregate(bars, 3)
    bars1h = W.aggregate_h1(bars, 12)
    ctx = W.make_ctx(bars, bars15=bars15, bars1h=bars1h)
    print("\n5m K 线 %d 根，窗口 %d 天" % (len(bars), args.days))

    base = B.prod_pending_params()
    for kind_name in kinds:
        kind = KIND_MAP[kind_name]
        print("\n" + "=" * 74)
        print("形态：%s  (bar_space=%s)" % (kind_name, P.BAR_SPACE[kind]))
        print("=" * 74)
        for lv in levers:
            msp = max_stop_for(lv)
            params = with_max_stop(base, msp)
            print("  ── 杠杆 %g×（止损上限 %.4f%%）" % (lv, msp))
            all_rows = []
            for direction in (P.UP, P.DOWN):
                rows = W.scan(bars, ctx, direction,
                              kind=kind, params=params)
                all_rows.extend(rows)
                W.summarize(direction, rows)
            tot = sum(r["r"] for r in all_rows)
            print("    合计 n=%d  总R净%+.2f  均R净%+.3f"
                  % (len(all_rows), tot,
                     tot / len(all_rows) if all_rows else 0.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
