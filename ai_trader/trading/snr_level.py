# -*- coding: utf-8 -*-
"""SnR 吞没位：语义层（P1 · 纯函数，不读库不下单）。

对应 `docs/SPEC-SnR-吞没位.md` 的 R1–R7。这个模块只做一件事：
把「吞没立位 → 空档 → 回碰 → 假突破确认 → 止损」翻译成**可单独测试**的函数。

为什么必须单独一个模块
----------------------
1. 规格 §6 的第一道验收是「detector 与人工标注逐条比对，一致率 ≥95%」。
   混进 `engulf.py` / `pending_plan.py` 就没法喂一组手工构造的 K 线进去。
2. 它**不吃窗口闸、不吃区间库**：立位只由吞没 K 自己决定（原文
   「掉头的那根K线有没有把前一根整个吞掉」），不是"背景里的形态"。

三条设计约束（都是踩过的坑，别为了简洁删掉）
--------------------------------------------
1. **位价是常量**。`Level.price` 在立位那一刻定死，之后不随行情重算。
   这跟 `kbar` 的观察线不同（那边的线价会随区间演化被覆盖，于是出现
   "用后来的线价解释已走完的走势"，实测多报 1736 次假触碰）。
2. **不许偷未来**。`confirm_fakeout` 只接受 `start_ts` 之后的 5m；15m 触碰那根
   要到 `ts + IV15` 才收盘，之前任何 5m 都不许拿来确认。
3. **同一事实只有一个来源**。位只从 `find_level` 出，止损只从
   `stop_price` 出。别在调用方再算一遍。
"""
from __future__ import annotations

import bisect
from typing import Any, Dict, List, Optional, Sequence

#: 15m / 5m 的毫秒数。策略固定跑在这两根周期上（用户 2026-11-26 裁定）。
IV15 = 900_000
IV5 = 300_000

#: 交易方向（不是趋势方向）。位在上方做空 = SHORT，位在下方做多 = LONG。
SHORT = "short"
LONG = "long"

#: 立位形态：单根吞没 / 两根才吞掉（原文 Q3 的那种）。
FORM_SINGLE = "single"
FORM_DOUBLE = "double"

#: 收法：情形一（假突破逆着冲）/ 情形三（位翻多后回踩顺着做）。
SETUP_FAKEOUT = "fakeout"
SETUP_RECLAIM = "reclaim"


# ---------------------------------------------------------------- K 线适配
class _Bar:
    """内部统一形状。吃 5 元组 / 6 元组 / 任何有 ts,o,h,l,c 的对象。

    ★ 与 `pending_plan._norm` **同口径**，但没有 import 它：那个是私有函数，
      跨模块引用私有名会把两个模块的演进焊死。这里只做形状适配，
      不携带任何判据 —— 判据全部在下面的具名函数里。
    """

    __slots__ = ("ts", "o", "h", "l", "c")

    def __init__(self, b: Any):
        self.ts = int(b[0]) if not hasattr(b, "ts") else int(b.ts)
        self.o = float(b[1]) if not hasattr(b, "o") else float(b.o)
        self.h = float(b[2]) if not hasattr(b, "h") else float(b.h)
        self.l = float(b[3]) if not hasattr(b, "l") else float(b.l)
        self.c = float(b[4]) if not hasattr(b, "c") else float(b.c)

    def __repr__(self) -> str:  # pragma: no cover
        return "Bar(%d,%.4f,%.4f,%.4f,%.4f)" % (self.ts, self.o, self.h, self.l, self.c)


def _norm(b: Any) -> _Bar:
    return b if isinstance(b, _Bar) else _Bar(b)


def _norm_all(bars: Sequence[Any]) -> List[_Bar]:
    """归一化。**已经归一过的列表必须原样返回**（连拷贝都不要）。

    ★ 这条快路径不是微优化：`scan` 对每个位都要重扫一遍序列，
      每次重归一 = O(n)；19425 根 × 上千个位就是 O(n²)，
      在生产库上跑直接跑不完（实测 ssh 被拖到断开）。
    """
    if isinstance(bars, list) and bars and isinstance(bars[0], _Bar):
        return bars
    return [_norm(b) for b in bars]


def _body_bottom(b: _Bar) -> float:
    """实体下沿。阳线是开盘、阴线是收盘 —— 用 min 一次说清。"""
    return min(b.o, b.c)


def _body_top(b: _Bar) -> float:
    return max(b.o, b.c)


def _is_bear(b: _Bar) -> bool:
    return b.c < b.o


def _is_bull(b: _Bar) -> bool:
    return b.c > b.o


# ---------------------------------------------------------------- R2 立位
class Level:
    """一个吞没位。`price` 是**常量**，`side` 是这个位最初属于谁。"""

    __slots__ = ("price", "side", "index", "ts", "form")

    def __init__(self, price: float, side: str, index: int, ts: int,
                 form: str = FORM_SINGLE):
        self.price = float(price)
        self.side = str(side)
        self.index = int(index)
        self.ts = int(ts)
        self.form = str(form)

    def __repr__(self) -> str:  # pragma: no cover
        return "Level(%s %.2f @%d %s)" % (self.side, self.price, self.ts, self.form)


def find_level(bars: Sequence[Any], i: int, side: str,
               pivot_n: int = 0) -> Optional[Level]:
    """规格 R2：**位 = 「第一根收盘价收破前一根实体沿」那根 K 线的开盘价**。

    这一条同时覆盖了原文的两个例子（单根吞没 Q2、两根才吞掉 Q3），
    所以不需要为"第一根吞不掉"写特例分支。

    前置的"反转"判据来自 R1：立位根必须处在**方向反转**之后。
    没有它，下跌趋势里每根阴线都"收破前一根实体下沿"，会每根立一个位。

    Args:
        bars: 15m K 线序列。
        i: 待判定那一根的下标（它的收盘是已实现的）。
        side: `SHORT`（阴吞阳，位在上方）或 `LONG`（阳吞阴，位在下方）。
        pivot_n: **R2b 尖顶/尖底强度**。>0 时要求"前一根收盘"是近 pivot_n 根
            收盘的最高（做空）/ 最低（做多）。原文：「尖顶和尖底图上有很多，
            不是每个都能做，只做其中**最强的**」。
            ★ 0 = 关闭（等价于"任何回调都算位"）。实测关闭时 202 天出 7484 个位
              （约 37 个/天），必须靠这个参数收紧数量级，见规格 §5。

    Returns:
        `Level` 或 `None`。
    """
    bs = _norm_all(bars)
    if not 1 <= i < len(bs):
        return None
    if pivot_n and pivot_n > 0:
        # 尖顶（做空）/ 尖底（做多）：前一根的**收盘**必须是近 pivot_n 根里的极值。
        # 用收盘而不是最高/最低，与原文「折线图只把每根K线的收盘价连起来」一致。
        lo = max(0, i - 1 - int(pivot_n) + 1)
        window = [b.c for b in bs[lo:i]]
        if side == SHORT and bs[i - 1].c < max(window):
            return None
        if side == LONG and bs[i - 1].c > min(window):
            return None

    cur, prev = bs[i], bs[i - 1]
    if side == SHORT:
        if not _is_bear(cur):
            return None
        if not cur.c < _body_bottom(prev):
            return None
        if _is_bull(prev):
            return Level(cur.o, SHORT, i, cur.ts, FORM_SINGLE)
        if i < 2:
            return None
        prev2 = bs[i - 2]
        # 两根才吞掉：阳 → 阴① → 阴②；阴① 收盘没有收破前阳的实体下沿。
        if _is_bull(prev2) and prev.c >= prev2.o:
            return Level(cur.o, SHORT, i, cur.ts, FORM_DOUBLE)
        return None
    if side == LONG:
        if not _is_bull(cur):
            return None
        if not cur.c > _body_top(prev):
            return None
        if _is_bear(prev):
            return Level(cur.o, LONG, i, cur.ts, FORM_SINGLE)
        if i < 2:
            return None
        prev2 = bs[i - 2]
        if _is_bear(prev2) and prev.c <= prev2.o:
            return Level(cur.o, LONG, i, cur.ts, FORM_DOUBLE)
        return None
    raise ValueError("side 必须是 %r 或 %r，收到 %r" % (SHORT, LONG, side))


def find_levels(bars: Sequence[Any], side: Optional[str] = None,
                pivot_n: int = 0) -> List[Level]:
    """扫全序列的位。只做统计/回测用，判定仍走 `find_level`。"""
    sides = (side,) if side else (SHORT, LONG)
    out: List[Level] = []
    for i in range(len(bars)):
        for s in sides:
            lv = find_level(bars, i, s, pivot_n=pivot_n)
            if lv is not None:
                out.append(lv)
    return out


# ---------------------------------------------------------------- R4/R5 空档与回碰
class Touch:
    __slots__ = ("index", "ts", "gap_ok", "gap_bars")

    def __init__(self, index: int, ts: int, gap_ok: bool, gap_bars: int):
        self.index = int(index)
        self.ts = int(ts)
        self.gap_ok = bool(gap_ok)
        self.gap_bars = int(gap_bars)

    def __repr__(self) -> str:  # pragma: no cover
        return "Touch(%d gap_ok=%s gap_bars=%d)" % (self.index, self.gap_ok, self.gap_bars)


def first_touch(bars: Sequence[Any], level: Level, *,
                gap: float = 0.0, tolerance: float = 0.0,
                max_wait_bars: int = 480) -> Optional[Touch]:
    """规格 R4 + R5：第一次回碰，以及它之前有没有"空档"。

    空档的可测定义（原文 Q4/Q5 唯一可量化的线索）：
    从立位后的下一根起、第一次回碰之前，**至少有一根**的极值距位留出 `gap`。
    `gap=0` 时退化成 Q5 的反例判据 ——「刚离开下一根就碰回来 = 没空档」，
    因为那样一根"够不着"的都没有。

    Args:
        gap: 空隙（价格单位）。调用方按 `gap_pct * price` 或 `gap_atr * AMP` 算。
        tolerance: 触碰容差（价格单位）。默认 0，与 `kbar.reaction.TOUCH_TOL_PCT`
            的口径一致（区间覆盖即算碰到）。
        max_wait_bars: 位的有效期（15m 根数）。超过就走开、位作废。
            ★ 规格原文没有这条，但它是**回测的物理必需**：不设上限时每个位
              都要扫到序列末尾，202 天样本上是 O(n²)，跑不完。
              默认 480 根 = 5 天，作为一个**待扫参数**记录在规格 §5。
    """
    bs = _norm_all(bars)
    qualified = 0
    last = min(len(bs), level.index + 1 + int(max_wait_bars))
    for j in range(level.index + 1, last):
        b = bs[j]
        if level.side == SHORT:
            if b.h >= level.price - tolerance:
                return Touch(j, b.ts, qualified > 0, qualified)
            if b.h < level.price - gap:
                qualified += 1
        else:
            if b.l <= level.price + tolerance:
                return Touch(j, b.ts, qualified > 0, qualified)
            if b.l > level.price + gap:
                qualified += 1
    return None


# ---------------------------------------------------------------- R3 方向状态
def flip_index(bars: Sequence[Any], level: Level, after: int,
               hold_n: int, max_wait_bars: int = 480) -> Optional[int]:
    """规格 R3：位被**收盘站上/跌破并守住 hold_n 根**之后，状态翻转。

    返回"状态已经翻转"的那一根的下标（即守住第 `hold_n` 根的位置）；
    没翻返回 None。起点 `after` 是第一次回碰那根 —— 原文的顺序是
    「先回碰，再站上」。
    """
    bs = _norm_all(bars)
    if hold_n <= 0:
        raise ValueError("hold_n 必须 >= 1")
    n = min(len(bs), max(int(after) + 1, level.index + 1) + int(max_wait_bars))
    start = max(int(after) + 1, level.index + 1)
    for i in range(start, n):
        if i + hold_n - 1 >= len(bs):
            return None
        ok = True
        for k in range(i, i + hold_n):
            if level.side == SHORT:
                if not bs[k].c > level.price:
                    ok = False
                    break
            else:
                if not bs[k].c < level.price:
                    ok = False
                    break
        if ok:
            return i + hold_n - 1
    return None


def retest_index(bars: Sequence[Any], level: Level, after: int, *,
                 tolerance: float = 0.0,
                 max_wait_bars: int = 480) -> Optional[int]:
    """位翻转之后的回踩（做多侧：`low <= P`；做空侧镜像）。"""
    bs = _norm_all(bars)
    stop = min(len(bs), max(int(after) + 1, level.index + 1) + int(max_wait_bars))
    for j in range(max(int(after) + 1, level.index + 1), stop):
        b = bs[j]
        if level.side == SHORT and b.l <= level.price + tolerance:
            return j
        if level.side == LONG and b.h >= level.price - tolerance:
            return j
    return None


# ---------------------------------------------------------------- R6 5m 确认
class Confirm:
    __slots__ = ("index", "ts", "entry", "extreme")

    def __init__(self, index: int, ts: int, entry: float, extreme: float):
        self.index = int(index)
        self.ts = int(ts)
        self.entry = float(entry)
        self.extreme = float(extreme)

    def __repr__(self) -> str:  # pragma: no cover
        return "Confirm(entry=%.2f extreme=%.2f @%d)" % (self.entry, self.extreme, self.ts)


def confirm_fakeout(bars5: Sequence[Any], level_price: float, side: str, *,
                    start_ts: int, window: int = 12,
                    tolerance: float = 0.0,
                    start_idx: Optional[int] = None) -> Optional[Confirm]:
    """规格 R6：5m 假突破确认。

    * `side=SHORT`（情形一）：5m `high > P` 且 `close < P` → 收回那根做空
    * `side=LONG`（情形三）：5m `low < P` 且 `close > P` → 收回那根做多

    原文 Q7：「价格碰到这个位置，经常还会再冲过去一段……看到价格真的掉头了
    再进场」。所以"冲过去"看极值、"掉头"看收盘 —— 两个条件必须在**同一根**上。

    ★ 只接受 `ts >= start_ts` 的 5m。调用方应传「15m 触碰那根的收盘时刻」
      (= ts + IV15)，否则就是拿未收盘的 15m 结论去解释更早的 5m（偷未来）。
    """
    if side not in (SHORT, LONG):
        raise ValueError("side 非法：%r" % (side,))
    bs = _norm_all(bars5)
    cnt = 0
    j = 0 if start_idx is None else int(start_idx)
    while j < len(bs):
        b = bs[j]
        if b.ts < int(start_ts):
            j += 1
            continue
        cnt += 1
        if cnt > int(window):
            return None
        if side == SHORT:
            if b.h > level_price - tolerance and b.c < level_price:
                return Confirm(j, b.ts, b.c, b.h)
        else:
            if b.l < level_price + tolerance and b.c > level_price:
                return Confirm(j, b.ts, b.c, b.l)
        j += 1
    return None


# ---------------------------------------------------------------- R7 止损
def stop_price(entry: float, extreme: float, side: str, *,
               k: float = 1.0, tick: float = 0.0) -> float:
    """规格 R7：位置永远在结构外 1 tick，宽度用倍数 `k` 放大。

    为什么不直接"放最小"（原文 Q10）：市价进出场往返 0.10%，
    而 15m 吞没结构的均值只有 0.325% → 费/1R 0.31R，每笔开仓先欠三分之一 R。
    详见 `docs/SPEC-SnR-吞没位.md` §4。
    """
    if k <= 0:
        raise ValueError("k 必须 > 0")
    if side == SHORT:
        structural = float(extreme) + float(tick)
        return entry + k * (structural - entry)
    if side == LONG:
        structural = float(extreme) - float(tick)
        return entry - k * (entry - structural)
    raise ValueError("side 非法：%r" % (side,))


# ---------------------------------------------------------------- 扫描（纯函数）
def amp_at(bars: Sequence[Any], i: int, n: int) -> Optional[float]:
    """近 `n` 根的振幅均值（high-low）。用于 `gap_mode='atr'`。"""
    bs = _norm_all(bars)
    lo = max(0, int(i) - int(n) + 1)
    if i < 0 or i >= len(bs) or lo > i:
        return None
    xs = [bs[k].h - bs[k].l for k in range(lo, i + 1)]
    return sum(xs) / float(len(xs)) if xs else None


class ScanParams:
    """扫描参数。默认值 = 规格 §5 的 S1 基线（k=3）。

    ★ 这些参数是**要被扫的**，不是定论；默认值只保证"能跑通"。
    """

    __slots__ = ("gap_mode", "gap_value", "hold_n", "k", "tick",
                 "window5", "fee_rt", "amp_n", "tolerance", "max_wait_bars",
                 "pivot_n")

    def __init__(self, gap_mode: str = "pct", gap_value: float = 0.0,
                 hold_n: int = 2, k: float = 3.0, tick: float = 0.0,
                 window5: int = 12, fee_rt: float = 0.0010,
                 amp_n: int = 20, tolerance: float = 0.0,
                 max_wait_bars: int = 480, pivot_n: int = 0):
        if gap_mode not in ("pct", "atr"):
            raise ValueError("gap_mode 只能是 'pct' 或 'atr'")
        self.gap_mode = gap_mode
        self.gap_value = float(gap_value)
        self.hold_n = int(hold_n)
        self.k = float(k)
        self.tick = float(tick)
        self.window5 = int(window5)
        self.fee_rt = float(fee_rt)
        self.amp_n = int(amp_n)
        self.tolerance = float(tolerance)
        #: 位的有效期（15m 根数）。规格 §5 里作为待扫参数，见 first_touch 的说明。
        self.max_wait_bars = int(max_wait_bars)
        #: R2b 尖顶/尖底强度：前一根收盘必须是近 pivot_n 根的极值。0 = 关闭。
        self.pivot_n = int(pivot_n)


def _gap_for(params: ScanParams, bars: Sequence[Any], level: Level) -> float:
    if params.gap_mode == "pct":
        return params.gap_value * level.price
    a = amp_at(bars, level.index, params.amp_n)
    return params.gap_value * (a if a else 0.0)


def scan(bars15: Sequence[Any], bars5: Sequence[Any],
         params: Optional[ScanParams] = None) -> List[Dict[str, Any]]:
    """把整段序列扫成信号列表（两种收法）。**不做盈亏评估** —— 那是 bt_snr 的事。

    每个信号带：位信息 / 触碰 / 收法 / 方向 / 入场价与时刻 / 极值 / 止损 /
    风险距离 / 单笔往返费 / 费占 1R 的比例。回测只需按规定口径出场。

    互斥（规格 R6）：同一个位若情形一先触发，其后的情形三**不发出交易**，
    但会额外记一条 `conflict_dropped=True` 的样本供统计 —— 如果这个数很大，
    说明两个收法在这个价位上语义冲突，要回规格改，不是在代码里加 if。
    """
    p = params or ScanParams()
    bs15 = _norm_all(bars15)
    bs5 = _norm_all(bars5)              # ★ 只归一一次：见 _norm_all 的快路径说明
    ts5 = [b.ts for b in bs5]
    out: List[Dict[str, Any]] = []

    for level in find_levels(bs15, pivot_n=p.pivot_n):
        gap = _gap_for(p, bs15, level)
        touch = first_touch(bs15, level, gap=gap, tolerance=p.tolerance,
                            max_wait_bars=p.max_wait_bars)
        if touch is None or not touch.gap_ok:
            continue
        acted = False

        # 情形一：逆着冲，做 level.side 那一侧
        t1 = touch.ts + IV15
        c1 = confirm_fakeout(bs5, level.price, level.side,
                             start_ts=t1, window=p.window5,
                             tolerance=p.tolerance,
                             start_idx=bisect.bisect_left(ts5, t1))
        if c1 is not None:
            acted = True
            out.append(_signal(level, touch, p, SETUP_FAKEOUT, level.side, c1))

        # 情形三：位被翻过去，再回踩，顺着翻后的方向做
        fi = flip_index(bs15, level, touch.index, p.hold_n,
                        max_wait_bars=p.max_wait_bars)
        if fi is not None:
            ri = retest_index(bs15, level, fi, tolerance=p.tolerance,
                              max_wait_bars=p.max_wait_bars)
            if ri is not None:
                flipped = LONG if level.side == SHORT else SHORT
                t3 = bs15[ri].ts + IV15
                c3 = confirm_fakeout(bs5, level.price, flipped,
                                     start_ts=t3, window=p.window5,
                                     tolerance=p.tolerance,
                                     start_idx=bisect.bisect_left(ts5, t3))
                if c3 is not None:
                    sig = _signal(level, touch, p, SETUP_RECLAIM, flipped, c3)
                    sig["conflict_dropped"] = bool(acted)
                    out.append(sig)
    return out


def _signal(level: Level, touch: Touch, p: ScanParams, setup: str, side: str,
            c: Confirm) -> Dict[str, Any]:
    sp = stop_price(c.entry, c.extreme, side, k=p.k, tick=p.tick)
    risk = abs(c.entry - sp)
    r_cost = (p.fee_rt * c.entry / risk) if risk > 0 else float("inf")
    return {
        "level_price": level.price,
        "level_side": level.side,
        "level_form": level.form,
        "level_ts": level.ts,
        "touch_ts": touch.ts,
        "gap_bars": touch.gap_bars,
        "setup": setup,
        "side": side,
        "entry": c.entry,
        "entry_ts": c.ts,
        "extreme": c.extreme,
        "stop": sp,
        "risk": risk,
        "risk_pct": (risk / c.entry * 100.0) if c.entry else float("inf"),
        "fee_rt": p.fee_rt,
        "fee_over_r": r_cost,
        "conflict_dropped": False,
    }
