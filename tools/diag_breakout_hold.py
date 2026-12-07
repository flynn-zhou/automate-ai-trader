# -*- coding: utf-8 -*-
"""区分度测试：突破根之后**下一根 1h** 刺破/收回 有没有信息。

## 用户的口径（2026-12-08，逐字）

  「上涨1h突破，判断下一根1h有没有上引线价格超过反包的那根1h K线的最高点，
    这个有没有影响。你看假如突破了上一根K线的最高点，意味着向上延续上一根1h
    突破K的态势，但是价格又回来，说明暂时失败！下跌镜像！」

## 我怎么编码的（先说清楚，免得测的不是你要的）

「反包的那根 1h K 线」= 策略内部的**突破根** b = bars[i]（它就是那根大 K）。
对照极值取突破根自己的极值，与策略的止损位是同一个价 —— 这不是巧合：
break_support 的止损本来就定义为「突破 K 的极值」，语义是「破位这件事本身不成立」。

  上涨（做多镜像）：刺破 = next.high > 突破根 high
                    收回 = next.close <= 突破根 high（价格又回来）
  下跌（做空基准）：刺破 = next.low < 突破根 low
                    收回 = next.close >= 突破根 low

每笔分三类：
    pierce_hold  刺破且站稳  → 延续确认
    pierce_fail  刺破又收回  → 用户说的「暂时失败」
    no_pierce    没碰到      → 延续没发生

## 这是「区分度」测试，不是「挑最优格」

要回答的是：这三类的期望值**是否不同**、以及差异是否超出噪声。
如果三类一样，这个条件就没有区分度，加不加都不改变结果。

## 结算口径

复用 bt_break_support.settle_plan（plan 自带目标价、朴素逐根、同根触停按止损），
与《REPORT-跌破支撑策略-第二轮》同源，不另写一套。费按该工具的 fee_r 折算。

用法：
    python tools/diag_breakout_hold.py
    python tools/diag_breakout_hold.py --hold 48 --retr 0.5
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

import ai_trader.trading.break_support as BS          # noqa: E402
import bt_break_support as BT                        # noqa: E402
from tools import bt_wicks_ab as W                   # noqa: E402


def _stat(rows, key="r_net"):
    n = len(rows)
    if not n:
        return None
    xs = [r[key] for r in rows]
    m = sum(xs) / n
    sd = 0.0
    if n > 1:
        sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    t = (m / (sd / math.sqrt(n))) if sd > 0 else 0.0
    return {"n": n, "gross": sum(r["r_gross"] for r in rows) / n,
            "net": m, "t": t,
            "win": sum(1 for x in xs if x > 0) / n}


def _row(tag, st):
    if st is None:
        return "  %-18s n=0" % tag
    return ("  %-18s n=%-4d 毛%+7.3f 净%+7.3f 胜率%5.1f%% t%+6.2f"
            % (tag, st["n"], st["gross"], st["net"], st["win"] * 100, st["t"]))


def _classify(plan, bars, i):
    """返回 pierce_hold / pierce_fail / no_pierce，以及刺破幅度。"""
    if i + 1 >= len(bars):
        return None, 0.0
    b = bars[i]
    nb = bars[i + 1]
    short = str(plan.direction).lower() == BS.DOWN
    if short:
        ref = float(b.l)
        rng_ref = float(b.h) - ref
        pierce = float(nb.l) < ref
        held = float(nb.c) < ref
        depth = (ref - float(nb.l)) if pierce else 0.0
    else:
        ref = float(b.h)
        rng_ref = ref - float(b.l)
        pierce = float(nb.h) > ref
        held = float(nb.c) > ref
        depth = (float(nb.h) - ref) if pierce else 0.0
    if not pierce:
        return "no_pierce", 0.0
    return (("pierce_hold" if held else "pierce_fail"),
            (depth / rng_ref * 100.0 if rng_ref > 0 else 0.0))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kbar-db", default=os.path.join(_ROOT, "data/kbar.db"))
    ap.add_argument("--hold", type=int, default=48)
    ap.add_argument("--retr", type=float, default=0.5)
    ap.add_argument("--tol", type=float, default=0.10)
    ap.add_argument("--target-r", type=float, default=2.0)
    ap.add_argument("--wait", type=int, default=3)
    args = ap.parse_args()

    bars5 = W.load_bars(args.kbar_db, 0, interval=300_000)
    bars = W.aggregate_h1(bars5, 12)
    print("1h K %d 根（由 5m %d 根聚合，带成交量）" % (len(bars), len(bars5)))

    params = BS.BreakSupportParams(retr=args.retr, tol=args.tol,
                                   target_r=args.target_r, wait=args.wait)
    print("参数：%s" % params.describe())

    plans = BS.detect(bars, params)
    print("探测到计划 %d 个（多单 %d / 空单 %d）"
          % (len(plans),
             sum(1 for p in plans if str(p.direction).lower() == BS.UP),
             sum(1 for p in plans if str(p.direction).lower() == BS.DOWN)))

    rows = []
    skipped = 0
    for p in plans:
        i = int(p.bar_index)
        cls, depth = _classify(p, bars, i)
        if cls is None:
            skipped += 1
            continue
        out = BT.settle_plan(p, bars, args.hold)
        if out is None:
            continue
        r_gross, risk_pct, why = out
        fee = BT.fee_r(risk_pct)
        rows.append({"ts": int(p.bar_ts), "dir": str(p.direction).lower(),
                     "cls": cls, "depth_pct": depth,
                     "r_gross": r_gross, "fee_r": fee,
                     "r_net": r_gross - fee, "why": why})
    print("（无下一根的样本 %d 个已跳过）" % skipped)
    if not rows:
        print("!! 无样本")
        return 1

    print("")
    print("=== 全样本 ===")
    print(_row("全部", _stat(rows)))

    print("")
    print("=== 按三类拆（问题：有没有区分度）===")
    for cls in ("no_pierce", "pierce_fail", "pierce_hold"):
        print(_row(cls, _stat([r for r in rows if r["cls"] == cls])))

    print("")
    print("=== 按方向 x 三类 ===")
    for d in ("down", "up"):
        sub = [r for r in rows if r["dir"] == d]
        print("  方向 %s（共 n=%d，净 %+.3f）"
              % (d, len(sub), (_stat(sub) or {}).get("net", 0.0)))
        for cls in ("no_pierce", "pierce_fail", "pierce_hold"):
            print(_row("    " + cls, _stat([r for r in sub if r["cls"] == cls])))

    print("")
    print("=== 作为过滤器：只留一类，组合期望会怎样 ===")
    print("  %-26s %-6s %s" % ("保留策略", "n", "净R/笔"))
    for keep in (("全部", None),
                 ("只留 pierce_fail", ("pierce_fail",)),
                 ("只留 pierce_hold", ("pierce_hold",)),
                 ("只留 no_pierce", ("no_pierce",)),
                 ("剔除 pierce_fail", ("no_pierce", "pierce_hold")),
                 ("剔除 no_pierce", ("pierce_fail", "pierce_hold"))):
        label, allow = keep
        sub = rows if allow is None else [r for r in rows if r["cls"] in allow]
        st = _stat(sub)
        if st is None:
            print("  %-26s n=0" % label)
            continue
        print("  %-26s n=%-4d  净%+7.3f t%+6.2f"
              % (label, st["n"], st["net"], st["t"]))

    print("")
    print("=== 刺破幅度分档（只在 pierce 样本内）===")
    pc = [r for r in rows if r["cls"] != "no_pierce"]
    if pc:
        pc.sort(key=lambda r: r["depth_pct"])
        k = max(1, len(pc) // 3)
        for name, seg in (("刺破最浅 1/3", pc[:k]),
                          ("中间 1/3", pc[k:2 * k]),
                          ("刺破最深 1/3", pc[2 * k:])):
            print(_row(name, _stat(seg)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())