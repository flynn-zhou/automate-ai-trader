# -*- coding: utf-8 -*-
"""通道内买入 + ATR 止损（用户 2026-12-13 第六次口径，修正上一版的误读）。

上一版错在哪（必须写下来，否则会重犯）
--------------------------------------
我把「上引线被后续行情越过」理解成了**入场价**：等价格突破引线高点才买。
用户 2026-12-13 明确纠正：**买点是价格位于 144/169 通道内**，止损是
买点减最大 ATR；引线被越过只是**趋势确认**，不是买入价。

    错：越过引线高点 -> 立刻追买（追涨，1R 从确认点起算）
    对：引线高点被越过 = 趋势得到确认 -> **等价格回落到通道内**再买（回踩）

这是「追涨」和「回踩」的区别，方向完全相反，结果不可互推。

正确口径（本工具实现）
----------------------
    S1  弱趋势：ema20 与 ema50 同向、间距 <= weak_gap_max（有方向、不强）
    S2  上引线（长上影）出现后，后续某根的高点越过该引线高点 -> 趋势确认
        （确认只在引线后 confirm_bars 根内有效；超时不算）
    S3  确认之后，价格回落到 144/169 **通道内**时买入
        （限价挂在上沿 band_hi，被回踩打穿即成交；已是通道内则下一根开盘买）
    S4  止损 = 买点 - (最近 14 根 ATR14 的最大值)，空头镜像
    S5  3m 跌破止损 -> 看 5m 的 144/169；连续失败 2 次换级别

平仓标准：本工具不预设，先量 MFE/MAE，再扫一遍常见平仓口径。

判据
----
    先看「先到 +1R 还是先到 -1R」的命中率，再看收益。
    命中率 < 50% 时，任何 1R:1R 的止盈都必亏（成本还要再吃一口）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bt_wick_break import Level, build, find_wicks, load  # noqa: E402
# ★★ 2026-12-15：成交判定只有一份实现（`thesis.fill_allowed()`）。
#   本文件原来自己写了一套，而且是从**确认根自己**（`range(ci, ...)`）开始扫的
#   —— 那等于把「确认根收盘之后才知道的挂单价」拿去成交「确认根自己的
#   h/l」，也就是那一根收盘之前的价格。生产侧（`thesis.run()`）一直是
#   严格晚于挂单锚点，所以这 29 条「成交根 == 确认根」的信号在生产里永远
#   进不来（回测 29 笔可成交、生产 19 笔）。
from ai_trader.trading.thesis import (  # noqa: E402
    ORDER_LIMIT, fill_allowed, fill_anchor_ok, side_of_direction,
)

LOCAL = dt.timedelta(hours=8)


def _ts(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y-%m-%d %H:%M")


class Sig(NamedTuple):
    side: str
    wick_i: int
    key: float          # 引线高点（趋势确认位）
    confirm_i: int      # 越过引线高点的那根
    fill_i: int         # 通道内成交的那根
    entry: float
    stop: float
    risk: float
    risk_pct: float
    band_w_pct: float


def _band(lv: Level, i: int) -> Optional[Tuple[float, float]]:
    a, b = lv.e144[i], lv.e169[i]
    if not a or not b:
        return None
    return (min(a, b), max(a, b))


def pullback_events(lv: Level, side: str, max_wait: int = 24) -> List[Tuple[int, int, float]]:
    """枚举「回踩进通道」事件，返回 [(start_i, out_i, extreme)]。

    回踩定义（用户 2026-12-13）：前一根收盘在通道上沿之外，这一根进入通道
    —— 价格是从通道外掉回来的，才叫回踩。
    extreme = 该次回踩区间内的最低价（做多）/ 最高价（做空），
    即用户说的「上一次回踩 144/169 通道时的最低点价格」。
    """
    bars = lv.bars
    n = len(bars)
    ev: List[Tuple[int, int, float]] = []
    i = 201
    while i < n:
        cur = _band(lv, i)
        prev = _band(lv, i - 1)
        if cur is None or prev is None:
            i += 1
            continue
        lo, hi = cur
        plo, phi = prev
        entered = (bars[i - 1].c > phi and bars[i].l <= hi) if side == "up" \
            else (bars[i - 1].c < plo and bars[i].h >= lo)
        if not entered:
            i += 1
            continue
        out_i = i
        for j in range(i, min(i + max_wait, n)):
            c = _band(lv, j)
            if c is None:
                continue
            lo_j, hi_j = c
            if side == "up":
                if bars[j].c < lo_j or bars[j].c > hi_j:
                    out_i = j
                    break
            else:
                if bars[j].c > hi_j or bars[j].c < lo_j:
                    out_i = j
                    break
        seg = bars[i:out_i + 1]
        ext = min(x.l for x in seg) if side == "up" else max(x.h for x in seg)
        ev.append((i, out_i, ext))
        i = max(i + 1, out_i + 1)
    return ev


def prev_pullback_extreme(events: Sequence[Tuple[int, int, float]],
                          fill_i: int) -> Optional[float]:
    """最后一次「在成交之前就已经结束」的回踩的极值。"""
    best: Optional[float] = None
    for start_i, out_i, ext in events:
        if out_i < fill_i:
            best = ext
        else:
            break
    return best


def resolve_stop(entry: float, side: str, prev_ext: Optional[float],
                 atr_max: float,
                 require_structure: bool = True) -> Tuple[float, bool, str]:
    """按用户口径定止损，返回 (stop, ok, why)。

    规则（用户 2026-12-13 两次确认）：
      1) 止损位 = 上一次回踩通道的极值（做多取最低价，做空取最高价）
      2) **结构闸**：若买点已经越过该极值 -> 结构已破，这笔不接（why=structure_broken）
         —— 这是 147 笔「成交当根就出场」的根因
    ★★ 2026-12-14 用户裁决：原来还有第 3 条「最小止损距离 0.21%」—— 它把
       结构止损顶平、让杠杆退化成常数，已从全系统删除（概念删除，不是改 0）。
       现在止损距离 = |买点 − 结构极值|，没有下限兜底。
    """
    d = 1 if side == "up" else -1
    if prev_ext is not None and require_structure:
        if side == "up" and entry <= prev_ext:
            return (entry, False, "structure_broken")
        if side == "down" and entry >= prev_ext:
            return (entry, False, "structure_broken")
    dist = abs(entry - prev_ext) if prev_ext is not None else abs(atr_max)
    if dist <= 0:
        return (entry, False, "no_stop")
    return (entry - d * dist, True, "ok")


def detect(lv: Level, side: str = "up", wick_pct: float = 0.60, wick_pts: float = 40.0,
           confirm_bars: int = 48, ttl: int = 48, weak_gap_max: float = 1.0,
           entry_at: str = "hi", require_close_in_band: bool = True,
           require_structure: bool = True,
           drop: Optional[Dict[str, int]] = None) -> List[Sig]:
    """S1-S4。注意：成交价来自「回落到通道内」，不是引线高点。"""
    out: List[Sig] = []
    bars = lv.bars
    n = len(bars)
    events = pullback_events(lv, side)
    i = 200
    while i < n:
        if (lv.e144[i] is None or lv.e169[i] is None or lv.e50[i] is None
                or lv.e20[i] is None or lv.atr_max14[i] is None):
            i += 1
            continue
        b = bars[i]
        gap = (lv.e20[i] - lv.e50[i]) / b.c * 100.0
        ok_trend = (0 < gap <= weak_gap_max) if side == "up" else (-weak_gap_max <= gap < 0)
        if not ok_trend:
            i += 1
            continue
        w = find_wicks(bars, i, wick_pct, wick_pts)
        if w is None or w[0] != side:
            i += 1
            continue
        key = w[1]
        # S2 趋势确认：后续某根越过引线高点
        ci = None
        for j in range(i + 1, min(i + 1 + confirm_bars, n)):
            if (side == "up" and bars[j].h > key) or (side == "down" and bars[j].l < key):
                ci = j
                break
        if ci is None:
            if drop is not None:
                drop["not_confirmed"] = drop.get("not_confirmed", 0) + 1
            i += 1
            continue
        # S3 确认后等价格回落到通道内
        # ★★ 2026-12-15：判据换成 `thesis.fill_allowed()`（成交判定的唯一实现）。
        #   挂单锚点 = **确认根**（`ci`）的开盘时刻：S2 在它收盘后才成立，
        #   所以它自己的 h/l 属于过去，不许拿来判成交。起点仍从 `ci` 开始 ——
        #   让判据自己挡掉那一根（而不是靠「起点记得 +1」这种约定）。
        armed_ts = int(bars[ci].ts)
        fill_i = fill_px = None
        for j in range(ci, min(ci + ttl, n)):
            if lv.e144[j] is None or lv.e169[j] is None:
                continue
            lo_b = min(lv.e144[j], lv.e169[j])
            hi_b = max(lv.e144[j], lv.e169[j])
            px = (lo_b + hi_b) / 2.0 if entry_at == "mid" else hi_b
            if side != "up":
                px = (lo_b + hi_b) / 2.0 if entry_at == "mid" else lo_b
            got = fill_allowed(
                side_of_direction(side), ORDER_LIMIT, float(px),
                armed_ts, int(bars[j].ts),
                float(bars[j].o), float(bars[j].h), float(bars[j].l))
            if got is None:
                continue
            # ★ 入场确认（用户 2026-12-13）：成交那根的收盘必须仍在通道内，
            #   否则这笔不认（那种成交等于在「通道已破」的位置买入，实测必亏）。
            #   ★ 这条是**本策略自己的形态闸**，不是成交口径，所以留在本地、
            #     不进 fill_allowed（否则别的策略会被它连坐）。
            if require_close_in_band:
                if side == "up" and bars[j].c < lo_b:
                    continue
                if side != "up" and bars[j].c > hi_b:
                    continue
            fill_i, fill_px = j, got
            break
        # ★★ 硬闸（不是 warning）：成交根必须**严格晚于**确认根。
        if fill_i is not None and not fill_anchor_ok(armed_ts,
                                                    int(bars[fill_i].ts)):
            raise ValueError(
                "成交根必须严格晚于确认根，否则就是把收盘后才知道的挂单价，"
                "去成交收盘前的价格：fill_i=%d ts=%s <= confirm_i=%d ts=%s"
                "（side=%s entry_at=%s）"
                % (fill_i, _ts(int(bars[fill_i].ts)), int(ci), _ts(armed_ts),
                   side, entry_at))
        if fill_i is None:
            if drop is not None:
                drop["no_pullback"] = drop.get("no_pullback", 0) + 1
            i += 1
            continue
        atr_max = lv.atr_max14[fill_i]
        if not atr_max:
            i += 1
            continue
        prev_ext = prev_pullback_extreme(events, fill_i)
        stop, ok, why = resolve_stop(fill_px, side, prev_ext, atr_max,
                                     require_structure)
        if not ok:
            if drop is not None:
                drop[why] = drop.get(why, 0) + 1
            i += 1
            continue
        risk = abs(fill_px - stop)
        lo_b = min(lv.e144[fill_i], lv.e169[fill_i])
        hi_b = max(lv.e144[fill_i], lv.e169[fill_i])
        out.append(Sig(
            side=side, wick_i=i, key=key, confirm_i=ci, fill_i=fill_i,
            entry=fill_px, stop=stop,
            risk=risk, risk_pct=risk / fill_px * 100.0,
            band_w_pct=(hi_b - lo_b) / bars[fill_i].c * 100.0))
        if drop is not None:
            drop["filled"] = drop.get("filled", 0) + 1
        i = fill_i + 1
    return out


def first_touch(lv: Level, sigs: Sequence[Sig], horizon: int, tp_r: float = 1.0) -> Dict[str, float]:
    win = lose = 0
    for s in sigs:
        d = 1 if s.side == "up" else -1
        tp = s.entry + d * tp_r * s.risk
        for j in range(s.fill_i, min(s.fill_i + horizon, len(lv.bars))):
            hit_sl = (lv.bars[j].l <= s.stop) if s.side == "up" else (lv.bars[j].h >= s.stop)
            if hit_sl:
                lose += 1
                break
            hit_tp = (lv.bars[j].h >= tp) if s.side == "up" else (lv.bars[j].l <= tp)
            if hit_tp:
                win += 1
                break
    tot = win + lose
    return {"win": win, "lose": lose, "n": tot, "rate": (100.0 * win / tot) if tot else 0.0}


def mfe_mae(lv: Level, sigs: Sequence[Sig], horizon: int) -> Tuple[List[float], List[float]]:
    mfe, mae = [], []
    for s in sigs:
        seg = lv.bars[s.fill_i:min(s.fill_i + horizon, len(lv.bars))]
        if not seg:
            continue
        if s.side == "up":
            mfe.append((max(b.h for b in seg) - s.entry) / s.entry * 100.0)
            mae.append((s.entry - min(b.l for b in seg)) / s.entry * 100.0)
        else:
            mfe.append((s.entry - min(b.l for b in seg)) / s.entry * 100.0)
            mae.append((max(b.h for b in seg) - s.entry) / s.entry * 100.0)
    return mfe, mae


def run_exit(lv: Level, sigs: Sequence[Sig], tp_r: Optional[float], horizon: int,
             cost: float) -> Tuple[List[float], Dict[str, int]]:
    rs, why = [], {}
    for s in sigs:
        d = 1 if s.side == "up" else -1
        tp = (s.entry + d * tp_r * s.risk) if tp_r else None
        exit_px = reason = None
        for j in range(s.fill_i, min(s.fill_i + horizon, len(lv.bars))):
            if (s.side == "up" and lv.bars[j].l <= s.stop) or \
               (s.side == "down" and lv.bars[j].h >= s.stop):
                exit_px, reason = s.stop, "stop"
                break
            if tp is not None and ((s.side == "up" and lv.bars[j].h >= tp)
                                   or (s.side == "down" and lv.bars[j].l <= tp)):
                exit_px, reason = tp, "tp"
                break
        if exit_px is None:
            exit_px, reason = lv.bars[min(s.fill_i + horizon, len(lv.bars)) - 1].c, "time"
        gross = (exit_px - s.entry) * d
        rs.append((gross - s.entry * cost / 100.0) / s.risk)
        why[reason] = why.get(reason, 0) + 1
    return rs, why


def pctile(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def report(tf: str, lv: Level, a) -> List[Sig]:
    drops: Dict[str, int] = {}
    sigs: List[Sig] = []
    for side in ("up", "down"):
        sigs.extend(detect(lv, side=side, wick_pct=a.wick_pct, wick_pts=a.wick_pts,
                           confirm_bars=a.confirm_bars, ttl=a.ttl,
                           weak_gap_max=a.weak_gap, drop=drops))
    sigs.sort(key=lambda s: s.fill_i)
    span = (lv.bars[-1].ts - lv.bars[0].ts) / 86_400_000
    print("\n[%s] 成交 %d 笔（%.2f/天）  流程拒因 %s" % (tf, len(sigs), len(sigs) / span, drops))
    if not sigs:
        return sigs
    rp = sorted(s.risk_pct for s in sigs)
    print("   1R（14根最大ATR）中位 %.3f%%  p10 %.3f%%  p90 %.3f%%  成本/1R = %.2f" % (
        rp[len(rp) // 2], rp[len(rp) // 10], rp[-1 - len(rp) // 10],
        a.cost / rp[len(rp) // 2] if rp[len(rp) // 2] else 0.0))
    bw = sorted(s.band_w_pct for s in sigs)
    print("   成交时通道宽度中位 %.4f%%（1R 是它的 %.1f 倍）" % (
        bw[len(bw) // 2], rp[len(rp) // 2] / bw[len(bw) // 2] if bw[len(bw) // 2] else 0))
    ft = first_touch(lv, sigs, a.horizon)
    print("   ★ 命中率（先到 +1R / 先到 -1R）：%d / %d = %.1f%%" % (
        ft["win"], ft["lose"], ft["rate"]))
    mfe, mae = mfe_mae(lv, sigs, a.horizon)
    print("   MFE%% 中位 %+.3f  MFE 均 %+.3f | MAE%% 中位 %+.3f  MAE 均 %+.3f" % (
        pctile(mfe, 0.5), sum(mfe) / len(mfe), pctile(mae, 0.5), sum(mae) / len(mae)))
    print("   平仓网格：")
    for tp_r in (None, 1.0, 1.5, 2.0, 3.0, 4.0):
        rs, why = run_exit(lv, sigs, tp_r, a.horizon, a.cost)
        tag = "只跟止损" if tp_r is None else "止盈 %.1fR" % tp_r
        print("     %-10s n=%4d 均净%+6.3fR 总%+8.1fR 胜率%5.1f%%  出场%s" % (
            tag, len(rs), sum(rs) / len(rs), sum(rs),
            100.0 * sum(1 for x in rs if x > 0) / len(rs), why))
    return sigs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="通道内买入 + ATR 止损")
    ap.add_argument("--tf", default="3m")
    ap.add_argument("--wick-pct", type=float, default=0.60)
    ap.add_argument("--wick-pts", type=float, default=40.0)
    ap.add_argument("--confirm-bars", type=int, default=48)
    ap.add_argument("--ttl", type=int, default=48)
    ap.add_argument("--weak-gap", type=float, default=1.0)
    ap.add_argument("--horizon", type=int, default=240)
    ap.add_argument("--cost", type=float, default=0.09)
    ap.add_argument("--all", action="store_true", help="3m 和 5m 都跑")
    a = ap.parse_args(argv)

    tfs = ["3m", "5m"] if a.all else [a.tf]
    print("往返成本 %.3f%% | 观察窗口 %d 根 | 引线阈值 %.0f点/%.0f%%" % (
        a.cost, a.horizon, a.wick_pts, a.wick_pct * 100))
    for tf in tfs:
        lv = build(tf, load(tf))
        print("\n数据 %s %d 根 %s -> %s" % (
            tf, len(lv.bars), _ts(lv.bars[0].ts), _ts(lv.bars[-1].ts)))
        report(tf, lv, a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
