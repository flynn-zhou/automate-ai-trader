# -*- coding: utf-8 -*-
"""把用户描述的两次行情打印出来，用于口径对齐。只读。"""
import os
import sys
import datetime

ROOT = "/home/cryptobot/ai-trader"
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_zero_decomp as ZD          # noqa: E402

BJ = 8 * 3600_000


def bj(ms):
    return datetime.datetime.utcfromtimestamp(
        (int(ms) + BJ) / 1000.0).strftime("%m-%d %H:%M")


def bj2ms(s):
    """'12-01 04:00' → 毫秒时间戳（按 2026 年，北京时间）。"""
    d = datetime.datetime.strptime("2026-%s" % s, "%Y-%m-%d %H:%M")
    return int((d - datetime.datetime(1970, 1, 1)).total_seconds() * 1000
               - BJ)


def ema(vals, n):
    k = 2.0 / (n + 1.0)
    out = []
    e = None
    for v in vals:
        e = v if e is None else (v - e) * k + e
        out.append(e)
    return out


bars = ZD.load_1h(os.path.join(ROOT, "data/market_range.db"))
bars = sorted(bars, key=lambda b: b.ts)
print("1h 根数 %d  范围 %s ~ %s"
      % (len(bars), bj(bars[0].ts), bj(bars[-1].ts)))
e20 = ema([b.c for b in bars], 20)
idx = {int(b.ts): i for i, b in enumerate(bars)}

T1 = bj2ms("12-01 04:00")
T2 = bj2ms("12-03 13:00")
T3 = bj2ms("12-03 14:00")
print("目标时刻：12-01 04:00 = %d ｜ 12-03 13:00 = %d ｜ 14:00 = %d"
      % (T1, T2, T3))
print("是否落在数据里：%s / %s / %s"
      % (T1 in idx, T2 in idx, T3 in idx))
print()

lo = bj2ms("11-30 20:00")
hi = bj2ms("12-03 22:00")
print("%-12s %9s %9s %9s %9s %9s %7s"
      % ("时间(北京)", "开", "高", "低", "收", "ema20", "收-ema"))
for i, b in enumerate(bars):
    if not (lo <= b.ts <= hi):
        continue
    mark = ""
    if int(b.ts) == T1:
        mark = "  ← 用户说的左侧支撑/结构位低点(12-01 04:00)"
    elif int(b.ts) == T2:
        mark = "  ← 用户说的突破K(12-03 13:00)"
    elif int(b.ts) == T3:
        mark = "  ← 用户说的反弹/挂单那根(12-03 14:00)"
    print("%-12s %9.2f %9.2f %9.2f %9.2f %9.2f %7.2f%s"
          % (bj(b.ts), b.o, b.h, b.l, b.c, e20[i],
             b.c - e20[i], mark))

print()
for label, t in (("12-01 04:00", T1), ("12-03 13:00", T2)):
    i = idx.get(t)
    if i is None:
        print("%s 不在数据里" % label)
        continue
    b = bars[i]
    print("【%s】开 %.2f 高 %.2f 低 %.2f 收 %.2f  振幅 %.2f  实体 %.2f"
          % (label, b.o, b.h, b.l, b.c, b.h - b.l, abs(b.c - b.o)))
    print("        下影 %.2f  上影 %.2f  涨跌 %+.2f (%+.3f%%)"
          % (min(b.o, b.c) - b.l, b.h - max(b.o, b.c), b.c - b.o,
             (b.c - b.o) / b.o * 100))
    print("        50%% 位置(高+低)/2 = %.2f ｜ 50%% 位置(开+收)/2 = %.2f"
          % ((b.h + b.l) / 2.0, (b.o + b.c) / 2.0))
    print("        ema20 = %.2f" % e20[i])

# 12-03 13:00 那根前后：谁被突破了？
i13 = idx.get(T2)
if i13:
    b = bars[i13]
    print()
    print("=== 12-03 13:00 之前 24 根 1h 的最低点（找「左侧支撑区间」）===")
    win = bars[max(0, i13 - 24):i13]
    lows = sorted((x.l for x in win))
    print("  最低 3 个低点：%s" % [round(x, 2) for x in lows[:3]])
    print("  这 24 根的整体低点 %.2f，出现在 %s"
          % (min(x.l for x in win),
             bj(min(win, key=lambda x: x.l).ts)))
    print("  12-03 13:00 的低点 %.2f 收 %.2f" % (b.l, b.c))
    print("  → 是否跌破该低点：%s（收在 %.2f）"
          % (b.l < min(x.l for x in win), b.c))
    i1 = idx.get(T1)
    if i1:
        print("  12-01 04:00 那根低点 %.2f 高 %.2f" % (bars[i1].l, bars[i1].h))
