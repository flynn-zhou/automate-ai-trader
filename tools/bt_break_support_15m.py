# -*- coding: utf-8 -*-
"""15m 周期回测：跌破左侧支撑 + 反抽不过 + 回撤挂单 + 反抽超阈值平仓。

## 为什么单独一个文件

15m 的数据在 `kbar.db` 的 `kbar_evolution`（20246 根，08-05 ~ 12-05），
而 1h 在 `market_range.db` 的 `bars_1h`。表结构、加载方式都不同，
硬塞进 `bt_break_support.py` 会让那个工具两头不靠。

## 周期换了，什么必须跟着换

`wait`（挂单有效期）和 `hold`（最长持有）都是**按根数**的，1h 的 3 根 =
3 小时；15m 用 3 根只有 45 分钟。所以这里按**时间等价**换算：
    15m 的 wait  = 1h 的 wait  × 4
    15m 的 hold  = 1h 的 hold  × 4
两个口径（按根 / 按时间）都跑一遍，看结论是否对口径敏感。

用法：
    python tools/bt_break_support_15m.py
    python tools/bt_break_support_15m.py --bars-mode
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_break_support as BT          # noqa: E402
import diag_early_exit as EE           # noqa: E402

M15 = 900_000


class _B(object):
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v=0.0):
        self.ts, self.o, self.h, self.l, self.c, self.v = (
            int(ts), float(o), float(h), float(l), float(c), float(v))


def load_15m(path):
    c = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    out = []
    skipped = 0
    for r in c.execute("select ts,o,h,l,c,vol from kbar_evolution "
                       "where interval_ms=? order by ts", (M15,)):
        # ★ 有 NULL 行（采集缺口）。跳过并计数，不许当 0 价吞进去 ——
        #   0 价会让「大 K 振幅」条件恒真，凭空造出信号。
        if r[1] is None or r[2] is None or r[3] is None or r[4] is None:
            skipped += 1
            continue
        out.append(_B(r[0], r[1], r[2], r[3], r[4], r[5] or 0.0))
    if skipped:
        print("⚠ 跳过 %d 根 NULL 行" % skipped)
    c.close()
    return out


def _sm(rows):
    return BT.summarize([{"ts": x["ts"], "r_gross": x["r_gross"],
                          "fee_r": BT.fee_r(x["risk_pct"]),
                          "r_net": x["r_gross"] - BT.fee_r(x["risk_pct"]),
                          "risk_pct": x["risk_pct"], "why": x["why"]}
                         for x in rows])


def rows_for(bars, retr, tol, target_r, exit_depth, wait, hold):
    from ai_trader.trading import break_support as BS
    p = BS.BreakSupportParams(retr=retr, tol=tol, target_r=target_r,
                              wait=wait)
    out = []
    for pl in BS.detect(bars, p):
        r = EE.settle_with_early_exit(pl, bars, hold, target_r, exit_depth,
                                      wait=wait)
        if r is None:
            continue
        out.append({"ts": int(pl.bar_ts), "r_gross": r[0],
                    "risk_pct": r[1], "why": r[2]})
    return out


def split_report(rows, frac):
    srt = sorted(rows, key=lambda x: x["ts"])
    cut = int(len(srt) * frac)
    tr = _sm(srt[:cut]) if cut else {"n": 0}
    te = _sm(srt[cut:]) if cut < len(srt) else {"n": 0}
    return tr, te

def compare_variants(bars, wait, hold, train_frac, min_n, tol, retr):
    '''第二轮：15m 周期下逐个变体做选参/留出对比。

    ★ 结算用 BT.run_variant（plan 自带目标价 + 朴素逐根），**不含**
      diag_early_exit 的认错线提前出场。理由：这一轮要回答的是
      「量能过滤与结构位目标有没有用」，必须单变量；把提前出场也打开，
      两个改动混在一起，谁带来的差异就分不开了。
      所以这张表的数字只能横向比（同口径），不能与上面那张表比。
    '''
    from ai_trader.trading import break_support as BS

    base = dict(retr=retr, tol=tol, target_r=2.0, wait=wait, pivot=3)
    variants = [('基线(R倍 2.0)', dict(base))]
    for vm in (1.0, 1.5, 2.0):
        variants.append(('量能>=%.1fx' % vm, dict(base, vol_mult=vm)))
    variants.append(('结构位目标', dict(base, target_mode='structure')))
    for vm in (1.0, 1.5, 2.0):
        variants.append(('结构位+量能>=%.1fx' % vm,
                         dict(base, target_mode='structure', vol_mult=vm)))

    print('=== 第二轮：量能过滤 / 结构位目标（15m，wait=%d hold=%d 根）==='
          % (wait, hold))
    print('%-22s %5s %10s %7s %10s %7s %6s  %s'
          % ('变体', 'n', '毛R', 't', '净R', '费R', '胜率', '留出判语'))
    out = []
    for name, kw in variants:
        rows = BT.run_variant(bars, BS.BreakSupportParams(**kw), hold)
        tr, te = BT.split_rows(rows, train_frac)
        s_tr, s_te = BT.summarize(tr), BT.summarize(te)
        if not s_tr.get('n'):
            print('%-22s %5d  （选参段无成交）' % (name, 0))
            continue
        v = (BT.verdict_of(s_te, min_n) if s_te.get('n')
             else '留出段无样本')
        print('%-22s %5d %+10.4f %+7.2f %+10.4f %7.4f %5.1f%%  %s'
              % (name, s_tr['n'], s_tr['gross'], s_tr['gross_t'],
                 s_tr['net'], s_tr['fee'], s_tr['win_rate'] * 100, v))
        if s_te.get('n'):
            print('%-22s %5d %+10.4f %+7.2f %+10.4f %7.4f %5.1f%%  <- 留出段'
                  % ('  留出', s_te['n'], s_te['gross'], s_te['gross_t'],
                     s_te['net'], s_te['fee'], s_te['win_rate'] * 100))
        out.append({'name': name, 'train': s_tr, 'test': s_te})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--retr", type=float, default=0.50)
    ap.add_argument("--tol", type=float, default=0.20)
    ap.add_argument("--target-r", type=float, default=2.0)
    ap.add_argument("--train-frac", type=float, default=0.70)
    ap.add_argument("--compare", action="store_true",
                    help="第二轮：量能过滤 / 结构位目标 变体对比")
    ap.add_argument("--bars-mode", action="store_true",
                    help="用与 1h 相同的根数（wait=3 hold=48），不按时间换算")
    args = ap.parse_args(argv)

    bars = load_15m(args.db)
    print("15m 数据 %d 根  %s ~ %s"
          % (len(bars), BT.bj(bars[0].ts), BT.bj(bars[-1].ts)))
    if args.bars_mode:
        wait, hold = 3, 48
        mode = "按根（与 1h 同根数）"
    else:
        wait, hold = 12, 192
        mode = "按时间等价（1h 的 3/48 根 ×4）"
    print("口径：%s  wait=%d 根（%.1f 小时）  hold=%d 根（%.1f 小时）"
          % (mode, wait, wait * 0.25, hold, hold * 0.25))
    print("retr=%.2f tol=%.2f target=%.1fR"
          % (args.retr, args.tol, args.target_r))
    print()

    if args.compare:
        compare_variants(bars, wait, hold, args.train_frac, 30,
                         args.tol, args.retr)
        return 0

    print("=== 全样本：认错线放在突破 K 振幅的百分之几 ===")
    print()
    print("%-10s %5s %9s %7s %9s %8s %8s  %s"
          % ("认错深度", "n", "毛R", "t", "净R", "胜率", "中位R", "出场分布"))
    grid = (None, 0.60, 0.65, 0.70, 0.75, 0.80)
    results = {}
    for d in grid:
        rows = rows_for(bars, args.retr, args.tol, args.target_r, d,
                        wait, hold)
        if not rows:
            print("%-10s %5d  （无成交）"
                  % ("None" if d is None else "%.2f" % d, 0))
            continue
        s = _sm(rows)
        results[d] = rows
        print("%-10s %5d %+9.4f %+7.2f %+9.4f %7.1f%% %+8.2f  %s"
              % ("None" if d is None else "%.2f" % d, s["n"], s["gross"],
                 s["gross_t"], s["net"], s["win_rate"] * 100,
                 s["median_r"], s["exit_mix"]))

    print()
    print("=== 选参/留出（按时间切 %.0f%% / %.0f%%）==="
          % (args.train_frac * 100, (1 - args.train_frac) * 100))
    print()
    print("%-10s %-32s %-32s" % ("认错深度", "选参段", "留出段"))
    for d in grid:
        if d not in results:
            continue
        tr, te = split_report(results[d], args.train_frac)
        fmt = lambda x: ("n=%4d 毛%+.3f 净%+.3f" % (x["n"], x["gross"],
                                                    x["net"])
                         if x.get("n") else "无成交")
        print("%-10s %-32s %-32s"
              % ("None" if d is None else "%.2f" % d, fmt(tr), fmt(te)))
    print()
    print("★ 判据：留出段净期望 > 0 且 n >= 30、且选参段与留出段同向。")
    return 0


if __name__ == "__main__":
    sys.exit(main())