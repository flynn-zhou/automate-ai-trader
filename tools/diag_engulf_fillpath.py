# -*- coding: utf-8 -*-
"""反包K：成交路径（先回调 vs 先顺向再回落）有没有区分度？只读。

## 问题

反包K 的挂单价 = 开盘 + 0.9 x 实体，只比收盘低约 0.03%（3 个 tick 量级）。
信号 K 收盘后挂单，之后价格走到挂单价有两条路：

  A 先回调直接买到     —— 成交前价格从未越过信号 K 的收盘价
  B 先顺向再回落买到   —— 成交前价格先朝盈利方向越过收盘价，再回落成交

问题：B 与 A 的结果（净 R）有没有系统性差别？有的话值得拿它做点什么。

## 结论（2026-12-10 实测，见 docs/NOTE-反包K成交路径-2026-12-10.md）

**没有稳定区分度，而且它天生不可交易。** 数字本身由本脚本产出。

## ★ 口径纪律（这是本脚本最容易出错的地方，两条前视坑）

① **「成交前」不能包含成交那根 K 自己的最高/最低价。**
   第一版就是这么写的，结果 A 组永远是 0 —— 因为任意一根 K 的最高价几乎总在
   挂单价之上，于是「顺向幅度」恒 >= 0。真正的区分是「成交前那几根
   （严格不含成交根）有没有越过**信号 K 的收盘价**」。

② **结算必须从成交的下一根开始。**
   第一版从成交那根开始，于是那根 K 在**成交之前**就已经打到的目标价被算成赢
   —— 「先冲 >1R」那一组因此虚高到 77.5% 胜率。这是纯前视，会让结论完全反向。

## ★ 它为什么仍然只是「事后口径」

路径只有成交之后才知道。要在下单那一刻用它，必须换成前瞻变量（挂多深、
只接多快的成交），那是另一套测量（参考 tools/diag_bounce_depth.py 的口径说明）。
本脚本只回答「有没有相关性」，不回答「能不能拿来选单」。

## 用法

    python tools/diag_engulf_fillpath.py            # 全样本（裸几何）
    python tools/diag_engulf_fillpath.py --amp-gate # 额外加振幅下限闸

本地/生产都只读 data/kbar.db 的 kbar_evolution（15m）。
注意：生产那张表是**增量表**，只覆盖最近约 1 天（见 T216），
所以这个分析要在**本地库**（全历史）上跑，不要在服务器上跑。
"""
from __future__ import annotations

import argparse
import math
import os
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from ai_trader.trading import engulf as E   # noqa: E402

M15 = 900_000
FILL_WIN = 6      # 挂单有效 6 根 15m = 90 分钟（与生产 horizon_min 一致）
HOLD_WIN = 24     # 成交后最多持有 24 根 = 6 小时


class _B(object):
    __slots__ = ("ts", "o", "h", "l", "c")

    def __init__(self, ts, o, h, l, c):
        self.ts, self.o, self.h, self.l, self.c = ts, o, h, l, c


def load(db, symbol="BTCUSDT"):
    con = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(db), uri=True)
    try:
        rows = con.execute(
            "select ts,o,h,l,c from kbar_evolution where symbol=? and interval_ms=?"
            " order by ts", (symbol, M15)).fetchall()
    finally:
        con.close()
    return [_B(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            for r in rows]


def scan(bars, use_amp_gate=False):
    """逐根扫反包信号，返回每笔的路径特征与结果。"""
    out = []
    n = len(bars)
    for i in range(1, n - 1):
        prev, cur = bars[i - 1], bars[i]
        for direction in ("UP", "DOWN"):
            ok = (E.is_up_engulfing(prev, cur) if direction == "UP"
                  else E.is_down_engulfing(prev, cur))
            if not ok:
                continue
            if use_amp_gate and not E.amplitude_ok(cur):
                continue
            tr = E.tranche_prices(cur, None, direction)
            if not tr:
                continue
            entry = float(tr[0]["entry"])
            stop = float(tr[0]["stop"])
            target = float(tr[0]["target"])
            risk = abs(entry - stop)
            if risk <= 0:
                continue
            filled = None
            for j in range(i + 1, min(i + 1 + FILL_WIN, n)):
                b = bars[j]
                hit = (b.l <= entry) if direction == "UP" else (b.h >= entry)
                if hit:
                    filled = j
                    break
            if filled is None:
                out.append({"filled": False})
                continue
            # ★ 坑①：只用**严格早于**成交那根 K 的行情判断「有没有先顺向」
            prior = bars[i + 1:filled]
            c0 = cur.c
            if direction == "UP":
                extreme = max([b.h for b in prior], default=c0)
                ran = extreme > c0
                run_R = (extreme - c0) / risk
            else:
                extreme = min([b.l for b in prior], default=c0)
                ran = extreme < c0
                run_R = (c0 - extreme) / risk
            # ★ 坑②：结算从成交的**下一根**开始
            out_R = None
            for j in range(filled + 1, min(filled + 1 + HOLD_WIN, n)):
                b = bars[j]
                if direction == "UP":
                    stop_hit, tgt_hit = b.l <= stop, b.h >= target
                else:
                    stop_hit, tgt_hit = b.h >= stop, b.l <= target
                if stop_hit:
                    out_R = -1.0
                    break
                if tgt_hit:
                    out_R = abs(target - entry) / risk
                    break
            if out_R is None:
                last = bars[min(filled + HOLD_WIN, n) - 1].c
                out_R = (((last - entry) if direction == "UP"
                          else (entry - last)) / risk)
            out.append({"filled": True, "ran": ran,
                        "run_R": run_R if ran else 0.0,
                        "out_R": out_R, "direction": direction})
    return out


def _stat(grp):
    n = len(grp)
    if n == 0:
        return 0, 0.0, 0.0, 0.0
    rs = [g["out_R"] for g in grp]
    mu = sum(rs) / n
    var = sum((x - mu) ** 2 for x in rs) / (n - 1) if n > 1 else 0.0
    se = math.sqrt(var / n) if n else 0.0
    win = sum(1 for x in rs if x > 0) / float(n)
    return n, mu, se, win


def _show(label, grp):
    n, mu, se, win = _stat(grp)
    t = mu / se if se else 0.0
    print("%-26s %5d %+8.3f %7.3f %6.1f%% %7.2f"
          % (label, n, mu, se, 100 * win, t))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "kbar.db"))
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--amp-gate", action="store_true",
                    help="额外加振幅下限闸（MIN_AMPLITUDE_PTS）")
    a = ap.parse_args(argv)

    bars = load(a.db, a.symbol)
    if not bars:
        print("没有 15m 数据：%s" % a.db)
        return 2
    print("15m %d 根 | %s -> %s | 振幅闸 %s"
          % (len(bars),
             time.strftime("%Y-%m-%d", time.gmtime(bars[0].ts / 1000)),
             time.strftime("%Y-%m-%d", time.gmtime(bars[-1].ts / 1000)),
             "开" if a.amp_gate else "关"))
    tr = scan(bars, a.amp_gate)
    filled = [t for t in tr if t["filled"]]
    nf = len(tr) - len(filled)
    print("信号 %d | 成交 %d | 未成交 %d (%.1f%%)"
          % (len(tr), len(filled), nf, 100.0 * nf / max(1, len(tr))))
    print()
    print("%-26s %5s %8s %7s %7s %7s" % ("分组", "n", "均R", "SE", "胜率", "t"))
    _show("全部成交", filled)
    _show("A 先回调直接买到", [t for t in filled if not t["ran"]])
    _show("B 先顺向再回落买到", [t for t in filled if t["ran"]])
    print()
    print("B 再按顺向幅度（相对信号K收盘，单位 R）：")
    for lo, hi in ((0.0, 0.25), (0.25, 0.5), (0.5, 1.0), (1.0, 1e9)):
        grp = [t for t in filled if t["ran"] and lo < t["run_R"] <= hi]
        lab = "   (%.2f, %s]" % (lo, "%.2f" % hi if hi < 1e8 else "inf")
        _show(lab, grp)
    print()
    for d in ("UP", "DOWN"):
        sub = [t for t in filled if t["direction"] == d]
        _show("方向 %s 全部" % d, sub)
        _show("  %s 先回调" % d, [t for t in sub if not t["ran"]])
        _show("  %s 先顺向" % d, [t for t in sub if t["ran"]])
    return 0


if __name__ == "__main__":
    sys.exit(main())
