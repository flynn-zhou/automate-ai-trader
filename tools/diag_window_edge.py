# -*- coding: utf-8 -*-
"""诊断：**开仓窗口到底有没有信息**（T174）。

## 要拆的是这个矛盾

· T148（716 笔 / 210 天，无窗口闸）全样本毛期望 **−0.0136R**，
  结论是「这套形态没有方向信息」。
· C1 回测（2026-12-07，有窗口闸）窗口内毛期望 **+0.21 ~ +0.32R**。

两者差 0.22~0.33R。这个差可能是三件事，必须分开：

    ⓐ 窗口 + 方向配对**真的在挑东西**
    ⓑ 只是**时间切片**（range_evolution 只覆盖 124 天）+ 小样本运气
    ⓒ 口径差（C1 跑的时候已经带上 min_rr=2.0 的 2R 地板）

## 做法：同一份数据、同一套参数，把计划分三段

    A  全部计划（无任何闸）           ← 对应 T148 的口径
    B  落在窗口时间区间内，但**方向不匹配**（生产会挡掉）
    C  窗口内且方向匹配（生产保留）   ← 对应 C1 的口径

关键比较是 **C vs B**，不是 C vs A：

· B 和 C 处在**同一段时期**、**同样"有窗口"的时刻**，唯一差别是方向配不配对。
  如果窗口有信息，C 的毛期望应显著高于 B —— 这才是「窗口挑东西」的直接证据。
· C vs A 混杂着「时期」和「是不是窗口时间段」，不能单独当证据。

显著性用**置换检验**（默认 2000 次）：把 B∪C 的标签打乱，看均差的分布，
不假设正态。样本量只有几十笔，t 检验的假设撑不住。

## 还要排除的两件事

1. **时期效应**：把 A 限制到 `range_evolution` 覆盖的区间内（A_period），
   与 A 全跨度对比。若 A_period 本身就明显好于 A，说明时期而非窗口在起作用。
2. **单一形态驱动**：按 kind 拆分。若差价全靠某一个形态，那它是那个形态的性质，
   不是「窗口」的性质。

## 纪律

· 复用 `build_open_windows` / `bt_wicks_ab.scan` / `settle_production`，不新写判定。
· 参数用 `bt_params.pending_params()`（生产口径），并显式打印 min_rr。
· 本工具**只诊断**，不改任何默认值。

用法：
    python tools/diag_window_edge.py                 # 生产参数
    python tools/diag_window_edge.py --min-rr 0      # 关掉 2R 地板做对照
    python tools/diag_window_edge.py --perms 5000
"""
from __future__ import annotations

import argparse
import dataclasses
import math
import os
import random
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ai_trader.trading.pending_plan as P          # noqa: E402
from tools import bt_wicks_ab as W                  # noqa: E402

HOUR = 3_600_000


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
    gross = [r["r"] + float(r.get("fee") or 0.0) for r in rows]
    mg = sum(gross) / n
    mn = sum(net) / n
    win = sum(1 for x in net if x > 0) / n
    t = 0.0
    if n > 1:
        sd = math.sqrt(sum((x - mn) ** 2 for x in net) / (n - 1))
        if sd > 0:
            t = mn / (sd / math.sqrt(n))
    return {"n": n, "gross": mg, "net": mn, "win": win, "t": t}


def _fmt(tag, st):
    if st is None:
        return "%-22s n=0" % tag
    return ("%-22s n=%-4d 毛%+7.3f  净%+7.3f  胜率%5.1f%%  t(净)%+6.2f"
            % (tag, st["n"], st["gross"], st["net"], st["win"] * 100, st["t"]))


def _perm_test(a, b, perms, seed=20261207):
    """单侧置换检验：a 的毛期望是否 > b 的毛期望。返回 (obs_diff, p)。"""
    ga = [x["r"] + float(x.get("fee") or 0.0) for x in a]
    gb = [x["r"] + float(x.get("fee") or 0.0) for x in b]
    if not ga or not gb:
        return 0.0, 1.0
    obs = sum(ga) / len(ga) - sum(gb) / len(gb)
    pool = ga + gb
    na = len(ga)
    rnd = random.Random(seed)
    hit = 0
    for _ in range(int(perms)):
        rnd.shuffle(pool)
        d = sum(pool[:na]) / na - sum(pool[na:]) / (len(pool) - na)
        if d >= obs:
            hit += 1
    return obs, (hit + 1.0) / (int(perms) + 1.0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--range-db", default=os.path.join(_ROOT, "data/market_range.db"))
    ap.add_argument("--kbar-db", default=os.path.join(_ROOT, "data/kbar.db"))
    ap.add_argument("--min-rr", type=float, default=None)
    ap.add_argument("--perms", type=int, default=2000)
    args = ap.parse_args()

    if args.min_rr is not None:
        W._PARAMS = dataclasses.replace(W._PARAMS, min_rr=float(args.min_rr))
    print("[口径] 形态 %s ｜ min_rr=%g ｜ vol_mult=%g vol_win=%d"
          % (",".join(P.ENABLED_KINDS),
             float(getattr(W._PARAMS, "min_rr", -1)),
             P.WINDOW_VOL_MULT if hasattr(P, "WINDOW_VOL_MULT") else -1, 24))

    rows_r = _load_range(args.range_db)
    tag_of = {int(r["ts"]): (str(r["tag"] or ""), str(r["direction"] or ""))
              for r in rows_r}
    h1 = _load_h1(args.range_db)
    book = _load_book(args.kbar_db)
    if not h1 or not tag_of:
        print("!! 缺数据（bars_1h 或 range_evolution 为空）")
        return 1
    rng_lo, rng_hi = min(tag_of), max(tag_of)

    def line_of(ts, key):
        pt = book.at(key, int(ts) + HOUR)
        return None if pt is None else float(getattr(pt, "price", pt))

    from ai_trader.trading.plan_source import WINDOW_VOL_MULT, WINDOW_VOL_WIN
    wins = P.build_open_windows(h1, lambda ts: tag_of.get(int(ts), ("", "")),
                                line_of, vol_mult=WINDOW_VOL_MULT,
                                vol_win=WINDOW_VOL_WIN,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    span = (h1[-1].ts - h1[0].ts) or 1
    cover = sum(int(w.end_ms) - int(w.start_ms) for w in wins) / span
    print("窗口 %d 个 ｜ 时间覆盖 %.2f%% ｜ range_evolution %d 行（%d 天）"
          % (len(wins), cover * 100, len(tag_of),
             int((rng_hi - rng_lo) / 86400000)))

    bars5 = W.load_bars(args.kbar_db, 0, interval=300_000)
    bars15 = W.aggregate(bars5, 3)
    bars1h = W.aggregate_h1(bars5, 12)

    allrows = []
    for kind in P.ENABLED_KINDS:
        space = P.BAR_SPACE.get(kind, "15m")
        seq = bars5 if space == "5m" else bars15
        ctx = W.make_ctx(seq, bars15=bars15, bars1h=bars1h)
        ctx.windows = list(wins)
        for d, label in W.sides(kind):
            bg = P.background_of(kind, d)
            for r in W.scan(seq, ctx, d, kind=kind,
                            settle_fn=W.settle_production):
                close_ms = int(r["ts"]) + P._space_ms(space)
                w = ctx.window_at(close_ms)
                if w is None:
                    zone = "A_out"        # 不在任何窗口时间区间内
                elif bg is not None and w.direction != bg:
                    zone = "B_mismatch"   # 在窗口内但方向不匹配 → 生产挡掉
                else:
                    zone = "C_keep"       # 生产保留
                allrows.append({"r": r["r"], "fee": r.get("fee"),
                                "ts": int(r["ts"]), "kind": kind,
                                "dir": d, "zone": zone})

    A = allrows
    B = [r for r in allrows if r["zone"] == "B_mismatch"]
    C = [r for r in allrows if r["zone"] == "C_keep"]
    A_period = [r for r in allrows if rng_lo <= r["ts"] <= rng_hi]
    A_outside = [r for r in allrows if not (rng_lo <= r["ts"] <= rng_hi)]

    print("")
    print("=== 三区（同一份数据、同一套参数）===")
    print(_fmt("A 全部（无闸）", _stat(A)))
    print(_fmt("A 限 range 覆盖期内", _stat(A_period)))
    print(_fmt("A 期外（range 覆盖外）", _stat(A_outside)))
    print(_fmt("B 窗口内·方向不匹配", _stat(B)))
    print(_fmt("C 窗口内·方向匹配", _stat(C)))

    obs, p = _perm_test(C, B, args.perms)
    print("")
    print("=== 关键比较 C vs B（同期、同「有窗口」，只差方向配对）===")
    print("  毛期望差 C−B = %+.3f R/笔    置换检验 p = %.4f（%d 次）"
          % (obs, p, args.perms))
    if p < 0.05:
        print("  → 窗口+方向配对**有信息**（C 显著优于 B）")
    else:
        print("  → **无法确认**窗口有信息：C 与 B 的差别在噪声范围内")

    obs2, p2 = _perm_test(C, A, args.perms)
    print("  参考：C vs A（全部，混杂时期效应）毛差 %+.3f  p=%.4f"
          % (obs2, p2))

    # ★★ 正确的对照组：C vs A_period。
    #   A_period 与 C 处在**同一段时期**（range_evolution 覆盖内），
    #   但包含「不在窗口 / 方向不匹配」的所有计划。
    #   这才是「窗口到底挑走了什么」的直接测量 —— 拿 A（全跨度）比会把
    #   时期效应算进窗口头上，而 A_period 已比 A 好 +0.06R（见上表）。
    obs3, p3 = _perm_test(C, A_period, args.perms)
    print("  ★ 正确对照 C vs A_period（同期、无闸）毛差 %+.3f  p=%.4f"
          % (obs3, p3))
    print("     （B 区只有 %d 笔，C vs B 的检验**没有统计意义**，"
          % len(B))
    print("       本工具保留它是为了暴露「窗口内几乎没有反向计划」这个事实，"
          "不是把它当证据。）")

    print("")
    print("=== 按形态拆（C 区 vs 同期全量）===")
    for kind in P.ENABLED_KINDS:
        cc = [r for r in C if r["kind"] == kind]
        bb = [r for r in B if r["kind"] == kind]
        s = _stat(cc)
        if s is None:
            print("  %-40s C: n=0" % kind[:40])
            continue
        ap = [r for r in A_period if r["kind"] == kind]
        sap = _stat(ap)
        o, pp = _perm_test(cc, ap, max(500, args.perms // 2))
        # ★ 留出段：按 bar_ts 取后 30%。**形态拆分不能只看全样本** ——
        #   三引线当年就是「全样本 767 笔 −0.487R」这种大样本才敢下结论，
        #   而 EMA 只有几十笔。留出段是唯一还能守住的东西。
        tss = sorted(set(x["ts"] for x in ap))
        cut = tss[int(len(tss) * 0.7)] if len(tss) > 3 else tss[-1]
        hold = [x for x in ap if x["ts"] >= cut]
        sh = _stat(hold)
        print("  %-38s C n=%-3d 毛%+7.3f 净%+7.3f"
              % (kind[:38], s["n"], s["gross"], s["net"]))
        print("      %-34s 同期全量 n=%-4d 毛%+7.3f 净%+7.3f t%+6.2f ｜ 差%+7.3f p=%.3f"
              % ("", len(ap), (sap["gross"] if sap else float("nan")),
                 (sap["net"] if sap else float("nan")),
                 (sap["t"] if sap else float("nan")), o, pp))
        print("      %-34s 留出30%% n=%-4d 毛%+7.3f 净%+7.3f t%+6.2f"
              % ("", (sh["n"] if sh else 0),
                 (sh["gross"] if sh else float("nan")),
                 (sh["net"] if sh else float("nan")),
                 (sh["t"] if sh else float("nan"))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())