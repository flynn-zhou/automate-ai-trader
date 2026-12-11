# -*- coding: utf-8 -*-
"""按 tag 分开设量能门槛：突破要量、反转不要（2026-12-08 用户口径）。

## 用户的原话

  「问题确实是反弹没量开不出单，能不能判断出行情是反弹把量能降下来？
    突破才需要量，区间内反弹、回调没有量的！」

## 为什么这个改动有道理（不是拍脑袋）

生产 2026-12-07 的 15 个 突破/反转 tag，量比（附近峰值 / 前 24h 均量）：

    反转类 9 个：3.81  1.49  0.92  0.70  0.56  0.75  0.63  0.47  1.42
                 中位 0.75 ｜ 过 3.0 门槛的只有 1 个
    突破类 6 个：1.36  0.31  3.55  0.46  1.11  1.10
                 中位 1.11 ｜ 过 3.0 门槛的只有 1 个

两类分布**整体都低于 3.0**，而反转类更低。用同一个阈值卡两者，
把「区间内温和反弹」这一类机会整体挡在门外 —— 而这一类恰恰是
用户在行情里看到的主要形态。

## 这个工具测什么

固定 `突破 = 3.0` 不动（突破要量，这条不改），只扫 **反转的阈值**：
3.0（现状）/ 2.0 / 1.5 / 1.2 / 1.0 / 0.0（等于反转不设量能门槛）。
看每一档的：窗口数、时间覆盖、成交笔数、净期望。

★ 纪律：本工具只测量。改不改默认值、改到多少，是另一次要用户拍的改动。

用法：
    python tools/bt_tag_volgate.py
    python tools/bt_tag_volgate.py --split 0.7
"""
from __future__ import annotations

import argparse
import math
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ai_trader.trading.pending_plan as P          # noqa: E402
from tools import bt_wicks_ab as W                  # noqa: E402

HOUR = 3_600_000
REV_MULTS = (3.0, 2.0, 1.5, 1.2, 1.0, 0.0)


def _load_range(db):
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(
            "SELECT ts, tag, direction FROM range_evolution "
            "WHERE symbol='BTCUSDT' ORDER BY ts")]
    finally:
        con.close()


def _load_h1(db):
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [W._Bar(int(d["ts"]), d["open"], d["high"], d["low"],
                       d["close"], d["volume"])
                for d in (dict(r) for r in con.execute(
                    "SELECT * FROM bars_1h ORDER BY ts"))]
    finally:
        con.close()


def _load_book(kbar_db):
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % kbar_db, uri=True)
    con.row_factory = sqlite3.Row
    book = P.T.LineBook()
    try:
        for r in con.execute(
                "SELECT line_key, ts, line_price, line_ready_ms FROM kbar_line "
                "WHERE symbol='BTCUSDT' AND line_key IN "
                "('range_soft_dn@1h','range_soft_up@1h')"):
            book.add({"line_key": str(r["line_key"]), "ts": int(r["ts"]),
                      "line_price": float(r["line_price"]),
                      "line_ready_ms": int(r["line_ready_ms"] or 0)})
    finally:
        con.close()
    return book


def _stat(rows):
    n = len(rows)
    if not n:
        return None
    net = [r["r"] for r in rows]
    m = sum(net) / n
    sd = 0.0
    if n > 1:
        sd = math.sqrt(sum((x - m) ** 2 for x in net) / (n - 1))
    t = (m / (sd / math.sqrt(n))) if sd > 0 else 0.0
    return {"n": n, "net": m, "t": t,
            "win": sum(1 for x in net if x > 0) / n}


def _split(rows, frac):
    if not rows:
        return [], []
    tss = sorted(set(r["ts"] for r in rows))
    cut = tss[int(len(tss) * frac) - 1] if len(tss) > 1 else tss[-1]
    return ([r for r in rows if r["ts"] <= cut],
            [r for r in rows if r["ts"] > cut])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--range-db", default=os.path.join(_ROOT, "data/market_range.db"))
    ap.add_argument("--kbar-db", default=os.path.join(_ROOT, "data/kbar.db"))
    ap.add_argument("--market-db", default=os.path.join(_ROOT, "data/market.db"))
    ap.add_argument("--split", type=float, default=0.7)
    ap.add_argument("--breakout-mult", type=float, default=3.0)
    args = ap.parse_args()

    rows_r = _load_range(args.range_db)
    tag_of = {int(r["ts"]): (str(r["tag"] or ""), str(r["direction"] or ""))
              for r in rows_r}
    h1 = _load_h1(args.range_db)
    book = _load_book(args.kbar_db)
    if not h1 or not tag_of:
        print("!! 缺数据")
        return 1

    def line_of(ts, key):
        pt = book.at(key, int(ts) + HOUR)
        return None if pt is None else float(getattr(pt, "price", pt))

    # ★★ T226（2026-12-11）：成交序列必须取**长历史**那一条。
    #   `kbar_evolution` 的 5m 只有 1.7 天，而建窗用 128 天的 bars_1h ——
    #   不修的话「净 R」列全是 1.7 天样本（实测 2 笔），口径差异不可分辨。
    bars5, _src5 = W.load_bars_best(args.kbar_db, args.market_db, 300_000)
    bars15 = W.aggregate(bars5, 3)
    bars1h = W.aggregate_h1(bars5, 12)
    _d_tr = W.coverage_days(bars5)
    print("成交序列 %s ｜ 5m %d 根 %.1f 天 ｜ 建窗 1h %.1f 天"
          % (_src5, len(bars5), _d_tr, days))
    if _d_tr * 2 < days:
        print("  ⚠ 成交历史不到建窗历史的一半：窗口层结论可信，成交层 n 以"
              "成交覆盖为准")

    seqs = {}
    for kind in P.ENABLED_KINDS:
        space = P.BAR_SPACE.get(kind, "15m")
        seq = bars5 if space == "5m" else bars15
        seqs[kind] = (seq, space, W.make_ctx(seq, bars15=bars15,
                                             bars1h=bars1h))

    span = (h1[-1].ts - h1[0].ts) or 1
    days = span / 86400000.0
    print("1h %d 根 ｜ range %d 行 ｜ 覆盖 %.0f 天"
          % (len(h1), len(tag_of), days))
    print("突破门槛固定 %.1f；只扫反转门槛" % args.breakout_mult)
    print("")
    print("%-7s %-6s %-5s %-8s %-8s %8s %8s %7s"
          % ("反转门槛", "窗口", "笔数", "日均", "覆盖率", "毛R/笔", "净R/笔", "t"))
    print("-" * 76)
    for rm in REV_MULTS:
        by_tag = {P.TAG_BREAKOUT: float(args.breakout_mult),
                  P.TAG_REVERSAL: float(rm)}
        wins = P.build_open_windows(
            h1, lambda ts: tag_of.get(int(ts), ("", "")), line_of,
            vol_mult=float(args.breakout_mult), vol_win=P.WINDOW_VOL_WIN,
            vol_mult_by_tag=by_tag, extra_bars=P.WINDOW_EXTRA_BARS)
        cover = sum(int(w.end_ms) - int(w.start_ms) for w in wins) / span
        rows = []
        for kind in P.ENABLED_KINDS:
            seq, space, ctx = seqs[kind]
            ctx.windows = list(wins)
            for d, _label in W.sides(kind):
                bg = P.background_of(kind, d)
                for r in W.scan(seq, ctx, d, kind=kind,
                                settle_fn=W.settle_production):
                    # ★★ T226：必须走 W.window_ok —— 它对非受闸形态（三引线）
                    #   直接放行，与生产 detect_all 同口径。旧的 blanket
                    #   `window_at` 把三引线整批吞掉（198 → 10 个信号）。
                    if not W.window_ok(ctx, kind,
                                       int(r["ts"]) + P._space_ms(space), bg):
                        continue
                    rows.append(r)
        st = _stat(rows)
        if st is None:
            print("%-7.1f %-6d %-5d" % (rm, len(wins), 0))
            continue
        gross = sum(r["r"] + float(r.get("fee") or 0.0) for r in rows) / st["n"]
        print("%-7.1f %-6d %-5d %-8.2f %-8.2f %+8.3f %+8.3f %+7.2f"
              % (rm, len(wins), st["n"], st["n"] / days, cover * 100,
                 gross, st["net"], st["t"]))

    print("-" * 76)
    print("=== 选定档的选参/留出（看稳不稳）===")
    for rm in (3.0, 1.5, 1.0):
        by_tag = {P.TAG_BREAKOUT: float(args.breakout_mult),
                  P.TAG_REVERSAL: float(rm)}
        wins = P.build_open_windows(
            h1, lambda ts: tag_of.get(int(ts), ("", "")), line_of,
            vol_mult=float(args.breakout_mult), vol_win=P.WINDOW_VOL_WIN,
            vol_mult_by_tag=by_tag, extra_bars=P.WINDOW_EXTRA_BARS)
        rows = []
        for kind in P.ENABLED_KINDS:
            seq, space, ctx = seqs[kind]
            ctx.windows = list(wins)
            for d, _label in W.sides(kind):
                bg = P.background_of(kind, d)
                for r in W.scan(seq, ctx, d, kind=kind,
                                settle_fn=W.settle_production):
                    # ★★ T226：必须走 W.window_ok —— 它对非受闸形态（三引线）
                    #   直接放行，与生产 detect_all 同口径。旧的 blanket
                    #   `window_at` 把三引线整批吞掉（198 → 10 个信号）。
                    if not W.window_ok(ctx, kind,
                                       int(r["ts"]) + P._space_ms(space), bg):
                        continue
                    rows.append(r)
        par, hold = _split(rows, args.split)
        for name, seg in (("选参", par), ("留出", hold)):
            s2 = _stat(seg)
            if s2 is None:
                print("  反转%-4.1f %s n=0" % (rm, name))
                continue
            print("  反转%-4.1f %s n=%-4d 净%+7.3f t%+6.2f"
                  % (rm, name, s2["n"], s2["net"], s2["t"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())