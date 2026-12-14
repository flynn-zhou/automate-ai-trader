# -*- coding: utf-8 -*-
"""上引线确认 + 通道内买入 + ATR 止损 + 级别递进（用户 2026-12-13 第五次口径）。

用户原话拆解
------------
    「如果买点只发生在 EMA144 和 EMA169 之间呢？止损放在买点 +/- 附近 14 根最大 ATR，
      上涨举例，我们通过上引线发生时，价格后续总是会越过引线高点确认趋势，这样买呢？
      如果 3m 跌破就看 5m 的 EMA144 和 EMA169，只要有弱趋势 + 上引线被后续行情越过，
      我们就一直买，我们只会失败一次，连续失败 2 次就换级别」

六条规则
--------
    R1  买点必须在 EMA144 与 EMA169 **之间**（通道带内部）
    R2  止损 = 买点 - (最近 14 根内 ATR14 的最大值)，空头镜像
    R3  上引线（长上影）的高点 = 待突破位；后续 bar 的高点越过它 -> 确认，买入
    R4  前提是弱趋势（ema20/ema50 有方向但不强）
    R5  3m 跌破就切 5m 的 144/169；连续失败 2 次换级别
    R6  用户断言「我们只会失败一次」

R1-R4 直接实现；R5 实现为状态机；**R6 拿来当待检验命题，不当前提**。

为什么 R6 必须检验
------------------
「只会失败一次」= 弱趋势里上引线高点必然被越过并延续。若不成立，级别递进就变成
「亏两次后放宽止损再来」，而每一级的 1R 点数更宽（5m 的 ATR 约为 3m 的 1.5~2 倍），
按 R 计仓位时名义敞口随级别放大 —— 这是风险预算问题，不是策略偏好问题。

用法
----
    python tools/bt_wick_break.py              # 单级：命中率 + 平仓网格
    python tools/bt_wick_break.py --escalate   # 级别递进模拟
    python tools/bt_wick_break.py --tf 5m      # 换到 5m 单级
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sqlite3
import sys
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading.multipin import Bar, Params, atr_series, ema  # noqa: E402

DB = os.path.join("data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)


def _ts(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y-%m-%d %H:%M")


def load(iv: str) -> List[Bar]:
    con = sqlite3.connect("file:%s?mode=ro" % DB.replace("\\", "/"), uri=True)
    try:
        return [Bar(*r) for r in con.execute(
            "select open_time,o,h,l,c,v from klines where interval=? order by open_time", (iv,))]
    finally:
        con.close()


class Level(NamedTuple):
    tf: str
    bars: List[Bar]
    e20: List[Optional[float]]
    e50: List[Optional[float]]
    e144: List[Optional[float]]
    e169: List[Optional[float]]
    atr: List[Optional[float]]
    atr_max14: List[Optional[float]]


def build(tf: str, bars: List[Bar], atr_n: int = 14, atr_win: int = 14) -> Level:
    closes = [b.c for b in bars]
    atr = atr_series(bars, atr_n)
    am: List[Optional[float]] = []
    for i in range(len(bars)):
        if i + 1 < atr_win:
            am.append(None)
            continue
        seg = atr[i - atr_win + 1:i + 1]
        am.append(None if any(v is None for v in seg) else max(seg))
    return Level(tf=tf, bars=bars, e20=ema(closes, 20), e50=ema(closes, 50),
                 e144=ema(closes, 144), e169=ema(closes, 169), atr=atr, atr_max14=am)


class Sig(NamedTuple):
    side: str
    wick_i: int
    key: float
    confirm_i: int
    entry: float
    stop: float
    risk: float
    risk_pct: float
    in_band: bool


def find_wicks(bars: Sequence[Bar], i: int, min_pct: float, min_pts: float):
    b = bars[i]
    rng = b.h - b.l
    if rng <= 0:
        return None
    up_sh = b.h - max(b.o, b.c)
    dn_sh = min(b.o, b.c) - b.l
    if up_sh >= min_pts and up_sh / rng >= min_pct:
        return ("up", b.h)
    if dn_sh >= min_pts and dn_sh / rng >= min_pct:
        return ("down", b.l)
    return None


def detect(lv: Level, side: str = "up", wick_pct: float = 0.60, wick_pts: float = 40.0,
           confirm_bars: int = 48, weak_gap_max: float = 1.0, require_band: bool = True,
           drop: Optional[Dict[str, int]] = None) -> List[Sig]:
    out: List[Sig] = []
    bars = lv.bars
    n = len(bars)
    free_from = 0
    for i in range(200, n):
        if (lv.e144[i] is None or lv.e169[i] is None or lv.e50[i] is None
                or lv.e20[i] is None or lv.atr_max14[i] is None):
            continue
        if i < free_from:
            continue
        b = bars[i]
        gap = (lv.e20[i] - lv.e50[i]) / b.c * 100.0
        if side == "up" and not (0 < gap <= weak_gap_max):
            continue
        if side == "down" and not (-weak_gap_max <= gap < 0):
            continue
        w = find_wicks(bars, i, wick_pct, wick_pts)
        if w is None or w[0] != side:
            continue
        key = w[1]
        lo_b = min(lv.e144[i], lv.e169[i])
        hi_b = max(lv.e144[i], lv.e169[i])
        if require_band and not (lo_b <= key <= hi_b):
            if drop is not None:
                drop["wick_outside_band"] = drop.get("wick_outside_band", 0) + 1
            continue
        ci = None
        for j in range(i + 1, min(i + 1 + confirm_bars, n)):
            if (side == "up" and bars[j].h > key) or (side == "down" and bars[j].l < key):
                ci = j
                break
        if ci is None:
            if drop is not None:
                drop["not_confirmed"] = drop.get("not_confirmed", 0) + 1
            continue
        risk = lv.atr_max14[i]
        out.append(Sig(side=side, wick_i=i, key=key, confirm_i=ci, entry=key,
                       stop=key - risk if side == "up" else key + risk,
                       risk=risk, risk_pct=risk / key * 100.0, in_band=True))
        free_from = ci + 1
    return out


def _fill(bars: Sequence[Bar], s: Sig) -> Optional[int]:
    for j in range(s.confirm_i, min(s.confirm_i + 48, len(bars))):
        if (s.side == "up" and bars[j].h >= s.entry) or \
           (s.side == "down" and bars[j].l <= s.entry):
            return j
    return None


def run_exit(bars: Sequence[Bar], sigs: Sequence[Sig], tp_r: Optional[float], horizon: int,
             cost: float) -> Tuple[List[float], List[str]]:
    rs, reasons = [], []
    free_from = 0
    for s in sorted(sigs, key=lambda x: x.confirm_i):
        if s.confirm_i < free_from:
            continue
        fill = _fill(bars, s)
        if fill is None:
            continue
        d = 1 if s.side == "up" else -1
        tp = (s.entry + d * tp_r * s.risk) if tp_r else None
        exit_i = exit_px = reason = None
        for j in range(fill, min(fill + horizon, len(bars))):
            hit_sl = (bars[j].l <= s.stop) if s.side == "up" else (bars[j].h >= s.stop)
            if hit_sl:
                exit_i, exit_px, reason = j, s.stop, "stop"
                break
            if tp is not None:
                hit_tp = (bars[j].h >= tp) if s.side == "up" else (bars[j].l <= tp)
                if hit_tp:
                    exit_i, exit_px, reason = j, tp, "tp"
                    break
        if exit_i is None:
            j = min(fill + horizon, len(bars)) - 1
            exit_i, exit_px, reason = j, bars[j].c, "time"
        gross = (exit_px - s.entry) * d
        rs.append((gross - s.entry * cost / 100.0) / s.risk)
        reasons.append(reason)
        free_from = exit_i + 1
    return rs, reasons


def first_touch(bars: Sequence[Bar], sigs: Sequence[Sig], horizon: int) -> Dict[str, float]:
    win = lose = 0
    free_from = 0
    for s in sorted(sigs, key=lambda x: x.confirm_i):
        if s.confirm_i < free_from:
            continue
        fill = _fill(bars, s)
        if fill is None:
            continue
        d = 1 if s.side == "up" else -1
        tp = s.entry + d * s.risk
        res_i = res = None
        for j in range(fill, min(fill + horizon, len(bars))):
            hit_sl = (bars[j].l <= s.stop) if s.side == "up" else (bars[j].h >= s.stop)
            hit_tp = (bars[j].h >= tp) if s.side == "up" else (bars[j].l <= tp)
            if hit_sl:
                res, res_i = "lose", j
                break
            if hit_tp:
                res, res_i = "win", j
                break
        if res is None:
            continue
        if res == "win":
            win += 1
        else:
            lose += 1
        free_from = res_i + 1
    tot = win + lose
    return {"win": win, "lose": lose, "n": tot, "rate": (100.0 * win / tot) if tot else 0.0}


def level_report(tf: str, lv: Level, args) -> List[Sig]:
    drops: Dict[str, int] = {}
    sigs: List[Sig] = []
    for side in ("up", "down"):
        ss = detect(lv, side=side, wick_pct=args.wick_pct, wick_pts=args.wick_pts,
                    weak_gap_max=args.weak_gap, require_band=not args.no_band, drop=drops)
        sigs.extend(ss)
    span = (lv.bars[-1].ts - lv.bars[0].ts) / 86_400_000
    print("\n[%s] 触发 %d 次（%.2f/天） 拒因 %s" % (tf, len(sigs), len(sigs) / span, drops))
    if not sigs:
        return sigs
    rp = sorted(s.risk_pct for s in sigs)
    print("   1R（14根最大ATR）中位 %.3f%%  p10 %.3f%%  p90 %.3f%%  | 成本/1R = %.2f" % (
        rp[len(rp) // 2], rp[len(rp) // 10], rp[-1 - len(rp) // 10],
        args.cost / rp[len(rp) // 2] if rp[len(rp) // 2] else 0.0))
    ft = first_touch(lv.bars, sigs, args.horizon)
    print("   ★ R6 检验（先到+1R 还是先到-1R）：赢 %d 输 %d  命中率 %.1f%%" % (
        ft["win"], ft["lose"], ft["rate"]))
    print("   平仓口径网格（净 R）：")
    for tp_r in (None, 1.0, 1.5, 2.0, 3.0, 4.0):
        rs, reasons = run_exit(lv.bars, sigs, tp_r, args.horizon, args.cost)
        if not rs:
            continue
        tag = "只跟止损" if tp_r is None else "止盈 %.1fR" % tp_r
        tail = {}
        for r_ in reasons:
            tail[r_] = tail.get(r_, 0) + 1
        print("     %-10s n=%4d 均净%+6.3fR 总%+8.1fR 胜率%5.1f%%  出场 %s" % (
            tag, len(rs), sum(rs) / len(rs), sum(rs),
            100.0 * sum(1 for x in rs if x > 0) / len(rs), tail))
    return sigs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="上引线确认 + 通道内买入")
    ap.add_argument("--tf", default="3m")
    ap.add_argument("--wick-pct", type=float, default=0.60)
    ap.add_argument("--wick-pts", type=float, default=40.0)
    ap.add_argument("--weak-gap", type=float, default=1.0)
    ap.add_argument("--horizon", type=int, default=240)
    ap.add_argument("--cost", type=float, default=0.09)
    ap.add_argument("--no-band", action="store_true")
    ap.add_argument("--escalate", action="store_true")
    a = ap.parse_args(argv)

    levels = {tf: build(tf, load(tf)) for tf in ("3m", "5m")}
    print("数据: " + " | ".join("%s %d 根 %s->%s" % (
        tf, len(lv.bars), _ts(lv.bars[0].ts), _ts(lv.bars[-1].ts))
        for tf, lv in levels.items()))
    print("往返成本 %.3f%% | 观察窗口 %d 根" % (a.cost, a.horizon))

    if not a.escalate:
        level_report(a.tf, levels[a.tf], a)
        return 0

    print("\n== 级别递进（连续失败 2 次换级别）==")
    print("注意：这是按「亏损笔数」递进，不是按时间。各级 1R 点数不同，")
    print("      所以每换一级，同样 1R 的名义敞口会放大 —— 下面同时报点数。")
    # 简化实现：把 3m 与 5m 的信号按时间合并，用一个"当前级别"状态机走一遍
    seq = []
    for tf in ("3m", "5m"):
        lv = levels[tf]
        for side in ("up", "down"):
            for s in detect(lv, side=side, wick_pct=a.wick_pct, wick_pts=a.wick_pts,
                            weak_gap_max=a.weak_gap, require_band=not a.no_band):
                seq.append((lv.bars[s.confirm_i].ts, tf, s))
    seq.sort(key=lambda x: x[0])
    print("合并信号 %d 个" % len(seq))

    lvl_idx = 0
    tf_order = ["3m", "5m"]
    streak = 0
    taken = {"3m": 0, "5m": 0}
    wins = {"3m": 0, "5m": 0}
    r_sum = 0.0
    last_exit_ts = 0
    for ts, tf, s in seq:
        if tf != tf_order[lvl_idx]:
            continue
        if ts <= last_exit_ts:
            continue
        lv = levels[tf]
        fill = _fill(lv.bars, s)
        if fill is None:
            continue
        d = 1 if s.side == "up" else -1
        tp = s.entry + d * 2.0 * s.risk
        exit_i = exit_px = reason = None
        for j in range(fill, min(fill + a.horizon, len(lv.bars))):
            if (s.side == "up" and lv.bars[j].l <= s.stop) or \
               (s.side == "down" and lv.bars[j].h >= s.stop):
                exit_i, exit_px, reason = j, s.stop, "stop"
                break
            if (s.side == "up" and lv.bars[j].h >= tp) or \
               (s.side == "down" and lv.bars[j].l <= tp):
                exit_i, exit_px, reason = j, tp, "tp"
                break
        if exit_i is None:
            j = min(fill + a.horizon, len(lv.bars)) - 1
            exit_i, exit_px, reason = j, lv.bars[j].c, "time"
        gross = (exit_px - s.entry) * d
        r = (gross - s.entry * a.cost / 100.0) / s.risk
        r_sum += r
        taken[tf] += 1
        last_exit_ts = lv.bars[exit_i].ts
        if r > 0:
            wins[tf] += 1
            streak = 0
        else:
            streak += 1
            if streak >= 2 and lvl_idx + 1 < len(tf_order):
                print("   连败 2 次于 %s（%s）-> 切到 %s" % (
                    tf, _ts(ts), tf_order[lvl_idx + 1]))
                lvl_idx += 1
                streak = 0
    print("   成交：3m %d 笔（胜 %d）| 5m %d 笔（胜 %d）" % (
        taken["3m"], wins["3m"], taken["5m"], wins["5m"]))
    print("   合计净 R = %+.1f" % r_sum)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
