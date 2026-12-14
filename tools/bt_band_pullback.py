# -*- coding: utf-8 -*-
"""v3「通道内买入 + 通道内移动止损」回测（用户 2026-12-13 第三次口径）。

规则
----
    弱趋势（ema20/ema50 间距 < 1%，方向对）
    -> 收盘站在 144/169 通道上方
    -> 回踩进通道内（最低价触到上沿、收盘仍在下沿之上）在上沿挂限价买入
    -> 止损放通道下沿，随通道逐根移动
    -> 止盈 = 4 × ATR（用户：4R 按最大波动率）

为什么同时跑「止损外扩」对照
----------------------------
EMA144 与 EMA169 的间距中位数只有 0.0347%，往返成本 0.090% —— 成本 = 2.6R。
如果只看「止损放通道下沿」这一组，出来的 −3R/笔 会被误读成「策略方向错了」，
其实一大半是「1R 比成本还小」这个算术必然。所以本工具跑
stop_buf_atr = 0 / 1 / 3 三档，把「止损宽度」和「信号优势」分开看。

判据（必须两个都看）
--------------------
    1. 每笔**毛收益（点/百分比）**是否 > 0 —— 信号有没有方向性优势
    2. 毛收益是否 > 成本 —— 优势够不够覆盖交易成本
第 1 条不成立就永远不成立，换止损、换止盈、换周期都改不了。
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import os
import sqlite3
import sys
from typing import Dict, List, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading.multipin import (  # noqa: E402
    BandTrade, Context, Params, atr_series, detect_band_pullback, simulate_band,
)

DB = os.path.join("data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)


def _ts(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y-%m-%d %H:%M")


def load(iv: str):
    from ai_trader.trading.multipin import Bar
    con = sqlite3.connect("file:%s?mode=ro" % DB.replace("\\", "/"), uri=True)
    try:
        return [Bar(*r) for r in con.execute(
            "select open_time,o,h,l,c,v from klines where interval=? order by open_time", (iv,))]
    finally:
        con.close()


def stats(rs: Sequence[float]) -> Dict[str, float]:
    n = len(rs)
    if n == 0:
        return {"n": 0, "mean": 0.0, "t": 0.0, "total": 0.0, "win": 0.0}
    mean = sum(rs) / n
    win = 100.0 * sum(1 for r in rs if r > 0) / n
    if n > 1:
        sd = math.sqrt(sum((r - mean) ** 2 for r in rs) / (n - 1))
        se = sd / math.sqrt(n) if sd else 0.0
        t = mean / se if se else 0.0
    else:
        t = 0.0
    return {"n": n, "mean": mean, "t": t, "total": sum(rs), "win": win}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="v3 通道内买入回测")
    ap.add_argument("--sides", default="up")
    ap.add_argument("--trace", default=None)
    a = ap.parse_args(argv)

    b3, b15, b1 = load("3m"), load("15m"), load("1h")
    p = Params()
    ctx = Context(b3, b1, b15, p)
    ATR = atr_series(b3, p.atr_n)
    span = (b3[-1].ts - b3[0].ts) / 86_400_000
    print("数据 3m %d 根 %s -> %s" % (len(b3), _ts(b3[0].ts), _ts(b3[-1].ts)))

    _ap = sorted(ATR[i] / b3[i].c * 100.0 for i in range(100, len(b3)) if ATR[i])
    med_atr_pct = _ap[len(_ap) // 2]
    print("3m ATR 中位 %.3f%% | 往返成本 %.3f%% = %.2f × ATR" % (
        med_atr_pct, p.cost_pct, p.cost_pct / med_atr_pct))

    sigs = []
    for side in [s.strip() for s in a.sides.split(",") if s.strip()]:
        ss = detect_band_pullback(b3, ctx, p, side, {})
        print("[%s] 触发 %d 次（%.2f/天）" % (side, len(ss), len(ss) / span))
        sigs.extend(ss)
    sigs.sort(key=lambda s: s.order_i)
    if sigs:
        w = sorted(s.band_w_pct for s in sigs)
        print("触发时通道宽度 中位 %.4f%%  成本/通道宽 = %.1f" % (
            w[len(w) // 2], p.cost_pct / w[len(w) // 2] if w[len(w) // 2] else 0))

    print("\n== 变体（止损外扩 0/1/3 ATR × 止盈口径）==")
    print("%-10s %-8s %5s %8s %8s %9s %8s %8s" % (
        "止损外扩", "止盈", "n", "均R净", "总R净", "毛总(点)", "净总(点)", "毛胜率"))
    results = {}
    for buf in (0.0, 1.0, 3.0):
        for tpm, tpr in (("atr", 4.0), ("r", 4.0), ("r", 2.0)):
            skip: Dict[str, int] = {}
            tr = simulate_band(b3, ctx, sigs, p, stop_buf_atr=buf, tp_r=tpr,
                               tp_mode=tpm, skip=skip)
            if not tr:
                print("%-10.1f %-8s %5d  (无可成交)" % (buf, "%s%.0f" % (tpm, tpr), 0))
                continue
            rs = [t.r_net for t in tr]
            g = [(t.exit - t.entry) * (1 if t.side == "up" else -1) for t in tr]
            c = [t.entry * p.cost_pct / 100.0 for t in tr]
            s = stats(rs)
            results[(buf, tpm, tpr)] = tr
            print("%-10.1f %-8s %5d %+8.3f %+8.1f %+9.1f %+9.1f %7.1f%%" % (
                buf, "%s%.0f" % (tpm, tpr), s["n"], s["mean"], s["total"],
                sum(g), sum(g) - sum(c),
                100.0 * sum(1 for x in g if x > 0) / len(g)))
            by: Dict[str, List[float]] = {}
            for t in tr:
                by.setdefault(t.exit_reason, []).append(t.r_net)
            print("           出场: " + "  ".join(
                "%s n=%d 均%+6.2f" % (k, len(v), sum(v) / len(v)) for k, v in sorted(by.items())))
            print("           风险: risk0%% 中位 %.3f  |  成本/risk0 = %.2fR  |  跳过 %s" % (
                sorted(t.risk0_pct for t in tr)[len(tr) // 2],
                p.cost_pct / sorted(t.risk0_pct for t in tr)[len(tr) // 2], skip))
    if a.trace:
        print("\n== %s 逐笔 ==" % a.trace)
        for key, tr in results.items():
            for t in tr:
                if _ts(t.entry_ts).startswith(a.trace):
                    print("  %s/%s%.0f %s 入%s@%.1f 出%s@%.1f 风险%.1f(%.3f%%) %s R净%+.2f" % (
                        key[1], key[1], key[2], t.side,
                        _ts(t.entry_ts), t.entry, _ts(t.exit_ts), t.exit,
                        t.risk0, t.risk0_pct, t.exit_reason, t.r_net))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
