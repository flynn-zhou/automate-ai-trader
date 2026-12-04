# -*- coding: utf-8 -*-
"""P2-a：查清 `surprise_bar` 为什么 117 天只有 21 笔。

## 这不是「把它变多」的工具

用户要的是解释，不是调参。本工具**只读不写**，不改任何生产参数。
结论若是「500 点本来就该这么稀有」，那 21 笔是对的，不该动它；
若是「条件不严、是被别的分支吃了」，那才值得讨论。

## 三个要分开回答的问题

1. **市场机会有多少？**（与策略无关）
   全部 5m 根里，顺向 `close-open` ≥ 500 点的根占几成？
   —— 这是「500 点在这个品种上到底算不算难得」的客观答案。

2. **持仓期里遇上多少？**（分母是机会）
   状态机在每个持仓根都会算一次 `_surprise_hit`（`thesis.py:1941`）。
   统计总判定次数、判定为真的次数 —— 后者才是「真的有惊喜但没走」的候选。

3. **★ 有多少被前面的分支吃掉了？**（遮蔽）
   分支顺序是 panic → stop → target → surprise。
   一根同时「顺向 500 点」又「打到 4R 止盈」的 K 线，会被记成 `target`，
   **永远不会**记成 `surprise_bar`。而大顺向根本来就最容易同时打到止盈。
   所以「21 笔」可能不是「惊喜难得」，而是「惊喜被止盈吃掉了」。

## 判读

- 若问题 1 的占比本来就极低（如 <0.5%）→ 21 笔是数学上的正常值，
  **500 点对这个品种就是稀缺事件**，不该为了「多几笔」去降阈值。
- 若问题 3 的遮蔽量远大于实际触发量 → 真正的结论是
  「惊喜K线这条规则在生产里几乎没机会独立生效」，
  它和 4R 止盈是**重叠的功能**，不是两条独立出口。

用法：
  python tools/diag_surprise_bar.py
  python tools/diag_surprise_bar.py --days 117
  python tools/diag_surprise_bar.py --pts 300,400,500,700,1000
  python tools/diag_surprise_bar.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B                              # noqa: E402
import bt_zero_decomp as _D                         # noqa: E402
from ai_trader.trading import pending_plan as P     # noqa: E402
from ai_trader.trading import thesis as T           # noqa: E402

M1H = 3_600_000
DEFAULT_PTS = (300.0, 400.0, 500.0, 700.0, 1000.0)

#: 会「抢在 surprise 之前」关仓的分支（顺序见 `_close_position`）
SHADOWING = ("panic_bar", "stop", "target", "ratchet_stop")


# ======================================================================
# 纯函数（可单测）
# ======================================================================

def directional_move(bar, direction):
    """这根 5m 的**顺向** `close-open` 幅度（点）。

    与生产 `_surprise_hit` 同口径：只用 close 与 open，
    不用影线极值 —— 判据用最好的一刻、成交用较差的一刻会让样本虚高。
    """
    o = float(getattr(bar, "o", 0.0) or 0.0)
    c = float(getattr(bar, "c", 0.0) or 0.0)
    if o <= 0:
        return 0.0
    return (c - o) if str(direction).upper() == T.UP else (o - c)


def bar_frequency(bars, pts):
    """全部 5m 根里，顺向幅度 ≥ pts 的占比（多空各算）。"""
    out = {}
    for d in (T.UP, T.DOWN):
        moves = [directional_move(b, d) for b in bars]
        hit = sum(1 for m in moves if m >= float(pts))
        n = len(moves)
        out[d] = {"n": n, "hit": hit, "rate": (hit / n) if n else 0.0}
    return out


def classify_shadow(actions):
    """从一次持仓的 action 列表里，找出「最后是哪条出口关的仓」。"""
    for a in actions:
        if a.kind == "close" and a.price is not None:
            return str(a.reason or "")
    return ""


def summarize(calls, fired, shadow_by):
    """把计数整理成结论用的字典。"""
    hits = sum(1 for c in calls if c.get("hit"))
    return {
        "evaluated": len(calls),          # 判定次数（= 持仓根数）
        "true": hits,                     # 判据为真的次数
        "fired": fired,                   # 真的以 surprise_bar 出手
        "shadowed": max(0, hits - fired),  # 命中了但被前面分支吃掉
        "shadow_by": dict(shadow_by),
        "true_rate": (hits / len(calls)) if calls else 0.0,
    }


# ======================================================================
# 跑
# ======================================================================

def run_instrumented(plans, all15, all5, book, params, ts15, pts):
    """在指定阈值下跑生产状态机，并记录每次 `_surprise_hit` 判定。

    返回 (calls, fired_reasons)。
    ★ 用 monkeypatch 而不是复制一份状态机：复制会立刻和生产分叉，
      而这里要回答的恰恰是「生产为什么是这个数」。
    """
    calls = []
    reasons = []
    orig = T._surprise_hit

    def spy(thesis, bar, entry_ref=None):
        got = orig(thesis, bar, entry_ref)
        calls.append({"ts": int(getattr(bar, "ts", 0) or 0),
                      "move": None if got is None else float(got),
                      "hit": got is not None})
        return got

    # ★ 参数是 frozen dataclass：**不能**在 finally 里回写（会抛
    #   FrozenInstanceError，第一版就是这么崩的）。要覆盖就用 `replace`
    #   造一份新的 —— 于是「回测不会改到生产参数对象」变成结构性保证，
    #   而不是靠「记得还原」。
    eff = params
    if pts is not None:
        import dataclasses
        eff = dataclasses.replace(params, surprise_pts=float(pts))

    T._surprise_hit = spy
    try:
        for pl in plans:
            risk = abs(float(pl.order_price) - float(pl.stop_price))
            if risk <= 0:
                reasons.append("risk<=0")
                continue
            th = P.to_thesis(pl, params=eff)
            try:
                start = _D.resolve_start(ts15, pl, "15m")
                res = T.run(th, all15, book, start_at=start, entry_bars=all5,
                            claim_on_entry=bool(
                                getattr(pl, "claim_on_entry", False)))
            except Exception as exc:                     # noqa: BLE001
                reasons.append("err:%s" % str(exc)[:24])
                continue
            reasons.append(classify_shadow(res.actions))
    finally:
        T._surprise_hit = orig
    return calls, reasons


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="surprise_bar 稀有度诊断（P2-a）")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--range-db",
                    default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=117)
    ap.add_argument("--pts", default=",".join(str(int(x)) for x in DEFAULT_PTS))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    params = _B.prod_pending_params()
    prod_pts = float(getattr(params, "surprise_pts", 0.0) or 0.0)

    bars5 = _D.load_evolution(args.db, _D.M5)
    bars15 = _D.load_evolution(args.db, _D.M15)
    bars1h = _D.load_1h(args.range_db)
    tags = _D.load_tags(args.range_db)
    vols = _D.load_h1_vols(args.db)
    book = _D.load_book(args.db)
    if not bars5 or not bars15 or not bars1h:
        raise SystemExit("K 线不足")

    if args.days:
        cut = bars5[-1].ts - int(args.days) * 86400_000
        bars5 = [b for b in bars5 if b.ts >= cut]
        bars15 = [b for b in bars15 if b.ts >= cut]
        bars1h = [b for b in bars1h if b.ts >= cut]

    pts_list = [float(x) for x in str(args.pts).split(",") if x.strip()]
    ts15 = [int(b.ts) for b in bars15]

    # ---- 问题 1：市场机会（与策略无关）
    freq = {str(int(p)): bar_frequency(bars5, p) for p in pts_list}

    # ---- 计划
    import bt_wicks_ab as W
    hours = [W._Bar(b.ts, b.o, b.h, b.l, b.c,
                    vols.get(int(b.ts) // M1H * M1H, 0.0)) for b in bars1h]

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
    plans, _errs = P.detect_all(ctx, params,
                                kinds=list(_D.KIND_MAP.values()),
                                require_window=True, include_mirror=True)
    if not plans:
        raise SystemExit("没有计划可测")

    # ---- 问题 2/3：在生产阈值下跑到「判定次数」和「实际出手」
    calls, reasons = run_instrumented(plans, bars15, bars5, book, params,
                                      ts15, None)
    fired = sum(1 for r in reasons if r == "surprise_bar")
    shadow_by = {}
    for r in reasons:
        if r in SHADOWING:
            shadow_by[r] = shadow_by.get(r, 0) + 1
    stats = summarize(calls, fired, shadow_by)

    out = {
        "days": args.days, "plans": len(plans), "prod_pts": prod_pts,
        "bar_frequency": freq,
        "surprise": stats,
        "exit_reasons": _count(reasons),
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print("=" * 78)
    print("P2-a：surprise_bar 稀有度诊断（只读，不改任何参数）")
    print("=" * 78)
    print("计划 %d 个｜样本 %d 天｜生产阈值 %.0f 点" % (len(plans), args.days,
                                                      prod_pts))
    print()
    print("【问题 1】市场机会：全部 5m 根里顺向 close-open 达标的占比")
    print("  %-8s %-14s %-14s" % ("阈值", "做多", "做空"))
    for p in pts_list:
        f = freq[str(int(p))]
        print("  %-8.0f %-14s %-14s"
              % (p,
                 "%d/%d (%.2f%%)" % (f[T.UP]["hit"], f[T.UP]["n"],
                                     f[T.UP]["rate"] * 100),
                 "%d/%d (%.2f%%)" % (f[T.DOWN]["hit"], f[T.DOWN]["n"],
                                     f[T.DOWN]["rate"] * 100)))
    print()
    print("【问题 2】持仓期判定")
    print("  判定次数（持仓根数）  %d" % stats["evaluated"])
    print("  判据为真            %d（%.2f%%）"
          % (stats["true"], stats["true_rate"] * 100))
    print("  真的以它出手        %d" % stats["fired"])
    print()
    print("【问题 3】被前面分支吃掉")
    print("  命中但未出手        %d" % stats["shadowed"])
    if stats["shadow_by"]:
        print("  各出口关仓笔数：")
        for k, v in sorted(stats["shadow_by"].items(), key=lambda x: -x[1]):
            print("    %-14s %d" % (k, v))
    print()
    print("【全部出场原因分布】")
    for k, v in sorted(out["exit_reasons"].items(), key=lambda x: -x[1])[:10]:
        print("  %-24s %d" % (k or "(未平仓)", v))
    print()
    if stats["true"] and stats["fired"] < stats["true"]:
        print("★ 判据为真 %d 次，实际出手 %d 次 → 遮蔽 %d 次（%.0f%%）。"
              % (stats["true"], stats["fired"], stats["shadowed"],
                 100.0 * stats["shadowed"] / stats["true"]))
        print("  这说明「惊喜K线」和它前面的出口（尤其 4R 止盈）是**重叠功能**，")
        print("  不是一个独立生效的通道。")
    else:
        print("★ 判据为真与实际出手一致：没有遮蔽，21 笔就是「市场没给那么多机会」。")
    return 0


def _count(items):
    out = {}
    for r in items:
        out[r or "(未平仓)"] = out.get(r or "(未平仓)", 0) + 1
    return out


if __name__ == "__main__":
    sys.exit(main())
