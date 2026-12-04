# -*- coding: utf-8 -*-
"""核查：observation_reject 的正期望是不是虚的（没成交却在记账）。只读。"""
import os
import sys
import collections

ROOT = "/home/cryptobot/ai-trader"
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B                      # noqa: E402
import bt_zero_decomp as ZD                 # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading import thesis as T         # noqa: E402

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
params = _B.structural_prod_params()
plans, _ = P.detect_all(ctx, params, require_window=True, include_mirror=True)

print("计划 %d 条，逐条看是否真的成交过" % len(plans))
tally = collections.Counter()
gross_by = collections.defaultdict(list)
for pl in plans:
    try:
        start = ZD.resolve_start(ts15, pl, "15m")
        th = P.to_thesis(pl, params=params)
        res = T.run(th, bars15, book, start_at=start, entry_bars=bars5,
                    claim_on_entry=bool(getattr(pl, "claim_on_entry", False)))
    except Exception:
        continue
    close = why = None
    for a in res.actions:
        if a.kind == "close" and a.price is not None:
            close, why = float(a.price), (a.reason or "")
    if close is None:
        continue
    entry = float(pl.order_price)
    risk = abs(entry - float(pl.stop_price))
    if risk <= 0:
        continue
    sign = 1.0 if str(pl.direction).upper() in (T.UP, "UP") else -1.0
    gross = (close - entry) * sign / risk
    filled = getattr(res, "filled_price", None)
    tag = (why or "?") + ("|已成交" if filled else "|未成交")
    tally[tag] += 1
    gross_by[why or "?"].append((gross, bool(filled)))

print()
print("%-38s %6s %8s %8s" % ("平仓原因｜是否成交", "n", "期望R", "合计R"))
for k in sorted(tally, key=lambda x: -tally[x]):
    why = k.split("|")[0]
    gs = [g for g, f in gross_by[why]
          if (k.endswith("已成交") and not k.endswith("未成交")) == f]
    if not gs:
        continue
    print("%-38s %6d %8.3f %8.1f"
          % (k, len(gs), sum(gs) / len(gs), sum(gs)))

print()
print("=== 只看**真正成交过**的单子（这才是实盘会发生的）===")
tot = []
for why, pairs in gross_by.items():
    f = [g for g, fl in pairs if fl]
    if not f:
        continue
    tot.extend(f)
    print("  %-30s n=%-4d 期望 %+.3f R" % (why, len(f), sum(f) / len(f)))
if tot:
    print("  %-30s n=%-4d 期望 %+.3f R  合计 %+.1f R"
          % ("【全部已成交】", len(tot), sum(tot) / len(tot), sum(tot)))
n_unfilled = sum(1 for pairs in gross_by.values() for g, fl in pairs if not fl)
print()
print("未成交却记了盈亏的单子：%d 条（这些 R 不是实盘能拿到的）" % n_unfilled)
