# -*- coding: utf-8 -*-
"""回补历史 trades 的 MFE/MAE（ERM-A3 的历史部分）。

为什么需要
----------
`trades.mfe/mae` 一直是 0：内存里的 `best/worst` 从**不落库**，
而平仓时那条路径传的是 `mfe_mae=False`。于是「这笔出场是不是太早」
这个最核心的问题，账本永远答不了 —— 而这正是用户最初问的那句
「差一点到止盈，我们能学到什么」。

为什么不用 best/worst 而用行情重算
--------------------------------
持仓中途重启过（11-27 那单重启两次），`best/worst` 会从入场价重来，
记出来的 MFE 比真值小一大截。按**官方 1m** 回算则与重启无关。

用法
----
    python tools/backfill_mfe_mae.py                # dry-run，默认
    python tools/backfill_mfe_mae.py --apply
    python tools/backfill_mfe_mae.py --apply --limit 20
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.market import official as _off           # noqa: E402

DEFAULT_DB = os.path.join(ROOT, "data", "market_trade.db")
M1 = 60_000


def ts8(ms):
    return time.strftime("%m-%d %H:%M", time.gmtime(ms / 1000 + 8 * 3600))


def main() -> int:
    ap = argparse.ArgumentParser(description="回补 MFE/MAE")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    rows = list(con.execute(
        "SELECT id, side, qty, entry_ts, entry_price, exit_ts, exit_price,"
        " stop_price, COALESCE(mfe, 0) AS mfe, COALESCE(mae, 0) AS mae"
        " FROM trades WHERE exit_ts IS NOT NULL AND entry_ts IS NOT NULL"
        "   AND (mfe IS NULL OR mae IS NULL OR ABS(mfe) < 1e-12)"
        " ORDER BY id DESC LIMIT ?", (args.limit,)))
    print("=== 待补 MFE/MAE：%d 笔 ===" % len(rows))
    if not rows:
        return 0

    now = int(time.time() * 1000)
    fixed = 0
    for r in rows:
        tid = int(r["id"])
        e_ts, x_ts = int(r["entry_ts"]), int(r["exit_ts"])
        entry = float(r["entry_price"] or 0.0)
        if entry <= 0 or x_ts <= e_ts:
            continue
        try:
            raw = _off.fetch_range(_off.DEFAULT_FAPI, args.symbol, "1m",
                                   e_ts, end_ms=x_ts)
            bars = [g for g in (_off.parse_ohlcv(x, M1, now_ms=now)
                                for x in (raw or [])) if g is not None]
        except Exception as e:                                # noqa: BLE001
            print("  #%-4d 取行情失败：%s" % (tid, e))
            continue
        if not bars:
            print("  #%-4d 无行情，跳过" % tid)
            continue
        hi = max(float(b[2]) for b in bars)
        lo = min(float(b[3]) for b in bars)
        d = -1.0 if str(r["side"]).lower() == "short" else 1.0
        # ★ 口径夹紧（与 `live_ledger` 的定案一致：mfe 为正、mae 为负）。
        #   直算会出现 mfe < 0（价格从没朝有利方向走过）、mae > 0
        #   （价格从没朝不利方向走过）—— 那是「没有这一段」，不是负的偏移。
        #   实测 #31 MFE 直算 -106、#38 MAE 直算 +13.19，都属这一类。
        mfe = max(0.0, round((hi - entry) * d if d > 0
                             else (lo - entry) * d, 6))
        mae = min(0.0, round((lo - entry) * d if d > 0
                             else (hi - entry) * d, 6))
        stop = float(r["stop_price"] or 0.0)
        r_dist = abs(entry - stop) if stop else 0.0
        print("  #%-4d %-5s %.2f  最低 %.2f 最高 %.2f → MFE %+.4f (%+.2fR)"
              " MAE %+.4f (%+.2fR)"
              % (tid, r["side"], entry, lo, hi, mfe,
                 mfe / r_dist if r_dist else 0, mae,
                 mae / r_dist if r_dist else 0))
        if args.apply:
            con.execute("UPDATE trades SET mfe=?, mae=? WHERE id=?",
                        (mfe, mae, tid))
            fixed += 1

    if args.apply:
        con.commit()
        print("\n已补 %d 笔。" % fixed)
    else:
        print("\n[dry-run] 未写库。加 --apply 执行。")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
