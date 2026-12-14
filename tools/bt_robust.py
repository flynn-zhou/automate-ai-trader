# -*- coding: utf-8 -*-
"""15m 单级别 · 稳健性与样本扩容（用户 2026-12-13 确认的方向）。

要回答的问题
------------
    1. 15m 的 +0.2234%/笔 是不是拟合？-> 按年份展开 + 参数扰动
    2. 九成收益靠 40 笔 -> 能不能在保持每笔期望的前提下把样本做大？

做法
----
    级别只建一次（build 很贵），参数扫描只改 detect 的三个旋钮：
        wick_mult   引线最小点数 = wick_mult * 中位ATR
        weak_gap    弱趋势上限（ema20/ema50 间距 %）
        confirm_bars 引线被越过的最长等待
        ttl         回踩成交的最长挂单期
    交易口径全部走 bt_multi_level.run_baseline（结构止损 + 通道失效离场 + 入场确认），
    与前面结论同源，避免两套口径打架。

判定稳健的标准（先写死，避免看完数再后悔）
----------------------------------------
    R1  参数扰动范围内，均净% 始终为正
    R2  收益三年里至少两年为正
    R3  引线阈值 ±50% 不改变结论的方向
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import os
import statistics
import sys
from typing import Dict, List, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bt_multi_level as M  # noqa: E402
from bt_band_buy import Sig, detect  # noqa: E402
from bt_wick_break import Level, build, load  # noqa: E402
from ai_trader.trading.multipin import atr_series  # noqa: E402

LOCAL = dt.timedelta(hours=8)


def _year(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y")


def tstat(v: Sequence[float]) -> float:
    if len(v) < 3:
        return 0.0
    m = sum(v) / len(v)
    sd = statistics.stdev(v)
    return m / (sd / math.sqrt(len(v))) if sd else 0.0


def sigs_for(lv: Level, wick_mult: float, gap: float, confirm: int, ttl: int,
             med_atr: float) -> List[Sig]:
    out: List[Sig] = []
    for side in ("up", "down"):
        out.extend(detect(lv, side=side, wick_pts=wick_mult * med_atr,
                          weak_gap_max=gap, confirm_bars=confirm, ttl=ttl))
    out.sort(key=lambda s: s.fill_i)
    return out


def evaluate(lv: Level, sigs: List[Sig], cost: float, horizon: int) -> Tuple[int, float, float, float]:
    rows = M.run_baseline({lv.tf: lv}, {lv.tf: sigs}, cost, horizon)
    net = [r[0] for r in rows]
    if not net:
        return 0, 0.0, 0.0, 0.0
    return len(net), sum(net) / len(net), sum(net), tstat(net)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="15m 稳健性")
    ap.add_argument("--tf", default="15m")
    ap.add_argument("--cost", type=float, default=0.09)
    ap.add_argument("--horizon", type=int, default=480)
    a = ap.parse_args(argv)

    lv = build(a.tf, load(a.tf))
    A = atr_series(lv.bars, 14)
    med_atr = statistics.median([x for x in A[200:] if x])
    print("级别 %s | %d 根 | 中位ATR %.1f 点 | 成本 %.3f%% | 窗口 %d 根" % (
        a.tf, len(lv.bars), med_atr, a.cost, a.horizon))

    # 默认口径
    base = sigs_for(lv, 0.8, 1.0, 48, 48, med_atr)
    print("\n== 1. 默认口径（wick=0.8×ATR, gap<=1%%, confirm=48, ttl=48）按年展开 ==")
    rows = M.run_baseline({lv.tf: lv}, {lv.tf: base}, a.cost, a.horizon)
    allnet = [r[0] for r in rows]
    print("   全年 n=%d 均%+.4f%% 总%+.1f%% t=%.2f" % (
        len(allnet), sum(allnet) / len(allnet), sum(allnet), tstat(allnet)))
    for yr in ("2024", "2025", "2026"):
        sub = [r[0] for r in rows if r[3] == yr]
        if sub:
            print("   %s n=%3d 均%+.4f%% 总%+.1f%% 胜率%5.1f%% t=%.2f" % (
                yr, len(sub), sum(sub) / len(sub), sum(sub),
                100.0 * sum(1 for x in sub if x > 0) / len(sub), tstat(sub)))

    print("\n== 2. 参数扰动（行=引线阈值倍数×ATR，列=弱趋势上限%）==")
    print("   %-10s" % "wick\\gap" + "".join("%14s" % ("%.1f%%" % g) for g in
                                              (0.5, 1.0, 1.5, 2.0, 3.0)))
    best = None
    for wm in (0.4, 0.5, 0.6, 0.8, 1.0, 1.2, 1.5):
        cells = []
        for g in (0.5, 1.0, 1.5, 2.0, 3.0):
            sg = sigs_for(lv, wm, g, 48, 48, med_atr)
            n, mean, tot, t = evaluate(lv, sg, a.cost, a.horizon)
            cells.append("%5d %+.3f" % (n, mean) if n else "%14s" % "-")
            if n >= 200 and (best is None or mean > best[3]):
                best = (wm, g, n, mean, tot)
        print("   %-10s" % ("%.1f×ATR" % wm) + "".join("%14s" % c for c in cells))
    if best:
        print("   样本>=200 里最优: wick=%.1f×ATR gap<=%.1f%% n=%d 均%+.4f%% 总%+.1f%%" % best)

    print("\n== 3. 等待窗口扰动（默认 wick/gap 下）==")
    for cd in (12, 24, 48, 96):
        for tl in (12, 24, 48, 96):
            sg = sigs_for(lv, 0.8, 1.0, cd, tl, med_atr)
            n, mean, tot, t = evaluate(lv, sg, a.cost, a.horizon)
            if tl == 48:
                print("   confirm=%-3d ttl=%-3d n=%4d 均%+.4f%% 总%+.1f%%" % (cd, tl, n, mean, tot))
    print("   （ttl 12/24/48/96 完整结果）")
    for tl in (12, 24, 48, 96):
        sg = sigs_for(lv, 0.8, 1.0, 48, tl, med_atr)
        n, mean, tot, t = evaluate(lv, sg, a.cost, a.horizon)
        print("   confirm=48  ttl=%-3d n=%4d 均%+.4f%% 总%+.1f%% t=%.2f" % (tl, n, mean, tot, t))

    print("\n== 4. 持仓窗口扰动（默认口径）==")
    for hz in (240, 480, 960, 1920):
        n, mean, tot, t = evaluate(lv, base, a.cost, hz)
        print("   horizon=%-5d n=%4d 均%+.4f%% 总%+.1f%% t=%.2f" % (hz, n, mean, tot, t))

    print("\n== 5. 成本敏感性（默认口径）==")
    for c in (0.09, 0.07, 0.05, 0.03):
        n, mean, tot, t = evaluate(lv, base, c, a.horizon)
        print("   cost=%.2f%% n=%4d 均%+.4f%% 总%+.1f%%" % (c, n, mean, tot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
