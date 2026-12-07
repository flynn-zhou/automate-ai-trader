# -*- coding: utf-8 -*-
"""C1：开仓窗口的**量能门槛**到底该多少（1.0 / 1.5 / 2.0 / 2.5 / 3.0）。

## 为什么做这个（2026-12-07）

生产实况：最后一个开仓窗口停在 12-05 06:00，之后 2.4 天一个窗口都没有，
所有计划被 outside_window 挡掉（累计 6 万多次）。而 12-07 13:00 明明是
UP 方向的突破、后面也跟了 forming 段 —— 形状全对，只有量比 1.10 < 门槛 3.0。

用户裁决：C1 —— 在**现在这套 15m 挂单形态**上扫门槛，看它是不是瓶颈。

## 纪律（必须写在代码里，不然下一个人会拿它去挑最优格）

· **不是**挑最优格。网格搜索挑最优格 = 挑到噪声极值（HANDOFF §八）。
  这里要回答的是「门槛调低之后，净期望是变好还是变差」，不是「哪一格最高」。
· **必须看留出段**。`docs/REPORT-跌破支撑策略-第二轮.md` 的教训就在眼前：
  选参段 t=5.29 的「铁证」，留出段塌成 −0.19R / t=0.93。
  所以本工具按 bar_ts 70/30 切，**两段都打印**，并且留出段打头看。
· 门槛只改 `build_open_windows(vol_mult=...)`，**不动**生产默认值。
  结论出来要改默认值，那是另一次独立的、要用户拍的改动。

## 复用（不新写判定）

· 窗口：`pending_plan.build_open_windows`（生产同源）
· 探测/结算：`bt_wicks_ab.scan` + `settle_production`（生产出场语义）
· 闸门：照抄 `detect_all` 的窗口配对（`background_of` + `window_at`）
· 形态清单：`pending_plan.ENABLED_KINDS`（唯一来源，三引线已停用）

用法：
    python tools/bt_window_volgate.py            # 默认 5 档
    python tools/bt_window_volgate.py --split 0.7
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
VOL_MULTS = (1.0, 1.5, 2.0, 2.5, 3.0)
VOL_WIN = 24


def _load_range(db):
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT ts, tag, direction FROM range_evolution "
            "WHERE symbol='BTCUSDT' ORDER BY ts").fetchall()
    finally:
        con.close()
    return {int(r["ts"]): (str(r["tag"] or ""), str(r["direction"] or ""))
            for r in rows}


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


def _split(rows, frac):
    """按 bar_ts 切选参/留出。**按时间切**，不按随机 —— 随机会让两段共享同一段行情。"""
    if not rows:
        return [], []
    tss = sorted(set(r["ts"] for r in rows))
    cut = tss[int(len(tss) * frac) - 1] if len(tss) > 1 else tss[-1]
    return ([r for r in rows if r["ts"] <= cut],
            [r for r in rows if r["ts"] > cut])


def _stat(rows):
    n = len(rows)
    if not n:
        return None
    gross = [r["r"] + float(r.get("fee") or 0.0) for r in rows]
    net = [r["r"] for r in rows]
    mg = sum(gross) / n
    mn = sum(net) / n
    win = sum(1 for x in net if x > 0) / n
    t = 0.0
    if n > 1:
        var = sum((x - mn) ** 2 for x in net) / (n - 1)
        sd = math.sqrt(var)
        if sd > 0:
            t = mn / (sd / math.sqrt(n))
    return {"n": n, "gross": mg, "net": mn, "win": win, "t": t,
            "fee": sum(float(r.get("fee") or 0.0) for r in rows) / n}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--range-db", default=os.path.join(_ROOT, "data/market_range.db"))
    ap.add_argument("--kbar-db", default=os.path.join(_ROOT, "data/kbar.db"))
    ap.add_argument("--split", type=float, default=0.7)
    # ★ 对照开关：把 RR 地板关掉（0.0）再跑一遍，才能说清「改善来自门槛
    #   还是来自 2026-12-07 上线的 min_rr=2.0」。不关闭就没法归因 ——
    #   而「数字变了但不知道为什么」正是本项目反复吃过的亏。
    ap.add_argument("--min-rr", type=float, default=None,
                    help="覆盖 PendingParams.min_rr（0 = 关掉地板）")
    args = ap.parse_args()

    if args.min_rr is not None:
        # ★ PendingParams 是 frozen dataclass —— 直接赋值会 FrozenInstanceError。
        #   用 dataclasses.replace 换一个对象出来，再放回去（不改它的类型/默认值）。
        import dataclasses
        W._PARAMS = dataclasses.replace(W._PARAMS, min_rr=float(args.min_rr))
        print("[对照] PendingParams.min_rr = %g" % float(args.min_rr))
    else:
        print("[口径] PendingParams.min_rr = %g（生产默认）"
              % float(getattr(W._PARAMS, "min_rr", float("nan"))))

    tag_of = _load_range(args.range_db)
    h1 = _load_h1(args.range_db)
    book = _load_book(args.kbar_db)
    if not h1:
        print("!! bars_1h 为空")
        return 1

    def line_of(ts, key):
        pt = book.at(key, int(ts) + HOUR)
        return None if pt is None else float(getattr(pt, "price", pt))

    bars5 = W.load_bars(args.kbar_db, 0, interval=300_000)
    bars15 = W.aggregate(bars5, 3)
    bars1h = W.aggregate_h1(bars5, 12)
    print("5m %d 根 / 15m %d 根 / 1h %d 根 / range %d 行 / 形态 %s"
          % (len(bars5), len(bars15), len(bars1h), len(tag_of),
             ",".join(P.ENABLED_KINDS)))

    seqs = {}
    for kind in P.ENABLED_KINDS:
        space = P.BAR_SPACE.get(kind, "15m")
        seq = bars5 if space == "5m" else bars15
        seqs[kind] = (seq, space,
                      W.make_ctx(seq, bars15=bars15, bars1h=bars1h))

    print("")
    print("%-8s %-6s %-4s %-6s %8s %8s %8s %8s %7s"
          % ("门槛", "段", "n", "覆盖率", "毛R/笔", "净R/笔", "费R/笔", "胜率", "t"))
    print("-" * 84)
    for vm in VOL_MULTS:
        wins = P.build_open_windows(h1, lambda ts: tag_of.get(int(ts), ("", "")),
                                    line_of, vol_mult=vm, vol_win=VOL_WIN,
                                    extra_bars=P.WINDOW_EXTRA_BARS)
        span = (h1[-1].ts - h1[0].ts) or 1
        cover = sum(int(w.end_ms) - int(w.start_ms) for w in wins) / span
        rows = []
        for kind in P.ENABLED_KINDS:
            seq, space, ctx = seqs[kind]
            ctx.windows = list(wins)
            for d, _label in W.sides(kind):
                bg = P.background_of(kind, d)
                for r in W.scan(seq, ctx, d, kind=kind,
                                settle_fn=W.settle_production):
                    w = ctx.window_at(int(r["ts"]) + P._space_ms(space))
                    if w is None or (bg is not None and w.direction != bg):
                        continue
                    rows.append(r)
        par, hold = _split(rows, args.split)
        for seg, rs in (("全样本", rows), ("选参", par), ("留出", hold)):
            st = _stat(rs)
            if st is None:
                print("%-8.1f %-6s %-4s" % (vm, seg, 0))
                continue
            print("%-8.1f %-6s %-4d %6.2f%% %+8.3f %+8.3f %8.3f %6.1f%% %+7.2f"
                  % (vm, seg, st["n"], cover * 100, st["gross"], st["net"],
                     st["fee"], st["win"] * 100, st["t"]))
        print("-" * 84)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())