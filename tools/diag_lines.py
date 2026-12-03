#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""确认生产 book 里趋势闸要的那两条线到底在不在。

`_build` 里写着：trend is None → return None, "no_trend_line"。
所以线缺了这三种形态**根本产不出计划**。但生产一直在产计划，
说明线一定在 —— 需要确认它在**哪个库/哪个 key**，否则以后会误判。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

ROOT = os.environ.get("BT_ROOT", "/home/cryptobot/ai-trader")
KB = os.path.join(ROOT, "data", "kbar.db")


def ts(v):
    v = int(v or 0)
    return "-" if v <= 0 else time.strftime("%m-%d %H:%M",
                                            time.localtime(v / 1000))


def main():
    c = sqlite3.connect("file:%s?mode=ro" % KB, uri=True)
    print("=== 趋势闸要的线 ===")
    for k in ("ema20@15m", "ema50@15m", "ema144@15m",
              "ema20@5m", "ema50@5m", "ema20@30m"):
        row = c.execute(
            "SELECT COUNT(*), MAX(ts) FROM kbar_line WHERE line_key=?",
            (k,)).fetchone()
        print("  %-14s %8d 条   最新 ts=%s (%s)"
              % (k, row[0], row[1], ts(row[1])))
    print("\n=== 所有含 15m 的 line_key ===")
    for r in c.execute("SELECT line_key, COUNT(*), MAX(ts) FROM kbar_line "
                       "WHERE line_key LIKE '%15m%' GROUP BY line_key"):
        print("  %-20s %8d  最新=%s" % (r[0], r[1], ts(r[2])))
    print("\n=== 所有 line_key 全量（按条数）===")
    for r in c.execute("SELECT line_key, COUNT(*) FROM kbar_line "
                       "GROUP BY line_key ORDER BY 2 DESC"):
        print("  %-24s %8d" % (r[0], r[1]))
    c.close()


if __name__ == "__main__":
    sys.exit(main())
