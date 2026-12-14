# -*- coding: utf-8 -*-
"""多针吞没 v2 · 生命线计数口径回测（用户 2026-12-13 重述）。

规则（逐条对着用户原话）
------------------------
    1. 价格站在 EMA144 与 EMA169 **之上**          -> 状态闸（生命线）
    2. EMA144 与 EMA169 要有**倾斜方向**（同向上行）  -> 斜率闸
    3. 站上之后**记录向上插针次数**，**达到 3 次才开始做** -> 计数触发
    4. **目标就是弱趋势上沿**                       -> 止盈 = 3 × 最大 ATR（见下）
    5. **止损永远是跌破 EMA200**                    -> 收盘破线离场，无最小止损例外
    6. **止盈 3 倍最大 ATR**                        -> entry + 3 × max(ATR14, 前 96 根)

出场优先级（保守）：同一根里止损与止盈都成立时按**止损**算。

止盈为什么要用「最大 ATR」而不是当前 ATR
----------------------------------------
用户原话是「3 倍最大 atr」。照字面实现 = 入场前 atr_max_lookback 根里 ATR 的最大值。
代价是目标更远、成交率更低；好处是不会被入场那一刻的低波动把目标压小。
本工具同时跑「当前 ATR」做对照，看这个选择值不值。

三个变体
--------
    stop  : trail_3m / trail_15m          （都是「收盘破 EMA200 离场」，线不同）
    entry : static（起涨点开盘价）/ mid（生命线带中间价）
    tp    : atr_max / atr_cur / none      （none = 只跟移动止损）

成本 0.09% 往返，按名义计。
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import os
import sqlite3
import sys
from typing import Dict, List, NamedTuple, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading.multipin import (  # noqa: E402
    Bar, Context, Params, PinStopStrategy, atr_series, detect_pin_count,
)

DB = os.path.join("data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)
DIR = {"up": 1, "down": -1}

EXIT_TP = "tp"
EXIT_STOP = "stop"
EXIT_TIME = "time"


class Trade(NamedTuple):
    side: str
    pin_count: int
    confirm_ts: int
    fill_ts: int
    exit_ts: int
    entry: float
    exit: float
    risk0: float
    risk0_pct: float
    exit_reason: str
    r_gross: float
    r_net: float
    bars_held: int


def _ts(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y-%m-%d %H:%M")


def load(iv: str) -> List[Bar]:
    con = sqlite3.connect("file:%s?mode=ro" % DB.replace("\\", "/"), uri=True)
    try:
        return [Bar(*r) for r in con.execute(
            "select open_time,o,h,l,c,v from klines where interval=? order by open_time", (iv,))]
    finally:
        con.close()


def stats(rs: Sequence[float]) -> Dict[str, float]:
    n = len(rs)
    if n == 0:
        return {"n": 0, "mean": 0.0, "t": 0.0, "total": 0.0, "win": 0.0, "ci_lo": 0.0, "ci_hi": 0.0}
    mean = sum(rs) / n
    win = sum(1 for r in rs if r > 0) / n * 100.0
    if n > 1:
        sd = math.sqrt(sum((r - mean) ** 2 for r in rs) / (n - 1))
        se = sd / math.sqrt(n) if sd else 0.0
        t = mean / se if se else 0.0
        ci = 1.96 * se
    else:
        t, ci = 0.0, 0.0
    return {"n": n, "mean": mean, "t": t, "total": sum(rs), "win": win,
            "ci_lo": mean - ci, "ci_hi": mean + ci}


def line(tag: str, rs: Sequence[float], width: int = 26) -> str:
    s = stats(rs)
    return ("%-*s n=%4d 均R净%+7.3f 总R净%+8.2f 胜率%5.1f%% t=%+5.2f CI[%+.3f,%+.3f]" % (
        width, tag, s["n"], s["mean"], s["total"], s["win"], s["t"], s["ci_lo"], s["ci_hi"]))


def simulate(bars: Sequence[Bar], ctx: Context, sigs: Sequence[PinStopStrategy], p: Params,
             entry_mode: str, stop_mode: str, tp_mode: str,
             skip: Optional[Dict[str, int]] = None) -> List[Trade]:
    """串行模拟：同一时间只允许一单。"""
    out: List[Trade] = []
    n = len(bars)
    atr = atr_series(bars, p.atr_n)
    free_from = 0
    for s in sigs:
        d = DIR[s.side]
        if s.order_from_i < free_from:
            if skip is not None:
                skip["busy"] = skip.get("busy", 0) + 1
            continue

        # ---- 挂单 ----
        fill_i = fill_px = None
        for j in range(s.order_from_i, min(s.order_from_i + p.order_ttl_bars, n)):
            px = s.entry_static if entry_mode == "static" else ctx.band_mid[j - 1]
            if px is None:
                continue
            if s.side == "up" and bars[j].l <= px:
                fill_i, fill_px = j, min(bars[j].o, px)
                break
            if s.side == "down" and bars[j].h >= px:
                fill_i, fill_px = j, max(bars[j].o, px)
                break
        if fill_i is None:
            if skip is not None:
                skip["no_fill"] = skip.get("no_fill", 0) + 1
            free_from = min(s.order_from_i + p.order_ttl_bars, n)
            continue

        # ---- 止损线（用户：永远是 EMA200）----
        series = ctx.m15_ema_trail if stop_mode == "trail_15m" else ctx.ema_trail
        line0 = series[fill_i]
        if line0 is None:
            if skip is not None:
                skip["no_stop_line"] = skip.get("no_stop_line", 0) + 1
            free_from = fill_i + 1
            continue
        risk0 = (fill_px - line0) if s.side == "up" else (line0 - fill_px)
        if risk0 <= 0:
            if skip is not None:
                skip["stop_wrong_side"] = skip.get("stop_wrong_side", 0) + 1
            free_from = fill_i + 1
            continue
        risk0_pct = risk0 / fill_px * 100.0

        # ---- 止盈（3 × ATR）----
        if tp_mode == "atr_max":
            # 用户口径：止盈 = 4 × 最大波动率（ATR 在入场前窗口内的最大值）
            tp = fill_px + d * p.tp_atr_mult * s.atr_max
        elif tp_mode == "atr_cur":
            a = atr[fill_i]
            if not a:
                if skip is not None:
                    skip["no_atr"] = skip.get("no_atr", 0) + 1
                free_from = fill_i + 1
                continue
            tp = fill_px + d * p.tp_atr_mult * a
        elif tp_mode == "stop4r":
            # 对照口径：R 用「到 EMA200 的止损距离」，止盈 = 4R
            tp = fill_px + d * p.tp_atr_mult * risk0
        else:
            tp = None

        # ---- 持仓 ----
        exit_i = exit_px = reason = None
        for j in range(fill_i, min(fill_i + p.max_hold_bars, n)):
            ln = series[j]
            if ln is not None and ((s.side == "up" and bars[j].c < ln)
                                   or (s.side == "down" and bars[j].c > ln)):
                exit_i, exit_px, reason = j, bars[j].c, EXIT_STOP
                break
            if tp is not None and ((s.side == "up" and bars[j].h >= tp)
                                   or (s.side == "down" and bars[j].l <= tp)):
                exit_i, exit_px, reason = j, tp, EXIT_TP
                break
        if exit_i is None:
            j = min(fill_i + p.max_hold_bars, n) - 1
            exit_i, exit_px, reason = j, bars[j].c, EXIT_TIME

        gross = (exit_px - fill_px) * d
        cost = fill_px * p.cost_pct / 100.0
        out.append(Trade(
            side=s.side, pin_count=s.pin_count, confirm_ts=bars[s.confirm_i].ts,
            fill_ts=bars[fill_i].ts, exit_ts=bars[exit_i].ts,
            entry=fill_px, exit=exit_px, risk0=risk0, risk0_pct=risk0_pct,
            exit_reason=reason, r_gross=gross / risk0,
            r_net=(gross - cost) / risk0, bars_held=exit_i - fill_i))
        free_from = exit_i + 1
    return out


def forward(bars: Sequence[Bar], sigs: Sequence[PinStopStrategy], horizon: int = 48) -> None:
    """前向收益体检：不看止损止盈，只量方向对不对（正 = 站在策略那边对）。"""
    print("\n== 前向收益（h=%d 根 = %d 分钟）==" % (horizon, horizon * 3))
    for side in ("up", "down"):
        rows = [s for s in sigs if s.side == side]
        mkt, lim = [], []
        for s in rows:
            i = s.confirm_i
            if i + horizon < len(bars):
                mkt.append((bars[i + horizon].c / bars[i].c - 1.0) * 100.0 * DIR[side])
            px = s.entry_static
            for j in range(s.order_from_i, min(s.order_from_i + 48, len(bars))):
                if (side == "up" and bars[j].l <= px) or (side == "down" and bars[j].h >= px):
                    if j + horizon < len(bars):
                        lim.append((bars[j + horizon].c / px - 1.0) * 100.0 * DIR[side])
                    break
        if rows:
            print("   %s n=%4d 市价%+7.3f%%  等回踩%+7.3f%%(n=%d)" % (
                side, len(rows),
                sum(mkt) / len(mkt) if mkt else 0.0,
                sum(lim) / len(lim) if lim else 0.0, len(lim)))
    base = [(bars[i + horizon].c / bars[i].c - 1.0) * 100.0
            for i in range(0, len(bars) - horizon, 12)]
    print("   基线 n=%d 均%+7.3f%%" % (len(base), sum(base) / len(base)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="多针吞没 v2 回测")
    ap.add_argument("--sides", default="up,down")
    ap.add_argument("--trace", default=None)
    ap.add_argument("--fwd", action="store_true")
    ap.add_argument("--pins", type=int, default=None, help="覆盖 pin_count_trigger")
    ap.add_argument("--atr-max-bars", type=int, default=None)
    ap.add_argument("--tp-mult", type=float, default=None)
    a = ap.parse_args(argv)

    if not os.path.exists(DB):
        print("缺 %s，先跑 tools/mp_fetch_klines.py" % DB)
        return 2

    base = Params()
    p = base._replace(
        pin_count_trigger=a.pins if a.pins else base.pin_count_trigger,
        atr_max_lookback=a.atr_max_bars if a.atr_max_bars else base.atr_max_lookback,
        tp_atr_mult=a.tp_mult if a.tp_mult else base.tp_atr_mult,
    )
    b3, b15, b1 = load("3m"), load("15m"), load("1h")
    ctx = Context(b3, b1, b15, p)
    print("数据 3m %d 根 %s -> %s" % (len(b3), _ts(b3[0].ts), _ts(b3[-1].ts)))
    print("v2 参数: 第%d次插针触发 | 倾斜回看%d根 | 生命线 ema%d/ema%d | 止损 ema%d | "
          "止盈 %.1f×ATR%d(前%d根最大) | TTL%d根 | 超时%d根" % (
              p.pin_count_trigger, p.band_slope_lookback, p.ema_band_lo, p.ema_band_hi,
              p.ema_trail, p.tp_atr_mult, p.atr_n, p.atr_max_lookback,
              p.order_ttl_bars, p.max_hold_bars))

    all_sigs: List[PinStopStrategy] = []
    for side in [s.strip() for s in a.sides.split(",") if s.strip()]:
        drop: Dict[str, int] = {}
        sigs = detect_pin_count(b3, ctx, p, side, drop)
        span = (b3[-1].ts - b3[0].ts) / 86_400_000
        print("\n[%s] 触发 %d 次（%.2f/天）内部拒因: %s" % (side, len(sigs), len(sigs) / span, drop))
        all_sigs.extend(sigs)
    all_sigs.sort(key=lambda s: s.confirm_i)

    if a.fwd:
        forward(b3, all_sigs, 48)
        forward(b3, all_sigs, 240)
        return 0

    print("\n== 变体矩阵 ==")
    results = {}
    for entry_mode in ("static", "mid"):
        for stop_mode in ("trail_3m", "trail_15m"):
            for tp_mode in ("atr_max", "atr_cur", "stop4r", "none"):
                skip: Dict[str, int] = {}
                tr = simulate(b3, ctx, all_sigs, p, entry_mode, stop_mode, tp_mode, skip)
                results[(entry_mode, stop_mode, tp_mode)] = tr
                rs = [t.r_net for t in tr]
                print("\n-- 入场=%s 止损=%s 止盈=%s" % (entry_mode, stop_mode, tp_mode))
                print("   " + line("全部", rs))
                print("   跳过: %s" % skip)
                if tr:
                    rp = sorted(t.risk0_pct for t in tr)
                    med = rp[len(rp) // 2]
                    print("   risk0%% p10=%.3f p50=%.3f p90=%.3f  成本R(中位)=%.2f" % (
                        rp[len(rp) // 10], med, rp[-1 - len(rp) // 10],
                        (p.cost_pct / med) if med else 0.0))
                    by: Dict[str, List[float]] = {}
                    for t in tr:
                        by.setdefault(t.exit_reason, []).append(t.r_net)
                    print("   出场归因: " + "  ".join(
                        "%s 合计%+7.2f n=%d 均%+6.2f" % (k, sum(v), len(v), sum(v) / len(v))
                        for k, v in sorted(by.items())))
                for side in ("up", "down"):
                    ss = [t.r_net for t in tr if t.side == side]
                    if ss:
                        print("   " + line("  " + side, ss))

    if a.trace:
        print("\n== %s 逐笔 ==" % a.trace)
        for key, tr in results.items():
            rows = [t for t in tr if _ts(t.confirm_ts).startswith(a.trace)]
            for t in rows:
                print("   %s/%s/%s %s 确认%s 成交%s@%.1f 出场%s@%.1f 风险%.1f(%.3f%%) %s R净%+.2f" % (
                    key[0], key[1], key[2], t.side, _ts(t.confirm_ts), _ts(t.fill_ts), t.entry,
                    _ts(t.exit_ts), t.exit, t.risk0, t.risk0_pct, t.exit_reason, t.r_net))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
