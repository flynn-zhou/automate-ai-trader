# -*- coding: utf-8 -*-
"""作废账本幽灵行（同一笔仓被记成两行）。

## 判据（与 tools/audit_duplicate_trades.py 完全一致）

一组 trades 行，若 **除 entry_ts / id 外逐字段相同**
（symbol / side / qty / entry_price / exit_ts / exit_price），
则其中**至少有一行是幽灵** —— 两笔独立的真实持仓不可能以完全相同的
价格各成交一次、再以完全相同的价格和相同时刻平掉，不需要再问交易所。

保留 `entry_ts` 最早的那一行当真身：接管/补记只会**迟到**，不会早到。

## 已确认的生产实例（2026-12-04 只读扫描）

    #37/#39  long  0.010  60758.35 → 60758.35  各 net -0.1215
    #59/#60  short 0.020  59640.00 → 59640.00  各 net -0.2386
    #65/#67  long  0.015  59715.00 → 59715.00  各 net  0.0000
    #76/#77  long  0.113  56070.80 → 56070.80  各 net -1.2672

每组多记一次同一笔亏损 → 账面净盈亏被**高估亏损 1.6273 U**，
笔数虚增 4 笔（0 盈亏行在胜率里算负）。

## 纪律

  · 默认 **dry-run**，必须显式 `--apply` 才写。
  · `--apply` 前**强制备份**（sqlite 在线备份 API，不是文件拷贝 ——
    服务正在写库，直接 cp 可能拿到半页）。
  · 删除是**物理删行**，不是置零：置零后那些行仍被统计成"交易"，
    笔数与胜率还是错的。
  · 每一行删之前把完整内容写进审计日志 `--journal`，可据此恢复。
  · 不删 #52/#53、#57/#58 那类——它们平仓价不同，是**真的分两笔**。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_duplicate_trades import scan, _cst        # noqa: E402


def backup(con, db_path: str) -> str:
    """用 sqlite 在线备份 API 做一致性备份（服务在写库时也安全）。"""
    dst = "%s.bak-ghost-%s" % (db_path,
                               time.strftime("%Y%m%d-%H%M%S",
                                             time.localtime()))
    out = sqlite3.connect(dst)
    with out:
        con.backup(out)
    out.close()
    return dst


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/market_trade.db")
    ap.add_argument("--apply", action="store_true", help="真删（默认只看）")
    ap.add_argument("--journal", default="", help="审计日志路径（jsonl）")
    args = ap.parse_args()
    if not os.path.exists(args.db):
        print("库不存在：%s" % args.db)
        return 2

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    hits = [(k, v) for k, v in scan(con)
            if any(int(x["exit_ts"] or 0) for x in v)]

    plan = []          # [(keep_row, [drop_row...])]
    for _key, rows in hits:
        keep = min(rows, key=lambda r: int(r["entry_ts"] or 0))
        drops = [r for r in rows if r["id"] != keep["id"]]
        if drops:
            plan.append((keep, drops))

    n_drop = sum(len(d) for _, d in plan)
    print("=" * 78)
    print("幽灵组 %d 组 → 保留 %d 行、作废 %d 行"
          % (len(plan), len(plan), n_drop))
    print("=" * 78)
    lost = 0.0
    for keep, drops in plan:
        print("\n  保留 #%-3d entry %s @%.2f net%+.4f"
              % (keep["id"], _cst(keep["entry_ts"]),
                 float(keep["entry_price"] or 0),
                 float(keep["pnl_net"] or 0)))
        for d in drops:
            lost += float(d["pnl_net"] or 0)
            print("  作废 #%-3d entry %s net%+.4f  ← 同一笔的重复行"
                  % (d["id"], _cst(d["entry_ts"]),
                     float(d["pnl_net"] or 0)))
    print("\n作废行合计净盈亏 %+.4f U —— 这部分目前被**重复计入**了账面"
          % lost)

    if not args.apply:
        print("\n[dry-run] 未写库。加 --apply 执行（会先自动备份）。")
        return 0

    dstdb = backup(con, args.db)
    print("\n已备份 → %s" % dstdb)

    journal = args.journal or "%s.ghost-%s.jsonl" % (
        args.db, time.strftime("%Y%m%d-%H%M%S", time.localtime()))
    n = 0
    with open(journal, "w", encoding="utf-8") as jf:
        try:
            con.execute("BEGIN IMMEDIATE")
            for keep, drops in plan:
                for d in drops:
                    rec = {k: d[k] for k in d.keys()}
                    rec["_reason"] = ("幽灵行：与 #%d 除 entry_ts 外逐字段相同"
                                      % keep["id"])
                    jf.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    con.execute("DELETE FROM trades WHERE id=?", (d["id"],))
                    n += 1
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    print("已作废 %d 行，审计日志 → %s" % (n, journal))

    left = con.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    print("trades 现有 %d 行；账面净盈亏合计 %+.4f U"
          % (left, float(con.execute(
              "SELECT COALESCE(SUM(pnl_net),0) FROM trades").fetchone()[0])))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
