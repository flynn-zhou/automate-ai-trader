# -*- coding: utf-8 -*-
"""中位回踩体检（用户 2026-12-13 第四次口径）。

用户主张（原话）
----------------
    「缓涨趋势下，3m 的 EMA144 和 EMA169 中间价格是很难到达的，一旦到达，
      反弹会很高，你止盈目标肯定不对……当你浮盈的时候，你在任何时候平仓
      都是赚的，有什么问题吗？唯一的就是什么标准平仓！」

这个主张可以拆成两条**各自可证伪**的命题：

    命题 1（可达性）：缓涨趋势里回踩到 144/169 中位是**稀缺**事件。
    命题 2（反弹性）：一旦到达中位，随后的**有利偏移（MFE）显著大于成本 0.09%**。

如果两条都成立，那么用户是对的：我此前执着于「止盈=4×ATR」是把这单做成了
猜目标位，真正该问的只有「什么时候平」。所以本工具**不预设止盈**，只做三件事：

    A. 触达率：缓涨趋势中，价格回踩到中位的比例有多低
    B. MFE/MAE 分布：成交之后，价格最多往我这边走多少、最多反着走多少
       （这两个数决定「浮盈是否必然出现」）
    C. 平仓标准网格：把常见平仓规则各跑一遍，看有没有一条能让净值转正

判据
----
    MFE 中位 > 成本 0.09% 且 MFE 明显大于 MAE  -> 命题 2 成立，问题确实在平仓
    MFE ≈ 成本 或 MFE < MAE                   -> 命题 2 不成立，问题在信号

## 与 v3 的关键区别（不要混淆）
    v3  回踩到通道**上沿**就买（浅回撤，2,548 次）
    本版 回踩到通道**中位**才买（深回撤）
用户说的是后者。v3 跑出来的结论不能外推到这里。

用法
----
    python tools/bt_mid_pullback.py
    python tools/bt_mid_pullback.py --horizon 240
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

from ai_trader.trading.multipin import Bar, Context, Params, atr_series  # noqa: E402

DB = os.path.join("data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)


class Fill(NamedTuple):
    touch_i: int
    fill_i: int
    entry: float
    mid: float
    atr: float
    band_w_pct: float
    slope_pct: float
    mfe: float          # 最大有利偏移（%）
    mae: float          # 最大不利偏移（%）
    mfe_i: int
    mae_i: int


def _ts(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y-%m-%d %H:%M")


def load(iv: str) -> List[Bar]:
    con = sqlite3.connect("file:%s?mode=ro" % DB.replace("\\", "/"), uri=True)
    try:
        return [Bar(*r) for r in con.execute(
            "select open_time,o,h,l,c,v from klines where interval=? order by open_time", (iv,))]
    finally:
        con.close()


def pct(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def scan(bars: Sequence[Bar], ctx: Context, p: Params, horizon: int,
         need_slope: bool = True, weak_gap_max: float = 1.0) -> List[Fill]:
    """缓涨趋势 + 站上通道 + 回踩到中位，买在中位。

    缓涨趋势的判据（三条都要，因为用户强调的是「缓慢的小趋势上涨」）：
        1. ema20 > ema50 且间距 <= weak_gap_max%（有方向、不强）
        2. ema144 与 ema169 都在上行（通道抬升）—— 可选，用 --no-slope 关掉对照
        3. 收盘价曾站在通道上沿之上（先在上方，才谈得上回踩）
    """
    out: List[Fill] = []
    n = len(bars)
    atr = atr_series(bars, p.atr_n)
    if n == 0:
        return out
    lo_line, hi_line, mid_line = ctx.band_lo, ctx.band_hi, ctx.band_mid
    fast, slow = ctx.ema_fast, ctx.ema_slow
    k = p.band_slope_lookback
    armed = False
    free_from = 0
    for i in range(max(k, 30), n):
        if not (lo_line[i] and hi_line[i] and mid_line[i] and fast[i] and slow[i]):
            continue
        b = bars[i]
        gap = (fast[i] - slow[i]) / b.c * 100.0
        if not (0 < gap <= weak_gap_max):
            armed = False
            continue
        if need_slope and not (lo_line[i] > lo_line[i - k] and hi_line[i] > hi_line[i - k]):
            armed = False
            continue
        up_band = max(lo_line[i], hi_line[i])
        mid = mid_line[i]
        if b.c > up_band:
            armed = True
            continue
        if not armed or i < free_from:
            continue
        # 回踩到中位：最低价触到中位，且收盘仍在中位之上（不是直接跌穿）
        if not (b.l <= mid and b.c >= mid):
            continue
        # 下一根起以中位为限价买入
        fill_i = fill_px = None
        for j in range(i + 1, min(i + 1 + p.order_ttl_bars, n)):
            if bars[j].l <= mid:
                fill_i, fill_px = j, min(bars[j].o, mid)
                break
        if fill_i is None:
            continue
        hi_px = max(bars[fill_i:min(fill_i + horizon, n)][k2].h
                    for k2 in range(min(horizon, n - fill_i)))
        lo_px = min(bars[fill_i:min(fill_i + horizon, n)][k2].l
                    for k2 in range(min(horizon, n - fill_i)))
        seg = bars[fill_i:min(fill_i + horizon, n)]
        mfe_i = max(range(len(seg)), key=lambda x: seg[x].h) + fill_i
        mae_i = min(range(len(seg)), key=lambda x: seg[x].l) + fill_i
        out.append(Fill(
            touch_i=i, fill_i=fill_i, entry=fill_px, mid=mid, atr=atr[i] or 0.0,
            band_w_pct=(up_band - min(lo_line[i], hi_line[i])) / b.c * 100.0,
            slope_pct=(lo_line[i] - lo_line[i - k]) / b.c * 100.0 if i >= k else 0.0,
            mfe=(hi_px - fill_px) / fill_px * 100.0,
            mae=(fill_px - lo_px) / fill_px * 100.0,
            mfe_i=mfe_i, mae_i=mae_i))
        armed = False
        free_from = fill_i + 1
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="中位回踩体检")
    ap.add_argument("--horizon", type=int, default=240, help="MFE/MAE 观察窗口（根）")
    ap.add_argument("--no-slope", action="store_true", help="不要求通道抬升")
    ap.add_argument("--weak-gap", type=float, default=1.0)
    a = ap.parse_args(argv)

    b3, b15, b1 = load("3m"), load("15m"), load("1h")
    p = Params()
    ctx = Context(b3, b1, b15, p)
    cost = p.cost_pct
    span = (b3[-1].ts - b3[0].ts) / 86_400_000
    print("数据 3m %d 根 %s -> %s（%.0f 天）" % (
        len(b3), _ts(b3[0].ts), _ts(b3[-1].ts), span))
    print("往返成本 %.3f%% | 观察窗口 %d 根 = %.1f 小时" % (
        cost, a.horizon, a.horizon * 3 / 60.0))

    fills = scan(b3, ctx, p, a.horizon, need_slope=not a.no_slope,
                 weak_gap_max=a.weak_gap)
    print("\n== A. 触达率 ==")
    print("缓涨趋势 + 站上通道后，回踩到中位并成交：%d 次（%.2f/天）" % (
        len(fills), len(fills) / span))
    if not fills:
        return 0
    holds = [f.fill_i - f.touch_i for f in fills]
    print("触到中位到下单价差 %.0f 根，成交延后中位 %.0f 根" % (0, pct(holds, 0.5)))

    print("\n== B. 成交后的有利/不利偏移（这是判断「浮盈是否必然出现」的关键）==")
    mfe = [f.mfe for f in fills]
    mae = [f.mae for f in fills]
    print("MFE%%  中位 %+.3f  p25 %+.3f  p75 %+.3f  均 %+.3f" % (
        pct(mfe, 0.5), pct(mfe, 0.25), pct(mfe, 0.75), sum(mfe) / len(mfe)))
    print("MAE%%  中位 %+.3f  p25 %+.3f  p75 %+.3f  均 %+.3f" % (
        pct(mae, 0.5), pct(mae, 0.25), pct(mae, 0.75), sum(mae) / len(mae)))
    print("MFE 先到还是 MAE 先到：MFE先 %d  MAE先 %d" % (
        sum(1 for f in fills if f.mfe_i <= f.mae_i),
        sum(1 for f in fills if f.mae_i < f.mfe_i)))
    for thr in (cost, cost * 2, cost * 4):
        hit = sum(1 for x in mfe if x >= thr) / len(mfe) * 100.0
        print("  MFE >= %.3f%%（%d×成本）的比例 = %.1f%%" % (thr, round(thr / cost), hit))
    print("\n★ 判据：MFE 中位 %.3f%% vs 成本 %.3f%% -> %s" % (
        pct(mfe, 0.5), cost,
        "有利偏移盖得住成本" if pct(mfe, 0.5) > cost else "有利偏移盖不住成本"))

    print("\n== C. 平仓标准网格（净收益按 %，已扣成本）==")
    print("%-28s %6s %8s %8s %8s %8s" % ("平仓规则", "n", "均净%", "总净%", "胜率", "持根"))
    rules = []
    for k in (0.0, 0.25, 0.5, 1.0, 2.0):
        rules.append(("固定止盈 %.2f×ATR" % k if k else "不止盈", "tp", k, None))
    for k in (0.5, 1.0, 2.0):
        rules.append(("固定止损 %.1f×ATR" % k, "sl", None, k))
    for tp_k, sl_k in ((1.0, 1.0), (2.0, 1.0), (2.0, 1.5), (4.0, 1.0), (4.0, 2.0)):
        rules.append(("TP%.0f×ATR / SL%.1f×ATR" % (tp_k, sl_k), "both", tp_k, sl_k))

    for tag, kind, tp_k, sl_k in rules:
        rs, held = [], []
        for f in fills:
            tp = f.entry * (1 + tp_k * f.atr / f.entry) if tp_k else None
            sl = f.entry * (1 - sl_k * f.atr / f.entry) if sl_k else None
            exit_px = None
            for j in range(f.fill_i, min(f.fill_i + a.horizon, len(b3))):
                b = b3[j]
                # 保守：同根两者都成立按止损算
                if sl is not None and b.l <= sl:
                    exit_px = sl
                    break
                if tp is not None and b.h >= tp:
                    exit_px = tp
                    break
            if exit_px is None:
                j = min(f.fill_i + a.horizon, len(b3)) - 1
                exit_px = b3[j].c
            net = (exit_px - f.entry) / f.entry * 100.0 - cost
            rs.append(net)
            held.append(j - f.fill_i)
        if rs:
            print("%-28s %6d %+8.3f %+8.1f %7.1f%% %8.0f" % (
                tag, len(rs), sum(rs) / len(rs), sum(rs),
                100.0 * sum(1 for x in rs if x > 0) / len(rs), pct(held, 0.5)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
