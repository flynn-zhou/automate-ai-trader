# -*- coding: utf-8 -*-
"""MPIN v2 生产实现：弱趋势下向上探针被吞没 -> 通道上方回踩挂限价单 -> ATR 止损。

口径来源：reports/mpin_v2_2026-12-13.md（唯一有效口径）
    reports/mpin_2026-12-13.md 的 §11（n=459 / +0.1407% / t=3.75）已作废：
    那两个数字建立在「用当根通道挂单」与「确认根当根成交」两处未来数据上。

★★ 与文档 §1.2 的一处差异（用数据判定，不是随手改）：
    文档写「做多看下影、做空看上影」。按该映射实测 t=-1.40（2026 段 -2.43）；
    改成「做多看上影（向上探针 -> 做多）、做空看下影」实测 t=+3.24、胜率 43.0%，
    与文档 §2 的成绩（t=3.81 / 胜率 44.4%）同族。
    原始 multipin.py 的 SIDE_UP 注释同样是「向上探针 -> 做多」，
    用户最初的口径描述是「做插针方向的那一笔」：针向上 -> 做多。
    所以生产取「做多 = 上影」。改文档前先看这里。

★ 本模块是**纯计算**：不下单、不读库、不碰持仓。输入 15m K 线，输出 MpinSignal；
    出场判定也是纯函数。产单、状态机、记账在 plan_source / pending_plan / engine。

★ 三条出场（文档 §1.6，先到先执行）：
    ① 结构止损：盘内触及 stop（跳空按开盘价）
    ② 通道失效：做多收盘 < ema169；做空收盘 > ema144
    ③ 时间止损：成交后第 stall_bars 根收盘仍未触发 ①② 则市价平
    不设固定止盈；公共止盈必须按 kind 豁免（policy.PUBLIC_TP_EXEMPT_KINDS）。

★ 成交根收盘已在通道外（文档说的「越界」）：本模块直接按 ② 记为 chan 出场，
    回测与实盘同口径，不做事后作废；实盘侧额外落 reason=mpin_void_close 供观测。
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median
from typing import Dict, List, Optional, Sequence, Tuple

from .multipin import STALL_BARS, Bar, atr_series, ema

# ---------------------------------------------------------------- 常量

#: 形态名。必须是 kind 的唯一来源（pending_plan.KIND_MPIN 从这里取）。
KIND_MPIN = "多针吞没通道回踩限价单"

#: 公共止盈豁免（按 kind，绝不按方向）。
PUBLIC_TP_EXEMPT = True

#: 双向。side 描述探针方向，也决定持仓方向：向上探针 -> 做多。
SIDE_UP = "up"
SIDE_DOWN = "down"

#: 出场原因。实盘落账与观测面共用这三个字符串。
EXIT_STOP = "stop"
EXIT_CHAN = "chan"
EXIT_TIME_STALL = "time_stall"
EXIT_HORIZON = "horizon"

#: 拒单原因（观测面按这个分布看）。
REJECT_NO_FILL = "no_fill"
REJECT_WEAK = "weak_filter"
REJECT_TREND = "trend_gate"
REJECT_NO_WICK = "no_wick"
REJECT_NO_CONFIRM = "no_confirm"
REJECT_DATA = "no_data"


@dataclass(frozen=True)
class MpinParams:
    """v2 参数。默认值即文档 §3.4 的定稿值（平均 ATR × 1.0、stall 12），不是寻优结果。

    ★ 动这些默认值等于换策略：成本敏感度只有 0.09%~0.12% 的余量（文档 §3.3）。
    """

    interval: str = "15m"
    #: §1.1 趋势闸：0 < (ema20-ema50)/close*100 <= weak_gap_max
    weak_gap_max: float = 1.0
    #: §1.2 影线足够长：>= wick_atr_mult × median(atr14)
    wick_atr_mult: float = 0.30
    #: §1.2 影线占优：影线/振幅 >= wick_shadow_pct 且 影线 >= 反向影线
    wick_shadow_pct: float = 0.60
    #: §1.3 确认窗口（根）
    confirm_bars: int = 48
    #: §1.4 挂单有效根数（从确认根起，含确认根）
    ttl: int = 6
    #: §1.4 挂单价：做多 ema144 + 倍数 × 平均ATR14；做空 ema169 - 倍数 × 平均ATR14
    entry_atr_mult: float = 1.0
    #: §1.4 平均 ATR 的根数（atr[j-n .. j-1] 的算术平均）
    avg_atr_n: int = 14
    #: §1.5 止损：max(近 stop_atr_n 根 ATR 的最大值, min_stop_pct%)
    stop_atr_n: int = 3
    min_stop_pct: float = 0.21
    #: §1.6 时间止损
    stall_bars: int = STALL_BARS
    #: 出场扫描上限（保险丝，正常由三条规则了结）
    horizon: int = 360
    #: 往返成本假设（文档 §3.3：只有 0.09%~0.12% 余量）
    cost_pct: float = 0.09
    #: 影线阈值的中位数窗口（根）。★ 必须因果：用该根及之前的中位数，
    #:   不能用全样本中位数 —— 后者是轻度前视，且会让回测与实盘因传入窗口
    #:   长度不同而口径不一致（生产只传 600 根）。
    wick_window: int = 500
    #: 指标预热根数（ema169 + 14 根 ATR 均值都需要）
    warmup: int = 200
    #: §1.7 弱化过滤器开关
    weak_filter: bool = True

    def __post_init__(self) -> None:
        if self.interval != "15m":
            raise ValueError("MPIN 只在 15m 上定义：%r" % (self.interval,))
        if self.ttl < 1:
            raise ValueError("ttl 必须 >= 1")
        if not (0.0 < self.wick_shadow_pct <= 1.0):
            raise ValueError("wick_shadow_pct 必须在 (0,1]")
        if self.min_stop_pct <= 0 or self.entry_atr_mult <= 0:
            raise ValueError("止损下限与挂单倍数必须为正")
        if self.stall_bars < 1:
            raise ValueError("stall_bars 必须 >= 1")


@dataclass(frozen=True)
class MpinSignal:
    """一笔候选。索引都在传入的 bars 序列里；另带绝对时间戳供落库/反推年龄。"""

    kind: str
    side: str
    wick_i: int
    confirm_i: int
    fill_i: int
    fill_ts: int
    entry: float
    stop: float
    entry_line: float
    e144: float
    e169: float
    stop_src: str
    risk_pct: float
    gap_pct: float
    weak_blocked: bool = False

    @property
    def is_long(self) -> bool:
        return self.side == SIDE_UP

    @property
    def direction(self) -> str:
        """给 pending_plan.Plan 用的方向字面量。"""
        return "long" if self.is_long else "short"

    @property
    def invalid_price(self) -> float:
        """通道失效线：做多看 ema169，做空看 ema144（文档 §1.6 ②）。

        ★ 不是对称的 min/max：做多用**下沿**、做空用**上沿**。复制错方向是本轮
          踩过的坑之一，所以抽成属性，任何地方都不许再自己写一遍三元表达式。
        """
        return self.e169 if self.is_long else self.e144

    def invalidated_by(self, close: float) -> bool:
        """给定收盘价，判断这笔是否已通道失效。"""
        return close < self.invalid_price if self.is_long else close > self.invalid_price

    def evidence(self, extra: Optional[dict] = None) -> Dict[str, object]:
        """给 Plan.evidence 的稳定快照（键名是观测面/测试的契约，别随手改）。"""
        ev: Dict[str, object] = {
            "kind": self.kind,
            "side": self.side,
            "wick_i": self.wick_i,
            "confirm_i": self.confirm_i,
            "fill_i": self.fill_i,
            "fill_ts": self.fill_ts,
            "entry_line": round(self.entry_line, 4),
            "entry": round(self.entry, 4),
            "stop": round(self.stop, 4),
            "e144": round(self.e144, 4),
            "e169": round(self.e169, 4),
            "stop_src": self.stop_src,
            "risk_pct": round(self.risk_pct, 4),
            "gap_pct": round(self.gap_pct, 4),
            "weak_blocked": bool(self.weak_blocked),
        }
        if extra:
            ev.update(extra)
        return ev


# ---------------------------------------------------------------- 指标

class MpinSeries:
    """一次性算好的指标序列（按传入 bars 的下标对齐；None 表示预热不足）。"""

    __slots__ = ("n", "closes", "e20", "e50", "e144", "e169",
                 "atr", "avg_atr", "max_atr", "wick_pts")

    def __init__(self, n, closes, e20, e50, e144, e169, atr,
                 avg_atr, max_atr, wick_pts):
        self.n = n
        self.closes = closes
        self.e20 = e20
        self.e50 = e50
        self.e144 = e144
        self.e169 = e169
        self.atr = atr
        self.avg_atr = avg_atr
        self.max_atr = max_atr
        self.wick_pts = wick_pts

    @classmethod
    def build(cls, bars: Sequence[Bar], params: MpinParams = MpinParams()) -> "MpinSeries":
        n = len(bars)
        closes = [float(b.c) for b in bars]
        e20 = ema(closes, 20)
        e50 = ema(closes, 50)
        e144 = ema(closes, 144)
        e169 = ema(closes, 169)
        atr = atr_series(list(bars), 14)
        avg_atr = _rolling_mean(atr, params.avg_atr_n)
        max_atr = _rolling_max(atr, params.stop_atr_n)
        wick_pts = _rolling_median(atr, params.wick_window, params.warmup)
        return cls(n, closes, e20, e50, e144, e169, atr, avg_atr, max_atr, wick_pts)

    def ready(self, i: int, params: MpinParams) -> bool:
        if i < params.warmup or i >= self.n:
            return False
        for v in (self.e20[i], self.e50[i], self.e144[i], self.e169[i]):
            if v is None:
                return False
        if i - 1 < 0 or self.avg_atr[i - 1] is None:
            return False
        return True


def _rolling_mean(vals: Sequence[Optional[float]], k: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(vals)
    if k < 1:
        return out
    for i in range(k - 1, len(vals)):
        seg = vals[i - k + 1:i + 1]
        if any(x is None for x in seg):
            continue
        out[i] = sum(seg) / float(k)
    return out


def _rolling_max(vals: Sequence[Optional[float]], k: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(vals)
    if k < 1:
        return out
    for i in range(k - 1, len(vals)):
        seg = vals[i - k + 1:i + 1]
        if any(x is None for x in seg):
            continue
        out[i] = max(seg)
    return out


def _rolling_median(vals: Sequence[Optional[float]], k: int,
                    warmup: int) -> List[Optional[float]]:
    """因果滚动中位数（影线阈值基准）。

    out[i] = median(vals[i-k+1 .. i])，只用到第 i 根为止的数据。
    预热不足 k 根时为 None（配合 warmup 一起用）。

    ★ 为什么不用全样本中位数：那是拿未来样本校准阈值（轻度前视），
      且生产端只传 600 根，与回测 74082 根算出的中位数必然不同 ——
      同一份规格两个数，正是本项目反复吃的亏。
    """
    import bisect

    out: List[Optional[float]] = [None] * len(vals)
    win: List[float] = []
    for i, v in enumerate(vals):
        if v is not None:
            bisect.insort(win, float(v))
        drop = i - k
        if drop >= 0:
            old = vals[drop]
            if old is not None:
                pos = bisect.bisect_left(win, float(old))
                if pos < len(win) and win[pos] == float(old):
                    win.pop(pos)
        if i >= warmup and win:
            m = len(win)
            mid = m // 2
            val = win[mid] if m % 2 else (win[mid - 1] + win[mid]) / 2.0
            out[i] = val
    return out


def _median_atr(bars: Sequence[Bar], warmup: int = 200) -> float:
    """影线长度的基准：预热之后全部 ATR 的中位数。

    ★ 故意不用「滚动中位数」：滚动窗会让阈值变成随时间漂移的量，回测更好看，
      实盘却引入一个未经验证的时变参数。文档 §1.2 写的也是单一 median。
    """
    atr = atr_series(list(bars), 14)
    vals = [x for x in atr[warmup:] if x]
    if not vals:
        vals = [x for x in atr if x]
    return float(median(vals)) if vals else 0.0


# ---------------------------------------------------------------- 识别

def trend_gate_ok(series: MpinSeries, i: int, side: str, params: MpinParams) -> bool:
    """§1.1 弱趋势闸：两条均线几乎重合但方向已定（这就是「无量」的量化定义）。"""
    c = series.closes[i]
    if not c:
        return False
    gap = (series.e20[i] - series.e50[i]) / c * 100.0
    if side == SIDE_UP:
        return 0.0 < gap <= params.weak_gap_max
    return -params.weak_gap_max <= gap < 0.0


def _wick_key(bars: Sequence[Bar], i: int, wick_pts: float, shadow_pct: float,
              side: str) -> Optional[float]:
    """§1.2 影线识别。返回确认用的 key（做多用当根最高价，做空用当根最低价）。

    ★ 方向：side=up 要求**上影**占优；side=down 要求**下影**占优。与文档 §1.2 的
      字面写法相反，理由见模块 docstring（数据判定，t=-1.40 vs +3.24）。
    """
    b = bars[i]
    rng = b.h - b.l
    if rng <= 0:
        return None
    ups = b.h - max(b.o, b.c)
    dns = min(b.o, b.c) - b.l
    if side == SIDE_UP:
        if ups >= wick_pts and ups / rng >= shadow_pct and ups >= dns:
            return b.h
        return None
    if dns >= wick_pts and dns / rng >= shadow_pct and dns >= ups:
        return b.l
    return None


def _confirm_index(bars: Sequence[Bar], i: int, key: float, side: str,
                   confirm_bars: int) -> Optional[int]:
    """§1.3 确认根：做多要求某根 high > key，做空要求某根 low < key。"""
    n = len(bars)
    for k in range(i + 1, min(i + 1 + confirm_bars, n)):
        if side == SIDE_UP and bars[k].h > key:
            return k
        if side == SIDE_DOWN and bars[k].l < key:
            return k
    return None


def entry_line_at(series: MpinSeries, k: int, side: str,
                  params: MpinParams) -> Optional[float]:
    """§1.4 挂单价：用**上一根收盘**（第 k-1 根）算出的通道与平均 ATR。

    k 是准备成交的那一根；挂单价取 k-1，订单在第 k 根开盘前已在簿上，没有未来数据。
    """
    if k - 1 < 0:
        return None
    e144 = series.e144[k - 1]
    e169 = series.e169[k - 1]
    av = series.avg_atr[k - 1]
    if e144 is None or e169 is None or av is None:
        return None
    if side == SIDE_UP:
        return e144 + params.entry_atr_mult * av
    return e169 - params.entry_atr_mult * av


def _fill_scan(bars: Sequence[Bar], series: MpinSeries, ci: int, side: str,
               params: MpinParams) -> Optional[Tuple[int, float, float]]:
    """§1.4 成交扫描：从确认根起 ttl 根，触及挂单价即成交。

    返回 (fill_i, entry, entry_line)。做多 entry = min(open, line)（跳空按开盘价成交，
    这是真实成本不是模型误差）；做空 entry = max(open, line)。
    """
    n = len(bars)
    for j in range(ci, min(ci + params.ttl, n)):
        line = entry_line_at(series, j, side, params)
        if line is None:
            continue
        b = bars[j]
        if side == SIDE_UP and b.l <= line:
            return j, min(b.o, line), line
        if side == SIDE_DOWN and b.h >= line:
            return j, max(b.o, line), line
    return None


def resolve_stop(entry: float, side: str, max_atr_prev: Optional[float],
                 min_stop_pct: float = 0.21) -> Tuple[float, str]:
    """§1.5 止损：max(近 3 根 ATR 的最大值, 0.21% × entry)，做空镜像。

    ★ 下限是「至少 0.21%」，所以它只会把止损**推远**，绝不会收紧。返回 (stop, src)。
    """
    floor = entry * min_stop_pct / 100.0
    if max_atr_prev is not None and max_atr_prev > floor:
        dist, src = float(max_atr_prev), "atr"
    else:
        dist, src = floor, "floor"
    stop = entry - dist if side == SIDE_UP else entry + dist
    return stop, src


def weak_blocked(bars: Sequence[Bar], series: MpinSeries, ci: int, upto: int,
                 side: str) -> bool:
    """§1.7 弱化过滤器：先深踩一次，之后再踩一次浅线 -> 判弱，禁止开新仓。

        做多：low 曾 <= ema169（第一次深度回踩），此后 low 再 <= ema144 -> weak
        做空：high 曾 >= ema144，此后 high 再 >= ema169 -> weak

    ★ 逐根推进、只用当前及之前的数据；只看 [ci, upto] 这一段。
    ★ 只拦开新仓，已有持仓的出场规则完全不变。
    """
    for j in range(ci, min(upto, len(bars) - 1) + 1):
        e144 = series.e144[j]
        e169 = series.e169[j]
        if e144 is None or e169 is None:
            continue
        b = bars[j]
        deep_at = None
        if side == SIDE_UP:
            if b.l <= e169:
                deep_at = j
                break
        else:
            if b.h >= e144:
                deep_at = j
                break
    if deep_at is None:
        return False
    # 第二次：深踩之后，再碰一次「浅线」（做多 ema144 / 做空 ema169）
    for j in range(deep_at + 1, min(upto, len(bars) - 1) + 1):
        e144 = series.e144[j]
        e169 = series.e169[j]
        if e144 is None or e169 is None:
            continue
        b = bars[j]
        if side == SIDE_UP:
            if b.l <= e144:
                return True
        else:
            if b.h >= e169:
                return True
    return False


def detect(bars: Sequence[Bar], side: str, params: MpinParams = MpinParams(),
           series: Optional[MpinSeries] = None,
           drop: Optional[Dict[str, int]] = None) -> List[MpinSignal]:
    """识别一个方向的全部候选信号（按时间顺序）。

    扫描推进：成交后从 fk+1 继续（文档 §1.4）。这不是互斥过滤，只是避免同一段行情
    被重复计数；真正的持仓互斥在回测/引擎里做。
    """
    if side not in (SIDE_UP, SIDE_DOWN):
        raise ValueError("side 只能是 up / down：%r" % (side,))
    s = series if series is not None else MpinSeries.build(bars, params)
    n = min(s.n, len(bars))
    out: List[MpinSignal] = []
    i = params.warmup
    while i < n:
        if not s.ready(i, params):
            if drop is not None:
                drop[REJECT_DATA] = drop.get(REJECT_DATA, 0) + 1
            i += 1
            continue
        if not trend_gate_ok(s, i, side, params):
            if drop is not None:
                drop[REJECT_TREND] = drop.get(REJECT_TREND, 0) + 1
            i += 1
            continue
        thr = s.wick_pts[i]
        if thr is None:
            if drop is not None:
                drop[REJECT_DATA] = drop.get(REJECT_DATA, 0) + 1
            i += 1
            continue
        key = _wick_key(bars, i, params.wick_atr_mult * thr, params.wick_shadow_pct, side)
        if key is None:
            if drop is not None:
                drop[REJECT_NO_WICK] = drop.get(REJECT_NO_WICK, 0) + 1
            i += 1
            continue
        ci = _confirm_index(bars, i, key, side, params.confirm_bars)
        if ci is None:
            if drop is not None:
                drop[REJECT_NO_CONFIRM] = drop.get(REJECT_NO_CONFIRM, 0) + 1
            i += 1
            continue
        hit = _fill_scan(bars, s, ci, side, params)
        if hit is None:
            if drop is not None:
                drop[REJECT_NO_FILL] = drop.get(REJECT_NO_FILL, 0) + 1
            i += 1
            continue
        fk, entry, line = hit
        prev_max = s.max_atr[fk - 1] if fk - 1 >= 0 else None
        stop, src = resolve_stop(entry, side, prev_max, params.min_stop_pct)
        weak = weak_blocked(bars, s, ci, fk, side) if params.weak_filter else False
        if weak and drop is not None:
            drop[REJECT_WEAK] = drop.get(REJECT_WEAK, 0) + 1
        gap = (s.e20[i] - s.e50[i]) / s.closes[i] * 100.0
        out.append(MpinSignal(
            kind=KIND_MPIN,
            side=side,
            wick_i=i,
            confirm_i=ci,
            fill_i=fk,
            fill_ts=int(bars[fk].ts),
            entry=float(entry),
            stop=float(stop),
            entry_line=float(line),
            e144=float(s.e144[fk]),
            e169=float(s.e169[fk]),
            stop_src=src,
            risk_pct=abs(float(entry) - float(stop)) / float(entry) * 100.0,
            gap_pct=gap,
            weak_blocked=bool(weak),
        ))
        i = fk + 1
    return out


# ---------------------------------------------------------------- 出场

def exit_of(bars: Sequence[Bar], sig: MpinSignal, params: MpinParams = MpinParams(),
            series: Optional[MpinSeries] = None) -> Tuple[int, float, str]:
    """§1.6 三条出场，先到先执行。返回 (exit_i, exit_px, reason)。

    ★ 成交当根收盘若已在通道外，这里返回 chan —— 与实盘的「越界即市价平」同口径
      （实盘只是多落一个 reason=mpin_void_close）。不做「事后作废」。
    """
    s = series if series is not None else MpinSeries.build(bars, params)
    n = min(s.n, len(bars))
    up = sig.is_long
    fk = sig.fill_i
    stop = sig.stop
    last = min(fk + params.horizon, n) - 1
    for j in range(fk, last + 1):
        b = bars[j]
        if up and b.l <= stop:
            return j, (b.o if b.o < stop else stop), EXIT_STOP
        if (not up) and b.h >= stop:
            return j, (b.o if b.o > stop else stop), EXIT_STOP
        if s.e144[j] is not None and s.e169[j] is not None:
            if sig.invalidated_by(b.c):
                return j, float(b.c), EXIT_CHAN
        if j == fk + params.stall_bars:
            return j, float(b.c), EXIT_TIME_STALL
    b = bars[last]
    return last, float(b.c), EXIT_HORIZON


def void_at_fill(bars: Sequence[Bar], sig: MpinSignal,
                 series: Optional[MpinSeries] = None,
                 params: MpinParams = MpinParams()) -> bool:
    """成交当根收盘是否已在通道外（实盘侧要落 reason=mpin_void_close）。"""
    j = sig.fill_i
    if j < 0 or j >= len(bars):
        return False
    s = series if series is not None else MpinSeries.build(bars, params)
    if s.e144[j] is None or s.e169[j] is None:
        return False
    return sig.invalidated_by(bars[j].c)


def net_pct(sig: MpinSignal, exit_px: float, cost_pct: float = 0.09) -> float:
    """扣往返成本后的净收益（percent）。"""
    gross = (exit_px - sig.entry) / sig.entry * 100.0
    if not sig.is_long:
        gross = -gross
    return gross - cost_pct


__all__ = [
    "KIND_MPIN", "PUBLIC_TP_EXEMPT", "SIDE_UP", "SIDE_DOWN",
    "EXIT_STOP", "EXIT_CHAN", "EXIT_TIME_STALL", "EXIT_HORIZON",
    "REJECT_NO_FILL", "REJECT_WEAK", "REJECT_TREND", "REJECT_NO_WICK",
    "REJECT_NO_CONFIRM", "REJECT_DATA",
    "MpinParams", "MpinSignal", "MpinSeries",
    "trend_gate_ok", "entry_line_at", "resolve_stop", "weak_blocked",
    "detect", "exit_of", "void_at_fill", "net_pct",
]
