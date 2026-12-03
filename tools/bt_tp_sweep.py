#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TP-1：止盈倍数扫参 —— 4R 到底该改成多少？

## 为什么要这个工具

实测（37 笔真实资金平仓 + 54 条计划）：

    最大浮盈 MFE   中位 0.117R   p75 0.402R   p95 1.095R   最大 1.674R
    规划止盈       中位 3.474R   p75 4.185R   p95 5.365R
    能到 4.27R 的  0 / 37 笔

也就是**止盈设在一个历史价格从未到过的位置**。它不是"太晚"，是"不存在"。

## 但"改小"不等于"改好"

止盈变小 → 胜率上升、单笔收益下降。净期望变好还是变坏，**必须回测**，
不能靠"看上去更合理"。这个工具把倍数当变量，用生产口径状态机结算，
报毛/费/净 R 与置信区间。

## 口径纪律（沿用既有报告）

  · 结算用 `bt_zero_decomp.settle_production()` —— **不重写第二份**
  · 参数用 `bt_params.prod_pending_params()` —— 生产真实参数
  · 计划用 `pending_plan.detect_all()` —— 生产真实探测器
  · CI 跨 0 只能写「无法判定」，不许写「正/负期望」

用法：
    python tools/bt_tp_sweep.py --days 117 --multiples 1.0,1.25,1.5,2.0,3.0,4.0
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B                        # noqa: E402
import bt_zero_decomp as Z                    # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading import thesis as T          # noqa: E402

M15 = Z.M15
M5 = Z.M5
M1H = Z.M1H

#: 出场模式 → 覆盖 `OBSERVATION_KEYS`。
#:
#:   prod       现网：5 条观察线全开（含最近的 ema20@15m）
#:   no_fast    去掉 ema20@15m（最近的快线），只留慢线/结构位
#:   slow_only  只留 ema50@15m + ema144@15m（真·慢线）
#:   off        全关 —— 让行情自己走到止损/止盈
#:
#: ★ 为什么用 monkeypatch 而不是给产品加开关：这是**测量反事实**，
#:   不是新功能。产品要加开关得先知道哪个模式值得加。
EXIT_MODES = {
    "prod": None,                                  # None = 不改
    "no_fast": (T.TREND_SLOW_KEY, T.EMA144_LINE_KEY,
                "prior_high@15m", "prior_low@15m"),
    "slow_only": (T.TREND_SLOW_KEY, T.EMA144_LINE_KEY),
    "off": (),
}
EXIT_LABEL = {
    "prod": "现网(5条全开)",
    "no_fast": "去ema20快线(4条)",
    "slow_only": "只留ema50/144",
    "off": "全关(走到止损/止盈)",
}


def ci95(vals):
    """净 R 的 95% 置信区间（正态近似）。"""
    n = len(vals)
    if n < 2:
        return (float("nan"), float("nan"))
    m = statistics.fmean(vals)
    sd = statistics.pstdev(vals)
    se = sd / (n ** 0.5)
    return (m - 1.96 * se, m + 1.96 * se)


def run_one(ctx, params, mult, require_window=True, exit_mode="prod"):
    """用给定 target_r_multiple + 出场模式跑一遍探测 + 生产口径结算。"""
    params = params.__class__(**{**params.__dict__,
                                 "target_r_multiple": float(mult)})
    kinds = [P.KIND_WICKS, P.KIND_INVERSE_V, P.KIND_EMA_REJECT]
    plans, _ = P.detect_all(ctx, params, kinds=kinds,
                            require_window=require_window,
                            include_mirror=True)
    bars15 = ctx.bars15
    bars5 = ctx.bars5          # ★ 属性名是 `bars5`，不是构造参数名 `bars_5m`
    book = ctx.book
    ts15 = [int(b.ts) for b in bars15]

    # ★ 只在结算期间改 `OBSERVATION_KEYS`，结算完立刻恢复 ——
    #   否则下一轮会带着上一轮的设置跑，静默串味。
    _saved = T.OBSERVATION_KEYS
    override = EXIT_MODES.get(exit_mode)
    if override is not None:
        T.OBSERVATION_KEYS = tuple(override)
    try:
        net, gross, fees, rrs = [], [], [], []
        by_kind = {}
        why_cnt = {}
        for pl in plans:
            g, f, why = Z.settle_production(pl, bars15, bars5, book, params,
                                            ts15)
            if g is None:
                why_cnt[why] = why_cnt.get(why, 0) + 1
                continue
            n = g - f
            net.append(n)
            gross.append(g)
            fees.append(f)
            # 出场原因归类（归因用）
            key = ("观察线拒绝" if "observation_reject" in why
                   else "止损" if "stop" in why.lower()
                   else "止盈" if "target" in why.lower() or "tp" in why.lower()
                   else "失效/其他")
            why_cnt[key] = why_cnt.get(key, 0) + 1
            lab = Z.KIND_LABEL.get(pl.kind, pl.kind)
            by_kind.setdefault(lab, []).append(n)
            entry = float(pl.order_price)
            risk = abs(entry - float(pl.stop_price))
            tgt = abs(float(pl.target_price) - entry)
            if risk > 0:
                rrs.append(tgt / risk)
    finally:
        T.OBSERVATION_KEYS = _saved
    return {"net": net, "gross": gross, "fees": fees, "rrs": rrs,
            "by_kind": by_kind, "n_plans": len(plans), "why": why_cnt}


def main(argv=None):
    ap = argparse.ArgumentParser(description="止盈倍数扫参（TP-1）")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--range-db",
                    default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=117)
    ap.add_argument("--multiples", default="1.0,1.25,1.5,2.0,3.0,4.0")
    ap.add_argument("--wicks-only", action="store_true",
                    help="只看三引线（它免窗口闸，样本最大）")
    args = ap.parse_args(argv)

    base = _B.prod_pending_params()
    mults = [float(x) for x in args.multiples.split(",") if x.strip()]

    print("=" * 86)
    print("TP-1 止盈倍数扫参（生产口径状态机结算）")
    print("=" * 86)
    print("生产参数：max_stop_pct=%.4f%%  原 target_r_multiple=%.2f"
          % (float(getattr(base, "max_stop_pct", 0.0)),
             float(getattr(base, "target_r_multiple", 0.0))))

    # ---- 数据（全部复用 bt_zero_decomp 的加载器）----
    bars5 = Z.load_evolution(args.db, M5)
    bars15 = Z.load_evolution(args.db, M15)
    bars1h = Z.load_1h(args.range_db)
    tags = Z.load_tags(args.range_db)
    vols = Z.load_h1_vols(args.db)
    book = Z.load_book(args.db)
    if not bars5 or not bars15 or not bars1h:
        raise SystemExit("K 线不足")

    if args.days:
        cut = bars5[-1].ts - int(args.days) * 86400_000
        bars5 = [b for b in bars5 if b.ts >= cut]
        bars15 = [b for b in bars15 if b.ts >= cut]
        bars1h = [b for b in bars1h if b.ts >= cut]

    hours = []
    for b in bars1h:
        hours.append(Z.W._Bar(b.ts, b.o, b.h, b.l, b.c,
                              vols.get(int(b.ts) // M1H * M1H, 0.0)))

    def tag_of(ts):
        v = tags.get((int(ts) // M1H) * M1H)
        return v if v else ("", "")

    def line_of(ts, key):
        pt = book.at(key, int(ts) + M1H)
        return None if pt is None else float(pt.price)

    wins = P.build_open_windows(hours, tag_of, line_of,
                               vol_mult=P.WINDOW_VOL_MULT,
                               vol_win=P.WINDOW_VOL_WIN,
                               vol_near=P.WINDOW_VOL_NEAR,
                               start_tags=P.WINDOW_START_TAGS,
                               extra_bars=P.WINDOW_EXTRA_BARS)
    ctx = P.PlanContext(bars15=bars15, book=book, bars_1h=hours,
                        bars_5m=bars5, windows=wins)

    ts15 = [int(b.ts) for b in bars15]
    days = (ts15[-1] - ts15[0]) / 86400_000
    print("样本 %.1f 天 / 15m %d 根 / 5m %d 根 / 开仓窗口 %d 个"
          % (days, len(bars15), len(bars5), len(wins)))
    print()

    # ---- 三引线免窗口闸；倒V/EMA 受闸（与生产一致）----
    # ★ 只扫出场模式：止盈倍数已被证明无效（1R~4R 净R 差 0.0003），
    #   拿它当第二个维度只会稀释样本、浪费时间。
    mult = float(getattr(base, "target_r_multiple", 4.0))
    rows = []
    for mode in EXIT_MODES:
        r = run_one(ctx, base, mult, require_window=True, exit_mode=mode)
        r["mode"] = mode
        rows.append(r)
        n = len(r["net"])
        if n:
            lo, hi = ci95(r["net"])
            rows[-1].update(lo=lo, hi=hi)
        print("  出场模式 %-10s → 结算 %d 笔" % (mode, n))

    # ---- 汇总表 ----
    print()
    print("-" * 92)
    print("%-22s %-6s %-9s %-9s %-9s %-8s %-20s"
          % ("出场模式", "n", "毛R/笔", "费R/笔", "净R/笔", "胜率",
             "净R 95%CI"))
    print("-" * 92)
    for r in rows:
        n = len(r["net"])
        if not n:
            print("%-22s （无结算样本）" % EXIT_LABEL.get(r["mode"], r["mode"]))
            continue
        win = sum(1 for x in r["net"] if x > 0) / float(n)
        cross = "跨0（无法判定）" if (r["lo"] <= 0 <= r["hi"]) else (
            "全正" if r["lo"] > 0 else "全负")
        print("%-22s %-6d %-9.4f %-9.4f %-9.4f %-8.1f%% [%+.3f,%+.3f] %s"
              % (EXIT_LABEL.get(r["mode"], r["mode"]), n,
                 statistics.fmean(r["gross"]), statistics.fmean(r["fees"]),
                 statistics.fmean(r["net"]), 100.0 * win,
                 r["lo"], r["hi"], cross))
    print("-" * 92)

    # ---- 出场原因构成（这才是「钱去哪了」的答案）----
    print()
    print("出场原因构成（笔数）：")
    whys = ["观察线拒绝", "止损", "止盈", "失效/其他"]
    print("%-22s " % "出场模式" + " ".join("%-12s" % w for w in whys))
    for r in rows:
        cells = []
        for w in whys:
            cells.append("%-12d" % int(r["why"].get(w, 0)))
        print("%-22s " % EXIT_LABEL.get(r["mode"], r["mode"]) + " ".join(cells))

    # ---- 分形态 ----
    print()
    print("分形态净 R/笔：")
    kinds = ["三引线", "倒V", "EMA拒绝"]
    print("%-22s " % "出场模式" + " ".join("%-20s" % k for k in kinds))
    for r in rows:
        cells = []
        for k in kinds:
            v = r["by_kind"].get(k) or []
            cells.append("%-20s" % ("n=%d %.4f" % (len(v), statistics.fmean(v))
                                    if v else "n=0 -"))
        print("%-22s " % EXIT_LABEL.get(r["mode"], r["mode"]) + " ".join(cells))

    # ---- 结论 ----
    print()
    print("=" * 92)
    print("怎么读这张表")
    print("=" * 92)
    ok = [r for r in rows if r["net"]]
    if ok:
        base_row = [r for r in ok if r["mode"] == "prod"]
        best = max(ok, key=lambda r: statistics.fmean(r["net"]))
        print("  · 净 R 最高：%s（%+.4f R/笔）"
              % (EXIT_LABEL.get(best["mode"]), statistics.fmean(best["net"])))
        if best["lo"] <= 0 <= best["hi"]:
            print("    95%% CI [%+.3f, %+.3f] **跨 0** → 只能写「无法判定」，"
                  "不能写「更优」。" % (best["lo"], best["hi"]))
        else:
            print("    95%% CI [%+.3f, %+.3f] 不跨 0。" % (best["lo"], best["hi"]))
        if base_row:
            d = statistics.fmean(best["net"]) - statistics.fmean(base_row[0]["net"])
            print("  · 相对现网的改善：%+.4f R/笔" % d)
            print("    （117 天约 %d 笔 → 累计 %+.1f R）"
                  % (len(base_row[0]["net"]), d * len(base_row[0]["net"])))
        # 费用的天花板
        if base_row:
            fr = statistics.fmean(base_row[0]["fees"])
            gr = statistics.fmean(best["gross"])
            print("  · 费用地板 = %.4f R/笔；最好的毛 R = %+.4f R/笔"
                  % (fr, gr))
            if gr < fr:
                print("    → 毛边仍低于费用地板，**单靠出场改造无法翻正**。")
                print("      必须同时降费（出场改 maker）或让毛边变大。")
            else:
                print("    → 毛边已高于费用地板，出路是可行的。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
