# -*- coding: utf-8 -*-
"""只读审计：找账本里「同一笔仓被记成两行」的幽灵。

## 为什么需要它

HALT-3 的六组重复分散在四种病灶里，其中两种（HALT3-B / HALT3-D）
长得一模一样：**同一次接管被记了两行**，症状是

    side / qty / entry_price / exit_price / pnl_net / exit_ts **全同**，
    只有 entry_ts 差十几分钟到半小时。

两笔**独立**的真实持仓不可能以完全相同的价格各成交一次，再以完全相同
的价格和相同的时刻平掉 —— 所以「除 entry_ts 外逐字段相同」就是幽灵的
充分证据，不需要再问交易所。

生产已确认两例：trades #76/#77、#59/#60（HALT3-B 并发接管），
以及 #65/#67（RESTART-1 只改了 reason、没删行，把两行都标成
「此量从未存在」，其中一行其实有真实成交）。

## 纪律

  · **只读**。这个脚本不写库、不加锁、不改任何一行 ——
    删幽灵是破坏性账本操作，必须人看过候选再决定。
  · 用「报价精度」比较价格：交易所价格有浮点尾巴
    （59715.00000000001 与 59715 是同一个价），按 1e-6 相对精度归并。
  · 分组键不含 entry_ts 与 id —— 它们正是我们要区分的东西。

用法：
  python tools/audit_duplicate_trades.py                 # 默认库
  python tools/audit_duplicate_trades.py --db X.db
  python tools/audit_duplicate_trades.py --all           # 连已平/未平都看
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

DEFAULT_DB = "data/market_trade.db"
PX_EPS = 1e-6          # 价格归并精度（相对）
QTY_EPS = 1e-9


def _px(v) -> float:
    """把价格归并到可比较的整数刻度，避免浮点尾巴拆散同一组。"""
    try:
        return round(float(v or 0.0) / PX_EPS) * PX_EPS
    except (TypeError, ValueError):
        return 0.0


def _cst(ms) -> str:
    try:
        return time.strftime("%m-%d %H:%M:%S", time.gmtime(int(ms) / 1000))
    except (TypeError, ValueError, OSError):
        return "?"


def scan(con):
    """返回 [(key, [row...]), ...] —— 每组里除 entry_ts/id 外都相同。"""
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT id, symbol, side, qty, entry_ts, entry_price, exit_ts,"
        " exit_price, pnl_net, close_reason, origin FROM trades"
        " ORDER BY id").fetchall()
    groups = {}
    for r in rows:
        key = (str(r["symbol"] or ""), str(r["side"] or "").lower(),
               round(float(r["qty"] or 0.0) / QTY_EPS) * QTY_EPS,
               _px(r["entry_price"]), int(r["exit_ts"] or 0),
               _px(r["exit_price"]))
        groups.setdefault(key, []).append(r)
    return [(k, v) for k, v in sorted(groups.items(),
                                      key=lambda kv: kv[1][0]["id"])
            if len(v) > 1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--all", action="store_true",
                    help="包含未平仓（exit_price 为空）的分组")
    args = ap.parse_args()
    if not os.path.exists(args.db):
        print("库不存在：%s" % args.db)
        return 2

    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    hits = scan(con)
    if not args.all:
        hits = [(k, v) for k, v in hits if any(int(x["exit_ts"] or 0)
                                               for x in v)]

    n_extra = sum(len(v) - 1 for _, v in hits)
    print("=" * 78)
    print("幽灵候选：%d 组，多出 %d 行（每组应只有 1 行是真的）"
          % (len(hits), n_extra))
    print("=" * 78)
    for key, v in hits:
        _sym, _side, _qty, _ep, _xts, _xp = key
        print()
        print("%s %-5s %.6f  入 %-10.2f 出 %-10.2f  平仓时刻 %s"
              % (_sym, _side, _qty, _ep, _xp, _cst(_xts)))
        for r in v:
            print("   #%-4d entry %s @%-10.2f  net%+9.4f  %-8s %s"
                  % (r["id"], _cst(r["entry_ts"]), float(r["entry_price"] or 0),
                     float(r["pnl_net"] or 0), str(r["origin"] or "-"),
                     str(r["close_reason"] or "")[:38]))
        # 谁最可能是真身：entry_ts 最早的那个（接管只会迟到，不会早到）
        first = min(v, key=lambda r: int(r["entry_ts"] or 0))
        print("   → 最可能是真身：#%d（entry_ts 最早）" % first["id"])

    if not hits:
        print("\n没有发现幽灵。")
    else:
        print()
        print("以上仅为**只读**报告。删行请先备份：")
        print("  cp %s %s.bak-<日期>" % (args.db, args.db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
