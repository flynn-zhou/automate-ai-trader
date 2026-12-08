# -*- coding: utf-8 -*-
"""连赢影子拦截观测的判定工具。

用法：
    python tools/streak_shadow_report.py
    python tools/streak_shadow_report.py --shadow data/streak_shadow.db
    python tools/streak_shadow_report.py --trade data/market_trade.db --min-n 30

先回填再报告：影子事件是靠 trades.thesis_id 前缀关联真实成交的，
所以每次看之前先跑一遍回填，免得「已平仓但影子表还显示没结论」。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import streak_shadow as SS      # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--shadow", default=os.path.join("data", SS.SHADOW_DB_NAME))
    ap.add_argument("--trade", default=os.path.join("data", SS.TRADE_DB_NAME))
    ap.add_argument("--min-n", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    now = int(time.time() * 1000)
    filled = SS.backfill(args.trade, args.shadow, now)
    rep = SS.report(args.shadow, min_n=args.min_n)

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0

    print("影子库: %s" % args.shadow)
    print("本次回填: %d 条" % filled)
    print("事件总数: %d，未结论: %d"
          % (rep["total"], rep["unsettled"]))
    it = rep.get("intercepted") or {}
    if it.get("n"):
        print("已结论 %d 次: 赢 %d (%.0f%%)  每单真实盈亏均值 %+.2f"
              % (it["n"], it["wins"], it["win_rate"] * 100, it["mean_pnl"]))
    else:
        print("已结论 0 次 —— 还没有一笔被记的事件真正平仓")
    print("判定: %s" % rep["verdict"])

    if os.path.exists(args.shadow):
        con = sqlite3.connect(args.shadow)
        try:
            rows = con.execute(
                "SELECT kind, direction, bar_ts, entry_basis, outcome,"
                " pnl_net, created_ms FROM streak_shadow_events"
                " ORDER BY created_ms DESC LIMIT 15").fetchall()
        finally:
            con.close()
        if rows:
            print()
            print("最近 15 条事件:")
            for k, d, ts, basis, outc, pnl, _c in rows:
                print("  %s %-4s %-28s %-10s %-5s %s"
                      % (time.strftime("%m-%d %H:%M", time.localtime(ts / 1000.0)),
                         d, k, basis, outc or "待平",
                         ("%+.2f" % pnl) if pnl is not None else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())