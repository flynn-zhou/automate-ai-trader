# -*- coding: utf-8 -*-
"""SnR 吞没位 · **S1 频次扫描**（只看笔数，不测盈亏）。

对应 `docs/SPEC-SnR-吞没位.md` §5 的 S1 阶段：

    空档度量(2) × 空档阈值(4) × 守住根数(3) = 24 组
    固定 k=3、止盈 A（S1 不测盈亏）
    产出：每组笔数 + 过滤留存率
    通过条件：202 天合计 ≥ 30 笔的组进入 S2

## 为什么先只数笔数

如果两道强过滤（空档 + 5m 确认）叠加之后只剩十几笔，那么后面
"算均 R、比止盈口径、切前后半段"全是**在噪声上做选择**——
组数越多，挑出来的那组越好看，但那是多重检验的产物，不是边缘。

所以这一步的产出只有两个：**能不能测**，以及**哪道过滤最狠**。

## 纪律：漏斗不许是第二个口径来源

这个项目栽过 8 次「同一判定两个来源」（见
`docs/CONVENTION-回测口径自检.md`）。漏斗要逐层计数，天然会重写一遍
`scan()` 的判定顺序 —— 那就成了第二个真相。

对策不是"小心一点"，是**机器每次核对**：

    funnel() 的终值  ==  len(scan(params))

不一致就 `SystemExit`。这样漏斗要么和生产口径一致，要么当场报错，
不存在"慢慢漂开"的中间状态。

## 不测盈亏（本阶段刻意）

`risk` / `fee_over_r` 只用于报"费占 1R"这个**成本画像**，
不算任何净 R。S1 通过之后才进 S2（k 曲线）和 S3（止盈三候选）。

用法::

    python tools/bt_snr.py                      # 全量 24 组
    python tools/bt_snr.py --pivot-n 0          # 关掉 R2b 尖顶强度
    python tools/bt_snr.py --funnel-only        # 只打漏斗
    python tools/bt_snr.py --md                 # 出 markdown（贴报告用）
"""
from __future__ import annotations

import argparse
import bisect
import os
import sqlite3
import statistics
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import snr_level as S  # noqa: E402

#: 20 天 = 判定"能不能测"的样本门槛（规格 §5 / §6 P2）。
MIN_TRADES = 30


class Bar(object):
    """与 `bt_wicks_ab._Bar` 同形（ts/o/h/l/c/v），`snr_level._norm` 认这个。"""

    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts: int, o: float, h: float, l: float,
                 c: float, v: float = 0.0) -> None:
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


# ---------------------------------------------------------------- 数据

def load_bars(db: str, interval: int,
              lo: Optional[int] = None,
              hi: Optional[int] = None) -> List[Bar]:
    """从 `kbar_evolution` 读一个周期。**只读**打开，不写生产库。"""
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        sql = ("SELECT ts,o,h,l,c,vol FROM kbar_evolution "
               "WHERE interval_ms=?")
        args: List[Any] = [interval]
        if lo is not None:
            sql += " AND ts>=?"
            args.append(lo)
        if hi is not None:
            sql += " AND ts<=?"
            args.append(hi)
        sql += " ORDER BY ts"
        return [Bar(*r) for r in con.execute(sql, args)]
    finally:
        con.close()


def overlap_window(db: str, iv_a: int, iv_b: int) -> Tuple[int, int]:
    """两个周期的**重叠**区间。规格 §5 的样本就是 15m ∩ 5m。"""
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        def rng(iv):
            return con.execute(
                "SELECT MIN(ts), MAX(ts) FROM kbar_evolution "
                "WHERE interval_ms=?", (iv,)).fetchone()
        a, b = rng(iv_a), rng(iv_b)
    finally:
        con.close()
    if not a or not b or a[0] is None or b[0] is None:
        raise SystemExit("kbar_evolution 里缺 %d 或 %d 周期" % (iv_a, iv_b))
    return max(a[0], b[0]), min(a[1], b[1])


def _day(ms: int) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 漏斗

def funnel(bars15: Sequence[Any], bars5: Sequence[Any],
           p: S.ScanParams) -> Tuple[Dict[str, int], List[Dict[str, Any]]]:
    """逐层计数 + 复用 `scan()` 取信号。返回 (计数, 信号)。

    ★ 每一层的判据必须与 `snr_level.scan()` 逐字同源（同一批私有函数、
      同样的参数），最后再用 `len(scan(...))` 对账。见模块 docstring。
    """
    bs15 = S._norm_all(bars15)          # noqa: SLF001 —— 与 scan 同源
    bs5 = S._norm_all(bars5)            # noqa: SLF001
    ts5 = [b.ts for b in bs5]

    c = {"bars15": len(bs15), "bars5": len(bs5),
         "levels": 0, "touched": 0, "gap_ok": 0,
         "c1": 0, "flip": 0, "retest": 0, "c3": 0}

    for level in S.find_levels(bs15, pivot_n=p.pivot_n):
        c["levels"] += 1
        gap = S._gap_for(p, bs15, level)          # noqa: SLF001
        touch = S.first_touch(bs15, level, gap=gap, tolerance=p.tolerance,
                              max_wait_bars=p.max_wait_bars)
        if touch is None:
            continue
        c["touched"] += 1
        if not touch.gap_ok:
            continue
        c["gap_ok"] += 1

        # 情形一：逆着冲（做 level.side 那一侧）
        t1 = touch.ts + S.IV15
        c1 = S.confirm_fakeout(bs5, level.price, level.side,
                               start_ts=t1, window=p.window5,
                               tolerance=p.tolerance,
                               start_idx=bisect.bisect_left(ts5, t1))
        if c1 is not None:
            c["c1"] += 1

        # 情形三：位被翻过去，回踩，顺着翻后方向做
        fi = S.flip_index(bs15, level, touch.index, p.hold_n,
                          max_wait_bars=p.max_wait_bars)
        if fi is None:
            continue
        c["flip"] += 1
        ri = S.retest_index(bs15, level, fi, tolerance=p.tolerance,
                            max_wait_bars=p.max_wait_bars)
        if ri is None:
            continue
        c["retest"] += 1
        flipped = S.LONG if level.side == S.SHORT else S.SHORT
        t3 = bs15[ri].ts + S.IV15
        c3 = S.confirm_fakeout(bs5, level.price, flipped,
                               start_ts=t3, window=p.window5,
                               tolerance=p.tolerance,
                               start_idx=bisect.bisect_left(ts5, t3))
        if c3 is not None:
            c["c3"] += 1

    sigs = S.scan(bs15, bs5, p)
    c["signals"] = c["c1"] + c["c3"]

    # ★★ 对账：漏斗终值必须等于生产口径的输出，否则本工具就是第二个真相
    if c["signals"] != len(sigs):
        raise SystemExit(
            "漏斗与 scan() 不一致：漏斗 %d 条（情形一 %d + 情形三 %d），"
            "scan() %d 条。本工具与生产口径分叉了，先修工具再谈结论。"
            % (c["signals"], c["c1"], c["c3"], len(sigs)))
    return c, sigs


def split_setups(sigs: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    out = {S.SETUP_FAKEOUT: 0, S.SETUP_RECLAIM: 0, "conflict_dropped": 0}
    for s in sigs:
        out[s["setup"]] = out.get(s["setup"], 0) + 1
        if s.get("conflict_dropped"):
            out["conflict_dropped"] += 1
    return out


# ---------------------------------------------------------------- 报告

def _pct(a: int, b: int) -> str:
    if not b:
        return "—"
    return "%.1f%%" % (100.0 * a / b)


def print_funnel(c: Dict[str, int], sigs: Sequence[Dict[str, Any]],
                 md: bool = False) -> None:
    """逐层留存率表 —— 回答"哪道过滤最狠"。"""
    rows = [
        ("① 15m K 线", c["bars15"], "—"),
        ("② 5m K 线", c["bars5"], "—"),
        ("③ 吞没立位（R1+R2+R2b）", c["levels"], _pct(c["levels"], c["bars15"])),
        ("④ 位被回碰（R5）", c["touched"], _pct(c["touched"], c["levels"])),
        ("⑤ 空档通过（R4）", c["gap_ok"], _pct(c["gap_ok"], c["touched"])),
        ("⑥ 情形一 5m 确认（R6）", c["c1"], _pct(c["c1"], c["gap_ok"])),
        ("⑦ 情形三 翻位（R3）", c["flip"], _pct(c["flip"], c["gap_ok"])),
        ("⑧ 情形三 回踩（R5）", c["retest"], _pct(c["retest"], c["flip"])),
        ("⑨ 情形三 5m 确认（R6）", c["c3"], _pct(c["c3"], c["retest"])),
    ]
    if md:
        print("| 层 | 数量 | 相对上一层留存 |")
        print("|---|---|---|")
        for name, n, rate in rows:
            print("| %s | %d | %s |" % (name, n, rate))
        print("| **合计信号** | **%d** | %s |"
              % (c["signals"], _pct(c["signals"], c["levels"])))
    else:
        print("%-26s %10s %12s" % ("层", "数量", "相对上一层"))
        print("-" * 52)
        for name, n, rate in rows:
            print("%-26s %10d %12s" % (name, n, rate))
        print("-" * 52)
        print("%-26s %10d %12s" % ("合计信号", c["signals"],
                                   _pct(c["signals"], c["levels"])))

    sp = split_setups(sigs)
    if md:
        print()
        print("| 收法 | 笔数 |")
        print("|---|---|")
        print("| 情形一 假突破(%s) | %d |"
              % (S.SETUP_FAKEOUT, sp[S.SETUP_FAKEOUT]))
        print("| 情形三 翻位回踩(%s) | %d |"
              % (S.SETUP_RECLAIM, sp[S.SETUP_RECLAIM]))
        print("| 其中被情形一吃掉(conflict) | %d |"
              % sp["conflict_dropped"])
    else:
        print("情形一 假突破 %d 笔 / 情形三 翻位回踩 %d 笔（冲突被吃 %d）"
              % (sp[S.SETUP_FAKEOUT], sp[S.SETUP_RECLAIM],
                 sp["conflict_dropped"]))

    if sigs:
        risks = [s["risk_pct"] for s in sigs if s.get("risk_pct")]
        fees = [s["fee_over_r"] for s in sigs if s.get("fee_over_r")]
        if risks:
            print()
            print("成本画像（**不是盈亏**，S1 只报成本）:")
            print("  止损距中位 %.3f%%（最小 %.3f%% / 最大 %.3f%%）"
                  % (statistics.median(risks), min(risks), max(risks)))
            if fees:
                print("  费/1R 中位 %.3fR（>0.15R 即超出规格红线）"
                      % statistics.median(fees))


def s1_grid(bars15, bars5, pivot_n: int) -> List[Dict[str, Any]]:
    """规格 §5 的 S1：空档度量(2) × 阈值(4) × 守住根数(3) = 24 组。"""
    #: 空档阈值的 4 档。pct 用百分比、atr 用 AMP 倍数 —— 两者量纲不同，
    #: 所以各给一组，不是"同一个数换单位"。
    #: ★ 单位：`_gap_for` 里是 `gap_value * price`，所以 pct 模式下
    #: 0.001 = 0.1%。第一版这里写的是 [0.0, 0.1, 0.2, 0.3]，
    #: 等于要求「空档 10%」—— 899 个位全部被砍成 0 笔，看着像
    #: 「策略没信号」，实际是工具的量纲错了。这种错最危险的地方在于
    #: 结论是「不可测」，和真结论长得一样。所以 main() 里加了对账。
    grid = {
        "pct": [0.0, 0.001, 0.002, 0.003],
        "atr": [0.0, 0.25, 0.5, 1.0],
    }
    out: List[Dict[str, Any]] = []
    for mode, values in grid.items():
        for v in values:
            for hold_n in (2, 3, 4):
                p = S.ScanParams(gap_mode=mode, gap_value=v, hold_n=hold_n,
                                  k=3.0, window5=12, fee_rt=0.0010,
                                  max_wait_bars=480, pivot_n=pivot_n)
                c, sigs = funnel(bars15, bars5, p)
                sp = split_setups(sigs)
                out.append({
                    "mode": mode, "value": v, "hold_n": hold_n,
                    "counts": c, "setups": sp,
                    "total": c["signals"],
                })
    return out


def print_s1(rows: Sequence[Dict[str, Any]], days: float = 0.0,
             md: bool = False) -> None:
    if md:
        print("| 空档度量 | 阈值 | 守住根数 | 情形一 | 情形三 | 合计 | 达标 |")
        print("|---|---|---|---|---|---|---|")
    else:
        print("%-10s %-8s %-10s %-8s %-8s %-8s %s"
              % ("空档度量", "阈值", "守住根数", "情形一", "情形三", "合计", "≥30"))
        print("-" * 66)
    for r in rows:
        sp = r["setups"]
        ok = "✅" if r["total"] >= MIN_TRADES else "❌"
        if md:
            print("| %s | %s | %d | %d | %d | **%d** | %s |"
                  % (r["mode"], r["value"], r["hold_n"],
                     sp[S.SETUP_FAKEOUT], sp[S.SETUP_RECLAIM],
                     r["total"], ok))
        else:
            print("%-10s %-8s %-10d %-8d %-8d %-8d %s"
                  % (r["mode"], r["value"], r["hold_n"],
                     sp[S.SETUP_FAKEOUT], sp[S.SETUP_RECLAIM],
                     r["total"], ok))
    best = max(r["total"] for r in rows) if rows else 0
    passed = [r for r in rows if r["total"] >= MIN_TRADES]
    print()
    print("24 组里 ≥%d 笔的有 **%d** 组（最多的一组 %d 笔）。"
          % (MIN_TRADES, len(passed), best))
    if not passed:
        print("★ 结论：在 %.1f 天样本上**不可测**。不许拿均 R 说事 —— "
              "十几笔的均值是噪声。先定位哪道过滤最狠。" % days)


def pivot_curve(bars15, bars5, gap_mode: str, gap_value: float,
                hold_n: int) -> List[Tuple[int, int, int, int]]:
    """R2b 尖顶强度的频次曲线 —— §9.1 说它是最狠的那道闸。"""
    out = []
    for pv in (0, 3, 5, 8, 12):
        p = S.ScanParams(gap_mode=gap_mode, gap_value=gap_value,
                         hold_n=hold_n, k=3.0, window5=12, fee_rt=0.0010,
                         max_wait_bars=480, pivot_n=pv)
        c, sigs = funnel(bars15, bars5, p)
        sp = split_setups(sigs)
        out.append((pv, c["levels"], sp[S.SETUP_FAKEOUT],
                    sp[S.SETUP_RECLAIM]))
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="SnR 吞没位 S1 频次扫描")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--gap-mode", default="pct", choices=("pct", "atr"))
    ap.add_argument("--gap-value", type=float, default=0.001,
                    help="空档阈值。pct 模式是**分数**（0.001 = 0.1%%）；atr 模式是 AMP 倍数")
    ap.add_argument("--hold-n", type=int, default=2)
    ap.add_argument("--pivot-n", type=int, default=8,
                    help="R2b 尖顶强度（0=关闭）；默认 8 = §9.1 的推荐")
    ap.add_argument("--k", type=float, default=3.0)
    ap.add_argument("--funnel-only", action="store_true")
    ap.add_argument("--md", action="store_true", help="输出 markdown")
    args = ap.parse_args(list(argv) if argv is not None else None)

    if not os.path.exists(args.db):
        raise SystemExit("找不到 %s" % args.db)

    lo, hi = overlap_window(args.db, S.IV15, S.IV5)
    bars15 = load_bars(args.db, S.IV15, lo, hi)
    bars5 = load_bars(args.db, S.IV5, lo, hi)
    if not bars15 or not bars5:
        raise SystemExit("重叠区间内没有 K 线")
    days = (hi - lo) / 86400_000.0

    print("=" * 70)
    print("SnR 吞没位 · S1 频次扫描（只数笔数，不测盈亏）")
    print("=" * 70)
    print("样本: %s .. %s  (%.1f 天)" % (_day(lo), _day(hi), days))
    print("      15m %d 根 / 5m %d 根" % (len(bars15), len(bars5)))
    shown = ("%.3f%%" % (args.gap_value * 100.0)
             if args.gap_mode == "pct" else "%g x AMP" % args.gap_value)
    print("参数: gap_mode=%s gap_value=%s hold_n=%d pivot_n=%d k=%g"
          % (args.gap_mode, shown, args.hold_n, args.pivot_n, args.k))
    print()

    # ★ 量纲对账：pct 模式下 0.1 意味着「空档 10%」，BTC 上不可能有样本。
    # 这种错会让结论变成「0 笔 = 不可测」，与真结论无法区分，所以直接拦死。
    if args.gap_mode == "pct" and args.gap_value >= 0.1:
        raise SystemExit(
            "--gap-value=%r 在 pct 模式下是 %.0f%% 的空档。"
            "参数是**分数**（0.001 = 0.1%%），不是百分数。"
            % (args.gap_value, args.gap_value * 100.0))

    p = S.ScanParams(gap_mode=args.gap_mode, gap_value=args.gap_value,
                     hold_n=args.hold_n, k=args.k, window5=12,
                     fee_rt=0.0010, max_wait_bars=480,
                     pivot_n=args.pivot_n)
    print("--- ① 逐层漏斗（回答「哪道过滤最狠」）---")
    c, sigs = funnel(bars15, bars5, p)
    print_funnel(c, sigs, md=args.md)
    print()

    if not args.funnel_only:
        print("--- ② S1 网格：24 组（规格 §5）---")
        rows = s1_grid(bars15, bars5, args.pivot_n)
        print_s1(rows, days=days, md=args.md)
        print()

        print("--- ③ R2b 尖顶强度频次曲线（§9.1 说它最狠）---")
        print("%-10s %-10s %-10s %-10s" % ("pivot_n", "位数", "情形一", "情形三"))
        print("-" * 44)
        for pv, nlev, n1, n3 in pivot_curve(bars15, bars5, args.gap_mode,
                                            args.gap_value, args.hold_n):
            print("%-10d %-10d %-10d %-10d" % (pv, nlev, n1, n3))
        print()

        passed = [r for r in rows if r["total"] >= MIN_TRADES]
        print("=" * 70)
        if passed:
            print("结论：可进入 S2。达标 %d 组，最多的 %d 笔（%.1f 笔/天）。"
                  % (len(passed), max(r["total"] for r in rows),
                     max(r["total"] for r in rows) / days if days else 0))
            print("      注意：S1 只证明「笔数够」，**不证明有边缘**。")
        else:
            print("结论：在 %.1f 天样本上 **不可测**（24 组全部 <%d 笔）。"
                  % (days, MIN_TRADES))
            print("      不许拿均 R 说事 —— 十几笔的均值是噪声。")
            print("      下一步：先按上面①②③定位最狠的那道闸，再谈放宽。")
        print("=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
