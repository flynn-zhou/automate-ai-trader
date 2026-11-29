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
那些止损是**结构性**的形态（三引线看影线、反包看振幅）还放得下吗？
放不下就被 `gates` 直接拒 —— 计划数塌了，系统等于停摆。

本工具就是回答这个：同一段行情、同一套参数，只改杠杆，
看 ① 计划数 ② 拒绝原因分布 ③ 净 R 怎么变。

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
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as B                      # noqa: E402
import bt_wicks_ab as W                    # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading.sizing import SizingConfig, derive  # noqa: E402

MMR = 0.005
SAFETY = 2.5


def max_stop_for(leverage: float, capital: float = 101.0,
                 risk_pct: float = 8.0) -> float:
    """按生产同一条公式算止损上限（不写死，改杠杆就跟着变）。"""
    c = SizingConfig(capital=capital, risk_pct=risk_pct, leverage=leverage)
    return float(derive(c).max_stop_distance_pct)


def with_max_stop(params, msp: float):
    """复制一份 PendingParams，只换 max_stop_pct。"""
    if dataclasses.is_dataclass(params):
        return dataclasses.replace(params, max_stop_pct=float(msp))
    import copy
    p = copy.deepcopy(params)
    p.max_stop_pct = float(msp)
    return p


def scan_detail(bars, ctx, kind, direction, params):
    """自己扫一遍，同时收集拒绝原因（`scan()` 把 why 丢了）。"""
    det = P.DETECTORS[kind]
    plans, whys = [], Counter()
    for i in range(1, len(bars)):
        plan, why = det(i, ctx, params, direction)
        if plan is None:
            whys[str(why or "?")] += 1
            continue
        r = W.settle(bars, plan)
        if r is not None:
            plans.append({"r": r, "ts": int(bars[i].ts),
                          "stop_pct": abs(plan.order_price - plan.stop_price)
                          / plan.order_price * 100})
    return plans, whys


def summarize(tag, rows):
    n = len(rows)
    if not n:
        print("    %-10s n=0" % tag)
        return 0.0
    tot = sum(r["r"] for r in rows)
    win = sum(1 for r in rows if r["r"] > 0)
    print("    %-10s n=%-4d 胜率%5.1f%%  总R净%+8.2f  均R净%+.3f"
          % (tag, n, win / n * 100, tot, tot / n))
    return tot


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
    kind_map = {
        "wicks": (P.KIND_WICKS, 300_000),
        "inverse_v": (P.KIND_INVERSE_V, 300_000),
        "ema_reject": (P.KIND_EMA_REJECT, 300_000),
    }
    kinds = list(kind_map) if args.kinds == "all" else [args.kinds]

    print("杠杆 → 止损上限：")
    for lv in levers:
        print("  %5.1f×  爆仓距 %6.3f%%  止损上限 %6.4f%%"
              % (lv, (1.0 / lv - MMR) * 100, max_stop_for(lv)))

    # 三种形态都在 5m 序列上跑（BAR_SPACE 里倒V/EMA 是 5m 检测、15m 触发，
    # 但探测本身吃 5m 序列，所以共用一份 bars 即可）
    bars = W.load_bars(args.db, args.days, interval=300_000)
    if not bars:
        print("没有行情")
        return 2
    bars15 = W.aggregate(bars, 3)
    bars1h = W.aggregate_h1(bars, 12)
    # ★ `make_ctx(bars, ...)` 的第一个参数必须是**探测器实际扫的那条序列**。
    #   三种形态的 BAR_SPACE 都是 "5m"（倒V/EMA 是 5m 检测 + 15m 触发），
    #   所以这里传 5m 的 `bars`，15m 只作背景线。
    #   第一版我错传了 bars15 当 `bars`，结果探测器几乎全 no_bar、
    #   活下来的计划止损距退化成同一个数、胜率 100% —— 一眼假的数字。
    ctx = W.make_ctx(bars, bars15=bars15, bars1h=bars1h)
    print("\n5m K 线 %d 根，窗口 %d 天" % (len(bars), args.days))

    base = B.prod_pending_params()
    for kind_name in kinds:
        kind, _ = kind_map[kind_name]
        print("\n" + "=" * 74)
        print("形态：%s" % kind_name)
        print("=" * 74)
        for lv in levers:
            msp = max_stop_for(lv)
            params = with_max_stop(base, msp)
            print("  ── 杠杆 %g×（止损上限 %.4f%%）" % (lv, msp))
            all_rows = []
            for direction in (P.UP, P.DOWN):
                rows, whys = scan_detail(bars, ctx, kind, direction, params)
                all_rows.extend(rows)
                tot = summarize(direction, rows)
                if rows:
                    sp = sorted(r["stop_pct"] for r in rows)
                    print("        止损距 %%（中位/最大）: %.3f / %.3f"
                          % (sp[len(sp) // 2], sp[-1]))
                top = whys.most_common(3)
                if top:
                    print("        主要拒绝: %s"
                          % ", ".join("%s×%d" % (k, v) for k, v in top))
            tot = sum(r["r"] for r in all_rows)
            print("    合计 n=%d  总R净%+.2f" % (len(all_rows), tot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
