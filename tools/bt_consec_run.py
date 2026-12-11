# -*- coding: utf-8 -*-
"""连续 K 突破的量能口径：研究工具（只测量，不改生产）。

## 用户 2026-12-11 的口径

  「突破往前几根，如果每一根都是同向的，比如连续几根阴线，最后一根突破，
    这时候算量的时候，要一直往前数，连续3根就是3，连续5根就是5」
  「只要其中一根的量比满足我们的2.2就算放量？」
  「最后一根是每个小时的最后一根，可能突破真一些」

## 要回答的三件事

  A. 连续 N 根的**量到底怎么算**：任一根够 / 均值够 / 每根都够 / 各自比各自基准
  B. 连续 N 根要不要有**最少根数**门槛（N>=3、N>=5）
  C. 15m 信号里，**整点那一根**（每小时第 4 根 15m）是不是真的更准

## 纪律

  · 本工具只测量。改不改、改成什么，是另一次要用户拍的改动。
  · `base` 规则必须与 `P.build_open_windows` **逐字等价**，否则整张表作废。
    等价性在 main() 里硬校验（数量 + 每段 start/end/direction/open_ended）。

用法（服务器上）：
    ./.venv/bin/python tools/bt_consec_run.py
"""
from __future__ import annotations

import math
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ai_trader.trading.pending_plan as P          # noqa: E402
from tools import bt_wicks_ab as W                  # noqa: E402
from tools import bt_tag_volgate as G                # noqa: E402

HOUR = 3_600_000
RUN_CAP = 20          # 连续段最多回溯几根（再长也不改变判定）


def run_len(hours, i: int, down: bool, cap: int = RUN_CAP) -> int:
    """从第 i 根往前数，连续「同向实体」有几根（含第 i 根）。

    同向 = 阳线(c>o) 或 阴线(c<o)，与突破方向一致。十字星(c==o)中断连续段。
    """
    n = 0
    j = i
    while j >= 0 and n < cap:
        o = float(getattr(hours[j], "o", 0.0) or 0.0)
        c = float(getattr(hours[j], "c", 0.0) or 0.0)
        if c == o:
            break
        if (c < o) != bool(down):
            break
        n += 1
        j -= 1
    return n


def _mean(xs):
    xs = list(xs)
    return (sum(xs) / len(xs)) if xs else 0.0


def build_windows(hours, tag_of, line_of, *, rule, thr_by_tag, vol_win,
                  vol_near, extra_bars, min_n: int = 1, period_ms=HOUR):
    """与 `P.build_open_windows` 同构，只把量能判据换成可插拔的 `rule`。

    返回 [(OpenWindow, N)]。`base` 规则 + min_n=1 必须与生产逐字等价。
    """
    hours = sorted([b for b in (hours or ()) if b is not None],
                   key=lambda b: int(b.ts))
    if not hours:
        return []
    vols = [float(getattr(b, "v", 0.0) or 0.0) for b in hours]
    # 每根自己的「前 vol_win 根均量」，供 run_any_self 用
    refs = []
    for k in range(len(vols)):
        refs.append(_mean(vols[max(0, k - vol_win):k]))
    out = []
    for direction in (P.DOWN, P.UP):
        key = P.FORWARD_BOUNDARY[direction]
        rng_dir = P._RANGE_DIR[direction]
        down = direction == P.DOWN
        for i, bar in enumerate(hours):
            if i == 0:
                continue
            ts = int(bar.ts)
            st = tag_of(ts)
            tag, tdir = (st if st else ("", ""))
            if tag not in P.WINDOW_START_TAGS or tdir != rng_dir:
                continue
            px = line_of(ts, key)
            if px is None:
                continue
            prev_close = float(getattr(hours[i - 1], "c"))
            close = float(getattr(bar, "c"))
            crossed = (prev_close >= float(px) > close) if down else \
                      (prev_close <= float(px) < close)
            if not crossed:
                continue
            ref = refs[i]
            if ref <= 0:
                continue
            thr = float(thr_by_tag.get(tag, 2.2))
            n = run_len(hours, i, down)
            if n < int(min_n):
                continue
            lo = max(0, i - int(vol_near))
            peak = max(vols[lo:i + 1])
            run = vols[max(0, i - n + 1):i + 1]
            if rule == "base":
                ok = peak / ref >= thr
            elif rule == "run_max":
                ok = (max(run) / ref) >= thr
            elif rule == "run_mean":
                ok = (_mean(run) / ref) >= thr
            elif rule == "run_min":
                ok = (min(run) / ref) >= thr
            elif rule == "run_any_self":
                ok = False
                for b in range(max(0, i - n + 1), i + 1):
                    if refs[b] > 0 and vols[b] / refs[b] >= thr:
                        ok = True
                        break
            elif rule == "run_last_only":
                ok = (vols[i] / ref) >= thr
            else:
                raise ValueError("未知规则 %r" % (rule,))
            if not ok:
                continue
            end = None
            extra_left = int(extra_bars)
            first_forming = None
            for nxt in hours[i + 1:]:
                nts = int(nxt.ts)
                st2 = tag_of(nts)
                t2, d2 = (st2 if st2 else ("", ""))
                if t2 in (P.TAG_BREAKOUT, P.TAG_REVERSAL):
                    break
                if t2 == P.TAG_FORMING and d2 == rng_dir:
                    if first_forming is None:
                        first_forming = nts
                    end = nts + int(period_ms)
                    extra_left = int(extra_bars)
                elif end is not None:
                    if extra_left > 0:
                        end = nts + int(period_ms)
                        extra_left -= 1
                    else:
                        break
            else:
                still = end is not None
                if end is not None:
                    _start = first_forming if first_forming is not None else ts
                    out.append((P.OpenWindow(_start, end, direction, still), n))
                continue
            if end is not None:
                _start = first_forming if first_forming is not None else ts
                out.append((P.OpenWindow(_start, end, direction, False), n))
    out.sort(key=lambda x: int(x[0].start_ms))
    return out




def diag_kinds(seqs, wins):
    """诊断：各形态在「不套窗口」时能出多少笔，套窗口后剩多少。"""
    import sys as _s
    rows = []
    for kind in P.ENABLED_KINDS:
        seq, space, ctx = seqs[kind]
        ctx.windows = list(wins)
        gated = P.window_gate_enabled(kind)
        tot = 0
        inw = 0
        for d, _label in W.sides(kind):
            bg = P.background_of(kind, d)
            for r in W.scan(seq, ctx, d, kind=kind,
                            settle_fn=W.settle_production):
                tot += 1
                w = ctx.window_at(int(r["ts"]) + P._space_ms(space))
                if w is not None and (bg is None or w.direction == bg):
                    inw += 1
        rows.append((kind, gated, tot, inw))
    return rows




def fwd_stats(wins, bars15, down_const):
    """窗口本身的前向行为（不依赖任何探测器，55 个窗口都有样本）。

    对每个窗口，取窗口区间内的 15m 序列，按窗口方向算：
      net  = 窗口结束时的顺向位移（bp）
      mfe  = 顺向最大有利偏移（bp）
      mae  = 逆向最大不利偏移（bp）
    判定口径好不好，看 net>0 占比、mfe/mae 比值。
    """
    import bisect
    ts = [int(b.ts) for b in bars15]
    out = []
    for w in wins:
        s = int(w.start_ms); e = int(w.end_ms)
        i0 = bisect.bisect_left(ts, s)
        i1 = bisect.bisect_left(ts, e)
        seg = bars15[i0:i1]
        if len(seg) < 4:
            continue
        entry = float(seg[0].o)
        if entry <= 0:
            continue
        hi = max(float(b.h) for b in seg)
        lo = min(float(b.l) for b in seg)
        last = float(seg[-1].c)
        if w.direction == down_const:
            mfe = (entry - lo) / entry * 1e4
            mae = (hi - entry) / entry * 1e4
            net = (entry - last) / entry * 1e4
        else:
            mfe = (hi - entry) / entry * 1e4
            mae = (entry - lo) / entry * 1e4
            net = (last - entry) / entry * 1e4
        out.append({"n": len(seg), "mfe": mfe, "mae": mae, "net": net})
    return out


def _med(xs):
    xs = sorted(xs)
    if not xs:
        return 0.0
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2.0


def sig(ws):
    return [(int(w.start_ms), int(w.end_ms), w.direction, bool(w.open_ended))
            for w in ws]


def stat(rows):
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




def load_bars_market(db, interval=300_000, symbol="BTCUSDT"):
    """从 `market.db.bars` 读 BTC 的 5m/15m 序列。

    ★ 2026-12-11：`W.load_bars` 读的是 `kbar_evolution`，那张表只留了 1.7 天
      （481 根）的 5m —— 用它会得到「建窗 128 天、成交只 1.7 天」的错配，
      于是任何量能口径都筛出同一批成交（实测 10 笔全是同一个集合）。
      `market.db` 的原生 5m 有 31 天（8925 根），是这里能拿到的最长成交历史。
    """
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        rows = list(con.execute(
            "SELECT open_time,o,h,l,c,v FROM bars WHERE symbol=? AND interval_ms=? "
            "ORDER BY open_time", (symbol, int(interval))))
    finally:
        con.close()
    return [W._Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                   float(r[4]), float(r[5] or 0.0)) for r in rows]


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--range-db", default=os.path.join(_ROOT, "data/market_range.db"))
    ap.add_argument("--kbar-db", default=os.path.join(_ROOT, "data/kbar.db"))
    ap.add_argument("--market-db", default=os.path.join(_ROOT, "data/market.db"))
    args = ap.parse_args()

    rows_r = G._load_range(args.range_db)
    tag_of = {int(r["ts"]): (str(r["tag"] or ""), str(r["direction"] or ""))
              for r in rows_r}
    h1 = G._load_h1(args.range_db)
    book = G._load_book(args.kbar_db)
    if not h1 or not tag_of:
        print("!! 缺数据")
        return 1

    def line_of(ts, key):
        pt = book.at(key, int(ts) + HOUR)
        return None if pt is None else float(getattr(pt, "price", pt))

    KW = dict(thr_by_tag=dict(P.WINDOW_VOL_MULT_BY_TAG),
              vol_win=P.WINDOW_VOL_WIN, vol_near=P.WINDOW_VOL_NEAR,
              extra_bars=P.WINDOW_EXTRA_BARS)

    # ---------------- 自校验：base 规则必须与生产逐字等价 ----------------
    prod = P.build_open_windows(h1, lambda ts: tag_of.get(int(ts), ("", "")),
                                line_of, vol_mult=P.WINDOW_VOL_MULT,
                                vol_win=P.WINDOW_VOL_WIN,
                                vol_near=P.WINDOW_VOL_NEAR,
                                vol_mult_by_tag=dict(P.WINDOW_VOL_MULT_BY_TAG),
                                extra_bars=P.WINDOW_EXTRA_BARS, vol_future=0)
    mine = [w for w, _n in build_windows(
        h1, lambda ts: tag_of.get(int(ts), ("", "")), line_of,
        rule="base", min_n=1, **KW)]
    ok = sig(prod) == sig(mine)
    print("自校验（我的复刻 vs 生产 build_open_windows）：%s"
          % ("✓ 逐字一致（%d 段）" % len(prod) if ok else "✗ 不一致，整张表作废"))
    if not ok:
        print("  生产 %d 段 / 复刻 %d 段" % (len(prod), len(mine)))
        for a, b in zip(sig(prod), sig(mine)):
            if a != b:
                print("  首个差异: 生产=%r 复刻=%r" % (a, b))
                break
        return 2

    span = (h1[-1].ts - h1[0].ts) or 1
    days = span / 86400000.0
    print("1h %d 根 ｜ range %d 行 ｜ 覆盖 %.0f 天 ｜ 生产窗口 %d 段"
          % (len(h1), len(tag_of), days, len(prod)))
    print("门槛：突破 %.1f / 反转 %.1f ｜量比分母=前 %d 根均量"
          % (P.WINDOW_VOL_MULT_BY_TAG[P.TAG_BREAKOUT],
             P.WINDOW_VOL_MULT_BY_TAG[P.TAG_REVERSAL], P.WINDOW_VOL_WIN))
    print("")

    # ---------------- 连续段长度分布 ----------------
    print("=== ① 突破/反转小时的「连续同向 K」长度分布 ===")
    dist = {}
    for i, bar in enumerate(h1):
        if i == 0:
            continue
        ts = int(bar.ts)
        st = tag_of.get(ts, ("", ""))
        tag, tdir = st if st else ("", "")
        if tag not in P.WINDOW_START_TAGS:
            continue
        for direction in (P.DOWN, P.UP):
            if tdir != P._RANGE_DIR[direction]:
                continue
            px = line_of(ts, P.FORWARD_BOUNDARY[direction])
            if px is None:
                continue
            pc = float(h1[i - 1].c); c = float(bar.c)
            crossed = (pc >= float(px) > c) if direction == P.DOWN else \
                      (pc <= float(px) < c)
            if not crossed:
                continue
            n = run_len(h1, i, direction == P.DOWN)
            dist[n] = dist.get(n, 0) + 1
    print("  N=连续根数（含突破根），次数：")
    for n in sorted(dist):
        bar_ = "#" * min(40, dist[n])
        print("    N=%-2d %3d 次 %s" % (n, dist[n], bar_))
    print("" )

    # ---------------- 交易扫描准备 ----------------
    # ★ 成交序列必须用 market.db 的长历史；kbar_evolution 只有 1.7 天。
    bars5 = load_bars_market(args.market_db, 300_000)
    if not bars5:
        bars5 = W.load_bars(args.kbar_db, 0, interval=300_000)
        print("!! market.db 无 5m，退回 kbar_evolution（只有几天，结论不牢）")
    _span_trade = (bars5[-1].ts - bars5[0].ts) / 86400000.0
    print("成交序列：market.db 5m %d 根，覆盖 %.1f 天（建窗 1h 覆盖 %.1f 天）"
          % (len(bars5), _span_trade, days))
    if _span_trade < days * 0.5:
        print("  ⚠ 成交历史远短于建窗历史：窗口层的数字可信，成交层的 n 以成交覆盖为准")
    bars15 = W.aggregate(bars5, 3)
    bars1h = W.aggregate_h1(bars5, 12)
    seqs = {}
    for kind in P.ENABLED_KINDS:
        space = P.BAR_SPACE.get(kind, "15m")
        seq = bars5 if space == "5m" else bars15
        seqs[kind] = (seq, space, W.make_ctx(seq, bars15=bars15, bars1h=bars1h))

    def scan(wins, want_n=False, tag_kind=False):
        """把窗口跑成成交 —— 严格按生产语义：窗口闸只作用于受闸形态。

        ★ 2026-12-11 修：旧版对所有形态都套 `window_at` 过滤，把三引线这类
          `WINDOW_GATE=False` 的形态整个丢了（128 天只剩 2 笔）。生产里
          非受闸形态根本不查窗口（见 pending_plan.detect_all 的 3393 行）。
        """
        rows = []
        for kind in P.ENABLED_KINDS:
            seq, space, ctx = seqs[kind]
            ctx.windows = list(wins)
            gated = P.window_gate_enabled(kind)
            for d, _label in W.sides(kind):
                bg = P.background_of(kind, d)
                for r in W.scan(seq, ctx, d, kind=kind,
                                settle_fn=W.settle_production):
                    ts_close = int(r["ts"]) + P._space_ms(space)
                    if gated:
                        w = ctx.window_at(ts_close)
                        if w is None or (bg is not None
                                         and w.direction != bg):
                            continue
                    if want_n:
                        r["hour_close"] = (ts_close % HOUR == 0)
                    if tag_kind:
                        r["_kind"] = kind
                        r["_gated"] = gated
                    rows.append(r)
        return rows

    # ---------------- 量能规则矩阵 ----------------
    RULES = [
        ("base 现状（附近2根取最大）", "base", 1),
        ("连续段取最大", "run_max", 1),
        ("连续段取均值", "run_mean", 1),
        ("连续段每根都够", "run_min", 1),
        ("段内各自比各自基准", "run_any_self", 1),
        ("只看突破根自己", "run_last_only", 1),
        ("连续段取最大 ≥3根", "run_max", 3),
        ("连续段取均值 ≥3根", "run_mean", 3),
        ("连续段取最大 ≥5根", "run_max", 5),
        ("连续段取均值 ≥5根", "run_mean", 5),
    ]
    print("=== ①b 各形态的可测样本量（诊断：窗口闸到底砍掉了多少）===")
    print("%-30s %-6s %8s %8s" % ("形态(基准)", "受闸", "信号总数", "落在窗口内"))
    for kind, gated, tot, inw in diag_kinds(seqs, prod):
        print("%-30s %-6s %8d %8d" % (kind, "是" if gated else "否", tot, inw))
    print("")
    print("=== ② 量能口径对比（同一套门槛，只换「怎么算量」）===")
    print("%-26s %-6s %-6s %-7s %8s %8s %7s %6s"
          % ("规则", "窗口", "笔数", "覆盖率", "毛R/笔", "净R/笔", "t", "胜率"))
    print("-" * 84)
    for label, rule, min_n in RULES:
        try:
            ws = build_windows(h1, lambda ts: tag_of.get(int(ts), ("", "")),
                               line_of, rule=rule, min_n=min_n, **KW)
        except ValueError as e:
            print("%-26s %s" % (label, e))
            continue
        wins = [w for w, _n in ws]
        cover = sum(int(w.end_ms) - int(w.start_ms) for w in wins) / span
        rows = scan(wins)
        st = stat(rows)
        if st is None:
            print("%-26s %-6d %-6d" % (label, len(wins), 0))
            continue
        gross = sum(r["r"] + float(r.get("fee") or 0.0) for r in rows) / st["n"]
        print("%-26s %-6d %-6d %6.1f%% %+8.3f %+8.3f %+7.2f %5.0f%%"
              % (label, len(wins), st["n"], cover * 100, gross, st["net"],
                 st["t"], st["win"] * 100))
    print("")

    # ---------------- 连续根数 → 盈亏 ----------------
    print("=== ③ 用现状口径建窗，按「该窗口连续根数」分组的盈亏 ===")
    ws_base = build_windows(h1, lambda ts: tag_of.get(int(ts), ("", "")),
                            line_of, rule="base", min_n=1, **KW)
    wins = [w for w, _n in ws_base]
    n_of_start = {int(w.start_ms): n for w, n in ws_base}
    rows = scan(wins)
    buckets = {}
    for r in rows:
        w = None
        for kind in P.ENABLED_KINDS:
            seq, space, ctx = seqs[kind]
            ww = ctx.window_at(int(r["ts"]) + P._space_ms(space))
            if ww is not None:
                w = ww
                break
        if w is None:
            continue
        n = n_of_start.get(int(w.start_ms))
        if n is None:
            continue
        k = "N=1" if n == 1 else ("N=2" if n == 2 else (
            "N=3-4" if n <= 4 else "N>=5"))
        buckets.setdefault(k, []).append(r)
    print("%-8s %8s %8s %7s %6s" % ("连续根数", "笔数", "净R/笔", "t", "胜率"))
    for k in ("N=1", "N=2", "N=3-4", "N>=5"):
        st = stat(buckets.get(k, []))
        if st is None:
            print("%-8s %8d" % (k, 0))
            continue
        print("%-8s %8d %+8.3f %+7.2f %5.0f%%"
              % (k, st["n"], st["net"], st["t"], st["win"] * 100))
    print("")

    # ---------------- 整点效应 ----------------
    print("=== ④ 「整点那一根」是否更准（现状口径的成交按收盘是否踩整点分组）===")
    rows_h = scan(wins, want_n=True)
    a = [r for r in rows_h if r.get("hour_close")]
    b = [r for r in rows_h if not r.get("hour_close")]
    for name, seg in (("整点收盘那根", a), ("非整点", b)):
        st = stat(seg)
        if st is None:
            print("  %-12s n=0" % name)
            continue
        print("  %-12s n=%-4d 净%+7.3f t%+6.2f 胜率%3.0f%%"
              % (name, st["n"], st["net"], st["t"], st["win"] * 100))
    print("")
    # ---------------- ⑤ 窗口本身的前向行为（不依赖探测器）----------------
    print("=== ⑤ 各量能口径筛出的窗口，前向行为如何（不依赖任何探测器）===")
    print("%-26s %-6s %8s %8s %8s %8s %7s"
          % ("规则", "窗口", "净位移bp", "有利MFE", "不利MAE", "MFE/MAE", "净>0"))
    print("-" * 84)
    for label, rule, min_n in RULES:
        try:
            ws2 = build_windows(h1, lambda ts: tag_of.get(int(ts), ("", "")),
                                line_of, rule=rule, min_n=min_n, **KW)
        except ValueError:
            continue
        fw = fwd_stats([w for w, _n in ws2], bars15, P.DOWN)
        if len(fw) < 3:
            print("%-26s %-6d (窗口太少，不做判定)" % (label, len(fw)))
            continue
        nets = [f["net"] for f in fw]
        mfes = [f["mfe"] for f in fw]
        maes = [f["mae"] for f in fw]
        ratio = (_med(mfes) / _med(maes)) if _med(maes) > 0 else 0.0
        pos = sum(1 for x in nets if x > 0) / len(nets)
        print("%-26s %-6d %+8.0f %8.0f %8.0f %8.2f %6.0f%%"
              % (label, len(fw), _med(nets), _med(mfes), _med(maes),
                 ratio, pos * 100))
    print("")
    print("★ 本工具只测量；改不改生产是另一次需要你拍的改动。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
