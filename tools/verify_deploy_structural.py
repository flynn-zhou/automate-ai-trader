# -*- coding: utf-8 -*-
"""部署验收：生产上真的按新口径定价了吗？只读。"""
import bisect
import os
import sys

ROOT = "/home/cryptobot/ai-trader"
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B                      # noqa: E402
import bt_zero_decomp as ZD                 # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading import policy             # noqa: E402

print("=" * 78)
print("部署验收：新口径是否真的在生产生效")
print("=" * 78)

pr = P.PendingParams()
print("PendingParams.pricing        =", pr.pricing)
print("EXCHANGE_MAX_LEVERAGE        =", policy.EXCHANGE_MAX_LEVERAGE)
print("k_stop / k_target / discount =", pr.k_stop, pr.k_target,
      pr.struct_tp_discount)
print("structure_pivot / vol5_window=", pr.structure_pivot, pr.vol5_window)
print()

DB = os.path.join(ROOT, "data/kbar.db")
RDB = os.path.join(ROOT, "data/market_range.db")
bars5 = ZD.load_evolution(DB, ZD.M5)
bars15 = ZD.load_evolution(DB, ZD.M15)
bars1h = ZD.load_1h(RDB)
tags = ZD.load_tags(RDB)
vols = ZD.load_h1_vols(DB)
book = ZD.load_book(DB)
ts15 = [int(b.ts) for b in bars15]
hours = [ZD.W._Bar(b.ts, b.o, b.h, b.l, b.c,
                   vols.get(int(b.ts) // ZD.M1H * ZD.M1H, 0.0))
         for b in bars1h]


def tag_of(ts):
    v = tags.get((int(ts) // ZD.M1H) * ZD.M1H)
    return v if v else ("", "")


def line_of(ts, key):
    pt = book.at(key, int(ts) + ZD.M1H)
    return None if pt is None else float(pt.price)


wins = P.build_open_windows(hours, tag_of, line_of,
                            vol_mult=P.WINDOW_VOL_MULT,
                            vol_win=P.WINDOW_VOL_WIN,
                            vol_near=P.WINDOW_VOL_NEAR,
                            start_tags=P.WINDOW_START_TAGS,
                            extra_bars=P.WINDOW_EXTRA_BARS)
ctx = P.PlanContext(bars15=bars15, book=book, bars_1h=hours,
                    bars_5m=bars5, windows=wins)

# 取最近若干决策点，看定价是不是真的由结构位/波动率决定
print("最近 12 个决策点的定价（生产参数，pricing=structural）：")
print("%-14s %-6s %10s %10s %9s %9s %8s %7s"
      % ("决策时刻", "方向", "止损距离", "止损%", "波动中位", "结构距离",
         "来源", "杠杆"))
n = 0
levs = []
for b in bars15[-40:]:
    ts = int(b.ts)
    close_ms = ts + 900000
    if not ctx.in_window(close_ms):
        continue
    for direction in (P.UP, P.DOWN):
        entry = float(b.c)
        try:
            d = _B.prod_r_caliber(bars15, bars5, entry, direction, close_ms)
        except Exception as exc:
            continue
        n += 1
        levs.append(d["leverage"])
        print("%-14d %-6s %10.2f %9.4f%% %9.2f %9s %8s %7.1f"
              % (close_ms, direction, d["stop_distance"], d["r_pct"],
                 d["vol5_median"] or 0,
                 ("%.2f" % d["struct_stop_dist"]) if d["struct_stop_dist"]
                 else "None",
                 d["stop_from"], d["leverage"]))
        if n >= 12:
            break
    if n >= 12:
        break

print()
if levs:
    print("杠杆分布：min %.1f / 中位 %.1f / max %.1f（旧口径下这些全是 83）"
          % (min(levs), sorted(levs)[len(levs) // 2], max(levs)))
    print("★ 关键判据：杠杆**不是常数**，说明止损由行情决定、不由杠杆决定。")
else:
    print("⚠ 没有落在开仓窗口内的决策点 —— 换个窗口再看")

print()
print("旧口径对照（pricing=legacy，83x）：")
legacy = P.PendingParams(pricing="legacy", max_stop_pct=0.2819)
for entry, direction in ((51000.0, P.UP),):
    pp = P.plan_prices(entry, direction, 560.0, 145.0, legacy)
    print("  止损 %.4f%%，来源 %s"
          % (pp.stop_distance / entry * 100, pp.evidence["stop_from"]))
pp = P.plan_prices(51000.0, P.UP, 560.0, 145.0, P.PendingParams(),
                   struct_stop_dist=900.0, struct_target_dist=1500.0,
                   vol5_med=300.0)
print("  新口径同输入：止损 %.4f%%（结构位 900 / 3×300=900 取 max），"
      "来源 %s，R:R %.2f"
      % (pp.stop_distance / 51000.0 * 100, pp.evidence["stop_from"],
         pp.evidence["gross_rr"]))
