# -*- coding: utf-8 -*-
"""反包K：加一道「实体比」闸门，值不值得？（2026-12-09 用户提出）

用户原话：「反包K 被反包的实体和反包的实体不能超过2倍吧？你可以回测下
把刚才那单过滤掉！看看2倍以内的才做行不行」。

起因那单：12-09 00:45 的 15m反包K 做空。
  反包根 00:45 实体 187.9（阴），被反包 00:30 实体 65.0（阳）
  → 反包/被反包 = 2.89 倍，振幅比却只有 1.13
  也就是说：振幅闸抓不到它，实体闸能。这正是用户直觉指出的地方。

★ 为什么量的方向是「反包/被反包」而不是反过来：
  反包成立本身就要求反包根盖住被反包根，实体上通常更大；要拦的是
  「反包根大得离谱」（2.89 倍那根），所以约束写成
  反包实体 <= k × 被反包实体。反过来的约束会放过这一单，与意图相反。

★ 结算口径：完全复用 tools/bt_engulf_ab.py 的 run()（它直接调生产的
  detect_engulf / tranche_prices），本工具只在结算之后按实体比分桶。
  自己再写一遍成交/止损/止盈 = 造第二个事实源。

用法：
    python tools/bt_engulf_bodyratio.py
    python tools/bt_engulf_bodyratio.py --days 120
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_engulf_ab as AB       # noqa: E402  结算口径的唯一来源


def body_ratio(bars, i):
    """反包根实体 / 被反包根实体。分母为 0 返回 inf（无实体不参与判定）。"""
    cur, prev = bars[i], bars[i - 1]
    bc = abs(float(cur.c) - float(cur.o))
    bp = abs(float(prev.c) - float(prev.o))
    if bp <= 0:
        return float("inf")
    return bc / bp


def attach(bars, rows):
    """给每笔结算挂上它信号根的实体比。"""
    idx = {}
    for i in range(1, len(bars)):
        idx.setdefault(int(bars[i].ts), i)
    out = []
    for r in rows:
        i = idx.get(int(r["ts"]))
        if i is None:
            continue
        q = dict(r)
        q["ratio"] = body_ratio(bars, i)
        out.append(q)
    return out


def stats(rows):
    n = len(rows)
    if not n:
        return None
    net = sum(r["r_net"] for r in rows)
    wins = sum(1 for r in rows if r["r_net"] > 0)
    return (n, net / n, wins / n, net)


def ci(rows):
    """均值的 95% CI（正态近似）。样本 < 3 不谈。"""
    n = len(rows)
    if n < 3:
        return None
    xs = [r["r_net"] for r in rows]
    m = sum(xs) / n
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    se = (var / n) ** 0.5
    return (m - 1.96 * se, m + 1.96 * se)


def fmt(tag, rows, base=None):
    st = stats(rows)
    if st is None:
        print("  %-22s n=0" % tag)
        return
    n, mean, win, net = st
    c = ci(rows)
    keep = (100.0 * n / base) if base else 100.0
    cs = ("[%+.2f,%+.2f]" % c) if c else "样本不足"
    print("  %-22s n=%-4d 保留%5.1f%%  胜率%5.1f%%  均R净%+.4f  "
          "总R净%+7.2f  CI %s" % (tag, n, keep, win * 100, mean, net, cs))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--days", type=int, default=0)
    ap.add_argument("--split", type=float, default=0.7)
    args = ap.parse_args()

    bars = AB.load_bars(args.db, args.days)
    if not bars:
        print("没有 15m 数据：%s" % args.db)
        return 2
    print("15m 根数 = %d" % len(bars))

    allrows = []
    for d in ("UP", "DOWN"):
        rs = attach(bars, AB.run(bars, d))
        for r in rs:
            r["side"] = d
        allrows.extend(rs)
        print("%s: 原始 n=%d" % (d, len(rs)))
    allrows.sort(key=lambda r: r["ts"])
    base = len(allrows)
    if not base:
        print("无成交")
        return 0

    print()
    print("== 全样本：按实体比上限分组（反包/被反包 <= k）==")
    fmt("不过滤", allrows, base)
    for k in (1.2, 1.5, 2.0, 2.5, 3.0, 4.0):
        fmt("<= %.1f 倍" % k, [r for r in allrows if r["ratio"] <= k], base)

    print()
    print("== 被这道闸挡掉的那些 ==")
    fmt("> 2 倍", [r for r in allrows if r["ratio"] > 2.0], base)
    for lo, hi in ((2, 3), (3, 5), (5, 999)):
        fmt("(%.0f,%.0f] 倍" % (lo, hi),
            [r for r in allrows if lo < r["ratio"] <= hi], base)

    cut = int(len(allrows) * args.split)
    tr, ho = allrows[:cut], allrows[cut:]
    print()
    print("== 时间切分（前 %.0f%% 训练 / 后 %.0f%% 留出）=="
          % (args.split * 100, (1 - args.split) * 100))
    for tag, seg in (("训练段", tr), ("留出段", ho)):
        print(" %s n=%d" % (tag, len(seg)))
        fmt("  不过滤", seg, len(seg))
        for k in (1.5, 2.0, 3.0):
            fmt("  <= %.1f 倍" % k,
                [r for r in seg if r["ratio"] <= k], len(seg))

    print()
    print("== 分方向 ==")
    for d in ("UP", "DOWN"):
        seg = [r for r in allrows if r["side"] == d]
        fmt("%s 不过滤" % d, seg, len(seg))
        fmt("%s <=2 倍" % d,
            [r for r in seg if r["ratio"] <= 2.0], len(seg))
    return 0


if __name__ == "__main__":
    sys.exit(main())