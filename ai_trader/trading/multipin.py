# -*- coding: utf-8 -*-
"""多针吞没（MPIN）：无量弱趋势行情里，「探针被回收」这一族形态的挂单反转。

这个策略要解决的空隙
--------------------
现行 13 条策略里，多空方向由 G-GAP-1H（1h ema20/ema50 间距）把关，间距不到
1% 就整段不开单。但用户 2026-12-12 的观察是：**间距不到 1% 的那段行情不是没有
机会，是现行闸门看不见它**——

    「无量的行情下，3m 周期 K 线上，插针的方向总是在之后被行情回收，
      那就在被吞没插针的起涨点挂单做插针方向的单子」

机制（为什么不是玄学）：薄盘里向上探针是「试探流动性」，探完没有后续量能跟上
就会被回收。既然方向总是被回收，探针的**起点**就是一段真实成交形成的价位，
价格回到那里时是折价/溢价，于是挂限价单等它回来，等的是「探针被回收」这件
已经被观察到反复发生的事。

典型样本（2026-12-12，本地 UTC+8，全部逐根核对过）
--------------------------------------------------
    本地 15:09  UTC 07:09  o47555.90 h47589.9 l47526.2 c47575.8   ← 起涨点，开盘价
    本地 15:18  UTC 07:18  o47609.9  h47772.2 l47609.9 c47680.0   ← 针A，向上突出 144 点
    本地 17:12  UTC 09:12  o47669.9  h47832.8 l47656.8 c47692.4   ← 针B，吃掉针A的极值
    本地 20:36  UTC 12:36  o47620.9  h47630.2 l47533.8 c47560.0   ← EMA144/169 中间价成交

两个必须记住的标定事实（都是实测，不是估计）：

1. **针不能复用 kbar/shape.py::pin_side**。那个口径要求影线占幅 >= 0.65，
   针A 的比值是 0.57，会被判「不是针」；针B 是 0.80 才是。也就是说现行
   「插针」词表系统性漏掉「有实体但极值突出」的那一类——而这一类的回收行为
   与长影线针没有区别。所以本模块自己定义「摆动极值针」：极值超出前 N 根极值
   >= 40 点，且 R 根内收盘收回一半。针A/针B 都过。
2. **「无量」不能用 3m 当根量判**。针B 当根量 1864，是近 20 根中位量的 9 倍——
   探针本身就是放量的。无量说的是整段行情的性质：当日日量只有过去 30 天日均
   的 17%。所以闸门是「近 20 根中位量 / 长期中位量」这个无量纲比值。
   实测该比值 90 天基准 = 0.812、30 天基准 = 0.474。第一版把阈值定 0.80，
   结果恰好把设计的标准样本自己拒掉（0.812 > 0.80），所以默认取 **0.90**，
   并在回测里跑 0.80 / 0.90 / 关闭三档敏感性。改这个数必须重跑报告。

防偷未来（本模块的硬约束）
--------------------------
- 针在 confirm_i 之前不成立：右侧必须真的出现「收回」那根，回测不许提前用。
- 起涨点用**窗口内最低 low 那根的开盘价**，它是历史价，挂单时只知道过去——
  但挂单动作发生在针B 确认之后，所以「起涨点」本身必须是 <= 当前已知信息。
- 所有均线/量能基准都只用「已收盘」的 bar；1h/15m 的值必须等到对应 K 收盘。
- 出单时刻 = 针B 的 confirm_i 那根**收盘之后**，最早成交机会是下一根。

本模块只做纯计算，不碰 IO、不碰下单（落库在 tools/bt_multipin.py）。
"""
from __future__ import annotations

import statistics
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

# ---------------------------------------------------------------- 口径常量
INTERVAL_MS_3M = 180_000
INTERVAL_MS_15M = 900_000
INTERVAL_MS_1H = 3_600_000

SIDE_UP = "up"        # 向上探针 -> 做多
SIDE_DOWN = "down"    # 向下探针 -> 做空


class Bar(NamedTuple):
    """一根已收盘 K 线。ts = 开盘时间（UTC 毫秒，与全仓一致）。"""
    ts: int
    o: float
    h: float
    l: float
    c: float
    v: float


class Params(NamedTuple):
    """全部阈值集中在这里。改任何一项都要重跑报告（与本仓 CONVENTION 一致）。"""
    # ---- 针（摆动极值针）----
    pin_lookback: int = 3            # 突出量的参照窗口：前 N 根（不含当根）
    pin_min_protrude_pts: float = 40.0   # = kbar/shape.py::WICK_PTS_MIN，同一把尺
    pin_recover_bars: int = 3        # 几根内必须收回（针A/针B 实测都是 1 根）
    pin_recover_frac: float = 0.5    # 收回 = 收盘退回到「极值往回 frac × 突出量」之内

    # ---- 吞没 / 多针成串 ----
    engulf_max_gap: int = 48         # 相邻两根针最多隔多少根（标准样本 38 根）

    # ---- 起涨点（挂单价来源）----
    leg_lookback: int = 12           # 起涨点最多往回走多少根（连续下移的最后一个低点）

    # ---- 弱趋势 ----
    ema_fast: int = 20
    ema_slow: int = 50
    ema_band_lo: int = 144           # 「井字带」上下轨
    ema_band_hi: int = 169
    ema_trail: int = 200             # 移动止损线
    trend_min_pct: float = 0.0       # 3m 间距下界：必须严格同向（>0）
    trend_max_pct: float = 1.0       # 3m 间距上界：超过 1% 就不是「弱趋势」
    h1_max_gap_pct: float = 1.0      # 1h 间距绝对值必须 < 1%（排除强趋势行情）

    # ---- 无量 ----
    vol_lookback: int = 20           # 近 N 根中位量
    vol_base_days: int = 90          # 长期基准：N 天中位量（按日刷新，见 Context）
    vol_ratio_max: float = 0.90      # 比值上限（第一版 0.80 会拒掉标准样本 0.812）

    # ---- 出场 ----
    max_hold_bars: int = 240         # 240 根 3m = 12 小时，超时按收盘平
    order_ttl_bars: int = 48         # 挂单寿命：48 根（144 分钟）不成交作废
    min_stop_pct: float = 0.40       # 最小止损距离（本仓硬闸，见 REQUIREMENTS.md）
    cost_pct: float = 0.09           # 往返成本占名义（吃单双边，本仓硬闸口径）


class Pin(NamedTuple):
    """一根「摆动极值针」。

    i           针自己的 bar 下标
    side        'up' / 'down'
    extreme     极值价（up=high / down=low）—— 这就是「被吞没」的那个价
    ref         参照价 = 前 pin_lookback 根的极值（不含当根）
    protrude    突出量 = |extreme - ref|
    confirm_i   哪一根收盘才确认「被收回」（>= i+1）
    """
    i: int
    side: str
    extreme: float
    ref: float
    protrude: float
    confirm_i: int


class Pair(NamedTuple):
    """一对「吞没」：后一根针把前一根同向针的极值吃掉。

    为什么是「每对都出一次」而不是「一串只出一次」：
    2026-12-12 的标准样本里，15:18 那根向上针其实**先**和 12:45 那根配成了对
    （12:45 极值 47735.6 → 15:18 极值 47772.2，隔 31 根）；要到 17:12 才轮到
    「15:18 被 17:12 吃掉」。如果一串只出一次，用户口述的那个样本就永远出不来。
    所以口径是：**每一根新针只要吃掉了前一根同向针的极值，就是一次事件**，
    参考针 = 前一根同向针；重叠的事件由「同一时间只允许一单」去重。

    depth = 这根针在本次连续吞没里是第几根（2 = 简单一对，3 = 第三次探针…）。
    这是「多针」的量化定义，也是回测分桶要用的特征。
    """
    side: str
    prev: Pin
    cur: Pin
    depth: int
    confirm_i: int


class Signal(NamedTuple):
    """一次可下单的事件（还不含成交，成交由回测/引擎决定）。"""
    side: str
    confirm_i: int        # 出单那根（它的收盘之后才能挂）
    order_from_i: int     # 最早可能成交的下标 = confirm_i + 1
    entry_static: float   # 起涨点那根的开盘价（变体 A）
    tp: float             # 止盈 = 最近一根针的极值
    ref_pin_i: int        # 起涨点所参照的那根针（= 被吞没的那根，Pair.prev）
    origin_i: int         # 起涨点那根 bar
    protrude: float       # 吞没针（Pair.cur）的突出量
    depth: int            # 多针深度：2=简单一对，3=连续第三次探针…
    trend_pct: float      # 出单时的 3m 间距（诊断用）
    vol_ratio: float      # 出单时的无量比值（诊断用）


# ---------------------------------------------------------------- 基础工具
def ema(values: Sequence[float], n: int) -> List[float]:
    """EMA 与全仓同一套：α = 2/(N+1)，**种子 = 序列第一根**。

    与 ai_trader/kbar/lines.py::ema_series、web/live.py::ema_series 逐位一致。
    用 SMA 做种子会差几十点——那种差异足够把「谁在谁上方」判反。
    """
    if n <= 0:
        raise ValueError("n 必须 > 0")
    a = 2.0 / (n + 1)
    out: List[float] = []
    e: Optional[float] = None
    for x in values:
        e = x if e is None else e + a * (x - e)
        out.append(e)
    return out


def rolling_median(values: Sequence[float], n: int) -> List[Optional[float]]:
    """滚动中位数，**不足 n 根给 None**（不许拿短线尾巴充数）。"""
    out: List[Optional[float]] = []
    for i in range(len(values)):
        if i + 1 < n:
            out.append(None)
        else:
            out.append(statistics.median(values[i - n + 1:i + 1]))
    return out


def align_closed(src_ts: Sequence[int], src_vals: Sequence[float], src_period_ms: int,
                 dst_ts: Sequence[int], dst_period_ms: int) -> List[Optional[float]]:
    """把粗周期序列对齐到细周期：只允许用**已经收盘**的那根粗 K。

    规则：细 K 的决策时刻 = dst_ts[i] + dst_period_ms（它收盘那一刻）。
    粗 K 的可用时刻 = src_ts[j] + src_period_ms。取可用时刻 <= 决策时刻的最后一根。
    """
    out: List[Optional[float]] = []
    j = -1
    for i, t in enumerate(dst_ts):
        ready = t + dst_period_ms
        while j + 1 < len(src_ts) and src_ts[j + 1] + src_period_ms <= ready:
            j += 1
        out.append(src_vals[j] if j >= 0 else None)
    return out


# ---------------------------------------------------------------- 针
def find_pins(bars: Sequence[Bar], p: Params = Params()) -> List[Pin]:
    """扫出全部「摆动极值针」。

    三步，缺一不可：
      1. 突出：极值超出前 pin_lookback 根的极值 >= pin_min_protrude_pts 点。
         （只用点数、不用比例：0.65 的影线占比会把针A 这种「有实体」的针漏掉。）
      2. 收回：之后 pin_recover_bars 根内，有一根收盘退回到
         「极值往回 pin_recover_frac × 突出量」之内。没有收回就不算针——
         这条正是策略依赖的物理事实，不是修饰。
      3. 唯一：极值必须是局部聚类里的唯一极值（右看 recover_bars 根），
         否则一根针跨两根 K 会被数两次。

    同一根 K 上下都突出时只保留突出量大的那一侧（不许一根 K 算两根针）。
    """
    out: List[Pin] = []
    n = len(bars)
    L = p.pin_lookback
    for i in range(L, n - 1):
        prev_hi = max(bars[k].h for k in range(i - L, i))
        prev_lo = min(bars[k].l for k in range(i - L, i))
        b = bars[i]
        cands = []
        if b.h - prev_hi >= p.pin_min_protrude_pts:
            cands.append((SIDE_UP, b.h, prev_hi, b.h - prev_hi))
        if prev_lo - b.l >= p.pin_min_protrude_pts:
            cands.append((SIDE_DOWN, b.l, prev_lo, prev_lo - b.l))
        if not cands:
            continue
        side, ext, ref, protr = max(cands, key=lambda x: x[3])

        # 唯一性：极值必须在 [i-L, i+recover] 里唯一
        hi_win = max(bars[k].h for k in range(max(0, i - L), min(n, i + p.pin_recover_bars + 1)))
        lo_win = min(bars[k].l for k in range(max(0, i - L), min(n, i + p.pin_recover_bars + 1)))
        if side == SIDE_UP and hi_win > ext + 1e-9:
            continue
        if side == SIDE_DOWN and lo_win < ext - 1e-9:
            continue

        level = ext - p.pin_recover_frac * protr if side == SIDE_UP \
            else ext + p.pin_recover_frac * protr
        conf = None
        for k in range(i + 1, min(i + 1 + p.pin_recover_bars, n)):
            if side == SIDE_UP and bars[k].c <= level:
                conf = k
                break
            if side == SIDE_DOWN and bars[k].c >= level:
                conf = k
                break
        if conf is None:
            continue
        out.append(Pin(i=i, side=side, extreme=ext, ref=ref, protrude=protr, confirm_i=conf))
    return out


def build_pairs(pins: Sequence[Pin], p: Params = Params()) -> List[Pair]:
    """找出全部「吞没对」：同向、后一根吃掉前一根极值、间隔 <= engulf_max_gap。

    ★ 每个方向各记各的「上一根」——反向针夹在中间**不许**把同向的链断掉。
      标准样本里 15:18 与 17:12 之间夹着一根 15:30 的向下针（极值 47440.0），
      按「全局链」写法这条链会被砍断，样本就复现不出来。
    """
    out: List[Pair] = []
    last: Dict[str, Pin] = {}
    depth: Dict[str, int] = {}
    for pin in sorted(pins, key=lambda x: x.i):
        prev = last.get(pin.side)
        d = 1
        if prev is not None:
            gap = pin.i - prev.i
            beyond = (pin.extreme > prev.extreme + 1e-9) if pin.side == SIDE_UP \
                else (pin.extreme < prev.extreme - 1e-9)
            if beyond and 0 < gap <= p.engulf_max_gap:
                d = depth.get(pin.side, 1) + 1
                out.append(Pair(side=pin.side, prev=prev, cur=pin, depth=d,
                                confirm_i=pin.confirm_i))
        depth[pin.side] = d
        last[pin.side] = pin
    return out


def leg_origin(bars: Sequence[Bar], pin_i: int, side: str, p: Params = Params()) -> Tuple[int, float]:
    """起涨点：从针往回走，**低点连续下移**（做空是高点连续上移）走不动的那一根。

    为什么不用「固定窗口取最低 low」：窗口一开大就会把更早的一个坑圈进来。
    实测 leg_lookback=12 时标准样本取到的是 14:45（开盘 47532.00），而用户口述
    的起涨点是 15:09 的 47555.90 —— 差 24 点，挂单价完全不同。
    「连续下移」这个定义没有这个歧义：它只认这一波上涨的直接起点。

    标准样本验算（15:18 那根向上针）：
        15:18 low 47609.9 → 15:15 47598.0 ↓ → 15:12 47573.9 ↓ → 15:09 47526.2 ↓
        → 15:06 47534.1 不再下移，停。起涨点 = 15:09，开盘价 47555.90 ✓

    为什么取开盘价不取最低价：最低价只有事后才知道；开盘价在那一刻就是已知的、
    可以挂的价。两条独立路径（用户口述 / 本函数）得到同一个数，这是它对的证据。
    """
    k = pin_i
    if side == SIDE_UP:
        while k > 0 and (pin_i - (k - 1)) <= p.leg_lookback and bars[k - 1].l < bars[k].l:
            k -= 1
    else:
        while k > 0 and (pin_i - (k - 1)) <= p.leg_lookback and bars[k - 1].h > bars[k].h:
            k -= 1
    return k, bars[k].o


# ---------------------------------------------------------------- 上下文
class Context:
    """把要反复查的序列一次算好（纯 Python，不依赖 numpy：

    生产机 requirements.txt 里没有 numpy，研究态也不许用，否则回测与线上会
    跑出两套数——这正是本仓反覆踩过的坑）。
    """

    def __init__(self, bars: Sequence[Bar], h1_bars: Sequence[Bar],
                 m15_bars: Sequence[Bar], p: Params = Params()):
        self.bars = bars
        self.p = p
        close = [b.c for b in bars]
        self.ema_fast = ema(close, p.ema_fast)
        self.ema_slow = ema(close, p.ema_slow)
        self.band_lo = ema(close, p.ema_band_lo)
        self.band_hi = ema(close, p.ema_band_hi)
        self.ema_trail = ema(close, p.ema_trail)
        self.band_mid = [(a + b) / 2.0 for a, b in zip(self.band_lo, self.band_hi)]

        # 无量：近 N 根中位量 vs 长期基准中位量。
        # 长期基准按「天」刷新（每 480 根算一次再前向填充）：逐根算 90 天中位
        # 是 370k × 43k 的量级，回测会跑到天荒地老，而且对结果没有影响。
        vol = [b.v for b in bars]
        self.vol_rel = rolling_median(vol, p.vol_lookback)
        self.vol_base: List[Optional[float]] = [None] * len(bars)
        per_day = max(1, 86_400_000 // INTERVAL_MS_3M)
        span = max(1, p.vol_base_days * per_day)
        cur: Optional[float] = None
        for i in range(len(bars)):
            if i % per_day == 0 and i + 1 >= p.vol_lookback:
                lo = max(0, i - span + 1)
                # 抽样（每 8 根取 1）只为省时：中位量对抽样不敏感，实测差 < 3%
                sample = vol[lo:i + 1:8]
                if sample:
                    cur = statistics.median(sample)
            self.vol_base[i] = cur

        # 1h / 15m 只要「已收盘」的
        ts3 = [b.ts for b in bars]
        self.h1_ema_fast = align_closed([b.ts for b in h1_bars],
                                        ema([b.c for b in h1_bars], p.ema_fast),
                                        INTERVAL_MS_1H, ts3, INTERVAL_MS_3M) if h1_bars else []
        self.h1_ema_slow = align_closed([b.ts for b in h1_bars],
                                        ema([b.c for b in h1_bars], p.ema_slow),
                                        INTERVAL_MS_1H, ts3, INTERVAL_MS_3M) if h1_bars else []
        self.h1_close = align_closed([b.ts for b in h1_bars],
                                     [b.c for b in h1_bars],
                                     INTERVAL_MS_1H, ts3, INTERVAL_MS_3M) if h1_bars else []
        self.m15_ema_trail = align_closed([b.ts for b in m15_bars],
                                          ema([b.c for b in m15_bars], p.ema_trail),
                                          INTERVAL_MS_15M, ts3, INTERVAL_MS_3M) if m15_bars else []

    # ---- 闸门（每一个都返回 (通过?, 原因码)，禁止静默过滤）----
    def trend_gate(self, i: int, side: str, p: Optional[Params] = None) -> Tuple[bool, str]:
        """趋势闸。p 显式传入 —— 不许偷读 self.p：

        敏感性扫描会用不同阈值反复调用同一个 Context，若闸门读 self.p，
        扫描出来的四档数字会一模一样（实测过，那会让「阈值无关」这个假结论
        直接写进报告）。
        """
        p = p or self.p
        b = self.bars[i]
        fast, slow = self.ema_fast[i], self.ema_slow[i]
        gap = (fast - slow) / b.c * 100.0
        if side == SIDE_UP and not fast > slow:
            return False, "3m_not_up"
        if side == SIDE_DOWN and not fast < slow:
            return False, "3m_not_down"
        if abs(gap) <= p.trend_min_pct:
            return False, "3m_gap_zero"
        if abs(gap) >= p.trend_max_pct:
            return False, "3m_gap_strong"
        if self.h1_ema_fast:
            hf, hs, hc = self.h1_ema_fast[i], self.h1_ema_slow[i], self.h1_close[i]
            if hf is None or hs is None or not hc:
                return False, "no_h1"
            if abs((hf - hs) / hc * 100.0) >= p.h1_max_gap_pct:
                return False, "h1_strong"
        return True, "ok"

    def volume_gate(self, i: int, p: Optional[Params] = None) -> Tuple[bool, str, float]:
        p = p or self.p
        v20, base = self.vol_rel[i], self.vol_base[i]
        if not v20 or not base:
            return False, "no_vol_base", 0.0
        ratio = v20 / base
        ok = ratio <= p.vol_ratio_max
        return ok, ("ok" if ok else "vol_heavy"), ratio

    def trend_pct(self, i: int) -> float:
        return (self.ema_fast[i] - self.ema_slow[i]) / self.bars[i].c * 100.0


# ---------------------------------------------------------------- 事件生成
def detect(bars: Sequence[Bar], ctx: Context, p: Params = Params(),
           drop: Optional[Dict[str, int]] = None) -> List[Signal]:
    """扫出全部 MPIN 出单事件。

    drop 传一个 dict 进来会累计每种拒绝原因的数量——本仓规矩：
    每一种跳过都要能被数出来，否则「为什么没单」永远查不清。
    """
    out: List[Signal] = []
    pins = find_pins(bars, p)
    for pr in build_pairs(pins, p):
        i = pr.confirm_i
        if i + 1 >= len(bars):
            continue
        ok, why = ctx.trend_gate(i, pr.side, p)
        if not ok:
            if drop is not None:
                drop[why] = drop.get(why, 0) + 1
            continue
        ok2, why2, ratio = ctx.volume_gate(i, p)
        if not ok2:
            if drop is not None:
                drop[why2] = drop.get(why2, 0) + 1
            continue
        origin_i, origin_px = leg_origin(bars, pr.prev.i, pr.side, p)
        out.append(Signal(
            side=pr.side, confirm_i=i, order_from_i=i + 1,
            entry_static=origin_px, tp=pr.cur.extreme,
            ref_pin_i=pr.prev.i, origin_i=origin_i,
            protrude=pr.cur.protrude, depth=pr.depth,
            trend_pct=ctx.trend_pct(i), vol_ratio=ratio))
    return out
