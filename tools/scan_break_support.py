# -*- coding: utf-8 -*-
"""新策略可行性扫描：跌破左侧未测试支撑 → 反弹到突破K的 X% 挂限价单。

★ 只回答可行性，不改生产、不下结论。三个数最关键：
   ① 210 天出现多少次（样本够不够）
   ② 严格 50% 的成交率是多少（会不会大部分都不成交）
   ③ 成交后毛盈亏大概什么形状（用最朴素的止损/目标，只为看形状）

用法：
    python tools/scan_break_support.py
    python tools/scan_break_support.py --period 15m --retr 0.5 --tol 0.0
"""

from __future__ import annotations

import argparse
import collections
import datetime
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

BJ = 8 * 3600_000


def bj(ms):
    return datetime.datetime.utcfromtimestamp(
        (int(ms) + BJ) / 1000.0).strftime("%m-%d %H:%M")


def load_1h(path):
    import sqlite3
    c = sqlite3.connect("file:%s?mode=ro" % path, uri=True)

    class B(object):
        __slots__ = ("ts", "o", "h", "l", "c", "v")

    out = []
    for r in c.execute("select ts,open,high,low,close,volume from bars_1h "
                       "order by ts"):
        b = B()
        b.ts, b.o, b.h, b.l, b.c, b.v = (
            int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
            float(r[5] or 0))
        out.append(b)
    c.close()
    return out


def swings_low(bars, pivot):
    """已确认摆动低点：``(confirm_idx, low)``。左侧 pivot 根都更高才算。"""
    out = []
    for i in range(pivot, len(bars) - pivot):
        lo = bars[i].l
        if all(bars[i - k].l > lo for k in range(1, pivot + 1)) and \
           all(bars[i + k].l > lo for k in range(1, pivot + 1)):
            out.append((i + pivot, lo))
    return out


def median_amp(bars, i, n=24):
    a = sorted(bars[k].h - bars[k].l for k in range(max(0, i - n), i))
    if not a:
        return None
    m = len(a) // 2
    return a[m] if len(a) % 2 else 0.5 * (a[m - 1] + a[m])


def scan(bars, args):
    """★★ 这里有个决定成败的编码选择，必须写清楚：

        「左侧支撑」到底是**最近的那个摆动低点**，还是**最近的、还没被踩过的**
        那个摆动低点？两者在 12-03 13:00 给出完全不同的答案：

            12-03 07:00 摆动低点 58758 → 但 12:00 的低点 58619.90 已经踩穿它
                                       → 它已被测试，不再是「左侧待破的支撑」
            12-01 04:00 摆动低点 57831 → 从 12-01 07:00 确认起两天半没被碰过
                                       → **这才是用户说的那个**

        第一版我写的是「最近的那个」，结果 12-03 13:00 那一单**没被扫出来**
        （因为最近的那个已被测试，整根被跳过）。用户给的金标准例子直接否掉了
        这种编码。所以正确规则是：**从近到远找第一个仍然未被测试的摆动低点**。

    「未被测试」= 从该摆动点**确认之后**到当前根之前，没有任何一根的最低点
    低于它。用确认时刻而不是摆动点本身作起点，是因为确认之前的 K 线本来就
    含有更低点，那是定义的一部分，不算「踩过」。
    """
    sw = swings_low(bars, args.pivot)
    import bisect
    sw_idx = [c for c, _ in sw]
    sw_val = [v for _, v in sw]

    rows = []
    for i in range(args.pivot + 24, len(bars) - 2):
        b = bars[i]
        # 从近到远，找第一个「仍未测试」且在突破根之前价格上方的摆动低点
        k = bisect.bisect_right(sw_idx, i - 1) - 1
        sup = None
        while k >= 0:
            v = sw_val[k]
            tested = any(x.l < v for x in bars[sw_idx[k]:i])
            if not tested and v > b.c:
                sup = v
                break
            k -= 1
        if sup is None:
            continue                     # 没有可用的左侧支撑
        if not (b.c < sup):
            continue                     # 收盘必须跌破（不是影线）
        med = median_amp(bars, i)
        if not med or (b.h - b.l) < args.big * med:
            continue                      # 必须是大 K
        rng = b.h - b.l
        retr = args.retr
        level = b.l + rng * retr          # 做空：反弹到 X% 挂卖
        tol = rng * args.tol
        filled = None
        enter = None
        for j in range(i + 1, min(len(bars), i + 1 + args.wait)):
            if bars[j].h >= level - tol:
                filled = level
                enter = j
                break
        row = {
            "ts": b.ts, "sup": sup, "close": b.c, "amp": rng,
            "level": level, "filled": filled is not None,
            "fill_delay": (enter - i) if enter is not None else None,
        }
        if filled is not None:
            # 最朴素的出场：止损 = 突破K 高点（回到结构内即错），
            # 目标 = args.target_r × 风险。只为看形状，不是最终口径。
            stop = b.h
            risk = stop - level
            if risk <= 0:
                continue
            tgt = level - args.target_r * risk
            row["risk"] = risk
            row["risk_pct"] = risk / level * 100.0
            out = None
            for j in range(enter, min(len(bars), enter + args.hold)):
                if bars[j].h >= stop:
                    out = -1.0
                    break
                if bars[j].l <= tgt:
                    out = args.target_r
                    break
            if out is None:
                j = min(len(bars) - 1, enter + args.hold - 1)
                out = (level - bars[j].c) / risk
            row["r"] = out
        rows.append(row)
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(
        ROOT, "data/market_range.db"))
    ap.add_argument("--pivot", type=int, default=3)
    ap.add_argument("--big", type=float, default=2.0,
                    help="突破K振幅 / 近24根中位振幅 的下限")
    ap.add_argument("--retr", type=float, default=0.5,
                    help="反弹到突破K振幅的什么比例挂单")
    ap.add_argument("--tol", type=float, default=0.0,
                    help="容差（占振幅比例）：高到 level-tol*rng 就算成交")
    ap.add_argument("--wait", type=int, default=3, help="挂单有效期（根）")
    ap.add_argument("--hold", type=int, default=48, help="最长持有（根）")
    ap.add_argument("--target_r", type=float, default=2.0)
    args = ap.parse_args(argv)

    bars = load_1h(args.db)
    print("1h 数据 %d 根  %s ~ %s" % (len(bars), bj(bars[0].ts),
                                     bj(bars[-1].ts)))
    print("参数：pivot=%d 大K≥%.1f×中位  回撤%.0f%%  容差%.0f%%  有效%d根"
          "  持有%d根  目标%.1fR"
          % (args.pivot, args.big, args.retr * 100, args.tol * 100,
             args.wait, args.hold, args.target_r))
    rows = scan(bars, args)
    n = len(rows)
    filled = [r for r in rows if r["filled"]]
    print()
    print("形态出现 %d 次（约 %.1f 天一个）" % (n, 210.0 / n if n else 0))
    print("限价成交 %d 次，成交率 %.1f%%"
          % (len(filled), 100.0 * len(filled) / n if n else 0))
    if filled:
        delay = collections.Counter(r["fill_delay"] for r in filled)
        print("成交延迟分布（根）：%s"
              % dict(sorted(delay.items())))
        rs = [r["r"] for r in filled]
        wins = [x for x in rs if x > 0]
        print("毛结果：期望 %+.3f R  胜率 %.1f%%  均值赢 %+.2f  均值亏 %+.2f"
              % (sum(rs) / len(rs), 100.0 * len(wins) / len(rs),
                 (sum(wins) / len(wins)) if wins else 0.0,
                 (sum(x for x in rs if x <= 0)
                  / max(1, len(rs) - len(wins)))))
        rp = sorted(r["risk_pct"] for r in filled)
        print("风险距离 %%：中位 %.3f  p10 %.3f  p90 %.3f"
              % (rp[len(rp) // 2], rp[len(rp) // 10], rp[len(rp) * 9 // 10]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
