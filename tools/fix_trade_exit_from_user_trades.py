# -*- coding: utf-8 -*-
"""用交易所 userTrades 回补一笔「出场价未知」的成交（2026-12-09）。

背景：12-09 01:15 那笔 15m反包K 做空（trades#129）平仓时没拿到成交价，
账本 exit_price=0 按入场价占位、pnl_net 只记了手续费 -0.509，
而交易所真实净亏约 -7.10U。这一行会把所有胜率/期望统计都稀释掉。

为什么必须从交易所拿：只有交易所知道真实成交价。用 K 线推测「大概在
止损附近」是猜不是事实。本仓库的纪律是「价未知就说价未知」，所以补账
也只能补真实成交价，且每一步都要能被复核。

★ 字段名以 live.py:899 的归一化结果为准（ts / order_id / realized_pnl），
  不是币安原始返回的 time / orderId / realizedPnl —— 这里踩过一次坑。
★ 费用口径：账本 `fee` 已经含入场手续费，所以净盈亏 = 交易所 realizedPnl
  − 入场费 − 平仓费，不能只减平仓费（那样会少算一半）。

用法（默认 dry-run，只看证据不写库）：
    python tools/fix_trade_exit_from_user_trades.py --trade-id 129
    python tools/fix_trade_exit_from_user_trades.py --trade-id 129 --apply

★ --apply 前会把两张表备份成 .bak-backfill-<时间戳>。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader import config as CFG                  # noqa: E402
from ai_trader.exchange.live import LiveExecutor     # noqa: E402

TRADE_DB = os.path.join(ROOT, "data", "market_trade.db")
PEND_DB = os.path.join(ROOT, "data", "market_pending.db")
TOL = 1e-9


def fmt_ms(v):
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(int(v) / 1000.0))
    except Exception:
        return str(v)


def load_trade(tid):
    con = sqlite3.connect("file:%s?mode=ro" % TRADE_DB, uri=True)
    con.row_factory = sqlite3.Row
    try:
        r = con.execute("SELECT * FROM trades WHERE id=?", (int(tid),)).fetchone()
    finally:
        con.close()
    return dict(r) if r else None


def legs(rows, ts, side, qty, win):
    """取某一侧、某一时刻附近、合计数量等于 qty 的成交腿。"""
    near = [r for r in rows
            if r["side"] == side and abs(r["ts"] - ts) <= win]
    if not near:
        return []
    tot = sum(r["qty"] for r in near)
    if abs(tot - qty) > TOL:
        return []
    return near


def vwap(rs):
    q = sum(r["qty"] for r in rs)
    return sum(r["price"] * r["qty"] for r in rs) / q, q


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trade-id", type=int, required=True)
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--window-min", type=int, default=30)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    tr = load_trade(args.trade_id)
    if not tr:
        print("找不到 trades#%d" % args.trade_id)
        return 2
    side = str(tr.get("side") or "")
    qty = abs(float(tr.get("qty") or 0))
    entry_ts = int(tr.get("entry_ts") or 0)
    exit_ts = int(tr.get("exit_ts") or 0)
    print("trades#%d %s %s qty=%.6f" % (tr["id"], side, tr.get("symbol"), qty))
    print("  账本 入场 %s @%.2f ／ 出场 %s @%.2f known=%s pnl_net=%s"
          % (fmt_ms(entry_ts), float(tr.get("entry_price") or 0),
             fmt_ms(exit_ts), float(tr.get("exit_price") or 0),
             tr.get("exit_price_known"), tr.get("pnl_net")))
    if not exit_ts:
        print("这笔没有 exit_ts（还持仓中），不补")
        return 2

    cfg = CFG.load()
    ex = LiveExecutor(None, cfg, cfg.trading.api_key, cfg.trading.api_secret,
                      proxy=cfg.market.http_proxy)
    try:
        rows = asyncio.run(ex.user_trades(days_back=args.days))
    finally:
        try:
            asyncio.run(ex.close())
        except Exception:
            pass
    print("userTrades 取回 %d 笔" % len(rows))
    if not rows:
        print("交易所没给成交，无法补账（保持价未知才是对的）")
        return 1

    win = args.window_min * 60 * 1000
    close_side = "BUY" if side == "short" else "SELL"
    open_side = "SELL" if side == "short" else "BUY"
    cl = legs(rows, exit_ts, close_side, qty, win)
    op = legs(rows, entry_ts, open_side, qty, win)
    for tag, rs in (("入场", op), ("平仓", cl)):
        if not rs:
            print("  %s腿：没找到合计 %.6f 的 %s 成交" % (tag, qty, 
                                                  (open_side if tag == "入场" else close_side)))
            continue
        for r in rs:
            print("  %s腿 %s %-4s price=%.2f qty=%.6f rp=%+.4f comm=%.4f oid=%s"
                  % (tag, fmt_ms(r["ts"]), r["side"], r["price"], r["qty"],
                     r["realized_pnl"], r["commission"], r["order_id"]))
    if not cl:
        print()
        print("没找到匹配的平仓成交 —— 不臆造价格，保持 exit_price_known=0")
        return 1

    px, _ = vwap(cl)
    rp = sum(r["realized_pnl"] for r in cl)
    fee_close = sum(r["commission"] for r in cl)
    fee_open = sum(r["commission"] for r in op) if op else float(tr.get("fee") or 0)
    fee_total = fee_open + fee_close
    net = rp - fee_total
    epx = vwap(op)[0] if op else float(tr.get("entry_price") or 0)
    print()
    print("== 结论（交易所事实）==")
    print("  真实入场价 = %.2f （账本 %.2f，差 %+.2f）"
          % (epx, float(tr.get("entry_price") or 0),
             epx - float(tr.get("entry_price") or 0)))
    print("  真实出场价 = %.2f （账本 %.2f，差 %+.2f）"
          % (px, float(tr.get("exit_price") or 0),
             px - float(tr.get("exit_price") or 0)))
    print("  交易所 realizedPnl = %+.4f" % rp)
    print("  手续费 入场 %.4f + 平仓 %.4f = %.4f" % (fee_open, fee_close, fee_total))
    print("  净盈亏 = %+.4f （账本 %s，差 %+.4f）"
          % (net, tr.get("pnl_net"), net - float(tr.get("pnl_net") or 0)))

    if not args.apply:
        print("[dry-run] 未写库。确认无误再加 --apply")
        return 0

    ts = time.strftime("%Y%m%d-%H%M%S")
    for p in (TRADE_DB, PEND_DB):
        if os.path.exists(p):
            shutil.copyfile(p, p + ".bak-backfill-" + ts)
            print("备份 -> %s.bak-backfill-%s" % (p, ts))
    reason = ("userTrades 回补：交易所真实成交 %d 腿→出场 %.2f，净 %+.4f"
              % (len(cl), px, net))
    con = sqlite3.connect(TRADE_DB)
    try:
        con.execute("UPDATE trades SET entry_price=?, exit_price=?, exit_price_known=1,"
                    " pnl_gross=?, fee=?, pnl_net=?, close_reason=? WHERE id=?",
                    (epx, px, rp, fee_total, net, reason, int(args.trade_id)))
        con.commit()
    finally:
        con.close()
    print("已更新 trades#%d：入场 %.2f 出场 %.2f 净 %+.4f"
          % (args.trade_id, epx, px, net))
    return 0


if __name__ == "__main__":
    sys.exit(main())