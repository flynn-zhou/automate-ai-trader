# -*- coding: utf-8 -*-
"""部署验收之二：生产 detect_all 出来的计划，evidence 里是不是新口径。只读。"""
import os
import sys
import collections

ROOT = "/home/cryptobot/ai-trader"
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B                      # noqa: E402
import bt_zero_decomp as ZD                 # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402

DB = os.path.join(ROOT, "data/kbar.db")
RDB = os.path.join(ROOT, "data/market_range.db")
bars5 = ZD.load_evolution(DB, ZD.M5)
bars15 = ZD.load_evolution(DB, ZD.M15)
bars1h = ZD.load_1h(RDB)
tags = ZD.load_tags(RDB)
vols = ZD.load_h1_vols(DB)
book = ZD.load_book(DB)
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
params = P.PendingParams()
plans, stats = P.detect_all(ctx, params, require_window=False,
                           include_mirror=True)
print("detect_all 产出 %d 条计划（require_window=False，只为验证定价留痕）"
      % len(plans))

if not plans:
    print("⚠ 没有计划")
    sys.exit(0)

pricing = collections.Counter()
stopfrom = collections.Counter()
targetfrom = collections.Counter()
stops = []
levs = []
missing = 0
for pl in plans:
    ev = pl.evidence or {}
    pp = ev.get("price_plan") or {}
    pricing[pp.get("pricing")] += 1
    stopfrom[pp.get("stop_from")] += 1
    targetfrom[pp.get("target_from")] += 1
    if pp.get("vol5_median") is None:
        missing += 1
    risk = abs(float(pl.order_price) - float(pl.stop_price))
    if risk > 0:
        stops.append(risk / float(pl.order_price) * 100.0)
        levs.append(1.0 / (2.5 * risk / float(pl.order_price) + 0.005))

stops.sort()
levs.sort()
print()
print("evidence.pricing     :", dict(pricing))
print("evidence.stop_from   :", dict(stopfrom))
print("evidence.target_from :", dict(targetfrom))
print("vol5_median 缺失     : %d / %d" % (missing, len(plans)))
print()
print("止损 %% ：p10 %.4f / 中位 %.4f / p90 %.4f / max %.4f"
      % (stops[len(stops) // 10], stops[len(stops) // 2],
         stops[len(stops) * 9 // 10], stops[-1]))
print("杠杆   ：p10 %.1f / 中位 %.1f / p90 %.1f / max %.1f"
      % (levs[len(levs) // 10], levs[len(levs) // 2],
         levs[len(levs) * 9 // 10], levs[-1]))
print()
n_old = sum(1 for s in stops if abs(s - 0.2106) < 0.01)
print("止损落在旧口径值 0.2106%%±0.01 的条数：%d / %d" % (n_old, len(stops)))
print("★ 若这个数≈全部，说明还在走走旧口径；≈0 说明新口径生效。")
print()
print("抽样 5 条：")
for pl in plans[:5]:
    pp = (pl.evidence or {}).get("price_plan") or {}
    print("  %-26s %-5s 入场 %.2f 止损 %.2f (%.4f%%) 目标 %.2f  "
          "来源=%s/%s 波动=%s"
          % (pl.kind[:26], str(pl.direction), pl.order_price, pl.stop_price,
             abs(pl.order_price - pl.stop_price) / pl.order_price * 100,
             pl.target_price, pp.get("stop_from"), pp.get("target_from"),
             pp.get("vol5_median")))
