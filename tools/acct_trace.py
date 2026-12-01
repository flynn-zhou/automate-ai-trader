# -*- coding: utf-8 -*-
"""账户回溯：把「一张单 / 一个时间段」在三个来源里串成一条时间线。

## 为什么需要它

09:00 那次事故，排查是这么进行的：先在日志里 grep 到「已撤单 1216238268046」，
再回头找这张单是谁挂的，再找那时候的可用保证金是多少，再找为什么降杠杆
被跳过 —— **四次翻日志，每一次都要重新猜关键词**，而且结论依赖
「我记得那行日志长什么样」。

日志是给人看的，不是给问题回答的。这个工具回答四类问题：

    python tools/acct_trace.py --cid aos_jZE1mQhsfRj4lOo92xqh
        这张单：谁挂的、什么时候、被谁撤的、撤它的理由是什么

    python tools/acct_trace.py --since-all --around 09:00 --date 2026-12-01
        09:00 前后发生了什么（账户事件 + 操作流水 + 归属）

    python tools/acct_trace.py --q cancel_warrant
        哪些撤单被红线拒了、被拒的理由

    python tools/acct_trace.py --seq 1234 --tail 40
        从某条事件往后看 40 条（配合界面上的 [GAP seq a→b] 用）

## 只读

这个工具**不写任何东西**，不开 WAL 写锁以外的动作，可以直接在生产上跑。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

DEFAULT_DB = os.path.join("data", "account.db")


def _connect(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        sys.exit("找不到账户库：%s\n（生产上在 ~/ai-trader/data/account.db；"
                 "第一次启动账户模块后才会生成）" % path)
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _ts(ms) -> str:
    try:
        ms = int(ms or 0)
    except (TypeError, ValueError):
        return "-"
    if not ms:
        return "-"
    # ★ 库里是 UTC 毫秒；这里打印**本地时间**（与生产日志同一时区）。
    #   混用这两个时区曾经让一份事故时间线整体错 8 小时。
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ms / 1000.0))


def _fmt_ev(r) -> str:
    return "#%-6s %s  %-22s %s" % (r["seq"], _ts(r["ts"]), r["kind"],
                                  (r["text"] or "").replace("\n", " ⏎ "))


def cmd_cid(conn, cid: str, tail: int) -> int:
    """一张单的一生：账本 → 事件 → 操作流水。"""
    print("=" * 78)
    print("单据 %s" % cid)
    print("=" * 78)

    row = conn.execute("SELECT * FROM order_ledger WHERE client_id=?",
                       (cid,)).fetchone()
    if row:
        print("\n[账本] 归属=%s  用途=%s  状态=%s" %
              (row["origin"], row["purpose"] or "-", row["status"]))
        print("       %s %s qty=%s 价=%s 止损=%s reduceOnly=%s" % (
            row["side"], row["otype"], row["qty"], row["price"],
            row["stop_price"], "是" if row["reduce_only"] else "否"))
        print("       首次观察 %s / 最近更新 %s" % (_ts(row["created_ts"]),
                                                _ts(row["updated_ts"])))
        if row["thesis_id"]:
            print("       论点 %s" % row["thesis_id"])
    else:
        print("\n[账本] **没有记录** —— 这张单不是系统经网关发出的。")
        print("       按归属规则判为「人工单」，任何撤单都必须有撤单凭证。")

    print("\n[操作流水]")
    ops = conn.execute("SELECT * FROM order_ops WHERE client_id=? ORDER BY id",
                       (cid,)).fetchall()
    if not ops:
        print("   （无）")
    for o in ops:
        stage = {1: "动之前", 2: "动之后"}.get(int(o["stage"] or 0), o["stage"])
        print("   %s %-8s %-16s %s" % (_ts(o["ts"]), stage, o["action"],
                                       (o["detail"] or "")[:110]))

    print("\n[相关事件]（按文本里出现这个 id 找）")
    evs = conn.execute(
        "SELECT * FROM account_events WHERE payload LIKE ? OR text LIKE ?"
        " ORDER BY seq DESC LIMIT ?", ("%" + cid + "%", "%" + cid + "%", tail)
    ).fetchall()
    if not evs:
        print("   （无）")
    for r in reversed(evs):
        print("   " + _fmt_ev(r))
    return 0


def cmd_search(conn, q: str, tail: int) -> int:
    print("=" * 78)
    print("搜索 %r（事件文本 + payload）" % q)
    print("=" * 78)
    rows = conn.execute(
        "SELECT * FROM account_events WHERE text LIKE ? OR payload LIKE ?"
        " ORDER BY seq DESC LIMIT ?",
        ("%" + q + "%", "%" + q + "%", tail)).fetchall()
    if not rows:
        print("（无匹配）")
    for r in reversed(rows):
        print(_fmt_ev(r))
    return 0


def cmd_around(conn, day: str, hhmm: str, span_min: int) -> int:
    """某一刻前后 N 分钟的全部事件（按本地时间）。"""
    try:
        base = time.mktime(time.strptime("%s %s" % (day, hhmm), "%Y-%m-%d %H:%M"))
    except ValueError:
        sys.exit("时间格式：--date 2026-12-01 --around 09:00")
    lo = int((base - span_min * 60) * 1000)
    hi = int((base + span_min * 60) * 1000)
    print("=" * 78)
    print("%s %s 前后 %d 分钟（本地时间）" % (day, hhmm, span_min))
    print("=" * 78)
    rows = conn.execute(
        "SELECT * FROM account_events WHERE ts BETWEEN ? AND ? ORDER BY seq",
        (lo, hi)).fetchall()
    if not rows:
        print("（这段没有任何事件）")
        print("★ 空的也要当证据看：如果账户模块当时在跑，那么「没有任何事件」")
        print("  本身就是结论 —— 而不是「没查」。")
    for r in rows:
        print(_fmt_ev(r))
    return 0


def cmd_seq(conn, seq: int, tail: int) -> int:
    rows = conn.execute("SELECT * FROM account_events WHERE seq>=? ORDER BY seq"
                        " LIMIT ?", (seq, tail)).fetchall()
    print("=" * 78)
    print("从 #%d 起 %d 条" % (seq, tail))
    print("=" * 78)
    for r in rows:
        print(_fmt_ev(r))
    if rows:
        gap = [r["seq"] for r in rows]
        missing = [s for s in range(gap[0], gap[-1] + 1) if s not in set(gap)]
        if missing:
            print("\n[GAP] 区间内缺 %d 个 seq：%s" % (len(missing), missing[:20]))
            print("      事件是先落库再广播的，所以库里缺 = 当时根本没产生，")
            print("      而不是「推送丢了」。这两件事必须分清。")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="账户事件/单据回溯（只读）")
    ap.add_argument("--db", default=DEFAULT_DB, help="账户库路径")
    ap.add_argument("--cid", help="按 client_id 追溯一张单的一生")
    ap.add_argument("--q", help="按关键字搜索事件")
    ap.add_argument("--seq", type=int, help="从某个 seq 往后看")
    ap.add_argument("--around", help="时刻 HH:MM（配合 --date）")
    ap.add_argument("--date", help="日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--span", type=int, default=10, help="前后多少分钟，默认 10")
    ap.add_argument("--tail", type=int, default=40, help="最多显示多少条")
    a = ap.parse_args(argv)

    conn = _connect(a.db)
    try:
        if a.cid:
            return cmd_cid(conn, a.cid, a.tail)
        if a.q:
            return cmd_search(conn, a.q, a.tail)
        if a.seq is not None:
            return cmd_seq(conn, a.seq, a.tail)
        if a.around:
            day = a.date or time.strftime("%Y-%m-%d")
            return cmd_around(conn, day, a.around, a.span)
        ap.print_help()
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
