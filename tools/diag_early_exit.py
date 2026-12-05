# -*- coding: utf-8 -*-
"""补测「反抽超过阈值立即平仓」—— 用户「深了会坏」洞察的唯一可交易形式。

## 为什么是这条规则

`docs/REPORT-跌破支撑策略.md` 第七节实测：

    反弹深度 < 70% 的 31 笔全部为正，≥ 70% 的 21 笔全部为负
    （85%~100% 毛 −0.489，胜率 22.2%）

用户口径的止损在突破 K 的**高点**（深度 100%），意味着这 21 笔坏单要被
一路扛到完全反包才认错，每笔亏满 1R。如果把认错线提前到 70%，它们只亏
   (0.70 − 入场深度) / (1.00 − 入场深度)  R
例如入场在 50% 深度、70% 认错 → 亏 0.20/0.50 = **0.4R** 而不是 1.0R。

## 这条规则为什么不是前视

「反弹深度」在**成交之后**才逐步揭晓。规则是：「已经成交的仓位，在后续
每根 K 上检查，若反抽到阈值就平仓」—— 这是持仓管理，用的是**已经发生的
价格**，不是未来信息。和「按最终反弹深度挑单」完全不同，后者才是前视。

## 同根 K 内的判定顺序

一根 K 里价格可能同时够到「提前认错线」和「止损线」。因为价格是从下往上
走（做空）才够到更远的那条，**先够到的是更近的那条** —— 所以按
「认错线优先于止损线」处理，同时**目标优先于两者**（目标在下、认错以上，
同一根内无法判定先后时按对交易者不利的方向取，目标那条已由 ② 的顺序覆盖）。

用法：
    python tools/diag_early_exit.py
    python tools/diag_early_exit.py --retr 0.5 --tol 0.2 --target-r 2
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_break_support as BT          # noqa: E402


def settle_with_early_exit(plan, bars, hold, target_r, exit_depth,
                           wait=3):
    """在 ``settle`` 的基础上加一条「反抽到 exit_depth 就平仓」。

    返回 ``(r_gross, risk_pct, reason)`` 或 ``None``（未成交）。
    """
    from ai_trader.trading import break_support as BS

    got = BS.fill_at(plan, bars)
    if got is None:
        return None
    j, entry = got
    bar = next((b for b in bars if int(b.ts) == int(plan.bar_ts)), None)
    if bar is None:
        return None
    ev = getattr(plan, "evidence", None) or {}
    rng = float(ev.get("breakout_range") or 0.0)
    if rng <= 0:
        return None
    short = str(plan.direction).lower() == BS.DOWN
    stop = float(plan.stop_price)
    risk = abs(stop - entry)
    if risk <= 0:
        return None
    risk_pct = risk / entry * 100.0
    target = (entry - target_r * risk) if short else (entry + target_r * risk)

    if exit_depth is None:
        exit_px = None
    elif short:
        exit_px = float(bar.l) + rng * float(exit_depth)
        if exit_px >= stop:
            exit_px = None            # 认错线不能在止损之外
    else:
        exit_px = float(bar.h) - rng * float(exit_depth)
        if exit_px <= stop:
            exit_px = None

    for k in range(j, min(len(bars), j + int(hold))):
        b = bars[k]
        if short:
            hit_tgt = b.l <= target
            hit_stop = b.h >= stop
            hit_exit = exit_px is not None and b.h >= exit_px
        else:
            hit_tgt = b.h >= target
            hit_stop = b.l <= stop
            hit_exit = exit_px is not None and b.l <= exit_px
        # ★ 认错线在止损之内，所以先判它；同根同时够到止损与目标按止损算。
        if hit_exit:
            r = ((entry - exit_px) if short else (exit_px - entry)) / risk
            return r, risk_pct, "early_exit"
        if hit_stop:
            return -1.0, risk_pct, "stop"
        if hit_tgt:
            return float(target_r), risk_pct, "target"
    k = min(len(bars) - 1, j + int(hold) - 1)
    r = ((entry - bars[k].c) if short else (bars[k].c - entry)) / risk
    return float(r), risk_pct, "timeout"


def rows_for(bars, retr, tol, target_r, exit_depth, wait=3, hold=48):
    from ai_trader.trading import break_support as BS
    p = BS.BreakSupportParams(retr=retr, tol=tol, target_r=target_r,
                              wait=wait)
    out = []
    for pl in BS.detect(bars, p):
        r = settle_with_early_exit(pl, bars, hold, target_r, exit_depth,
                                   wait=wait)
        if r is None:
            continue
        out.append({"ts": int(pl.bar_ts), "r_gross": r[0],
                    "risk_pct": r[1], "why": r[2]})
    return out


def _sm(rows):
    return BT.summarize([{"ts": x["ts"], "r_gross": x["r_gross"],
                          "fee_r": BT.fee_r(x["risk_pct"]),
                          "r_net": x["r_gross"] - BT.fee_r(x["risk_pct"]),
                          "risk_pct": x["risk_pct"], "why": x["why"]}
                         for x in rows])


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--retr", type=float, default=0.50)
    ap.add_argument("--tol", type=float, default=0.20)
    ap.add_argument("--target-r", type=float, default=2.0)
    ap.add_argument("--hold", type=int, default=48)
    ap.add_argument("--wait", type=int, default=3)
    ap.add_argument("--train-frac", type=float, default=0.70)
    args = ap.parse_args(argv)

    bars = BT.load_1h(args.db)
    print("1h 数据 %d 根  %s ~ %s"
          % (len(bars), BT.bj(bars[0].ts), BT.bj(bars[-1].ts)))
    print("retr=%.2f tol=%.2f target=%.1fR hold=%d根 wait=%d根"
          % (args.retr, args.tol, args.target_r, args.hold, args.wait))
    print()
    print("=== 全样本：认错线放在突破 K 振幅的百分之几 ===")
    print("（None = 用户原口径，只认突破 K 高点这个止损）")
    print()
    print("%-10s %4s %9s %7s %9s %8s %8s  %s"
          % ("认错深度", "n", "毛R", "t", "净R", "胜率", "中位R", "出场分布"))
    grid = (None, 0.60, 0.65, 0.70, 0.75, 0.80, 0.90)
    results = {}
    for d in grid:
        rows = rows_for(bars, args.retr, args.tol, args.target_r, d,
                        wait=args.wait, hold=args.hold)
        if not rows:
            print("%-10s %4d  （无成交）"
                  % ("None" if d is None else "%.2f" % d, 0))
            continue
        s = _sm(rows)
        results[d] = (s, rows)
        print("%-10s %4d %+9.4f %+7.2f %+9.4f %7.1f%% %+8.2f  %s"
              % ("None" if d is None else "%.2f" % d, s["n"], s["gross"],
                 s["gross_t"], s["net"], s["win_rate"] * 100,
                 s["median_r"], s["exit_mix"]))

    # ---- 选参/留出：按 bar_ts 切，别按插入顺序
    print()
    print("=== 选参/留出（按时间切 %.0f%% / %.0f%%）==="
          % (args.train_frac * 100, (1 - args.train_frac) * 100))
    print()
    print("%-10s %-26s %-26s" % ("认错深度", "选参段", "留出段"))
    for d in grid:
        if d not in results:
            continue
        s, rows = results[d]
        srt = sorted(rows, key=lambda x: x["ts"])
        cut = int(len(srt) * args.train_frac)
        tr = _sm(srt[:cut]) if cut else {"n": 0}
        te = _sm(srt[cut:]) if cut < len(srt) else {"n": 0}
        fmt = lambda x: ("n=%3d 毛%+.3f 净%+.3f" % (x["n"], x["gross"],
                                                    x["net"])
                         if x.get("n") else "无成交")
        print("%-10s %-26s %-26s"
              % ("None" if d is None else "%.2f" % d, fmt(tr), fmt(te)))
    print()
    print("★ 判据：留出段净期望 > 0 且 n >= 30 才算可确认；"
          "选参段与留出段方向必须一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
