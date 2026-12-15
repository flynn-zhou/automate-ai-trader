# -*- coding: utf-8 -*-
"""「15m回调通道多」的**周期不变性**诊断（2026-12-15）。

把 2026-12-14 定稿的那一组参数（ai_trader/trading/chan_pb_long.py）**原样**
搬到 4 个大周期上，跑 4×2 = 8 组，回答一个问题：

    这条策略赚的是「15m 尺度上的回踩结构」，还是「一段行情的趋势」？
    同一组参数搬到大周期之后，还剩多少经济学？

## 两个旋钮（只有这两个）

    周期 P ∈ {30m, 1h, 2h, 4h}
    通道定义：
      A「根数不变」：EMA144 / EMA169，**根数固定**（和 15m 一模一样）。
        含义：4h 上跨度 = 24 天，策略从「日内回调」变成「中线回调」。
      B「时间不变」：跨度保持 36h / 42.25h（= 15m 上 144/169 根的时间跨度），
        换算成该周期的根数：30m→72/85、1h→36/42、2h→18/21、4h→9/11。

★ 其余参数**一个都没改**：params 就是 chan_pb_long.production_params() 的
  那一份 frozen 实例。这些参数全是「根数」与比值，换周期不需要动它们
  （interval='15m' 只是标签，本工具不用它做任何计算）。启动打印逐字段
  指纹，跑完再断言指纹未变。

## 三处周期相关的硬编码（不在 params 里，必须单独处理）

生产模块里这三处写死了「一根 15m = 900000ms」。直接拿去跑 4h 不报错，
只会静默跑成另一条策略。本工具的处置写在这里，**生产代码一行没改**：

  ① 通道跨度：MpinSeries.build 里 ema(closes,144)/ema(closes,169) 是硬编码。
     → 本工具按 (k1,k2) 自建 MpinSeries（字段语义与生产完全一致；自检用
       144/169 与生产 MpinSeries.build 逐位对账，8 个数组全覆盖）。
  ② 急跌闸的时点：detect() 里 crash_ok_5m 的 ts_end = bars[i].ts + 900000
     （= 一根 15m 的收盘）。在 4h 上这句把急跌窗口钉在「这根 4h 开盘后
     15 分钟」，看着是 1.5 小时窗口，实际离这根收盘还有 3h45m —— 它读的是
     陈旧数据，不是「最近急跌」。
     → 不复制 detect()：把 5m 序列的 ts **整体平移** (900000 − period_ms) 再传
       进去。crash_ok_5m 只按 ts 做二分，平移后窗口终点正好落在「这根 P 的
       收盘」。自检逐根对比「平移版」与「直接以 ts+period_ms 调用」，必须
       完全一致（不一致当场抛）。
  ③ 出场确认的细周期：exit_of 里 _confirm_break_fine(..., ts_from =
     bars[j].ts + 900000, ...) 用 5m 确认「有效跌破」。在 P>15m 上 ts_from
     落在这根 P 的**内部** —— 等于拿「这根 4h 还没收盘时的 5m 收盘」确认
     「这根 4h 收盘破位」，是最典型的未来数据。
     → 8 组**统一不传 fine**：确认口径退化为 break_confirm_bars=3 根 P 收盘
       （因果、8 组同口径可比）。15m 那一组另跑「带 5m 确认」的对照行，
       把这条口径差异量化出来（见【1】校准表）。

## ★★ 生产口径 vs 研究口径（成交）—— 本诊断的核心发现

  · 研究侧 multipin_plan._fill_scan 的扫描起点曾是 range(ci, ci+ttl)：
    **确认根当根本身**就允许成交。但「确认」是这根**收盘**时才成立的
    （越过针尖），那一刻挂单还没来得及挂出去。
    结果：所有信号都是「已成交」的（detect 只在成交后才吐信号），
    也就是说**研究口径的成交率恒等于 100%**，它不是一个可观测指标。
  · 生产侧 plan_source._chan_pb_plans 当时**只收** fill_i == confirm_i 的
    信号（判据 + 计数器 kind:fill_not_confirm），即只交易「研究口径里
    成交根 = 确认根」的那一批 —— 而被那条前视造出来的正是这一批（15m 上 29/55）。

  ★ 2026-12-15 已修（本工具的结论促成了这次修复）：
    · `_fill_scan` 起点改成 `range(ci + 1, ...)`，且加「成交根开盘 > 确认时刻」
      的闸（armed_ts）；研究口径不再能自成交。
    · plan_source 的 `fill_i == confirm_i` 过滤**已删除**（它把「成交根晚于
      确认根」这种**常态**当成了异常，导致 26/55 条信号永远产不出计划）。
    · 入场确认也搬到了 5m 网格（12 小时窗口），`confirm_i` 现在的含义是
      「下单锚点那根 15m」（`bucket_ts` 的下标），**事件时刻**看 `confirm_ts`。
    → 本工具下面的 from_confirm 对照分支保留，用于回看历史口径的数字；
      但它已经**不是**生产路径，生产路径见 multipin_plan._fill_scan。

  按任务要求，本工具把**生产口径**定义为：**成交根严格晚于确认根**
  （j >= ci+1），窗口沿用 ttl 的绝对窗口（ci+1 .. ci+ttl-1；ci 那根不可交易）。
  「研究口径（含确认根内成交）」只在【1】校准表出现，**不参与结论**。
  --ttl-mode extension 另给「从第一根可交易的那根起再数满 ttl 根」的敏感性，
  用来证明结论不靠这个窗口选择。

## 指标（任务指定的 6 项）

  1 信号数  2 成交率（生产口径）  3 出场分布
  4 每笔 R 的均值/中位/最好/最差/去掉最大一笔后的均值
  5 止损距离%（每笔）的均值与分布
  6 盈亏（capital=100U / risk=20% / cap=90x / 往返 cost_pct=0.07%，
     sizing.resolve_leverage，allow_shrink=True —— 直接复用
     tools/drill_chan_pb_1215.py::pnl_of，不另写一份公式）

## 用法

    python tools/diag_period_invariance_1215.py                 # 8 组全跑
    python tools/diag_period_invariance_1215.py --period 4h --chan-def B
    python tools/diag_period_invariance_1215.py --period 30m,1h --chan-def AB
    python tools/diag_period_invariance_1215.py --json out.json --dump
    python tools/diag_period_invariance_1215.py --ttl-mode extension   # 敏感性

★ 只读 data/mp_klines.db；不写库、不下单、不改生产代码。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import statistics
import sys
from dataclasses import replace
from typing import Dict, List, Optional, Sequence, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import chan_pb_long as CH             # noqa: E402
from ai_trader.trading import multipin_plan as MP           # noqa: E402
from ai_trader.trading import thesis as T                    # noqa: E402
from ai_trader.trading.multipin import Bar, atr_series, ema  # noqa: E402
from tools import kline_agg as KA                            # noqa: E402

# ══════════════════════════════════════════════════════════ 常量

#: 通道定义 A：根数不变（与 15m 完全一致）。
SPANS_A = (144, 169)

#: 通道定义 B：时间跨度不变。15m 上 144 根 = 36h、169 根 = 42.25h。
SPAN_HOURS = (36.0, 42.25)

#: 任务里给出的 B 换算结果 —— 只用来**对账**（算出来不一致就当场抛），
#: 不是被抄进来的输入。
EXPECTED_B = {
    "30m": (72, 85),
    "1h": (36, 42),
    "2h": (18, 21),
    "4h": (9, 11),
}

#: 15m 一根的毫秒数（生产模块把这一条写死在 detect / exit_of 里）。
BAR_MS_15M = 900_000

#: 出场分类的显示名（字符串本身取自 thesis，别在这里另起名字）。
EXIT_STOP = "结构止损"
EXIT_LOW_STOP = T.CHAN_BREAK_STOP_REASON        # chan_break_low_stop
EXIT_EFF_BREAK = T.CHAN_BREAK_REASON            # chan_effective_break
EXIT_HORIZON = T.CHAN_HORIZON_REASON            # chan_time_horizon
EXIT_CENSORED = "数据到期未了结"
EXIT_UNPRICEABLE = "止损距离0(不可交易)"

EXIT_ORDER = [EXIT_STOP, EXIT_LOW_STOP, EXIT_EFF_BREAK, EXIT_HORIZON,
              EXIT_CENSORED, EXIT_UNPRICEABLE]

LOCAL = dt.timedelta(hours=8)


def _pnl_of():
    """生产口径的逐笔盈亏（复用 drill 脚本里的那一份，绝不另写公式）。"""
    try:
        from tools.drill_chan_pb_1215 import (CAPITAL_USD, LEVERAGE_CAP,
                                              RISK_PCT, pnl_of)
    except Exception as e:                     # pragma: no cover
        raise RuntimeError(
            "算盈亏必须用 tools/drill_chan_pb_1215.pnl_of（生产口径的唯一"
            "一份实现），导入失败：%s" % (e,))
    return pnl_of, CAPITAL_USD, RISK_PCT, LEVERAGE_CAP


# ══════════════════════════════════════════════════════════ 小工具

def fmt_ts(ms) -> str:
    """UTC+8 的「YYYY-MM-DD HH:MM」。"""
    if not ms:
        return "-"
    return (dt.datetime.utcfromtimestamp(int(ms) / 1000.0)
            + LOCAL).strftime("%Y-%m-%d %H:%M")


def _round_half_up(x: float) -> int:
    """四舍五入（不用 banker's rounding：42.25h/30m = 84.5 必须进到 85）。"""
    return int(math.floor(float(x) + 0.5))


def _disp_w(text) -> int:
    """显示宽度（CJK 占 2 列）—— 只为了把中文表排齐，不参与任何计算。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def _cell(text, width, right=False) -> str:
    s = str(text)
    gap = max(0, width - _disp_w(s))
    return (" " * gap + s) if right else (s + " " * gap)


def table(title: str, headers: Sequence[str], rows: Sequence[Sequence[object]],
          aligns: Optional[Sequence[str]] = None) -> str:
    """把一张表排成字符串（中文对齐）。aligns: 'l'/'r'。"""
    aligns = list(aligns or (["l"] + ["r"] * (len(headers) - 1)))
    widths = []
    for i, h in enumerate(headers):
        w = _disp_w(h)
        for r in rows:
            w = max(w, _disp_w(r[i]))
        widths.append(w)
    out = []
    if title:
        out.append("  " + title)
    out.append("  " + "  ".join(_cell(h, widths[i], aligns[i] == "r")
                                for i, h in enumerate(headers)))
    out.append("  " + "  ".join("-" * widths[i] for i in range(len(headers))))
    for r in rows:
        out.append("  " + "  ".join(_cell(r[i], widths[i], aligns[i] == "r")
                                    for i in range(len(headers))))
    return "\n".join(out)


def _stats(vals: Sequence[float]) -> Dict[str, object]:
    """均值/中位/最好/最差/去最大一笔后的均值/样本 t。空列表全 None。"""
    v = [float(x) for x in vals]
    n = len(v)
    out = {"n": n, "mean": None, "median": None, "max": None, "min": None,
           "mean_ex_max": None, "max_dropped": None, "t": None, "stdev": None}
    if not n:
        return out
    out["mean"] = sum(v) / n
    out["median"] = statistics.median(v)
    out["max"] = max(v)
    out["min"] = min(v)
    if n > 1:
        i_max = max(range(n), key=lambda k: v[k])
        out["max_dropped"] = v[i_max]
        rest = [x for k, x in enumerate(v) if k != i_max]
        out["mean_ex_max"] = sum(rest) / len(rest)
        sd = statistics.stdev(v)
        out["stdev"] = sd
        out["t"] = (out["mean"] / (sd / math.sqrt(n))) if sd > 0 else None
    return out


def _pct(vals: Sequence[float], q: float) -> Optional[float]:
    """线性插值分位数（q ∈ [0,1]）。空列表 → None。"""
    v = sorted(float(x) for x in vals)
    if not v:
        return None
    if len(v) == 1:
        return v[0]
    pos = (len(v) - 1) * float(q)
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    if lo == hi:
        return v[lo]
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def _f(x, nd=2, dash="-") -> str:
    """带符号浮点（None → dash）。"""
    if x is None:
        return dash
    return "%+.*f" % (nd, x)


def _f0(x, nd=2, dash="-") -> str:
    """无符号浮点（None → dash）。"""
    if x is None:
        return dash
    return "%.*f" % (nd, x)


# ══════════════════════════════════════════════════════════ 两个旋钮

def spans_b(per_ms: int) -> Tuple[int, int]:
    """定义 B：按「时间跨度不变」换算成该周期的 EMA 根数（四舍五入）。

    Raises:
        ValueError: 换算结果 < 1（该周期比跨度还长，通道根本不存在）。
    """
    k1 = _round_half_up(SPAN_HOURS[0] * 3_600_000.0 / int(per_ms))
    k2 = _round_half_up(SPAN_HOURS[1] * 3_600_000.0 / int(per_ms))
    if k1 < 1 or k2 < 1:
        raise ValueError(
            "周期 %s 上按时间跨度换算出的通道根数 < 1（%d/%d）—— 这个跨度上"
            "没有通道可言" % (KA.period_label(per_ms), k1, k2))
    return k1, k2


def spans_for(per_ms: int, chan_def: str) -> Tuple[int, int]:
    """周期(ms) + 通道定义 → EMA 根数 (k1, k2)。"""
    if chan_def == "A":
        return SPANS_A
    if chan_def == "B":
        return spans_b(per_ms)
    raise ValueError("chan_def 只能是 A / B：%r" % (chan_def,))


def span_days(spans: Tuple[int, int], per_ms: int) -> Tuple[float, float]:
    """通道跨度换算成「天」（报告里要写「4h 上 A 定义 = 24 天」）。"""
    day = 86_400_000.0
    return (spans[0] * int(per_ms) / day, spans[1] * int(per_ms) / day)


# ══════════════════════════════════════════════════════════ 指标构建

def build_series(bars: Sequence[Bar], k1: int, k2: int,
                 params: MP.MpinParams) -> MP.MpinSeries:
    """按 (k1, k2) 自建 MpinSeries —— 与 MpinSeries.build 唯一的差别是跨度。

    字段语义与生产逐位一致（自检里用 144/169 与生产 build() 比全部数组）。
    """
    n = len(bars)
    closes = [float(b.c) for b in bars]
    e20 = ema(closes, 20)
    e50 = ema(closes, 50)
    e144 = ema(closes, int(k1))
    e169 = ema(closes, int(k2))
    atr = atr_series(list(bars), 14)
    avg_atr = MP._rolling_mean(atr, params.avg_atr_n)
    wick_pts = MP._rolling_median(atr, params.wick_window, params.warmup)
    return MP.MpinSeries(n, closes, e20, e50, e144, e169, atr, avg_atr,
                         wick_pts, bars=list(bars))


def fine_shifted(fine5: Sequence[Bar], per_ms: int) -> List[Bar]:
    """把 5m 序列的 ts 整体平移，使 detect() 里的 15m 时点落到本周期收盘。

    detect() 里传给 crash_ok_5m 的是 ts_end = bars[i].ts + 900000，而
    crash_ok_5m 内部取的窗口是「ts <= ts_end - 300000」，即

        detect 原式：ts <= bars[i].ts + 900000 - 300000 = ts_i + 600000
        本周期应有：ts <= bars[i].ts + per_ms   - 300000 = ts_i + per_ms - 300000

    把 5m 的 ts 整体平移 shift 后，detect 判的就是 ts + shift <= ts_i + 600000，
    于是

        600000 - shift == per_ms - 300000   →   shift = 900000 - per_ms

    ★ 只改 ts 的**参照系**（crash_ok_5m 只按 ts 的相对位置取窗口），
      不改任何行情数值。15m 上 shift = 0，逐位不变（A 组与生产完全同径）。
    """
    shift = BAR_MS_15M - int(per_ms)
    if shift == 0:
        return list(fine5)
    return [Bar(int(b.ts) + shift, b.o, b.h, b.l, b.c, b.v) for b in fine5]


def crash_gate_reference(bars: Sequence[Bar], i: int, per_ms: int,
                         fine5: Sequence[Bar],
                         params: MP.MpinParams) -> bool:
    """急跌闸的**参照实现**：窗口终点硬写成本周期收盘（不依赖 detect 平移）。"""
    ts_end = int(bars[i].ts) + int(per_ms)
    return MP.crash_ok_5m(fine5, ts_end, params,
                          [int(b.ts) for b in fine5])


def bar_state_counts(bars: Sequence[Bar], series: MP.MpinSeries,
                     params: MP.MpinParams) -> Dict[str, int]:
    """逐根状态计数（**只统计，不参与任何判定**）。

    用来回答「这组为什么没信号」—— 样本量陷阱必须能被拆开看：
        n_ready   预热完成、指标齐备的根数
        n_regime  其中「ema20/50 站上通道」成立的根数（趋势闸）
        n_wick    其中还满足插针条件的根数（影线阈值 + 影线占比）

    ★ 这三条判据逐条来自 detect() 的同一个 if 链（MP.ready / MP.regime_ok /
      MP._wick_key），这里只是数它们各挡掉了多少根，不新增任何逻辑。
    """
    n = len(bars)
    ready = regime = wick = 0
    thr_mult = float(params.wick_atr_mult)
    shadow = float(params.wick_shadow_pct)
    for i in range(int(params.warmup), n):
        if not series.ready(i, params):
            continue
        ready += 1
        if not MP.regime_ok(series, i, MP.SIDE_UP):
            continue
        regime += 1
        thr = series.wick_pts[i]
        if thr is None:
            continue
        if MP._wick_key(bars, i, thr_mult * thr, shadow,
                        MP.SIDE_UP) is not None:
            wick += 1
    return {"n_ready": ready, "n_regime": regime, "n_wick": wick}


def detect_signals(bars: Sequence[Bar], series: MP.MpinSeries,
                   params: MP.MpinParams, fine_shift: Sequence[Bar],
                   drop: Optional[Dict[str, int]] = None
                   ) -> List[MP.MpinSignal]:
    """生产探测器（真代码 MP.detect），kind 盖成本策略的章。"""
    raw = MP.detect(list(bars), MP.SIDE_UP, params, series, drop=drop,
                    fine5=list(fine_shift))
    return [replace(s, kind=CH.KIND) for s in raw if s.is_long]


def fill_after_confirm(bars: Sequence[Bar], series: MP.MpinSeries, ci: int,
                       params: MP.MpinParams, ttl_mode: str = "anchored",
                       from_confirm: bool = False
                       ) -> Optional[Tuple[int, float, float]]:
    """成交扫描：规则逐条照抄 _fill_scan，只有**扫描起点**可选。

    Args:
        ttl_mode: "anchored"  = 沿用 ttl 的绝对窗口（研究侧是 [ci, ci+ttl)）
                   "extension" = 从起点那根起再数满 ttl 根（敏感性用）
        from_confirm: False（生产口径）= 从 ci+1 开始 —— 确认根那根不可交易，
                       因为「确认」是它收盘时才成立的；
                      True（研究口径，仅供对照）= 从 ci 开始，与 _fill_scan 一致。

    Returns:
        (fill_i, entry, entry_line)；未成交返回 None。
    """
    n = len(bars)
    ttl = max(1, int(params.ttl))
    start = int(ci) + (0 if from_confirm else 1)
    stop = (int(ci) + ttl) if ttl_mode == "anchored" else (start + ttl)
    side = MP.SIDE_UP
    for j in range(start, min(stop, n)):
        # 每根收盘撤单重挂：挂单价用 j-1 根的通道重算（只用到已收盘数据）
        line = MP.entry_line_at(series, j, side, params, bars)
        if line is None:
            continue
        if params.require_valid_buy_point and str(params.entry_mode) == "ema144":
            pe144 = series.e144[j - 1] if j - 1 >= 0 else None
            pe169 = series.e169[j - 1] if j - 1 >= 0 else None
            if pe144 is None or pe169 is None:
                continue
            blo = pe169 if pe144 > pe169 else pe144
            bhi = pe144 if pe144 > pe169 else pe169
            if side == MP.SIDE_UP and line < blo:
                continue
            if side == MP.SIDE_DOWN and line > bhi:
                continue
        b = bars[j]
        if side == MP.SIDE_UP and b.l <= line:
            return j, (line if params.fill_at_limit_price else min(b.o, line)), line
        if side == MP.SIDE_DOWN and b.h >= line:
            return j, (line if params.fill_at_limit_price else max(b.o, line)), line
    return None


def stop_for_fill(bars: Sequence[Bar], series: MP.MpinSeries, fk: int,
                  entry: float, params: MP.MpinParams,
                  last_wick_i: int, last_fill_i: int) -> Tuple[float, str]:
    """按 detect() 的口径、在**真实成交根**上重算止损（逐条对应生产代码）。

    ★ 必须重算，不能沿用 sig.stop：研究侧的 stop 是在它的成交根上算的
      （近 stop_range_n 根最大振幅 + 通道位 + 上一次买点极值）。成交根差
      一根，窗口整体右移一格 —— 那是另一个数。公式一个字没动。
    """
    side = MP.SIDE_UP
    seg = bars[max(0, fk - int(params.stop_range_n)):fk]
    prev_max = max((float(b.h) - float(b.l)) for b in seg) if seg else None
    prev_ext = None
    if (last_wick_i >= 0 and last_fill_i >= 0
            and (fk - last_fill_i) <= int(params.prev_extreme_max_gap)):
        cand = MP.prev_pin_extreme(bars, last_wick_i, last_fill_i, side)
        if cand is not None and prev_max:
            if abs(float(entry) - float(cand)) <= float(
                    params.prev_extreme_max_atr) * float(prev_max):
                prev_ext = cand
        elif cand is not None:
            prev_ext = cand
    chan_level = None
    if fk - 1 >= 0 and series.e144[fk - 1] is not None \
            and series.e169[fk - 1] is not None:
        _e144 = series.e144[fk - 1]
        _e169 = series.e169[fk - 1]
        _bhi = _e144 if _e144 > _e169 else _e169
        _blo = _e169 if _e144 > _e169 else _e144
        _buf = float(params.stop_channel_buffer) * float(prev_max or 0.0)
        chan_level = _blo - _buf
    return MP.resolve_stop(float(entry), side, prev_max,
                           prev_extreme=prev_ext, channel_level=chan_level)


# ══════════════════════════════════════════════════════════ 跑一组

def run_group(bars: Sequence[Bar], per_ms: int, chan_def: str,
              params: MP.MpinParams, fine5: Sequence[Bar],
              ttl_mode: str = "anchored",
              exit_fine: Optional[Sequence[Bar]] = None,
              from_confirm: bool = False,
              checks: bool = True) -> Dict[str, object]:
    """跑一个 (周期, 通道定义) 组，返回该组的全部原始事实。

    Args:
        bars: 该周期的 K 线（已收盘、升序）。
        fine5: 5m K 线（急跌闸要用；只有 per_ms == 15m 时才能也拿去做出场确认）。
        exit_fine: 出场确认用的细周期。★ 只在 15m 上合法（ts_from 落在收盘
            之后）；P>15m 传 5m 会把未来数据喂进"有效跌破"确认，本工具禁止。
        from_confirm: True = 研究口径（含确认根内成交，仅供对照）。
    """
    pnl_of, cap, risk_pct, lev_cap = _pnl_of()
    per_ms = int(per_ms)
    if exit_fine is not None and per_ms != BAR_MS_15M:
        raise ValueError(
            "exit_fine 只能在 15m 上使用：周期=%s 时 exit_of 的 ts_from 落在"
            "这根 K 线内部，等于用未来数据确认破位"
            % KA.period_label(per_ms))
    k1, k2 = spans_for(per_ms, chan_def)
    n = len(bars)
    drop: Dict[str, int] = {}
    series = build_series(bars, k1, k2, params)
    fs = fine_shifted(fine5, per_ms)
    sigs = detect_signals(bars, series, params, fs, drop=drop)
    chk: Dict[str, object] = {}

    # ---- 自检①：急跌闸的平移 == 「窗口终点 = 本周期收盘」
    if checks and fs and n > 0:
        step = max(1, n // 200)
        probe = list(range(int(params.warmup), n, step))
        mism = 0
        for i in probe:
            a = MP.crash_ok_5m(fs, int(bars[i].ts) + BAR_MS_15M, params,
                               [int(b.ts) for b in fs])
            b = crash_gate_reference(bars, i, per_ms, fine5, params)
            if bool(a) != bool(b):
                mism += 1
        chk["crash_shim_mismatch"] = mism
        chk["crash_shim_probes"] = len(probe)
        if mism:
            raise AssertionError(
                "急跌闸平移与原义不等价：%d/%d 根不一致（周期=%s）"
                % (mism, len(probe), KA.period_label(per_ms)))

    # ---- 自检②：探测的**前缀一致性**（把数据砍到 K 根，K 之前已完成的信号
    #      必须逐字段不变 —— 这是"没有用到未来数据"的可执行判据）
    if checks and sigs:
        for idx in sorted({0, len(sigs) // 2, len(sigs) - 1}):
            s = sigs[idx]
            K = int(s.fill_i) + 1
            if K >= n or K <= int(params.warmup) + 1:
                continue
            sub_bars = list(bars[:K])
            sub_series = build_series(sub_bars, k1, k2, params)
            cut = int(sub_bars[-1].ts) + BAR_MS_15M - 300_000
            fine_tr = [b for b in fs if int(b.ts) <= cut]
            sub = detect_signals(sub_bars, sub_series, params, fine_tr)
            want = [x for x in sigs if int(x.fill_i) < K]
            got_keys = [(int(x.wick_i), int(x.confirm_i), int(x.fill_i))
                        for x in sub]
            want_keys = [(int(x.wick_i), int(x.confirm_i), int(x.fill_i))
                         for x in want]
            if got_keys != want_keys:
                raise AssertionError(
                    "探测不是前缀一致的（用到了未来数据）：砍到 %d 根后得到 %d 条"
                    "信号，全样本里成交根 < %d 的有 %d 条（周期=%s 定义=%s，"
                    "首个不一致：%r vs %r）"
                    % (K, len(sub), K, len(want),
                       KA.period_label(per_ms), chan_def,
                       got_keys[:3], want_keys[:3]))
            for x, y in zip(sub, want):
                if (abs(float(x.entry) - float(y.entry)) > 1e-9
                        or abs(float(x.stop) - float(y.stop)) > 1e-9
                        or int(x.fill_i) != int(y.fill_i)):
                    raise AssertionError(
                        "前缀复跑改了已完成信号的价（前视迹象）：%r vs %r"
                        % (x.entry, y.entry))
    chk["detect_prefix_invariant"] = bool(checks)

    # ---- 逐条信号：成交 → 重算止损 → 出场 → 盈亏
    n_at_confirm = 0            # 研究侧成交根 == 确认根（生产口径下不可实现）
    trades: List[Dict[str, object]] = []
    untraded: List[Dict[str, object]] = []
    last_wick_i, last_fill_i = -1, -1
    for s in sigs:
        ci = int(s.confirm_i)
        if int(s.fill_i) == ci:
            n_at_confirm += 1
        hit = fill_after_confirm(bars, series, ci, params, ttl_mode,
                                 from_confirm=from_confirm)
        if hit is None:
            untraded.append({
                "wick_i": int(s.wick_i), "confirm_i": ci,
                "confirm_ts": int(s.confirm_ts), "bucket_ts": int(bars[ci].ts),
                "research_fill_i": int(s.fill_i),
                "research_filled_at_confirm": int(s.fill_i) == ci,
                "window_truncated": bool(ci + max(1, int(params.ttl)) > n),
            })
            continue
        fk, entry, line = hit
        # ★ 防前视硬断言：生产口径下成交根必须严格晚于确认根
        if (not from_confirm) and fk <= ci:
            raise AssertionError("成交根 %d 不晚于确认根 %d（引入前视）" % (fk, ci))
        if from_confirm and fk < ci:
            raise AssertionError("成交根 %d 早于确认根 %d" % (fk, ci))
        if checks:
            # 自检③：成交时的挂单价只用到 bars[<fk]
            s_tr = build_series(bars[:fk + 1], k1, k2, params)
            line_tr = MP.entry_line_at(s_tr, fk, MP.SIDE_UP, params,
                                       bars[:fk + 1])
            if line_tr is None or abs(float(line_tr) - float(line)) > 1e-9:
                raise AssertionError(
                    "挂单价用到了成交根及之后的数据：%r != %r（fk=%d）"
                    % (line_tr, line, fk))
        try:
            stop, stop_src = stop_for_fill(bars, series, fk, entry, params,
                                           last_wick_i, last_fill_i)
        except ValueError as e:
            untraded.append({
                "wick_i": int(s.wick_i), "confirm_i": ci,
                "confirm_ts": int(s.confirm_ts), "bucket_ts": int(bars[ci].ts),
                "research_fill_i": int(s.fill_i),
                "research_filled_at_confirm": int(s.fill_i) == ci,
                "window_truncated": False, "unpriceable": str(e)[:200],
            })
            continue
        sig2 = replace(s, fill_i=fk, fill_ts=int(bars[fk].ts),
                       entry=float(entry), entry_line=float(line),
                       stop=float(stop), stop_src=str(stop_src),
                       risk_pct=(abs(float(entry) - float(stop))
                                 / float(entry) * 100.0),
                       e144=float(series.e144[fk]),
                       e169=float(series.e169[fk]))
        ex_i, ex_px, reason = MP.exit_of(bars, sig2, params, series,
                                        fine=exit_fine)
        censored = (reason == MP.EXIT_HORIZON
                    and (fk + int(params.horizon)) > n)
        if reason == MP.EXIT_STOP:
            cat = EXIT_STOP
        elif reason == MP.EXIT_HORIZON:
            cat = EXIT_CENSORED if censored else EXIT_HORIZON
        elif reason == MP.EXIT_CHAN:
            cat = EXIT_LOW_STOP if int(ex_i) == int(fk) else EXIT_EFF_BREAK
        else:
            cat = str(reason)
        risk = float(entry) - float(stop)
        r_mult = (float(ex_px) - float(entry)) / risk if risk > 0 else 0.0
        p = pnl_of(float(entry), float(stop), float(ex_px),
                   float(params.cost_pct))
        trades.append({
            "wick_i": int(s.wick_i), "confirm_i": ci, "fill_i": int(fk),
            "exit_i": int(ex_i), "confirm_ts": int(s.confirm_ts), "bucket_ts": int(bars[ci].ts),
            "fill_ts": int(bars[fk].ts), "exit_ts": int(bars[ex_i].ts),
            "lag_bars": int(fk) - ci,
            "research_fill_i": int(s.fill_i),
            "entry": float(entry), "entry_line": float(line),
            "stop": float(stop), "stop_src": str(stop_src),
            "exit_px": float(ex_px), "exit_reason": str(reason),
            "exit_cat": cat, "censored": bool(censored),
            "stop_pct": (risk / float(entry) * 100.0) if entry else 0.0,
            "hold_bars": int(ex_i) - int(fk),
            "hold_days": (int(ex_i) - int(fk)) * per_ms / 86_400_000.0,
            "r": float(r_mult), "pnl_ok": bool(p["ok"]),
            "pnl": float(p["net"]) if p["ok"] else 0.0,
            "pnl_why": str(p["why"]),
            "leverage": float(p["leverage"]) if p["ok"] else 0.0,
            "notional": float(p["notional"]) if p["ok"] else 0.0,
            "qty": float(p["qty"]) if p["ok"] else 0.0,
            "exit_same_bar": int(ex_i) == int(fk),
        })
        last_wick_i, last_fill_i = int(s.wick_i), int(fk)

    # ---- 汇总
    used = [t for t in trades if not t["censored"]]
    priced = [t for t in used if t["pnl_ok"]]
    exits = {k: 0 for k in EXIT_ORDER}
    for t in trades:
        exits[t["exit_cat"]] = exits.get(t["exit_cat"], 0) + 1
    n_unpriceable = sum(1 for u in untraded if u.get("unpriceable"))
    if n_unpriceable:
        exits[EXIT_UNPRICEABLE] = n_unpriceable

    # 持仓重叠峰值（同时间最多几笔在手上 —— 报告"样本量陷阱"要用）
    events = []
    for t in used:
        events.append((int(t["fill_i"]), 1))
        events.append((int(t["exit_i"]), -1))
    cur = max_conc = 0
    for _i, d in sorted(events, key=lambda kv: (kv[0], -kv[1])):
        cur += d
        max_conc = max(max_conc, cur)

    r_st = _stats([t["r"] for t in used])
    pnl_st = _stats([t["pnl"] for t in priced])
    sp = [t["stop_pct"] for t in used]
    g: Dict[str, object] = {
        "period": KA.period_label(per_ms),
        "per_ms": per_ms,
        "chan_def": chan_def,
        "spans": [int(k1), int(k2)],
        "span_days": [round(x, 2) for x in span_days((k1, k2), per_ms)],
        "n_buckets": n,
        "first_ts": int(bars[0].ts) if n else 0,
        "last_ts": int(bars[-1].ts) if n else 0,
        "last_close_ts": (int(bars[-1].ts) + per_ms) if n else 0,
        "days": ((int(bars[-1].ts) + per_ms - int(bars[0].ts)) / 86_400_000.0
                 if n else 0.0),
        "from_confirm": bool(from_confirm),
        "exit_fine": exit_fine is not None,
        "n_signals": len(sigs),
        "n_fill_at_confirm": n_at_confirm,
        "n_fill_prod": len(trades),
        "fill_rate": (len(trades) / len(sigs)) if sigs else None,
        "n_no_fill": sum(1 for u in untraded if not u.get("unpriceable")),
        "n_unpriceable": n_unpriceable,
        "n_no_fill_research_at_confirm": sum(
            1 for u in untraded if u.get("research_filled_at_confirm")),
        "n_no_fill_window_truncated": sum(
            1 for u in untraded if u.get("window_truncated")),
        "exits": exits,
        "n_trades": len(trades),
        "n_used_for_stats": len(used),
        "n_priced": len(priced),
        "horizon_days": int(params.horizon) * per_ms / 86_400_000.0,
        "r": r_st,
        "stop_pct": {
            "mean": (sum(sp) / len(sp)) if sp else None,
            "median": statistics.median(sp) if sp else None,
            "p10": _pct(sp, 0.10), "p25": _pct(sp, 0.25),
            "p75": _pct(sp, 0.75), "p90": _pct(sp, 0.90),
            "max": max(sp) if sp else None, "min": min(sp) if sp else None,
        },
        "pnl": {
            "n": len(priced),
            "total": sum(t["pnl"] for t in priced) if priced else None,
            "mean": pnl_st["mean"],
            "mean_ex_max": pnl_st["mean_ex_max"],
            "total_ex_max": (sum(t["pnl"] for t in priced)
                             - float(pnl_st["max_dropped"] or 0.0))
                            if priced else None,
            "max_dropped": pnl_st["max_dropped"],
            "win_rate": (100.0 * sum(1 for t in priced if t["pnl"] > 0)
                         / len(priced)) if priced else None,
            "lev_median": (statistics.median([t["leverage"] for t in priced])
                           if priced else None),
            "notional_median": (statistics.median([t["notional"] for t in priced])
                                if priced else None),
            "capital": cap, "risk_pct": risk_pct, "leverage_cap": lev_cap,
            "cost_pct": float(params.cost_pct),
        },
        "hold": {
            "median_bars": (statistics.median([t["hold_bars"] for t in used])
                            if used else None),
            "median_days": (statistics.median([t["hold_days"] for t in used])
                            if used else None),
        },
        "overlap": {"max_concurrent": max_conc},
        "drop": {k: int(v) for k, v in drop.items()},
        "bar_states": bar_state_counts(bars, series, params),
        "checks": chk,
        "trades": trades,
        "untraded": untraded,
    }
    return g


# ══════════════════════════════════════════════════════════ 输出

def _label(g: Dict[str, object]) -> str:
    return "%s/%s" % (g["period"], g["chan_def"])


def print_data_section(meta: Dict[str, object]) -> None:
    print("")
    print("=" * 108)
    print("【0】数据来源与聚合（只读 data/mp_klines.db）")
    print("=" * 108)
    print("  库里现成的 interval：%s ｜ 2h 没有 → 只能聚合"
          % "，".join(meta["intervals"]))
    for row in meta["sources"]:
        print("  %-4s 原生 %5d 根 ｜ 由 %s 聚合 %6d 根（%d 根/桶，丢弃未完成桶 %d）"
              " ｜ %s → 收盘 %s"
              % (row["period"], row["n_native"], row["base"], row["n_agg"],
                 row["n_subbars"], row["n_partial"], fmt_ts(row["first_ts"]),
                 fmt_ts(row["last_close_ts"])))
        if row["n_native"]:
            print("       与原生同周期逐根对比：交集 %d 根，OHLC 不一致 %d 根"
                  "（聚合多出 %d 根 / 原生多出 %d 根）"
                  % (row["n_common"], row["n_diff"], row["only_agg"],
                     row["only_native"]))
    print("  ★ 为让 8 组同源同窗口，全部周期一律由 %s 聚合（2h 本来就只能聚合）。"
          % meta["base"])
    print("  ★ 已收盘判据：一个桶必须由「相邻、齐全、offset 对齐」的 %s 根子 K 线"
          "构成，凑不满的一律丢弃。" % meta["base"])


def print_calibration(rows: List[Dict[str, object]]) -> None:
    print("")
    print("=" * 108)
    print("【1】校准：15m 原样（native 15m + 定义 A = 生产参数的原跑道）")
    print("=" * 108)
    body = []
    for c in rows:
        g = c["group"]
        e = g["exits"]
        body.append([
            c["name"], g["n_signals"], g["n_fill_at_confirm"],
            g["n_fill_prod"], _f0(g["fill_rate"] * 100.0, 1),
            e.get(EXIT_STOP, 0), e.get(EXIT_LOW_STOP, 0),
            e.get(EXIT_EFF_BREAK, 0), e.get(EXIT_HORIZON, 0),
            _f(g["r"]["mean"], 3), _f(g["r"]["mean_ex_max"], 3),
            _f0(g["stop_pct"]["mean"], 3),
            _f(g["pnl"]["mean"], 2), _f(g["pnl"]["mean_ex_max"], 2),
        ])
    print(table("", ["口径", "信号", "成交@确认根", "成交", "成交率%",
                     "止损", "low_stop", "eff_break", "horizon",
                     "R均值", "去最大R", "止损%", "均值U", "去最大均值U"],
                body, "lrrrrrrrrrrrrr"))


def print_main_tables(groups: List[Dict[str, object]]) -> None:
    print("")
    print("=" * 108)
    print("【2】8 组汇总（4 周期 × 2 通道定义；参数一个未改）")
    print("=" * 108)
    rows = []
    for g in groups:
        rows.append([
            _label(g), "%d/%d" % tuple(g["spans"]),
            "%.1f/%.1f" % tuple(g["span_days"]),
            g["n_buckets"], g["n_signals"], g["n_fill_at_confirm"],
            g["n_fill_prod"],
            _f0(g["fill_rate"] * 100.0, 1) if g["fill_rate"] is not None else "-",
            _f0(g["horizon_days"], 1),
        ])
    print(table("表1 样本与成交（成交率 = 生产口径成交 / 信号数；"
                "「成交@确认根」是研究侧前视子集，不计入成交）",
                ["组", "通道根数", "跨度天", "根数", "信号数",
                 "成交@确认根", "生产成交", "成交率%", "horizon天"],
                rows, "lrrrrrrrr"))

    rows = []
    for g in groups:
        nf = g["n_fill_prod"]
        e = g["exits"]

        def cell(k):
            v = e.get(k, 0)
            pct = (100.0 * v / nf) if nf else 0.0
            return "%d (%.0f%%)" % (v, pct) if nf else "%d (-)" % v

        rows.append([_label(g), nf, cell(EXIT_STOP), cell(EXIT_LOW_STOP),
                     cell(EXIT_EFF_BREAK), cell(EXIT_HORIZON),
                     e.get(EXIT_CENSORED, 0), g["n_no_fill"],
                     g["n_unpriceable"]])
    print("")
    print(table("表2 出场分布（占比按成交笔数；截断 = 数据到期还没走满 horizon）",
                ["组", "成交", "结构止损", "chan_break_low_stop",
                 "chan_effective_break", "chan_time_horizon", "截断",
                 "未成交", "止损0"],
                rows, "lrrrrrrrr"))

    rows = []
    for g in groups:
        st = g["r"]
        rows.append([
            _label(g), g["n_used_for_stats"],
            _f(st["mean"], 3), _f(st["median"], 3), _f(st["max"], 3),
            _f(st["min"], 3), _f(st["mean_ex_max"], 3),
            _f(st["t"], 2) if st["t"] is not None else "-",
        ])
    print("")
    print(table("表3 每笔 R（剔除截断笔；R = (出场-入场)/|入场-止损|，价格口径）",
                ["组", "笔数", "均值", "中位", "最好", "最差",
                 "去最大后均值", "t"],
                rows, "lrrrrrrr"))

    rows = []
    for g in groups:
        s, p = g["stop_pct"], g["pnl"]
        rows.append([
            _label(g),
            _f0(s["mean"], 3), _f0(s["median"], 3), _f0(s["p10"], 3),
            _f0(s["p90"], 3), _f0(s["max"], 3),
            _f0(p["lev_median"], 1),
            _f(p["total"], 2), _f(p["mean"], 2), _f(p["mean_ex_max"], 2),
            _f0(p["win_rate"], 1),
        ])
    print("")
    p0 = groups[0]["pnl"]
    print(table("表4 止损距离%% 与盈亏（%dU / risk %.0f%% / cap %.0fx / 往返 %.2f%%，"
                "resolve_leverage(allow_shrink=True)）"
                % (p0["capital"], p0["risk_pct"], p0["leverage_cap"],
                   p0["cost_pct"]),
                ["组", "止损%均值", "止损%中位", "止损%p10", "止损%p90",
                 "止损%max", "杠杆中位", "总净U", "均值U", "去最大均值U",
                 "胜率%"],
                rows, "lrrrrrrrrrr"))


def print_per_group_detail(groups: List[Dict[str, object]],
                           dump: bool = False) -> None:
    print("")
    print("=" * 108)
    print("【3】逐组体检（样本量、拒绝原因、持仓重叠、自检）")
    print("=" * 108)
    for g in groups:
        e = g["exits"]
        nf = g["n_fill_prod"]
        print("  %-7s 根数 %6d ｜ 信号 %3d ｜ 生产成交 %3d ｜ 未成交 %3d ｜ "
              "截断 %d ｜ 重叠峰值 %d ｜ horizon %.1f 天 ｜ 中位持仓 %s 天"
              % (_label(g), g["n_buckets"], g["n_signals"], nf,
                 g["n_no_fill"], e.get(EXIT_CENSORED, 0),
                 g["overlap"]["max_concurrent"], g["horizon_days"],
                 _f0(g["hold"]["median_days"], 1)))
        bs = g.get("bar_states") or {}
        if bs:
            print("          逐根漏斗：预热后 %d 根 → 趋势闸后 %d 根（%.1f%%）"
                  " → 插针后 %d 根（%.4f%%）→ 出单 %d"
                  % (bs.get("n_ready", 0), bs.get("n_regime", 0),
                     100.0 * bs.get("n_regime", 0) / max(1, bs.get("n_ready", 0)),
                     bs.get("n_wick", 0),
                     100.0 * bs.get("n_wick", 0) / max(1, bs.get("n_ready", 0)),
                     g["n_signals"]))
        if g["n_signals"]:
            print("          信号密度：1 条 / %.0f 根（%.1f 天）"
                  % (g["n_buckets"] / g["n_signals"],
                     g["days"] / g["n_signals"]))
        drop = g["drop"]
        if drop:
            tot = sum(drop.values()) or 1
            top = sorted(drop.items(), key=lambda kv: -kv[1])[:5]
            print("          逐根拒绝：%s"
                  % "，".join("%s=%d(%.1f%%)" % (k, v, 100.0 * v / tot)
                             for k, v in top))
        if g["n_unpriceable"]:
            print("          ▲ 止损距离为 0（无结构候选）：%d 条，按不可交易计"
                  % g["n_unpriceable"])
        if g["n_no_fill_window_truncated"]:
            print("          ▲ 未成交里 %d 条的挂单窗口被数据末尾截断（非策略原因）"
                  % g["n_no_fill_window_truncated"])
        if g["n_no_fill_research_at_confirm"]:
            print("          ▲ 未成交里 %d 条是「研究口径在确认根内就成交」的"
                  "（生产挂单挂出时价已离开）"
                  % g["n_no_fill_research_at_confirm"])
        warn = []
        if g["n_signals"] < 10:
            warn.append("★ 信号 %d < 10：样本不足，不构成结论" % g["n_signals"])
        if 0 < nf < 10:
            warn.append("★ 成交 %d < 10：R/盈亏只能当方向性参考" % nf)
        for w in warn:
            print("          " + w)
        if dump and g["trades"]:
            rows = []
            for t in g["trades"]:
                rows.append([
                    fmt_ts(t["confirm_ts"]), fmt_ts(t["fill_ts"]),
                    t["lag_bars"], "%.2f" % t["entry"], "%.2f" % t["stop"],
                    "%.3f" % t["stop_pct"], t["exit_cat"],
                    _f(t["r"], 2), _f(t["pnl"], 2), "%.1fx" % t["leverage"]])
            print(table("", ["确认根", "成交根", "延后", "入场", "止损",
                             "止损%", "出场", "R", "净U", "杠杆"],
                        rows, "llrrrrrrrr"))


def print_observations(groups: List[Dict[str, object]]) -> None:
    """把结论要用到的几个量按周期排好（只陈述数字，判断写报告）。"""
    print("")
    print("=" * 108)
    print("【4】按周期的走向（只陈述数字）")
    print("=" * 108)
    order = sorted(groups, key=lambda g: (g["per_ms"], g["chan_def"]))
    for key, name, nd, scale in (
            ("n_signals", "信号数", 0, 1.0),
            ("fill_rate", "成交率%", 1, 100.0),
            ("horizon_days", "horizon天", 1, 1.0)):
        cells = []
        for g in order:
            v = g[key]
            if key == "fill_rate" and v is None:
                cells.append("%s=-" % _label(g))
            elif nd == 0:
                cells.append("%s=%s" % (_label(g), _f0(v, 0) if v is not None else "-"))
            else:
                cells.append("%s=%s" % (_label(g), _f0(None if v is None else v * scale, nd)))
        print("  %-12s %s" % (name, " ｜ ".join(cells)))
    cells = []
    for g in order:
        nf = g["n_fill_prod"]
        e = g["exits"]
        brk = e.get(EXIT_LOW_STOP, 0) + e.get(EXIT_EFF_BREAK, 0)
        cells.append("%s=%s" % (_label(g),
                               _f0(100.0 * brk / nf, 0) + "%" if nf else "-"))
    print("  %-12s %s" % ("破位出场占比", " ｜ ".join(cells)))
    cells = []
    for g in order:
        nf = g["n_fill_prod"]
        e = g["exits"]
        cells.append("%s=%s" % (_label(g),
                               _f0(100.0 * e.get(EXIT_STOP, 0) / nf, 0) + "%"
                               if nf else "-"))
    print("  %-12s %s" % ("结构止损占比", " ｜ ".join(cells)))
    cells = []
    for g in order:
        cells.append("%s=%s" % (_label(g), _f0(g["stop_pct"]["mean"], 3)))
    print("  %-12s %s" % ("止损%均值", " ｜ ".join(cells)))
    cells = []
    for g in order:
        cells.append("%s=%s" % (_label(g), _f(g["r"]["mean"], 3)))
    print("  %-12s %s" % ("R均值", " ｜ ".join(cells)))
    cells = []
    for g in order:
        cells.append("%s=%s" % (_label(g), _f(g["r"]["mean_ex_max"], 3)))
    print("  %-12s %s" % ("去最大R均值", " ｜ ".join(cells)))
    cells = []
    for g in order:
        cells.append("%s=%s" % (_label(g), _f(g["pnl"]["mean"], 2)))
    print("  %-12s %s" % ("均值净U", " ｜ ".join(cells)))
    cells = []
    for g in order:
        cells.append("%s=%s" % (_label(g), _f(g["pnl"]["mean_ex_max"], 2)))
    print("  %-12s %s" % ("去最大均值U", " ｜ ".join(cells)))


# ══════════════════════════════════════════════════════════ 全局自检

def params_fingerprint(p: MP.MpinParams) -> Dict[str, object]:
    """参数字典（报告里原样打印，证明一个数都没动）。"""
    d = {}
    for name in getattr(p, "__dataclass_fields__"):
        v = getattr(p, name)
        d[name] = v if isinstance(v, (int, float, str, bool)) else str(v)
    return d


def global_self_checks(db: str, base_interval: str,
                       params: MP.MpinParams) -> Dict[str, object]:
    """跑 8 组之前的对账：换算表、series 逐位、15m 与生产逐字段一致。"""
    out: Dict[str, object] = {}
    for p, want in EXPECTED_B.items():
        got = spans_b(KA.period_ms(p))
        if tuple(got) != tuple(want):
            raise AssertionError("定义 B 的换算与任务不符：%s → %r，应为 %r"
                                 % (p, got, want))
        out["spans_b_" + p] = list(got)
    if tuple(spans_b(BAR_MS_15M)) != tuple(SPANS_A):
        raise AssertionError("定义 B 在 15m 上没有退化成 A：%r"
                             % (spans_b(BAR_MS_15M),))
    b15 = KA.load_bars(db, "15m")
    s_mine = build_series(b15, *SPANS_A, params)
    s_prod = MP.MpinSeries.build(b15, params)
    for field in ("closes", "e20", "e50", "e144", "e169", "atr", "avg_atr",
                  "wick_pts"):
        a, b = getattr(s_mine, field), getattr(s_prod, field)
        if len(a) != len(b):
            raise AssertionError("自建 series 的 %s 长度不一致" % field)
        for x, y in zip(a, b):
            if x is None or y is None:
                if (x is None) != (y is None):
                    raise AssertionError("自建 series 的 %s 有 None 错位" % field)
                continue
            if abs(float(x) - float(y)) > 1e-9:
                raise AssertionError("自建 series 的 %s 与生产不一致：%r vs %r"
                                     % (field, x, y))
    out["series_bit_identical"] = True
    fine5 = KA.load_bars(db, base_interval)
    mine = detect_signals(b15, s_mine, params,
                          fine_shifted(fine5, BAR_MS_15M))
    prod = CH.detect_long(b15, fine5=fine5)
    if len(mine) != len(prod):
        raise AssertionError("15m 信号数与生产不一致：%d vs %d"
                             % (len(mine), len(prod)))
    for x, y in zip(mine, prod):
        for f in ("wick_i", "confirm_i", "fill_i", "stop_src", "kind"):
            if getattr(x, f) != getattr(y, f):
                raise AssertionError("15m 信号字段 %s 不一致：%r vs %r"
                                     % (f, getattr(x, f), getattr(y, f)))
        for f in ("entry", "stop", "entry_line", "risk_pct", "e144", "e169"):
            if abs(float(getattr(x, f)) - float(getattr(y, f))) > 1e-9:
                raise AssertionError("15m 信号字段 %s 不一致：%r vs %r"
                                     % (f, getattr(x, f), getattr(y, f)))
    out["15m_signals"] = len(prod)
    out["15m_fill_at_confirm"] = sum(1 for s in prod
                                     if int(s.fill_i) == int(s.confirm_i))
    out["15m_detect_identical_to_production"] = True
    return out


# ══════════════════════════════════════════════════════════ 主流程

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="「15m回调通道多」周期不变性诊断（4 周期 × 2 通道定义）")
    ap.add_argument("--period", default="30m,1h,2h,4h",
                    help="周期，逗号分隔（默认 30m,1h,2h,4h）")
    ap.add_argument("--chan-def", default="AB",
                    help="通道定义 A/B/AB（默认 AB）")
    ap.add_argument("--db", default=KA.DEFAULT_DB, help="行情库路径")
    ap.add_argument("--base", default="5m",
                    help="聚合的基准周期（默认 5m：最细、覆盖最长）")
    ap.add_argument("--ttl-mode", default="anchored",
                    choices=("anchored", "extension"),
                    help="成交窗口：anchored=[ci+1,ci+ttl)；"
                         "extension=从 ci+1 起再给 ttl 根（敏感性）")
    ap.add_argument("--json", default="", help="把全部原始事实写成 JSON")
    ap.add_argument("--dump", action="store_true", help="打印逐笔明细")
    ap.add_argument("--no-checks", action="store_true",
                    help="跳过防前视自检（不建议）")
    ap.add_argument("--no-calibration", action="store_true",
                    help="跳过 15m 校准表")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    checks = not a.no_checks
    params = CH.production_params()
    fp = params_fingerprint(params)
    periods = [s.strip() for s in str(a.period).split(",") if s.strip()]
    raw_defs = [c.strip().upper() for c in str(a.chan_def).split(",") if c.strip()]
    defs = ["A", "B"] if "AB" in raw_defs else raw_defs
    for c in defs:
        if c not in ("A", "B"):
            raise SystemExit("chan-def 只能是 A/B/AB：%r" % (a.chan_def,))

    print("=" * 108)
    print("「15m回调通道多」周期不变性诊断 ｜ 参数来源 = "
          "chan_pb_long.production_params()")
    print("=" * 108)
    print("  参数指纹（一个都没改，逐字段原样打印）：")
    items = sorted(fp.items())
    for i in range(0, len(items), 4):
        print("    " + "  ".join("%s=%s" % kv for kv in items[i:i + 4]))
    print("  ★ (k1,k2) 不在 MpinParams 里：生产把它硬编码在 MpinSeries.build "
          "的 144/169，本工具按定义 A/B 单独传入（见【2】表1）。")

    print("")
    print("  跑之前先对账：")
    chk = global_self_checks(a.db, a.base, params)
    print("    ① 定义 B 换算 = %s（与任务给定的换算表逐项相等；且 B 在 15m 上"
          "退化回 144/169）"
          % "，".join("%s→%d/%d" % (p, *chk["spans_b_" + p])
                     for p in ("30m", "1h", "2h", "4h")))
    print("    ② 自建 MpinSeries(144,169) 与生产 MpinSeries.build 的 "
          "closes/e20/e50/e144/e169/atr/avg_atr/wick_pts 逐位一致")
    print("    ③ 15m+定义A → 与 CH.detect_long 逐字段一致：%d 条信号，"
          "其中成交根==确认根 %d 条（=生产 plan_source 只收的那一批）"
          % (chk["15m_signals"], chk["15m_fill_at_confirm"]))

    # ---- 数据（全部由 base 周期聚合，同源同窗口）
    base_bars = KA.load_bars(a.db, a.base)
    sources = []
    ready: Dict[str, Tuple[List[Bar], object]] = {}
    for p in periods:
        bars, st = KA.resample(a.db, p, a.base)
        ready[p] = (bars, st)
        nat = KA.verify_native(a.db, p, bars, a.base)
        sources.append({
            "period": p, "base": a.base, "n_native": nat["n_native"],
            "n_agg": len(bars), "n_subbars": st.n_subbars_per_bucket,
            "n_partial": st.n_partial_dropped,
            "first_ts": int(bars[0].ts),
            "last_close_ts": int(bars[-1].ts) + KA.period_ms(p),
            "n_common": nat["n_common"], "n_diff": nat["n_diff"],
            "only_agg": nat["only_agg"], "only_native": nat["only_native"],
        })
    print_data_section({"db": a.db, "base": a.base,
                        "intervals": KA.available_intervals(a.db),
                        "sources": sources})

    # ---- 15m 校准（两个轴各两档：成交口径 × 出场确认口径）
    cal: List[Dict[str, object]] = []
    if not a.no_calibration:
        b15 = KA.load_bars(a.db, "15m")
        cal.append({"name": "研究口径 + 5m确认（研究原样）",
                    "group": run_group(b15, BAR_MS_15M, "A", params, base_bars,
                                       ttl_mode=a.ttl_mode,
                                       exit_fine=list(base_bars),
                                       from_confirm=True, checks=False)})
        cal.append({"name": "研究口径 + 3根15m确认",
                    "group": run_group(b15, BAR_MS_15M, "A", params, base_bars,
                                       ttl_mode=a.ttl_mode,
                                       from_confirm=True, checks=False)})
        cal.append({"name": "生产口径 + 5m确认",
                    "group": run_group(b15, BAR_MS_15M, "A", params, base_bars,
                                       ttl_mode=a.ttl_mode,
                                       exit_fine=list(base_bars),
                                       checks=False)})
        cal.append({"name": "生产口径 + 3根15m确认（8组口径）",
                    "group": run_group(b15, BAR_MS_15M, "A", params, base_bars,
                                       ttl_mode=a.ttl_mode, checks=False)})
        print_calibration(cal)

    # ---- 8 组
    groups: List[Dict[str, object]] = []
    for p in periods:
        bars, _st = ready[p]
        for d in defs:
            g = run_group(bars, KA.period_ms(p), d, params, base_bars,
                          ttl_mode=a.ttl_mode, checks=checks)
            groups.append(g)
            print("  · %s/%s 跑完：根数 %d，信号 %d，生产成交 %d"
                  % (g["period"], g["chan_def"], g["n_buckets"],
                     g["n_signals"], g["n_fill_prod"]))

    print_main_tables(groups)
    print_per_group_detail(groups, dump=a.dump)
    print_observations(groups)

    if params_fingerprint(CH.production_params()) != fp:
        raise AssertionError("生产参数在运行期间被改过 —— 本诊断无效")
    print("")
    print("  ★ 跑完 8 组后 CH.production_params() 指纹未变（未调参）。")

    if a.json:
        payload = {
            "generated_at": dt.datetime.utcnow().isoformat() + "Z",
            "tool": "tools/diag_period_invariance_1215.py",
            "db": a.db, "base": a.base, "ttl_mode": a.ttl_mode,
            "params": fp, "self_checks": chk, "sources": sources,
            "calibration": [{"name": c["name"], "group": c["group"]}
                            for c in cal],
            "groups": groups,
        }
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
        print("  JSON 已写：%s" % a.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
