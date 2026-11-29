# -*- coding: utf-8 -*-
"""三引线背景条件：三条背景代码到底做了几条（A/B 工具）。

## 用户口径

三引线的背景不是「随便一个三引线形状」，而是三条同时成立：

    ① 趋势           —— 顺着趋势，不是逆着
    ② 区间顺向带量突破多次  —— 同一方向的带量突破出现过不止一次
    ③ 价格远离 EMA20  —— 是「远离」，不只是「在某一侧」

## 代码实到哪一步（2026-11-29 逐条核对）

| 背景 | 生产实际 | 证据 |
|---|---|---|
| ① 趋势 | **做了** | `TREND_GATE[KIND_WICKS] = True` → `trend_context()` 比 ema20/ema50：位置错 = `trend_wrong_side` 直接拒，判不出 = `trend_flat` 也拒（`pending_plan.py:1998, 2076-2091`） |
| ② 带量突破多次 | **没做** | `WINDOW_GATE = {KIND_WICKS: False}`（`pending_plan.py:1769`）。而开仓窗口正是由 `WINDOW_VOL_MULT=3.0` / `WINDOW_VOL_NEAR=2` / `WINDOW_START_TAGS=(BREAKOUT, REVERSAL)` 定义的那件事。三引线被**显式豁免** |
| ③ 远离 EMA20 | **只做了「哪一侧」** | `guard_preconditions` 末尾只有 `close < fast.price` / `close > fast.price`（`pending_plan.py:2785-2788`）。**没有任何距离阈值**。函数名与注释都写「远离」 |

结论：三条背景里 **1 条做了、1 条只做了符号、1 条没做**。

## 这个工具干什么

1. **不重写窗口判定**：先 `detect_all` 拿全集（生产口径，`WINDOW_GATE` 原样），
   再把 `WINDOW_GATE[三引线]` 临时置 True 跑一次，两次结果做**集合关系**对比。
   闸门只可能让集合变小，所以「施加窗口闸」= 取子集，不需要复制任何判定逻辑。
2. **不重写结算**：全部复用 `bt_zero_decomp.settle_production`。
3. **③ 的距离**是新指标（生产里没有），所以只能在本工具里算 ——
   ★ 这是**测量参数，不是生产参数**，报告中必须标明它没有被部署。
4. 逐档报 A/B：基线 / +窗口闸 / +窗口闸+距离阈值（0.5% / 1% / 2%）。

## 用法

    .venv/bin/python tools/bt_zero_context.py --days 117
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B                      # noqa: E402
import bt_zero_decomp as ZD                 # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading import thesis as T         # noqa: E402

KIND = P.KIND_WICKS
LABEL = "三引线"

#: ③ 的候选阈值（%，按 |close − ema20| / close 计）。**测量参数，未部署。**
DIST_THRESHOLDS = (0.5, 1.0, 2.0)


# ---------------------------------------------------------------- 距离（③）

def guard_line(book, close_ms):
    """按生产同一条回退链取「判位置用的那条线」。

    ★ 这里**复制**了 `guard_preconditions` 的取值优先级
    （`FAST_LINE_KEY` → `GUARD_LINE_FALLBACKS`），因为生产没有把它单独
    暴露成函数。这本身就是「同一判定两个来源」的隐患 ——
    记在报告里，后续应当把它抽成 `pending_plan.guard_line()` 让两边共用。
    在抽出来之前，本工具只拿它算**距离**，不改任何放行/拒绝的判定。
    """
    p = book.at(T.FAST_LINE_KEY, int(close_ms))
    if p is not None:
        return float(p.price), T.FAST_LINE_KEY
    for alt in P.GUARD_LINE_FALLBACKS:
        p = book.at(alt, int(close_ms))
        if p is not None:
            return float(p.price), alt
    return None, None


def distance_pct(close, line):
    """|close − line| / close，单位 %。任一端缺失返回 None。

    ★ 用**绝对值**：「远离」不分上下侧。上侧远离和下侧远离是同一件事，
      哪一侧才算对是背景方向问题（①③ 各管一段），不该混进距离里。
    """
    if close is None or line is None:
        return None
    try:
        c = float(close)
        if c == 0:
            return None
        return abs(c - float(line)) / abs(c) * 100.0
    except (TypeError, ValueError):
        return None


def filter_by_distance(rows, min_pct):
    """按距离阈值筛。`min_pct <= 0` = 不过滤。

    ★ 算不出距离的行在设了阈值时**一律排除**（保守）：
      「不知道」不许当成「满足」。这条与 `guard_preconditions` 取不到线就拒
      是同一个原则。
    """
    if not min_pct or min_pct <= 0:
        return list(rows)
    return [r for r in rows
            if r.get("dist_pct") is not None and r["dist_pct"] >= min_pct]


def subset_of(sub, sup):
    """`sub` 的 key 是否全部落在 `sup` 里（闸门只许收缩，不许新增）。"""
    return set(sub) <= set(sup)


# ---------------------------------------------------------------- 主流程

def _key(pl):
    return (pl.kind, str(pl.direction), int(pl.effective_claim_ts),
            round(float(pl.order_price), 2))


def _dedupe(plans):
    seen, out = set(), []
    for pl in plans:
        k = _key(pl)
        if k in seen:
            continue
        seen.add(k)
        out.append(pl)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="三引线背景条件 A/B")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--range-db",
                    default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=117)
    args = ap.parse_args(argv)

    params = _B.prod_pending_params()
    bars5 = ZD.load_evolution(args.db, ZD.M5)
    bars15 = ZD.load_evolution(args.db, ZD.M15)
    bars1h = ZD.load_1h(args.range_db)
    tags = ZD.load_tags(args.range_db)
    vols = ZD.load_h1_vols(args.db)
    book = ZD.load_book(args.db)
    if not (bars5 and bars15 and bars1h):
        raise SystemExit("K 线不足")

    if args.days:
        cut = bars5[-1].ts - int(args.days) * 86400_000
        bars5 = [b for b in bars5 if b.ts >= cut]
        bars15 = [b for b in bars15 if b.ts >= cut]
        bars1h = [b for b in bars1h if b.ts >= cut]

    ts15 = [int(b.ts) for b in bars15]
    days = (ts15[-1] - ts15[0]) / 86400_000
    close5 = {int(b.ts): float(b.c) for b in bars5}

    hours = [ZD.W._Bar(b.ts, b.o, b.h, b.l, b.c,
                       vols.get(int(b.ts) // ZD.M1H * ZD.M1H, 0.0))
             for b in bars1h]

    def tag_of(ts):
        v = tags.get((int(ts) // ZD.M1H) * ZD.M1H)
        return v if v else ("", "")

    def line_of(ts, key):
        pt = book.at(key, int(ts) + ZD.M1H)
        return None if pt is None else float(pt.price)

    wins = P.build_open_windows(hours, tag_of, line_of,
                                vol_mult=P.WINDOW_VOL_MULT,
                                vol_win=P.WINDOW_VOL_WIN,
                                vol_near=P.WINDOW_VOL_NEAR,
                                start_tags=P.WINDOW_START_TAGS,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    ctx = P.PlanContext(bars15=bars15, book=book, bars_1h=hours,
                        bars_5m=bars5, windows=wins)

    print("=" * 80)
    print("三引线背景条件对账 + 逐闸 A/B")
    print("=" * 80)
    print("样本 %.1f 天  5m %d / 15m %d / 开仓窗口 %d 个"
          % (days, len(bars5), len(bars15), len(wins)))
    print()
    print("三条背景的代码状态：")
    print("  ① 趋势            ✅ 做了    TREND_GATE[三引线]=True → trend_context")
    print("  ② 带量突破多次    ❌ 没做    WINDOW_GATE[三引线]=False（显式豁免）")
    print("  ③ 远离 EMA20      ⚠ 半个    guard_preconditions 只判「哪一侧」，无距离阈值")
    print()

    # ---- 集合关系：不加闸（生产口径） vs 加闸（临时覆写）
    orig_gate = dict(P.WINDOW_GATE)
    try:
        P.WINDOW_GATE[KIND] = False
        base_plans, _ = P.detect_all(ctx, params, kinds=[KIND],
                                     require_window=True, include_mirror=True)
        base = _dedupe(base_plans)

        P.WINDOW_GATE[KIND] = True
        win_plans, win_stats = P.detect_all(ctx, params, kinds=[KIND],
                                            require_window=True,
                                            include_mirror=True)
        win = _dedupe(win_plans)
    finally:
        P.WINDOW_GATE.clear()
        P.WINDOW_GATE.update(orig_gate)

    base_keys = [_key(p) for p in base]
    win_keys = [_key(p) for p in win]
    ok_subset = subset_of(win_keys, base_keys)
    print("计划集合：")
    print("  基线（生产口径，三引线免闸）  %d 条" % len(base))
    print("  施加窗口闸后                  %d 条（被拒 %d 条，%.0f%%）"
          % (len(win), len(base) - len(win),
             100.0 * (len(base) - len(win)) / max(1, len(base))))
    print("  子集关系：%s" % ("✅ 加闸后是基线的子集（闸门只收缩）"
                             if ok_subset else "⚠ 不是子集，说明两次 detect 不一致"))
    if win_stats:
        n_out = sum(v for k, v in win_stats.items() if "outside_window" in str(k))
        if n_out:
            print("  detect_all 自报 outside_window 拒绝 %d 次" % n_out)
    print()

    # ---- ③ 距离分布
    dist_rows = []
    for pl in base:
        cm = int(pl.effective_claim_ts) + P._space_ms("5m")
        lp, lk = guard_line(book, cm)
        c = close5.get(int(pl.bar_ts))
        d = distance_pct(c, lp)
        dist_rows.append(d)
    have = [d for d in dist_rows if d is not None]
    print("③ 决策时刻 |close − ema20| / close 的分布（n=%d，缺线 %d）："
          % (len(have), len(dist_rows) - len(have)))
    if have:
        print("  中位 %.3f%%  p25 %.3f%%  p75 %.3f%%  最大 %.3f%%"
              % (ZD.quantile(have, 0.5), ZD.quantile(have, 0.25),
                 ZD.quantile(have, 0.75), max(have)))
        for t in DIST_THRESHOLDS:
            k = sum(1 for d in have if d >= t)
            print("  ≥ %.1f%%：%d 条（%.0f%%）"
                  % (t, k, 100.0 * k / len(have)))
    print()

    # ---- 结算全集（只结算一次），再按闸取子集
    print("结算 %d 条基线计划（生产状态机，起点 bisect）……" % len(base))
    settled, skipped = {}, 0
    for pl in base:
        g, f, why = ZD.settle_production(pl, bars15, bars5, book, params, ts15)
        if g is None:
            skipped += 1
            continue
        cm = int(pl.effective_claim_ts) + P._space_ms("5m")
        lp, _lk = guard_line(book, cm)
        settled[_key(pl)] = dict(
            gross_r=g, fee_r=f, net_r=g - f,
            ts=int(pl.effective_claim_ts),
            side=str(pl.direction),
            dist_pct=distance_pct(close5.get(int(pl.bar_ts)), lp))
    print("  结算成功 %d，未结算 %d" % (len(settled), skipped))
    print()

    win_set = set(win_keys)
    base_rows = list(settled.values())
    win_rows = [r for k, r in settled.items() if k in win_set]

    combos = [("基线（生产口径：三引线免闸）", base_rows)]
    combos.append(("+ 窗口闸（② 带量突破多次）", win_rows))
    for t in DIST_THRESHOLDS:
        combos.append(("+ 窗口闸 + 距离 ≥ %.1f%%（③ 远离）" % t,
                       filter_by_distance(win_rows, t)))

    print("=" * 80)
    print("A/B：施加背景后样本与期望怎么变")
    print("=" * 80)
    print("%-34s %5s %8s %8s %8s  %-20s %s"
          % ("口径", "n", "毛/笔", "费/笔", "净/笔", "净 95%CI", "判定"))
    print("-" * 80)
    for name, rows in combos:
        st = ZD.core_stats(rows)
        if not st.get("n"):
            print("%-34s %5d  %s" % (name, 0, "无样本"))
            continue
        if ZD.have_cross_ci(st):
            verdict = "跨0·无法判定"
        elif st["lo"] > 0:
            verdict = "可确认正"
        else:
            verdict = "可确认负"
        print("%-34s %5d %+8.3f %8.3f %+8.3f  [%+.3f, %+.3f]     %s"
              % (name, st["n"], st["gross_per"], st["fee_per"],
                 st["net_per"], st["lo"], st["hi"], verdict))

    print()
    print("按方向拆开（做多=基准版，做空=镜像版）：")
    print("%-34s %-6s %5s %8s %8s %8s  %s"
          % ("口径", "方向", "n", "毛/笔", "费/笔", "净/笔", "净 95%CI"))
    print("-" * 80)
    for name, rows in combos:
        for d in (P.UP, P.DOWN):
            # ★ 方向常量是**小写** `'up'/'down'`（`pending_plan.UP`）。
            #   第一版写 `str(...).upper() == d`，一边大写一边小写，
            #   于是逐方向一行都印不出来而且不报错 —— 又是"大小写两个来源"。
            sub = [r for r in rows if str(r.get("side")).lower() == str(d).lower()]
            st = ZD.core_stats(sub)
            if not st.get("n"):
                continue
            print("%-34s %-6s %5d %+8.3f %8.3f %+8.3f  [%+.3f, %+.3f]"
                  % (name, d, st["n"], st["gross_per"], st["fee_per"],
                     st["net_per"], st["lo"], st["hi"]))

    print()
    print("★ 距离阈值是**测量参数，未部署到生产**。生产里 `guard_preconditions`")
    print("  只判「在哪一侧」，没有距离阈值 —— 本表是「如果加上会怎样」的实验。")
    print("★ 结算区间/尾部/前后半段请看 docs/REPORT-三形态-背景条件.md。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
