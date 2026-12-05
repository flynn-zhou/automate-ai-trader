# -*- coding: utf-8 -*-
"""验证用户的假设：反弹越不过 50% → 预期更好，还是更差？

## 用户的原话与推论

  「为什么容差越大胜率越高，就是说反弹越不超过 50%，突破概率更高」
  「50% 都过不去，说明有人提前做空了」
  「这个例子反弹过了 50% 反而预期变差，正式因为反弹没过 50%，可能成交率更高」

## 这个假设为什么值得单独测

`tol` 从 0 加到 20% 时胜率从 34.6% 涨到 41.7%，而**入场价是被越抬越差的**
（做空：容差内成交在当根最高价，比挂单价更低 = 更差的卖价；同时风险距离
变大、目标更远）。按理说胜率该降，实际却涨了 —— 说明「反弹没到 50%」这批
标的本身更弱。这是一个**可交易**的性质：把挂单价放浅一点，就能主动挑到它们。

## 两种口径，别混

  ① **前瞻口径（可交易）**：挂单价 retr 扫低 → 只接「反弹很浅」的单。
     这是能直接改成生产规则的。
  ② **事后口径（不可交易，只作描述）**：按「实际反弹到底多深」分桶。
     反弹深度是成交之后才知道的（甚至是用未来 K 线算的），拿它当选单条件
     就是前视。只用来确认 ① 的机制是否合理。

★ 上一轮的教训：任何「按结果分组再看结果」的统计都要标清楚是描述性的。
"""

from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_break_support as BT          # noqa: E402


def bounce_depth(plan, bars, wait):
    """成交前价格最多反抽了多少（占突破 K 振幅的比例）。**事后口径**。"""
    from ai_trader.trading import break_support as BS
    import bisect
    ts = [int(b.ts) for b in bars]
    i = bisect.bisect_left(ts, int(plan.bar_ts))
    if i >= len(bars):
        return None
    ev = getattr(plan, "evidence", None) or {}
    rng = float(ev.get("breakout_range") or 0.0)
    if rng <= 0:
        return None
    short = str(plan.direction).lower() == BS.DOWN
    hi = max((float(b.h) for b in bars[i + 1:min(len(bars), i + 1 + wait)]),
             default=None)
    lo = min((float(b.l) for b in bars[i + 1:min(len(bars), i + 1 + wait)]),
             default=None)
    if hi is None:
        return None
    if short:
        return (hi - float(bars[i].l)) / rng
    return (float(bars[i].h) - lo) / rng


def _rows(bars, retr, tol, target_r=2.0, wait=3, hold=48,
          stop_depth=None):
    """``stop_depth`` 给定时把止损从突破 K 极值收窄到该深度（占振幅比例）。

    ★ 用户口径的止损是突破 K 的高点（做空）= 深度 100%。数据说「反弹越深越
      差」，而 100% 深度意味着必须让价格完全反包突破 K 才认错 —— 那么
      「反弹 85%~100%」那一档（毛 -0.49）全程都在亏损区里被扛着。
      收窄止损就是直接砍这一档。**这是可交易的口径改动，必须回测验证。**
    """
    import dataclasses
    from ai_trader.trading import break_support as BS
    p = BS.BreakSupportParams(retr=retr, tol=tol, target_r=target_r,
                              wait=wait)
    plans = BS.detect(bars, p)
    if stop_depth is not None:
        fixed = []
        for pl in plans:
            ev = dict(getattr(pl, "evidence", None) or {})
            rng = float(ev.get("breakout_range") or 0.0)
            short = str(pl.direction).lower() == BS.DOWN
            if rng <= 0:
                continue
            bar = next((b for b in bars if int(b.ts) == int(pl.bar_ts)), None)
            if bar is None:
                continue
            if short:
                stop = float(bar.l) + rng * float(stop_depth)
                if stop <= float(pl.order_price):
                    continue
            else:
                stop = float(bar.h) - rng * float(stop_depth)
                if stop >= float(pl.order_price):
                    continue
            ev["stop_from"] = "stop_depth_%.2f" % stop_depth
            fixed.append(dataclasses.replace(pl, stop_price=stop,
                                             evidence=ev))
        plans = fixed
    out = []
    for pl in plans:
        r = BT.settle(pl, bars, hold, target_r)
        if r is None:
            continue
        out.append({"plan": pl, "r_gross": r[0], "risk_pct": r[1],
                    "why": r[2], "depth": bounce_depth(pl, bars, wait),
                    "dir": str(pl.direction)})
    return out


# ---------------------------------------------------------------- ① 前瞻口径

RETRS = (0.15, 0.20, 0.25, 0.30, 0.40, 0.50)


def forward_scan(bars, **kw):
    print("=== ① 前瞻口径：把挂单价放浅，主动只接「浅反弹」 ===")
    print("（retr = 挂单在突破 K 振幅的百分之几；tol=0 严格挂单）")
    print()
    print("%-6s %4s %9s %7s %9s %8s %8s %8s" %
          ("retr", "n", "毛R", "t", "净R", "胜率", "风险%", "中位R"))
    best = []
    for r in RETRS:
        rows = _rows(bars, r, 0.0, **kw)
        if not rows:
            print("%-6.2f %4d  （无成交）" % (r, 0))
            continue
        s = BT.summarize([{"ts": 0, "r_gross": x["r_gross"],
                           "fee_r": BT.fee_r(x["risk_pct"]),
                           "r_net": x["r_gross"] - BT.fee_r(x["risk_pct"]),
                           "risk_pct": x["risk_pct"], "why": x["why"]}
                          for x in rows])
        print("%-6.2f %4d %+9.4f %+7.2f %+9.4f %7.1f%% %7.3f %+8.2f"
              % (r, s["n"], s["gross"], s["gross_t"], s["net"],
                 s["win_rate"] * 100, s["risk_pct_med"], s["median_r"]))
        best.append((r, s))
    return best


# ---------------------------------------------------------------- ② 事后口径

DEPTH_BUCKETS = ((0.25, 0.35), (0.35, 0.50), (0.50, 0.60),
                 (0.60, 0.70), (0.70, 0.85), (0.85, 1.00),
                 (1.00, 99.0))


def bucket_scan(bars, retr=0.50, tol=0.20, **kw):
    print()
    print("=== ② 事后口径（不可交易，只描述）：按「实际反弹深度」分桶 ===")
    print("（retr=%.2f tol=%.2f；深度 = 成交前最高反抽 / 突破K振幅）"
          % (retr, tol))
    print()
    rows = _rows(bars, retr, tol, **kw)
    print("%-14s %4s %9s %8s %9s" % ("反弹深度", "n", "毛R", "胜率", "净R"))
    for lo, hi in DEPTH_BUCKETS:
        sel = [x for x in rows
               if x["depth"] is not None and lo <= x["depth"] < hi]
        if not sel:
            print("%-14s %4d  —" % ("%.0f%%~%.0f%%" % (lo * 100, hi * 100), 0))
            continue
        g = [x["r_gross"] for x in sel]
        net = [x["r_gross"] - BT.fee_r(x["risk_pct"]) for x in sel]
        print("%-14s %4d %+9.4f %7.1f%% %+9.4f"
              % ("%.0f%%~%.0f%%" % (lo * 100, hi * 100), len(sel),
                 BT.mean(g), 100.0 * sum(1 for v in g if v > 0) / len(g),
                 BT.mean(net)))
    print()
    print("★ 深度是成交后才知道的。若「浅更深」单调成立，说明规律真实存在；")
    print("  但**不能**拿它当选单条件 —— 那是前视。可交易的只有 ① 那张表。")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--retr", type=float, default=0.50)
    ap.add_argument("--tol", type=float, default=0.20)
    ap.add_argument("--target-r", type=float, default=2.0)
    args = ap.parse_args(argv)
    bars = BT.load_1h(args.db)
    print("1h 数据 %d 根  %s ~ %s"
          % (len(bars), BT.bj(bars[0].ts), BT.bj(bars[-1].ts)))
    print()
    forward_scan(bars, target_r=args.target_r)
    bucket_scan(bars, retr=args.retr, tol=args.tol, target_r=args.target_r)
    print()
    print("=== ③ 收窄止损：止损放在突破K振幅的百分之几（做空从低点往上量）===")
    print("（retr=%.2f tol=%.2f；100%% = 用户口径的突破K高点）"
          % (args.retr, args.tol))
    print()
    print("%-8s %4s %9s %7s %9s %8s %8s" %
          ("止损深度", "n", "毛R", "t", "净R", "胜率", "风险%"))
    for sd in (0.60, 0.70, 0.80, 0.90, 1.00):
        rows = _rows(bars, args.retr, args.tol, target_r=args.target_r,
                     stop_depth=sd)
        if not rows:
            print("%-8.2f %4d  （无成交）" % (sd, 0))
            continue
        s = BT.summarize([{"ts": 0, "r_gross": x["r_gross"],
                           "fee_r": BT.fee_r(x["risk_pct"]),
                           "r_net": x["r_gross"] - BT.fee_r(x["risk_pct"]),
                           "risk_pct": x["risk_pct"], "why": x["why"]}
                          for x in rows])
        print("%-8.2f %4d %+9.4f %+7.2f %+9.4f %7.1f%% %8.3f"
              % (sd, s["n"], s["gross"], s["gross_t"], s["net"],
                 s["win_rate"] * 100, s["risk_pct_med"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
