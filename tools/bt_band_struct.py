# -*- coding: utf-8 -*-
"""通道内买入 · 结构与预期管理（用户 2026-12-13 第七次口径）。

用户纠正的是方法论，不是参数
---------------------------
    「我们预期是价格在144/169通道附近停止下跌，人家没站住我们还要等价格打到止损吗？
      真的一笔打到止损的我们认亏，但更多情况是价格不会一次性打到止损，然后反弹……
      反弹站不住144/169通道又下去，我们是不是立即止损？……第一次回踩的最低价就不该
      被破，那么第二次回踩时止损就是第一次的最低价和最大的atr取价格高者……
      当第三次的时候，止损可能挪动到第二次回踩的最低点了」

上一版的错误：**假设每笔都吃满 ATR 止损**，把「预期验证」简化成「进去就不动」。
本版实现四层出场：

    L1 通道失效：收盘跌破通道下沿 -> 立即离场（前提破了就不该继续持有）
    L2 结构止损：max(上一次回踩最低价, 买点-最大ATR)，取更紧的一侧（棘轮抬高）
    L3 灾难止损：买点-最大ATR（兜底）
    L4 止盈：按 ATR 百分比倍数扫网格

★ 记账口径（这一版最重要的修正）
--------------------------------
上一版用 R 归一化，结果「止损抬得越高、R 分母越小、同一笔亏钱显示成 -4.69R」——
那是记账假象，不是亏损放大。本版一律用**占名义的百分比**记账：

    net% = (出场-入场)/入场*100*方向 - 成本%

R 只是把百分比除以止损距离，改分母不改变账户。报告里两个都给，但**结论只看 %**。
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from typing import Dict, List, NamedTuple, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bt_band_buy import Sig, detect as detect_band  # noqa: E402
from bt_wick_break import Level, build, load  # noqa: E402

LOCAL = dt.timedelta(hours=8)


def _ts(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y-%m-%d %H:%M")


class T(NamedTuple):
    side: str
    entry: float
    exit: float
    stop: float
    stop_pct: float     # 止损距离占名义 %
    net_pct: float      # 已扣成本的每笔损益（占名义 %）
    reason: str
    bars: int


def simulate(lv: Level, sigs: Sequence[Sig], cost: float, tp_atr_mult: Optional[float],
             horizon: int, use_struct: bool, use_channel_exit: bool) -> List[T]:
    bars = lv.bars
    out: List[T] = []
    prev_struct: Dict[str, Optional[float]] = {"up": None, "down": None}
    last_fill: Dict[str, int] = {"up": -1, "down": -1}
    free: Dict[str, int] = {"up": -1, "down": -1}

    for s in sorted(sigs, key=lambda x: x.fill_i):
        d = 1 if s.side == "up" else -1
        if s.fill_i < free[s.side]:
            continue
        lo_i = last_fill[s.side]
        if use_struct and lo_i >= 0 and s.fill_i > lo_i:
            seg = bars[lo_i:s.fill_i]
            if seg:
                prev_struct[s.side] = (min(b.l for b in seg) if s.side == "up"
                                       else max(b.h for b in seg))
        stop = s.stop
        if use_struct and prev_struct[s.side] is not None:
            stop = (max(prev_struct[s.side], s.stop) if s.side == "up"
                    else min(prev_struct[s.side], s.stop))
        stop_pct = abs(s.entry - stop) / s.entry * 100.0
        if stop_pct <= 0:
            continue
        # 止盈按 ATR 百分比倍数（与止损解耦，避免用 R 混淆两件事）
        tp_px = None
        if tp_atr_mult:
            tp_px = s.entry + d * tp_atr_mult * s.risk

        exit_i = exit_px = reason = None
        for j in range(s.fill_i, min(s.fill_i + horizon, len(bars))):
            b = bars[j]
            if (s.side == "up" and b.l <= stop) or (s.side == "down" and b.h >= stop):
                exit_i = j
                exit_px = min(b.o, stop) if s.side == "up" else max(b.o, stop)
                reason = "struct_stop" if use_struct else "atr_stop"
                break
            if use_channel_exit and lv.e144[j] and lv.e169[j]:
                b_lo = min(lv.e144[j], lv.e169[j])
                b_hi = max(lv.e144[j], lv.e169[j])
                if (s.side == "up" and b.c < b_lo) or (s.side == "down" and b.c > b_hi):
                    exit_i, exit_px, reason = j, b.c, "channel_break"
                    break
            if tp_px is not None:
                if (s.side == "up" and b.h >= tp_px) or (s.side == "down" and b.l <= tp_px):
                    exit_i, exit_px, reason = j, tp_px, "tp"
                    break
        if exit_i is None:
            j = min(s.fill_i + horizon, len(bars)) - 1
            exit_i, exit_px, reason = j, bars[j].c, "time"
        gross = (exit_px - s.entry) / s.entry * 100.0 * d
        out.append(T(side=s.side, entry=s.entry, exit=exit_px, stop=stop,
                     stop_pct=stop_pct, net_pct=gross - cost, reason=reason,
                     bars=exit_i - s.fill_i))
        last_fill[s.side] = s.fill_i
        free[s.side] = exit_i + 1
    return out


def med(v: Sequence[float]) -> float:
    if not v:
        return 0.0
    s = sorted(v)
    return s[len(s) // 2]


def show(tag: str, tr: Sequence[T], indent: str = "   ") -> None:
    if not tr:
        print("%s%-30s 无成交" % (indent, tag))
        return
    net = [t.net_pct for t in tr]
    win = [x for x in net if x > 0]
    lose = [x for x in net if x <= 0]
    by: Dict[str, List[float]] = {}
    for t in tr:
        by.setdefault(t.reason, []).append(t.net_pct)
    print("%s%-30s n=%4d 均净%+7.4f%% 总%+9.1f%% 胜率%5.1f%% 赢均%+.3f%% 亏均%+.3f%%" % (
        indent, tag, len(net), sum(net) / len(net), sum(net),
        100.0 * len(win) / len(net),
        (sum(win) / len(win)) if win else 0.0,
        (sum(lose) / len(lose)) if lose else 0.0))
    print("%s%-30s 出场: %s" % (indent, "", "  ".join(
        "%s n=%d 均%+.3f%%" % (k, len(v), sum(v) / len(v)) for k, v in sorted(by.items()))))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="通道内买入 · 结构与预期管理")
    ap.add_argument("--tf", default="3m")
    ap.add_argument("--horizon", type=int, default=240)
    ap.add_argument("--cost", type=float, default=0.09)
    a = ap.parse_args(argv)

    lv = build(a.tf, load(a.tf))
    print("数据 %s %d 根 %s -> %s | 往返成本 %.3f%% | 窗口 %d 根" % (
        a.tf, len(lv.bars), _ts(lv.bars[0].ts), _ts(lv.bars[-1].ts), a.cost, a.horizon))
    sigs: List[Sig] = []
    for side in ("up", "down"):
        sigs.extend(detect_band(lv, side=side))
    sigs.sort(key=lambda s: s.fill_i)
    sp = sorted(s.risk_pct for s in sigs)
    print("信号 %d 个（%.2f/天） | 1R(14根最大ATR) 中位 %.3f%% | 成本/1R = %.2f" % (
        len(sigs), len(sigs) / ((lv.bars[-1].ts - lv.bars[0].ts) / 86_400_000),
        sp[len(sp) // 2], a.cost / sp[len(sp) // 2] if sp[len(sp) // 2] else 0))

    print("\n== 预期管理值多少钱（同信号，只改出场层级；单位=占名义%）==")
    for mult in (1.0, 2.0, 3.0, 4.0, None):
        lbl = "无固定止盈" if mult is None else "止盈 %.0f×ATR" % mult
        print("\n [%s]" % lbl)
        show("旧口径：只等满额止损", simulate(lv, sigs, a.cost, mult, a.horizon, False, False))
        show("+通道失效退出(L1)", simulate(lv, sigs, a.cost, mult, a.horizon, False, True))
        show("+结构止损棘轮(L1L2)", simulate(lv, sigs, a.cost, mult, a.horizon, True, True))
        show("结构止损但不等通道(L2)", simulate(lv, sigs, a.cost, mult, a.horizon, True, False))

    print("\n== 止损距离验证（棘轮是否真的把止损抬高）==")
    for use_struct, ch in ((False, False), (False, True), (True, True)):
        tr = simulate(lv, sigs, a.cost, 2.0, a.horizon, use_struct, ch)
        if tr:
            sp2 = sorted(t.stop_pct for t in tr)
            print("   struct=%-5s 通道退出=%-5s 止损距离中位 %.4f%% p10 %.4f%% 成本/止损 = %.2f" % (
                use_struct, ch, sp2[len(sp2) // 2], sp2[len(sp2) // 10],
                a.cost / sp2[len(sp2) // 2] if sp2[len(sp2) // 2] else 0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
