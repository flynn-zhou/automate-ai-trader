#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核实：11:00 那笔 long 0.107 是被止盈/止损平掉的，还是重启弄丢的？"""
import sqlite3
import time

TD = "/home/cryptobot/ai-trader/data/market_trade.db"
PD = "/home/cryptobot/ai-trader/data/market_pending.db"


def ts(v):
    return "-" if not v else time.strftime("%m-%d %H:%M:%S", time.localtime(int(v) / 1000))


c = sqlite3.connect("file:%s?mode=ro" % TD, uri=True)
c.row_factory = sqlite3.Row
p = sqlite3.connect("file:%s?mode=ro" % PD, uri=True)
p.row_factory = sqlite3.Row

print("=== trades 今天的实盘单 ===")
for r in c.execute(
        "SELECT id, side, qty, entry_ts, entry_price, exit_ts, exit_price, "
        "pnl_net, close_reason, open_reason FROM trades "
        "WHERE entry_ts > ? ORDER BY entry_ts DESC LIMIT 6",
        (int(time.time() * 1000) - 86400_000,)):
    d = dict(r)
    print("  #%s %-4s qty=%-8s entry %s @ %-9s" %
          (d["id"], d["side"], d["qty"], ts(d["entry_ts"]), d["entry_price"]))
    print("       exit %s @ %-9s  pnl=%-9s  %s | %s"
          % (ts(d["exit_ts"]), d["exit_price"], d["pnl_net"],
             str(d["open_reason"] or "")[:22], str(d["close_reason"] or "")[:40]))

print("\n=== live_rounds 今天 ===")
for r in c.execute(
        "SELECT round_key, side, qty, entry_ts, entry_price, exit_ts, exit_price, "
        "net, n_fills, source FROM live_rounds WHERE entry_ts > ? "
        "ORDER BY entry_ts DESC LIMIT 6",
        (int(time.time() * 1000) - 86400_000,)):
    d = dict(r)
    print("  %s %-4s qty=%-8s entry %-10s exit %s @ %-10s net=%-9s fills=%s %s"
          % (ts(d["entry_ts"]), d["side"], d["qty"], d["entry_price"],
             ts(d["exit_ts"]), d["exit_price"], d["net"], d["n_fills"],
             str(d["source"] or "")[:12]))

print("\n=== working_orders 今天 ===")
for r in c.execute(
        "SELECT client_order_id, side, otype, qty, executed_qty, price, status, "
        "exchange_order_id, created_ts, updated_ts, note FROM working_orders "
        "WHERE created_ts > ? ORDER BY created_ts DESC LIMIT 8",
        (int(time.time() * 1000) - 86400_000,)):
    d = dict(r)
    print("  %s %-4s %-12s qty=%-7s exec=%-7s %-10s ex=%s"
          % (ts(d["created_ts"]), d["side"], d["otype"], d["qty"],
             d["executed_qty"], d["status"], (d["exchange_order_id"] or "")[:14]))
    if d["note"]:
        print("        %s" % str(d["note"])[:130])

print("\n=== risk_events 今天 ===")
for r in c.execute(
        "SELECT ts, kind, substr(message,1,120) m FROM risk_events "
        "WHERE ts > ? ORDER BY ts DESC LIMIT 12",
        (int(time.time() * 1000) - 86400_000,)):
    print("  %s %-28s %s" % (ts(r["ts"]), str(r["kind"])[:28], str(r["m"])[:110]))

print("\n=== pending_theses 今天 ===")
for r in p.execute(
        "SELECT thesis_id, direction, state, order_price, stop_price, target_price, "
        "updated_ts, filled_ts, exit_ts, net_r, note FROM pending_theses "
        "WHERE updated_ts > ? ORDER BY updated_ts DESC LIMIT 6",
        ((int(time.time() * 1000) - 86400_000) * 1000,)):
    d = dict(r)
    print("  %s %-9s %-5s ep=%-9s sp=%-9s tp=%-9s fill=%s exit=%s r=%s"
          % (ts(d["updated_ts"]), d["state"], d["direction"], d["order_price"],
             d["stop_price"], d["target_price"], ts(d["filled_ts"]),
             ts(d["exit_ts"]), d["net_r"]))
    if d["note"]:
        print("        %s" % str(d["note"])[:130])
c.close()
p.close()
