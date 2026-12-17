# -*- coding: utf-8 -*-
"""「熊市1h反弹ema200做空」——纯策略模块（2026-12-16）。

用户 2026-12-16 裁决：**单独上线**，策略名「熊市1h反弹ema200做空」。
统计门槛（§6）未达标（2025 年 t<2），用户知情后仍批准单独上线 —— 见
`reports/bear_1h_short_params_2026-12-16.md` §「用户裁决」。

## 口径（v13 · 严格因果）

```
1h（UTC 对齐）  e144 = EMA(close,144) / e169 = EMA(close,169) / e200 = EMA(close,200)
背景    e144 < e169 < e200，且最近 M=200 根内三者互不交叉
        （必须发生过交叉，且距上次交叉 >= M 根）
E1 phase 连续两段收盘 > e200，后一段最高 < 前一段最高；
        事件 i = 后一段结束后的第一根（该根收盘 <= e200）
E2 touch 连续 below_run >= 2 根收盘 <= e200；本轮下方以来尚未触及过，
        某根 high >= e200*(1+TAU%) → 记 touched，且下一根收盘 < e200
        → 事件 i = 下一根（i-1 即触及根）
反弹强度 反弹高点 / 下方运行以来最低 low - 1 >= REB%
止损    E1: max(p1.high, r1[i].high)   E2: max(high[s0..i])   （s0 = 下方运行起点）
入场    **事件 1h bar 的收盘价**（信号在该 1h 收盘才成立 —— 严格因果）
门控    4h 枢轴带（4h ZigZag 15% + T=84 + weekly10 状态机）里最后一个
        **已确认** dir=+1 带的高点 high → dd(t) = min(low since high) / high - 1
        dd <= -30% 才放行（t = 决策时刻，只收 t 之前已收盘的 4h）
出场    30m 放量：30m 成交量 >= 前 W=48 根 30m 成交量中第 rank=1 大
        → 该 30m 收盘价平仓；或 15m high >= stop 按 stop 平；同根先到止损算止损
仓位    由生产 sizing 负责（研究里 size_params R=20U，仅用于统计 U）
```

## 与 v12 研究结论的差异（★ 必须知道）

v10–v12 的「15m 结构优化入场」扫的是**信号 1h bar 之内**的 4 根 15m
（offset 1/2 = 该小时的第 2/3 根 15m 收盘），而信号（含 e200[i] 与背景条件）
要到该 1h **收盘**才成立 —— offset 1/2 的入场用了未来信息（前视 15–45 分钟）。
v13 删除该层：全部按信号 1h 收盘入场。因果重算结果见报告（2026 门控后
n=23 +463.7U / 去最大 +361.9U / t=3.45；2025 n=9 −7.8U）。

## 纯计算

本模块不做 I/O、不持全局可变状态、不读时钟；输入全是排好序的 K 线。
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------- 身份

KIND = "熊市1h反弹ema200做空"
STRATEGY_NAME = KIND
#: 无固定止盈（止损 + 30m 放量出场）→ 公共止盈规则必须豁免本策略。
PUBLIC_TP_EXEMPT = True
#: 只做空
DIRECTION = "DOWN"

#: 毫秒
H1_MS = 3_600_000
H4_MS = 14_400_000
M30_MS = 1_800_000


# ---------------------------------------------------------------- 参数

@dataclass(frozen=True)
class BearShortParams:
    """冻结参数（`production_params()` 是唯一来源）。改这里 = 换一条策略。"""

    # ---- 1h 信号
    ema_trend_a: int = 144
    ema_trend_b: int = 169
    ema_slow: int = 200
    #: 背景：三者互不交叉的窗口（根 1h）
    bg_no_cross_bars: int = 200
    #: E2 触及阈值（% of e200）
    touch_tau_pct: float = 0.3
    #: 反弹强度下限（%）
    rebound_min_pct: float = 4.0
    # ---- 4h 大结构门控
    gate_tf_ms: int = H4_MS
    gate_zigzag_th: float = 0.15
    gate_phase_T: int = 84
    gate_struct: str = "weekly10"
    gate_th_w: float = 0.10
    #: 自上一个已确认 4h 枢轴高回撤 >= 该值（%）才放行
    gate_dd_max_pct: float = 30.0
    # ---- 出场
    exit_tf_ms: int = M30_MS
    exit_vol_window: int = 48
    exit_vol_rank: int = 1
    # ---- 研究成本口径（%）。生产费率由引擎记账；此值只用于回测/复核
    cost_pct: float = 0.07
    # ---- 方向（只做空）
    direction: str = "DOWN"


_FROZEN = BearShortParams()


def production_params() -> BearShortParams:
    """生产参数（冻结实例）。"""
    return _FROZEN


# ---------------------------------------------------------------- 基础工具

def _f(x: Any) -> float:
    return float(x)


def _ts(b: Any) -> int:
    return int(b[0])


def _oh(l: Sequence[Any]) -> Tuple[float, float, float, float]:
    """取一根 K 的 (o,h,l,c)（Bar 对象或序列都行）。"""
    if hasattr(l, "h") and hasattr(l, "l"):
        return float(l.o), float(l.h), float(l.l), float(l.c)
    return float(l[1]), float(l[2]), float(l[3]), float(l[4])


def ema(vals: Sequence[float], n: int) -> List[float]:
    """EMA（与研究报告同一实现：首值作为种子，无 SMA 预热）。"""
    k = 2.0 / (n + 1)
    e = None
    out: List[float] = []
    for x in vals:
        e = float(x) if e is None else float(x) * k + e * (1.0 - k)
        out.append(e)
    return out


# ---------------------------------------------------------------- 1h 信号

def prep_1h(bars_1h: Sequence[Any], p: Optional[BearShortParams] = None
            ) -> Dict[str, Any]:
    """1h EMA 三线与「最近一次交叉」数组。

    Args:
        bars_1h: 升序 1h K 线（Bar 或 (ts,o,h,l,c)）。
    Returns:
        {"e144", "e169", "e200", "lc": List[int]}  lc[i] = 最近一次三者交叉的
        根号（要么落在 e144/e169、e144/e200、e169/e200 任一对上）；无则 -1。
    """
    p = p or _FROZEN
    closes = [_oh(b)[3] for b in bars_1h]
    e144 = ema(closes, p.ema_trend_a)
    e169 = ema(closes, p.ema_trend_b)
    e200 = ema(closes, p.ema_slow)
    n = len(closes)
    lc_arr = [-1] * n
    lc = -1
    for j in range(1, n):
        a = e144[j - 1] - e169[j - 1]
        b = e144[j] - e169[j]
        c1 = e144[j - 1] - e200[j - 1]
        c2 = e144[j] - e200[j]
        c3 = e169[j - 1] - e200[j - 1]
        c4 = e169[j] - e200[j]
        if a * b < 0 or c1 * c2 < 0 or c3 * c4 < 0:
            lc = j
        lc_arr[j] = lc
    return {"e144": e144, "e169": e169, "e200": e200, "lc": lc_arr}


def detect_events(bars_1h: Sequence[Any],
                  p: Optional[BearShortParams] = None) -> List[Dict[str, Any]]:
    """v8 1h EMA200 做空事件（touch / phase）。

    Returns: 升序事件列表，每条
        {"i": 事件 1h 根号, "stop": 止损价, "kind": "phase"|"touch",
         "reb": 反弹强度%, "gap": ...}
    ★ 事件 i 的条件（含 e200[i] 与背景）只在第 i 根 1h **收盘**成立。
    """
    p = p or _FROZEN
    bars = list(bars_1h)
    n = len(bars)
    if n == 0:
        return []
    d = prep_1h(bars, p)
    e144, e169, e200, lc_arr = d["e144"], d["e169"], d["e200"], d["lc"]
    M = int(p.bg_no_cross_bars)
    TAU = float(p.touch_tau_pct)
    REB = float(p.rebound_min_pct)
    H = [float(_oh(b)[1]) for b in bars]
    L = [float(_oh(b)[2]) for b in bars]
    C = [float(_oh(b)[3]) for b in bars]
    warm = int(p.ema_slow)

    def bg(i: int) -> bool:
        return (e144[i] < e169[i] < e200[i]
                and lc_arr[i] >= 0 and (i - lc_arr[i]) >= M)

    ev: List[Dict[str, Any]] = []

    # ---- E1 phase：两段收盘 > e200，后一段最高 < 前一段最高
    phases: List[Tuple[int, int, float, int]] = []
    i = warm
    while i < n:
        if C[i] > e200[i]:
            j = i
            hi = H[i]
            hi_i = i
            while j < n and C[j] > e200[j]:
                if H[j] > hi:
                    hi = H[j]
                    hi_i = j
                j += 1
            phases.append((i, j - 1, hi, hi_i))
            i = j
        else:
            i += 1
    for k in range(1, len(phases)):
        p0 = phases[k - 1]
        p1 = phases[k]
        if p1[2] < p0[2] and p1[1] + 1 < n:
            j = p1[1] + 1
            if not bg(j):
                continue
            s0 = p0[1] + 1
            low = min(L[x] for x in range(s0, j + 1))
            reb = (p1[2] / low - 1.0) * 100.0
            if reb < REB:
                continue
            stop = max(p1[2], H[j])
            ev.append({"i": j, "stop": stop, "kind": "phase",
                       "reb": reb, "gap": p1[0] - p0[1]})

    # ---- E2 touch：下方运行中一次触及 e200*(1+TAU%)，下一根收盘仍 < e200
    below_len = 0
    touched = False
    for i in range(warm, n):
        c = C[i]
        if c > e200[i]:
            below_len = 0
            touched = False
            continue
        below_len += 1
        if below_len < 2:
            continue
        if not bg(i):
            continue
        if (not touched) and H[i] >= e200[i] * (1.0 + TAU / 100.0):
            touched = True
            if i + 1 < n and C[i + 1] < e200[i + 1]:
                s0 = i - below_len + 1
                low = min(L[x] for x in range(s0, i + 2))
                reb = (H[i] / low - 1.0) * 100.0
                if reb >= REB:
                    hi = max(H[x] for x in range(s0, i + 2))
                    ev.append({"i": i + 1, "stop": hi, "kind": "touch",
                               "reb": reb, "gap": below_len})

    ev.sort(key=lambda e: e["i"])
    return ev


def signal_at_last_bar(bars_1h: Sequence[Any],
                       p: Optional[BearShortParams] = None
                       ) -> Optional[Dict[str, Any]]:
    """最后一根已收盘 1h 是不是一个信号（生产入口）。

    ★ 严格因果：`bars_1h` 只许含**已收盘**的 1h（最后一行 = 刚收盘的那小时）。
    同一根 1h 上若 phase 与 touch 同时成立，取排序在前（phase）的那条。
    """
    p = p or _FROZEN
    bars = list(bars_1h)
    n = len(bars)
    if n == 0:
        return None
    last = n - 1
    for e in detect_events(bars, p):
        if e["i"] == last:
            return e
    return None


# ---------------------------------------------------------------- 4h 枢轴带（大结构）

def bars_4h_from_1h(bars_1h: Sequence[Any],
                    tf_ms: int = H4_MS) -> List[List[float]]:
    """把已收盘的 1h 聚合成 4h（UTC 对齐），只保留**完整 4 根**的桶。

    Returns: [[ts, o, h, l, c], ...]（与 _band_detect 的 bars 形状一致）。
    """
    tf_ms = int(tf_ms)
    out: List[List[float]] = []
    cur: Optional[List[Any]] = None
    for b in bars_1h:
        t = _ts(b)
        o, h, l, c = _oh(b)
        k = t - (t % tf_ms)
        if cur is None or cur[0] != k:
            if cur is not None and cur[5] == tf_ms // H1_MS:
                out.append([cur[0], cur[1], cur[2], cur[3], cur[4]])
            cur = [k, o, h, l, c, 1]
        else:
            cur[2] = max(cur[2], h)
            cur[3] = min(cur[3], l)
            cur[4] = c
            cur[5] += 1
    if cur is not None and cur[5] == tf_ms // H1_MS:
        out.append([cur[0], cur[1], cur[2], cur[3], cur[4]])
    return out


def zigzag4h(bars: Sequence[Sequence[float]], th: float) -> List[Tuple[str, float, int, int]]:
    """4h ZigZag。返回 [('H'|'L', price, ext_i, conf_i), ...]（conf_i = 确认根）。"""
    piv: List[Tuple[str, float, int, int]] = []
    dirn, ext, ei = 1, bars[0][2], 0
    for i in range(1, len(bars)):
        h, l = bars[i][2], bars[i][3]
        if dirn == 1:
            if h > ext:
                ext, ei = h, i
            elif l <= ext * (1.0 - th):
                piv.append(("H", ext, ei, i))
                dirn, ext, ei = -1, l, i
        else:
            if l < ext:
                ext, ei = l, i
            elif h >= ext * (1.0 + th):
                piv.append(("L", ext, ei, i))
                dirn, ext, ei = 1, h, i
    return piv


def weekly_pivots(bars: Sequence[Sequence[float]], th_w: float
                  ) -> List[Tuple[str, float, int, int]]:
    """周线枢轴（每周取最高/最低，ZigZag th_w），再算确认根。"""
    wk: List[List[Any]] = []
    for i, b in enumerate(bars):
        day = datetime.datetime.utcfromtimestamp(b[0] / 1000.0)
        key = (day - datetime.timedelta(days=day.weekday())).strftime("%Y-%m-%d")
        if not wk or wk[-1][0] != key:
            wk.append([key, b[2], i, b[3], i])
        else:
            w = wk[-1]
            if b[2] > w[1]:
                w[1], w[2] = b[2], i
            if b[3] < w[3]:
                w[3], w[4] = b[3], i
    wpiv: List[Tuple[str, float, int]] = []
    dirn = 1
    hi, hi_i, lo, lo_i = wk[0][1], wk[0][2], wk[0][3], wk[0][4]
    for k in range(1, len(wk)):
        w = wk[k]
        if dirn == 1:
            if w[1] > hi:
                hi, hi_i = w[1], w[2]
            elif w[3] <= hi * (1.0 - th_w):
                wpiv.append(("H", hi, hi_i))
                dirn, lo, lo_i = -1, w[3], w[4]
        else:
            if w[3] < lo:
                lo, lo_i = w[3], w[4]
            elif w[1] >= lo * (1.0 + th_w):
                wpiv.append(("L", lo, lo_i))
                dirn, hi, hi_i = 1, w[1], w[2]
    out: List[Tuple[str, float, int, int]] = []
    n = len(bars)
    for kind, price, ei in wpiv:
        conf = None
        for j in range(ei + 1, n):
            if kind == "H" and bars[j][3] <= price * (1.0 - th_w):
                conf = j
                break
            if kind == "L" and bars[j][2] >= price * (1.0 + th_w):
                conf = j
                break
        if conf is not None:
            out.append((kind, price, ei, conf))
    return out


def run_machine(bars: Sequence[Sequence[float]],
                p: Optional[BearShortParams] = None
                ) -> Tuple[List[str], Dict[str, Any]]:
    """4h 大结构状态机（移植自 automate-k-trader _band_detect.run_machine）。

    默认参数：th=0.15 / T=84 / struct='weekly10' / th_w=0.10 / dn_up='zz' /
    crash_retr=0.30 / crash_hold=42。
    """
    p = p or _FROZEN
    th = float(p.gate_zigzag_th)
    T = int(p.gate_phase_T)
    th_w = float(p.gate_th_w)
    crash_retr, crash_hold = 0.30, 42
    struct = p.gate_struct
    n = len(bars)
    micro = zigzag4h(bars, th)
    if struct == "weekly10":
        spiv = weekly_pivots(bars, 0.10)
    elif struct == "weekly15":
        spiv = weekly_pivots(bars, 0.15)
    elif struct == "weekly20":
        spiv = weekly_pivots(bars, 0.20)
    elif struct == "micro4h":
        spiv = zigzag4h(bars, th)
    elif struct in ("prevleg", "none"):
        spiv = []
    else:
        raise ValueError("unknown struct %s" % struct)

    lo_conf = sorted([q for q in spiv if q[0] == "L"], key=lambda q: q[3])
    hi_conf = sorted([q for q in spiv if q[0] == "H"], key=lambda q: q[3])
    li = hi_used = 0
    WH_live = None
    WL_last = None

    mi = 0
    phase, p_start = "UP", 0
    peak, peak_i = bars[0][2], 0
    trough, trough_i = bars[0][3], 0
    prev_peak = prev_trough = None
    WH_ref = WL_ref = None
    broke_i = None
    legs: List[Dict[str, Any]] = []
    events: List[Tuple[int, str, str]] = []
    state_at = [""] * n

    def refs_now():
        if struct == "prevleg":
            return prev_peak, prev_trough
        if struct == "none":
            return None, None
        return WH_live, WL_last

    def cls_down(hi0, trough_v, wl_ref, broke, i):
        r = (trough_v / float(hi0) - 1.0) * 100.0 if (hi0 is not None and hi0 > 0) else None
        if r is not None and r <= -crash_retr * 100.0:
            return "CRASH", "幅度 %.1f%% (>=30%%)" % r
        if wl_ref is not None and broke is not None:
            held = i - broke
            if held >= crash_hold:
                return "CRASH", "幅度 %s 但破位后 %d 根未创新高" % (r, held)
            return "PULLBACK", "幅度 %s < 30%%，破位后 %d 根即反转" % (r, held)
        return "PULLBACK", "幅度 %s < 30%%，未破位" % (r,)

    for i in range(n):
        b = bars[i]
        h, l = b[2], b[3]
        while li < len(lo_conf) and lo_conf[li][3] <= i:
            WL_last = lo_conf[li][1]
            li += 1
        while hi_used < len(hi_conf) and hi_conf[hi_used][3] <= i:
            if WH_live is None or hi_conf[hi_used][1] > WH_live:
                WH_live = hi_conf[hi_used][1]
            hi_used += 1

        if phase == "UP":
            if h > peak:
                peak, peak_i = h, i
            if l < trough:
                trough, trough_i = l, i
        else:
            if l < trough:
                trough, trough_i = l, i
            if h > peak:
                peak, peak_i = h, i

        flipped = False
        while mi < len(micro) and micro[mi][3] == i:
            kind = micro[mi][0]
            mi += 1
            if kind == "H" and phase == "UP":
                legs.append({"phase": "UP", "a": p_start, "ext_i": peak_i, "conf_i": i,
                             "peak": peak, "trough": trough, "why": "zzH",
                             "WH_ref": WH_ref, "WL_ref": WL_ref, "hi0": prev_peak,
                             "broke_i": broke_i})
                events.append((i, "UP->DOWN", "zzH"))
                prev_peak = peak
                phase, p_start = "DOWN", i
                broke_i = None
                trough, trough_i, peak, peak_i = l, i, h, i
                WH_ref, WL_ref = refs_now()
                flipped = True
            elif kind == "L" and phase == "DOWN":
                legs.append({"phase": "DOWN", "a": p_start, "ext_i": trough_i, "conf_i": i,
                             "peak": peak, "trough": trough, "why": "zzL",
                             "WH_ref": WH_ref, "WL_ref": WL_ref, "hi0": prev_peak,
                             "broke_i": broke_i})
                events.append((i, "DOWN->UP", "zzL"))
                prev_trough = trough
                phase, p_start = "UP", i
                peak, peak_i, trough, trough_i = h, i, l, i
                WH_ref, WL_ref = refs_now()
                flipped = True
        if flipped:
            pass
        elif phase == "UP" and (i - peak_i) >= T:
            legs.append({"phase": "UP", "a": p_start, "ext_i": peak_i, "conf_i": i,
                         "peak": peak, "trough": trough, "why": "T",
                         "WH_ref": WH_ref, "WL_ref": WL_ref, "hi0": prev_peak,
                         "broke_i": broke_i})
            events.append((i, "UP->DOWN", "T"))
            prev_peak = peak
            phase, p_start = "DOWN", i
            broke_i = None
            trough, trough_i, peak, peak_i = l, i, h, i
            WH_ref, WL_ref = refs_now()
        elif phase == "DOWN":
            broke_hi = prev_peak is not None and h > prev_peak
            if broke_hi:
                legs.append({"phase": "DOWN", "a": p_start, "ext_i": trough_i, "conf_i": i,
                             "peak": peak, "trough": trough, "why": "HH",
                             "WH_ref": WH_ref, "WL_ref": WL_ref, "hi0": prev_peak,
                             "broke_i": broke_i})
                events.append((i, "DOWN->UP", "HH"))
                phase, p_start = "UP", i
                peak, peak_i, trough, trough_i = h, i, l, i
                WH_ref, WL_ref = refs_now()

        if phase == "DOWN" and broke_i is None and WL_ref is not None and l < WL_ref:
            broke_i = i

        if phase == "UP":
            st = "BULL" if (WH_ref is None or peak > WH_ref) else "REBOUND"
        else:
            st = cls_down(prev_peak, trough, WL_ref, broke_i, i)[0]
        state_at[i] = st

    legs.append({"phase": phase, "a": p_start,
                 "ext_i": peak_i if phase == "UP" else trough_i,
                 "conf_i": n - 1, "peak": peak, "trough": trough, "why": "live",
                 "WH_ref": WH_ref, "WL_ref": WL_ref, "hi0": prev_peak,
                 "broke_i": broke_i})
    info = {"micro": micro, "struct_pivots": spiv, "WH_live": WH_live,
            "legs": legs, "events": events, "WH_ref": WH_ref, "WL_ref": WL_ref}
    return state_at, info


_DIRECTION = {"BULL": 1, "REBOUND": 1, "PULLBACK": -1, "CRASH": -1}


def pivot_bands(bars: Sequence[Sequence[float]], info: Dict[str, Any],
                state_at: Sequence[str]) -> List[Dict[str, Any]]:
    """枢轴口径分段（移植自 _band_detect.pivot_bands）。"""
    legs = info["legs"]
    bands: List[Dict[str, Any]] = []
    prev_i, prev_px = 0, bars[0][4]
    for lg in legs:
        if lg["why"] == "live":
            continue
        ei = lg["ext_i"]
        if ei <= prev_i:
            continue
        px = lg["peak"] if lg["phase"] == "UP" else lg["trough"]
        if lg["phase"] == "UP":
            label = "BULL" if (lg["WH_ref"] is None or lg["peak"] > lg["WH_ref"]) else "REBOUND"
        else:
            hi0 = lg.get("hi0")
            label = "CRASH" if (hi0 is not None and (lg["trough"] / float(hi0) - 1.0) * 100 <= -30.0) else "PULLBACK"
        bands.append({"label": label, "a": prev_i, "b": ei, "px0": prev_px, "px1": px,
                      "conf_i": lg["conf_i"],
                      "dir": 1 if lg["phase"] == "UP" else -1,
                      "WH_ref": lg["WH_ref"], "WL_ref": lg["WL_ref"],
                      "why": lg["why"], "hi0": lg.get("hi0"),
                      "broke_i": lg.get("broke_i")})
        prev_i, prev_px = ei, px
    last = legs[-1]
    bands.append({"label": state_at[-1], "a": prev_i, "b": len(bars) - 1,
                  "px0": prev_px, "px1": bars[-1][4], "conf_i": len(bars) - 1,
                  "dir": _DIRECTION[state_at[-1]], "live": True, "why": last["why"],
                  "hi0": last.get("hi0"), "broke_i": last.get("broke_i"),
                  "ext_i": last["ext_i"], "WH_ref": last["WH_ref"],
                  "WL_ref": last["WL_ref"]})
    return bands


def big_drawdown(bars_4h: Sequence[Sequence[float]], bands: Sequence[Dict[str, Any]],
                 t: int, tf_ms: int = H4_MS) -> Optional[float]:
    """t 时刻的大结构回撤（<=0）：min(low since 最后一个已确认 dir=+1 枢轴高) / 高 - 1。

    ★ 严格在线：只收 conf 根 4h 收盘（bars[conf_i][0] + tf_ms <= t）的带。
    Returns: None = 还没有已确认的 4h 枢轴高（门控未成立 → 不放行）。
    """
    tf_ms = int(tf_ms)
    hi = hi_i = None
    for b in bands:
        # ★ 只认**已确认**的带：`pivot_bands` 的最后一条是 live 带（当前未确认相位，
        #   conf_i 硬写成最后一根）—— 在数据末端它会满足「conf_i 已收盘」，
        #   于是「已确认枢轴高」被换成最新收盘价、dd 恒 ≈ 0、门控永远关闭。
        #   研究的回放里 t 落在数据内部，live 带自然被排除，这个坑没暴露；
        #   生产 t 永远等于数据末端，必须显式跳过。
        if b.get("live"):
            continue
        if b.get("dir") == 1 and bars_4h[b["conf_i"]][0] + tf_ms <= t:
            hi, hi_i = b["px1"], b["b"]
    if hi is None:
        return None
    last = len(bars_4h) - 1
    for i, x in enumerate(bars_4h):
        if x[0] + tf_ms > t:
            last = i - 1
            break
    if last < hi_i:
        return None
    return min(bars_4h[i][3] for i in range(hi_i, last + 1)) / float(hi) - 1.0


def gate_open(bars_4h: Sequence[Sequence[float]], t: int,
              p: Optional[BearShortParams] = None) -> Tuple[bool, Optional[float]]:
    """大结构门控：dd(t) <= -gate_dd_max_pct% → 放行。返回 (放行?, dd)。"""
    p = p or _FROZEN
    if len(bars_4h) < 2:
        return False, None
    state_at, info = run_machine(bars_4h, p)
    bands = pivot_bands(bars_4h, info, state_at)
    dd = big_drawdown(bars_4h, bands, t, p.gate_tf_ms)
    ok = dd is not None and dd <= -float(p.gate_dd_max_pct) / 100.0
    return ok, dd


# ---------------------------------------------------------------- 放量阈值

def vol_thresholds(vols: Sequence[float], window: int, rank: int) -> List[float]:
    """thr[bi] = 前 window 根中第 rank 大的成交量；不足 window 根 → inf（不可触发）。"""
    import bisect
    out = [float("inf")] * len(vols)
    win: List[float] = []
    for bi in range(len(vols)):
        if bi >= window:
            old = vols[bi - window]
            pos = bisect.bisect_left(win, old)
            if pos < len(win) and win[pos] == old:
                win.pop(pos)
        if len(win) >= rank:
            out[bi] = win[-rank]
        bisect.insort(win, vols[bi])
    return out


def resample_close_vol(bars_15m: Sequence[Any], mult: int
                       ) -> List[Tuple[int, float, float, int]]:
    """把 15m 聚成 mult*15m 桶：返回 (bucket_ts, close, vol_sum, last_15m_ts)。

    与研究报告 resample 同口径：要求桶对齐且 15m 根连续（缺根桶丢弃）。
    """
    out: List[Tuple[int, float, float, int]] = []
    step = 900_000 * mult
    src = [(int(_ts(b)), _oh(b)[3], _vol(b)) for b in bars_15m]
    for k in range(0, len(src) - mult + 1, mult):
        g = src[k:k + mult]
        if g[-1][0] - g[0][0] != 900_000 * (mult - 1):
            continue
        if g[0][0] % step != 0:
            continue
        out.append((g[0][0], g[-1][1], sum(x[2] for x in g), g[-1][0]))
    return out


def _vol(b: Any) -> float:
    """取一根 K 的成交量（Bar 对象或序列；没有量 → 0）。"""
    if hasattr(b, "v"):
        return float(b.v or 0.0)
    if len(b) > 5:
        return float(b[5] or 0.0)
    return 0.0


# ---------------------------------------------------------------- 汇总入口

def evaluate(bars_1h: Sequence[Any], bars_4h: Optional[Sequence[Any]] = None,
             t: Optional[int] = None, p: Optional[BearShortParams] = None
             ) -> Dict[str, Any]:
    """在决策时刻（最后一根已收盘 1h 的收盘价）评估一次。

    Args:
        bars_1h: 升序、**已收盘**的 1h K 线（最后一行 = 刚收盘的那小时）。
        bars_4h: 升序、已收盘的 4h（通常由 bars_1h 聚合得到；不传则内部聚合）。
        t: 决策时刻（毫秒）；默认 = 最后一根 1h 的收盘时刻。
    Returns:
        {"signal": 事件 or None, "dd": 回撤 or None, "gate_ok": bool,
         "entry_price": float or None, "stop_price": float or None,
         "decision_ts": int}
    """
    p = p or _FROZEN
    bars_1h = list(bars_1h)
    if not bars_1h:
        return {"signal": None, "dd": None, "gate_ok": False, "entry_price": None,
                "stop_price": None, "decision_ts": 0}
    if t is None:
        t = int(_ts(bars_1h[-1])) + H1_MS
    if bars_4h is None:
        bars_4h = bars_4h_from_1h(bars_1h, p.gate_tf_ms)
    sig = signal_at_last_bar(bars_1h, p)
    ok, dd = gate_open(bars_4h, t, p)
    if sig is not None:
        o, h, l, c = _oh(bars_1h[-1])
        entry = c
    else:
        entry = None
    return {"signal": sig, "dd": dd, "gate_ok": bool(ok),
            "direction": DIRECTION,
            "entry_price": entry,
            "stop_price": (None if sig is None else float(sig["stop"])),
            "decision_ts": int(t)}
