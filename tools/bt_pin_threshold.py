# -*- coding: utf-8 -*-
"""「插针」阈值扫描 —— 什么才配叫一根针（对齐 2026-12-12 样本的关键变量）。

为什么单独立这个工具
--------------------
v2 按字面实现「站上生命线后第 3 次插针就做」，在 12-12 那天落在**本地 07:33**
（第 3 根针是 07:30 那根，只突出 49 点），而用户故事里的那一笔是 17:12 的针B
（突出 140 点）。差 10 小时，说明差异不在触发逻辑，在「什么算一根针」。

v1 传下来的阈值 pin_min_protrude_pts = 40 点太松：40 点在 47,000 的价位上只有
0.085%，比一次往返成本（0.09%）还小。用这种针去数「3 次」，数出来的当然是噪声。

本工具扫 40/80/100/120 点，对每一档报：
    1. 12-12 那天触发在几点（能不能对上 17:12）
    2. 事件数量与频率
    3. 前向收益（h=48 / 240 根），成本 0.09% 是标尺
    4. 两组最佳模拟口径的均 R 净

用法：
    python tools/bt_pin_threshold.py
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import sys
from typing import Dict, List, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading.multipin import (  # noqa: E402
    Bar, Context, Params, PinStopStrategy, detect_pin_count, find_pins,
)

DB = os.path.join("data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)
DIR = {"up": 1, "down": -1}


def _ts(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%m-%d %H:%M")


def _day(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y-%m-%d")


def load(iv: str) -> List[Bar]:
    con = sqlite3.connect("file:%s?mode=ro" % DB.replace("\\", "/"), uri=True)
    try:
        return [Bar(*r) for r in con.execute(
            "select open_time,o,h,l,c,v from klines where interval=? order by open_time", (iv,))]
    finally:
        con.close()


def fwd(bars: Sequence[Bar], sigs: Sequence[PinStopStrategy], h: int) -> float:
    vals = []
    for s in sigs:
        i = s.confirm_i
        if i + h < len(bars):
            vals.append((bars[i + h].c / bars[i].c - 1.0) * 100.0 * DIR[s.side])
    return sum(vals) / len(vals) if vals else 0.0


def main() -> int:
    b3, b15, b1 = load("3m"), load("15m"), load("1h")
    base = Params()
    ctx_cache = {}
    span = (b3[-1].ts - b3[0].ts) / 86_400_000
    target_day = "2026-12-12"

    print("数据 3m %d 根 %s -> %s（%.0f 天）" % (
        len(b3), _ts(b3[0].ts), _ts(b3[-1].ts), span))
    print("往返成本 %.2f%% = %.1f 点（47,000 价位）\n" % (
        base.cost_pct, 47000 * base.cost_pct / 100.0))
    print("%-8s %6s %8s %10s %10s %10s   %s" % (
        "针阈值", "事件", "每天", "h48前向", "h240前向", "12-12触发", "该针突出"))

    for thr in (40.0, 80.0, 100.0, 120.0, 160.0):
        p = base._replace(pin_min_protrude_pts=thr)
        ctx = ctx_cache.setdefault(thr, Context(b3, b1, b15, p))
        sigs_all: List[PinStopStrategy] = []
        for side in ("up", "down"):
            sigs_all.extend(detect_pin_count(b3, ctx, p, side, {}))
        sigs_all.sort(key=lambda s: s.confirm_i)

        day = [s for s in sigs_all if _day(b3[s.confirm_i].ts) == target_day]
        dtag = " 无" if not day else " ".join(_ts(b3[s.confirm_i].ts).split()[1] for s in day)
        prot = " 无" if not day else "%.0f" % max(
            pin.protrude for pin in find_pins(b3, p)
            if pin.side == "up" and pin.confirm_i == day[0].confirm_i) if any(
                pin.confirm_i == day[0].confirm_i for pin in find_pins(b3, p)) else "-"
        print("%-8.0f %6d %8.2f %+9.3f%% %+9.3f%% %10s   %s" % (
            thr, len(sigs_all), len(sigs_all) / span,
            fwd(b3, sigs_all, 48), fwd(b3, sigs_all, 240), dtag, prot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
