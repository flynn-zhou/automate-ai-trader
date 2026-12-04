# -*- coding: utf-8 -*-
"""执行链路诊断：最近 N 笔 + 硬停事件。只读。"""
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "market_trade.db")


def ro(p):
    return sqlite3.connect("file:%s?mode=ro" % p.replace("\\", "/"), uri=True)


def fmt(ms):
    if not ms:
        return "-"
    return time.strftime("%m-%d %H:%M:%S", time.gmtime(int(ms) / 1000 + 8 * 3600))


def cols(con, t):
    try:
        return [r[1] for r in con.execute("PRAGMA table_info(%s)" % t)]
    except sqlite3.Error:
        return []


def main(n=6):
    con = ro(DB)
    con.row_factory = sqlite3.Row
    print("trades 列:", ", ".join(cols(con, "trades")))
    print("orders 列:", ", ".join(cols(con, "orders")))
    print()

    rows = con.execute(
        "SELECT * FROM trades ORDER BY COALESCE(exit_ts, entry_ts) DESC LIMIT ?",
        (n,)).fetchall()
    print("=" * 100)
    print("最近 %d 笔（按平仓时间倒序）" % len(rows))
    print("=" * 100)
    for r in rows:
        d = dict(r)
        print("-" * 100)
        print("#%s %s %s qty=%s" % (d.get("id"), d.get("symbol"),
                                    d.get("side"), d.get("qty")))
        print("  入场 %s @ %s" % (fmt(d.get("entry_ts")), d.get("entry_price")))
        print("  平仓 %s @ %s" % (fmt(d.get("exit_ts")), d.get("exit_price")))
        if d.get("entry_ts") and d.get("exit_ts"):
            print("  持仓 %.1f 分钟"
                  % ((int(d["exit_ts"]) - int(d["entry_ts"])) / 60000.0))
        print("  pnl=%s fee=%s" % (d.get("pnl"), d.get("fee")))
        for k, v in d.items():
            if k in ("id", "symbol", "side", "qty", "entry_ts", "exit_ts",
                     "entry_price", "exit_price", "pnl", "fee"):
                continue
            if v not in (None, ""):
                print("  %s=%s" % (k, v))

    print()
    print("=" * 100)
    print("相关订单（最近 60 条）")
    print("=" * 100)
    for r in con.execute("SELECT * FROM orders ORDER BY ts DESC LIMIT 60"):
        d = dict(r)
        print("%s | %s" % (fmt(d.get("ts")),
                           " | ".join("%s=%s" % (k, v) for k, v in d.items()
                                      if k != "ts" and v not in (None, ""))[:200]))

    print()
    print("=" * 100)
    print("表清单")
    print("=" * 100)
    for t in con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                         "ORDER BY name"):
        cnt = 0
        try:
            cnt = con.execute("SELECT COUNT(*) FROM %s" % t[0]).fetchone()[0]
        except sqlite3.Error:
            pass
        print("  %-28s %d" % (t[0], cnt))
    con.close()


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 6)
