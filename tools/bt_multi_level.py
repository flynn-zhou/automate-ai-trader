# -*- coding: utf-8 -*-
"""多级别通道策略 · 升级/降级状态机（v2，修正三处 bug 后）。

用户确认口径（2026-12-13）
--------------------------
    Q1  R = |买点 - 实际止损价|，止损价 = max(上次回踩最低价, 买点-14根最大ATR)
    Q2  不设固定止盈，只在通道失效 / 结构止损时离场
    Q3  升级与降级用同一谓词（最近两次回踩的结局），对称不自锁
    Q4  级别序列 15m -> 30m -> 1h -> 4h
    Q5  入场确认：成交那根收盘必须仍在通道内，否则不成交
    Q6  跨级别一次只持一仓

v1 的三个 bug（已修，记录在此以免重犯）
---------------------------------------
    B1 前瞻污染：v1 的 level_valid_at 用回踩**开始**时间做二分（start_i），
       但结局在 out_i 才确定（最多晚 24 根）-> 348/914 = 38.1% 的判定
       用了「尚未发生的结局」。**这是偷看未来，v1 的 +0.335% 作废。**
       修法：只统计 out_i 时刻 <= 判定时刻 的回踩（见 complete_before）。
    B2 换级别但不换下标：v1 选级后把 tf 改成 sel，却仍用原级别信号的
       s.fill_i 去索引新级别的 K 线 -> 15 例价格/止损/出场全错位。
       修法：信号永远使用**自己级别**的 K 线；选级只决定做不做。
    B3 同刻对齐：v1 要求候选级别在**同一根** K 线上也正好有信号
       （不同级别 K 线边界不同，几乎不可能同时成立）-> 66 例被丢弃，
       312 笔里 182 笔仍留在 15m，几乎升不了级。
       修法：L(t) = 最小有效级别；仅当信号自身级别 == L(t) 时成交。

回踩定义（v1 太宽，已收紧）
--------------------------
    v1：任何落在通道内的 K 线都算回踩（含一路下跌穿过通道的行情，那不是回踩）。
    v2：**前一根收盘在通道上沿之上**，这一根进入通道 —— 价格是从上方掉回来的，
        才叫回踩。空头镜像。

级别有效性
----------
    有效(T, t) = 「t 之前已完成的最近 MIN_INTERACTIONS 次回踩」不全是 BREACH。
    结局：回踩后最多 max_wait 根内
        收盘跌破下沿 -> BREACH（支撑没托住）
        收盘升破上沿 -> HOLD  （托住了）
        都没发生     -> HOLD  （未知不降级，避免把噪声当成破坏）
    对称性：15m 连着两次破 -> 无效 -> 升级；15m 出现一次 HOLD ->
    最近两次不再全破 -> 立刻恢复有效 -> **自动降级**，无需人工重置。

用法
----
    python tools/bt_multi_level.py --levels --oos
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import statistics
import sys
from collections import Counter
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bt_band_buy import Sig, detect  # noqa: E402
from bt_wick_break import Level, build, load  # noqa: E402
from ai_trader.trading.multipin import atr_series  # noqa: E402

LOCAL = dt.timedelta(hours=8)
TF_ORDER = ["15m", "30m", "1h", "4h"]
MIN_INTERACTIONS = 2
MAX_WAIT = 24


def _ts(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y-%m-%d %H:%M")


def _year(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y")


class Inter(NamedTuple):
    start_i: int
    out_i: int
    outcome: str        # "BREACH" / "HOLD"
    side: str


def band_at(lv: Level, i: int) -> Optional[Tuple[float, float]]:
    e1, e2 = lv.e144[i], lv.e169[i]
    if not e1 or not e2:
        return None
    return (min(e1, e2), max(e1, e2))


def interactions(lv: Level, side: str, max_wait: int = MAX_WAIT) -> List[Inter]:
    """枚举真回踩：前一根收盘在通道上沿之上，这一根进入通道。"""
    out: List[Inter] = []
    bars = lv.bars
    n = len(bars)
    i = 201
    while i < n:
        cur = band_at(lv, i)
        prev = band_at(lv, i - 1)
        if cur is None or prev is None:
            i += 1
            continue
        lo, hi = cur
        plo, phi = prev
        b = bars[i]
        if side == "up":
            entered = bars[i - 1].c > phi and b.l <= hi
        else:
            entered = bars[i - 1].c < plo and b.h >= lo
        if not entered:
            i += 1
            continue
        outcome, out_i = "HOLD", i
        for j in range(i, min(i + max_wait, n)):
            c = band_at(lv, j)
            if c is None:
                continue
            lo_j, hi_j = c
            if side == "up":
                if bars[j].c < lo_j:
                    outcome, out_i = "BREACH", j
                    break
                if bars[j].c > hi_j:
                    outcome, out_i = "HOLD", j
                    break
            else:
                if bars[j].c > hi_j:
                    outcome, out_i = "BREACH", j
                    break
                if bars[j].c < lo_j:
                    outcome, out_i = "HOLD", j
                    break
        out.append(Inter(start_i=i, out_i=out_i, outcome=outcome, side=side))
        i = max(i + 1, out_i + 1)
    return out


def complete_before(lv: Level, inter: List[Inter], ts: int) -> int:
    """返回「结局时刻 <= ts」的最后一个回踩下标（B1 修正：不看未完成的）。"""
    lo, hi = 0, len(inter) - 1
    idx = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if lv.bars[inter[mid].out_i].ts <= ts:
            idx = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return idx


def level_valid(inter: List[Inter], lv: Level, ts: int) -> bool:
    idx = complete_before(lv, inter, ts)
    if idx < 0:
        return True          # 尚无已完成的回踩，不判无效
    recent = inter[max(0, idx - MIN_INTERACTIONS + 1):idx + 1]
    if len(recent) < MIN_INTERACTIONS:
        return True
    return not all(r.outcome == "BREACH" for r in recent)


def choose_level(levels: Dict[str, Level], inters: Dict[str, List[Inter]],
                 ts: int) -> Optional[str]:
    """B3 修正：从最小级别往上，第一个有效级别。"""
    for tf in TF_ORDER:
        if tf not in levels:
            continue
        if level_valid(inters[tf], levels[tf], ts):
            return tf
    return None


def trade_one(lv: Level, s: Sig, key_side: str, cost: float, horizon: int,
              last_fill: Dict[str, int], prev_struct: Dict[str, Optional[float]]) -> Tuple[float, str, int]:
    """在**信号自己所属级别**的 K 线上模拟一笔（B2 修正）。"""
    bars = lv.bars
    # 止损只由 detect() 解析（结构位 = 上一次回踩通道的极值 + 最小止损 0.15%）。
    # 这里不再自己取 prev_struct —— 两套口径并存正是 147 笔当根出场的来源。
    stop = s.stop
    d = 1 if s.side == "up" else -1
    exit_i = exit_px = reason = None
    for j in range(s.fill_i, min(s.fill_i + horizon, len(bars))):
        b = bars[j]
        if (s.side == "up" and b.l <= stop) or (s.side == "down" and b.h >= stop):
            exit_i = j
            exit_px = min(b.o, stop) if s.side == "up" else max(b.o, stop)
            reason = "struct_stop"
            break
        c = band_at(lv, j)
        if c is not None:
            lo_j, hi_j = c
            if (s.side == "up" and b.c < lo_j) or (s.side == "down" and b.c > hi_j):
                exit_i, exit_px, reason = j, b.c, "channel_break"
                break
    if exit_i is None:
        j = min(s.fill_i + horizon, len(bars)) - 1
        exit_i, exit_px, reason = j, bars[j].c, "time"
    gross = (exit_px - s.entry) / s.entry * 100.0 * d
    last_fill[s.side] = s.fill_i
    return gross - cost, reason, exit_i


def run_baseline(levels, sigs_by, cost, horizon) -> List[Tuple[float, str, str, str, int]]:
    """基准：每条信号都在自己级别做（不受状态机约束）。"""
    events = [(levels[tf].bars[s.fill_i].ts, tf, s)
              for tf in TF_ORDER for s in sigs_by.get(tf, [])]
    events.sort(key=lambda x: x[0])
    rows = []
    free_ts: Dict[str, int] = {tf: 0 for tf in TF_ORDER}
    last_fill: Dict[str, Dict[str, int]] = {tf: {"up": -1, "down": -1} for tf in TF_ORDER}
    prev_struct: Dict[str, Dict[str, Optional[float]]] = {tf: {"up": None, "down": None} for tf in TF_ORDER}
    for ts, tf, s in events:
        if ts < free_ts[tf]:
            continue
        net, reason, exit_i = trade_one(levels[tf], s, tf, cost, horizon,
                                        last_fill[tf], prev_struct[tf])
        rows.append((net, reason, tf, _year(ts), exit_i - s.fill_i))
        free_ts[tf] = levels[tf].bars[exit_i].ts
    return rows


def run_state(levels, sigs_by, inters, cost, horizon) -> List[Tuple[float, str, str, str, int, str]]:
    """状态机：L(t)=最小有效级别；只做「自身级别 == L(t)」的信号；跨级别一仓。"""
    events = [(levels[tf].bars[s.fill_i].ts, tf, s)
              for tf in TF_ORDER for s in sigs_by.get(tf, [])]
    events.sort(key=lambda x: x[0])
    rows = []
    free_ts = 0
    last_fill = {"up": -1, "down": -1}
    prev_struct: Dict[str, Optional[float]] = {"up": None, "down": None}
    skipped_lower = skipped_higher = 0
    for ts, tf, s in events:
        if ts < free_ts:
            continue
        L = choose_level(levels, inters, ts)
        if L is None:
            continue
        if TF_ORDER.index(tf) < TF_ORDER.index(L):
            skipped_lower += 1      # 级别已失效，这条比 L 更小的信号不做
            continue
        if TF_ORDER.index(tf) > TF_ORDER.index(L):
            skipped_higher += 1     # 更小级别还有效，先不跳级
            continue
        net, reason, exit_i = trade_one(levels[tf], s, tf, cost, horizon,
                                        last_fill, prev_struct)
        rows.append((net, reason, tf, _year(ts), exit_i - s.fill_i, L))
        free_ts = levels[tf].bars[exit_i].ts
    return rows, skipped_lower, skipped_higher


def show(tag: str, rows: Sequence[tuple], indent: str = "  ") -> None:
    if not rows:
        print("%s%-26s 无成交" % (indent, tag))
        return
    net = [r[0] for r in rows]
    w = [x for x in net if x > 0]
    l = [x for x in net if x <= 0]
    print("%s%-26s n=%4d 均净%+8.4f%% 总%+8.1f%% 胜率%5.1f%% 赢均%+7.3f%% 亏均%+7.3f%%" % (
        indent, tag, len(net), sum(net) / len(net), sum(net),
        100.0 * len(w) / len(net),
        (sum(w) / len(w)) if w else 0.0, (sum(l) / len(l)) if l else 0.0))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="多级别通道策略 v2")
    ap.add_argument("--cost", type=float, default=0.09)
    ap.add_argument("--horizon", type=int, default=480)
    ap.add_argument("--levels", action="store_true")
    ap.add_argument("--oos", action="store_true")
    a = ap.parse_args(argv)

    levels, sigs_by, inters = {}, {}, {}
    print("级别   根数     引线阈值  信号   1R中位    成本/1R  回踩事件  连续破两次占比")
    for tf in TF_ORDER:
        lv = build(tf, load(tf))
        levels[tf] = lv
        A = atr_series(lv.bars, 14)
        wp = 0.8 * statistics.median([x for x in A[200:] if x])
        s: List[Sig] = []
        for side in ("up", "down"):
            s.extend(detect(lv, side=side, wick_pts=wp))
        s.sort(key=lambda x: x.fill_i)
        sigs_by[tf] = s
        it = [x for side in ("up", "down") for x in interactions(lv, side)]
        inters[tf] = it
        rp = sorted(x.risk_pct for x in s) or [0]
        m = rp[len(rp) // 2]
        both = sum(1 for i in range(MIN_INTERACTIONS, len(it))
                   if all(it[j].outcome == "BREACH" for j in range(i - MIN_INTERACTIONS + 1, i + 1)))
        print("%-5s %6d %8.0f %5d %8.3f%% %7.2f %8d %10.1f%%" % (
            tf, len(lv.bars), wp, len(s), m, (a.cost / m) if m else 0,
            len(it), 100.0 * both / max(1, len(it) - MIN_INTERACTIONS + 1)))

    print("\n== A. 单级别基准（不设止盈 · 通道失效离场 · 入场确认已开）==")
    for tf in TF_ORDER:
        rows = run_baseline({k: levels[k] for k in [tf]}, {tf: sigs_by[tf]}, a.cost, a.horizon)
        show(tf, rows)

    if not a.levels:
        return 0

    base = run_baseline(levels, sigs_by, a.cost, a.horizon)
    st, sl, sh = run_state(levels, sigs_by, inters, a.cost, a.horizon)
    print("\n== B. 状态机（L(t)=最小有效级别；只做自身级别==L(t) 的信号）==")
    show("基准：各做各的级别", base)
    show("状态机选级", st)
    print("   状态机成交分布: %s" % dict(Counter(r[2] for r in st)))
    print("   因级别失效被跳过(更小级别) %d 条 | 因更小级别仍有效被跳过(跳级) %d 条" % (sl, sh))
    if st:
        print("   出场构成: %s" % dict(Counter(r[1] for r in st)))
        hp = sorted(r[4] for r in st)
        print("   持仓根数中位 %d  p90 %d" % (hp[len(hp) // 2], hp[int(0.9 * (len(hp) - 1))]))

    if a.oos:
        print("\n== C. 分年度样本外（状态机）==")
        for yr in ("2025", "2026", "2024"):
            sub = [r for r in st if r[3] == yr]
            if sub:
                show(yr, sub)
        print("\n== D. 分年度（基准）==")
        for yr in ("2025", "2026", "2024"):
            sub = [r for r in base if r[3] == yr]
            if sub:
                show(yr, sub)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
