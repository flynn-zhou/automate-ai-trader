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

    # ---- v2：生命线计数口径（2026-12-13 用户重述）----
    band_slope_lookback: int = 12    # 倾斜判定回看根数（12 根 = 36 分钟）
    pin_count_trigger: int = 3       # 站上生命线之后第几次插针才做
    atr_n: int = 14                  # ATR 周期
    atr_max_lookback: int = 96       # 「最大 ATR」的回看窗口（96 根 = 8 小时）
    tp_atr_mult: float = 4.0         # 止盈 = N × 最大 ATR（用户：4R）
    #: 计数起点的状态判据。ema50_band = EMA50 穿越 144/169 通道（用户口径）；
    #: price_band = 价格穿越通道（上一版，留作对比）。
    regime_mode: str = "ema50_band"

    # ---- 出场 ----
    max_hold_bars: int = 240         # 240 根 3m = 12 小时，超时按收盘平
    order_ttl_bars: int = 48         # 挂单寿命：48 根（144 分钟）不成交作废
    #: ★★ 2026-12-14 用户裁决：「最小止损这个参数从全系统删除！！！！」
    #:   这里曾经有一个「最小止损距离」字段（当时 0.40%）—— 删掉的是**概念**，
    #:   不是把值改成 0：止损距离只由结构决定（见 `multipin_plan.resolve_stop`），
    #:   没有任何下限兜底。守门测试扫 `ai_trader/` 全树钉死 0 命中。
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

# ================================================================ v2 口径
# 2026-12-13 用户重述（这一版替换 v1 的「吞没对」触发，不删 v1，两份都留着对比）：
#
#   「上涨形态举例，价格要在 EMA-144 和 149 之上，EMA-144 和 149 要有倾斜方向，
#     EMA-144 和 149 是我们的生命线，站上 EMA-144 和 149 之后，我们记录往上插针
#     次数，达到 3 次才开始做，目标就是弱趋势上沿，止损永远是跌破 ema200 止损，
#     止盈 3 倍最大 atr」
#
# 与 v1 的三处实质差别（为什么必须重跑、不能拿旧结果外推）：
#
#   1. **触发换成了「计数」**：v1 是「后一根针吃掉前一根」（一对就出），
#      v2 是「站上生命线之后第 3 次向上插针才出」。样本量会掉一个量级，
#      但每次出单前的信息更多。
#   2. **加了「生命线」前置**：价格必须在 EMA144/169 之上，且两条线必须同向倾斜。
#      这是 v1 完全没有的**状态闸**——v1 那 3,543 个事件里绝大多数根本没有
#      站在生命线上方，这是 v1 期望为负的一个合理嫌疑。
#   3. **止损这次自然变宽**：价格站在 EMA144/169 之上时，EMA200 在它们下方，
#      所以「收盘破 EMA200」的距离不再是 v1 里那个要命的 0.09%（=1R 成本）。
#      v1 报告第五节说的「成本 = 1R」的结构性毛病，被「必须站在生命线上方」
#      这条前置条件在一定程度上治掉了 —— 这是本次重跑最值得期待的一点。
#
#   ⚠ 「149」按 EMA169 读：全文其余处都写 169，且 144/169 正是本仓「井字带」
#     的固定口径（kbar/lines.py: EMA_PERIODS）。若你确实要 149 我改一个数即可。
#
#   ⚠ 「止盈 3 倍最大 atr」按「3 × 入场前 atr_max_lookback 根内的 ATR 最大值」
#     实现。用「最大值」而不是「当前值」是用户原话，含义是止盈目标要够宽，
#     不被入场那一刻的低波动压小；代价是它会让很多单子挂不到。

SIDE_LONG = "up"
SIDE_SHORT = "down"


def atr_series(bars: Sequence[Bar], n: int) -> List[Optional[float]]:
    """ATR（真实波幅的简单平均）——与 tools/backtest.py::atr 同口径。

    TR 必须用**前一收盘**算：只用 high-low 会在跳空处低估波幅。
    不足 n+1 根给 None，不许拿半截窗口充数。
    """
    out: List[Optional[float]] = []
    acc: List[float] = []
    for i, b in enumerate(bars):
        if i == 0:
            out.append(None)
            acc.append(b.h - b.l)
            continue
        pc = bars[i - 1].c
        tr = max(b.h - b.l, abs(b.h - pc), abs(b.l - pc))
        acc.append(tr)
        if i < n:
            out.append(None)
            continue
        out.append(sum(acc[i - n + 1:i + 1]) / n)
    return out


def rolling_max(values: Sequence[Optional[float]], n: int) -> List[Optional[float]]:
    """滚动最大值；窗口内有 None 就给 None（宁缺勿错）。"""
    out: List[Optional[float]] = []
    for i in range(len(values)):
        if i + 1 < n:
            out.append(None)
            continue
        seg = values[i - n + 1:i + 1]
        out.append(None if any(v is None for v in seg) else max(seg))
    return out


class PinStopStrategy(NamedTuple):
    """v2 的一次出单（字段与 v1 的 Signal 刻意分开，避免两套口径混用）。"""
    side: str
    regime_i: int          # 站上生命线的那根
    pin_count: int         # 本次是站上之后第几次插针（= 触发阈值）
    trigger_i: int         # 触发插针自己的下标
    confirm_i: int         # 该插针被确认的下标（出单时刻）
    order_from_i: int
    entry_static: float    # 起涨点那根开盘价
    entry_mid: float       # 生命线带中间价（出单时）
    stop_line: float       # EMA200（出单时，之后逐根跟随）
    atr_max: float         # 3×ATR 止盈用的「最大 ATR」（点数）
    band_slope_pct: float  # 生命线倾斜度（诊断：出单时 144 与 169 的斜率差）
    vol_ratio: float


def detect_pin_count(bars: Sequence[Bar], ctx: "Context", p: Params = Params(),
                     side: str = SIDE_LONG,
                     drop: Optional[Dict[str, int]] = None) -> List[PinStopStrategy]:
    """v2 触发：站上生命线 + 倾斜 + 第 N 次插针。

    状态机（逐根，全部只用已收盘数据）：
        ABOVE   close > max(ema144, ema169) 且 ema144、ema169 都在上行（下行镜像）
        BELOW   close < min(ema144, ema169)
        中间带  不改变状态（价格在两条线之间来回不算破也不算出）

    ABOVE 期间每确认一根「向上插针」就 +1；到 pin_count_trigger 出单一次，
    然后计数清零（同一段行情不会连着出两单，要等下一次重新站上）。

    为什么用「站点态」而不是「逐根判定」：用户把 144/169 叫**生命线**，
    语义是「站上去之后就在这段趋势里了」，不是每根都要重新过一遍条件。
    """
    out: List[PinStopStrategy] = []
    n = len(bars)
    if n == 0:
        return out
    lo_line = ctx.band_lo
    hi_line = ctx.band_hi
    trail = ctx.ema_trail
    atr = atr_series(bars, p.atr_n)
    atr_max = rolling_max(atr, p.atr_max_lookback)

    want = SIDE_UP if side == "up" else SIDE_DOWN
    above = False
    regime_i = -1
    count = 0
    fired = False
    pins = {pin.i: pin for pin in find_pins(bars, p)}
    confirm_map: Dict[int, Pin] = {}
    for pin in pins.values():
        if pin.side == want:
            confirm_map.setdefault(pin.confirm_i, pin)

    for i in range(n):
        b = bars[i]
        up_band = max(lo_line[i], hi_line[i])
        dn_band = min(lo_line[i], hi_line[i])
        k = p.band_slope_lookback
        if i >= k:
            if side == "up":
                slope_ok = (lo_line[i] > lo_line[i - k]) and (hi_line[i] > hi_line[i - k])
            else:
                slope_ok = (lo_line[i] < lo_line[i - k]) and (hi_line[i] < hi_line[i - k])
        else:
            slope_ok = False

        # ★ 状态判据（2026-12-13 用户第二次澄清）：
        #   「从 ema50 站上 ema144 和 169 通道开始记录针次数」
        #   —— 计数起点是 **EMA50 与通道的穿越**，不是（上一版的）价格与通道。
        #   这个差别不是细节：价格可以在通道上方来回穿几十次，EMA50 穿过去
        #   只有一次，所以它把「一段趋势」切得粗得多，样本量会掉一个量级。
        #   regime_mode="price_band" 保留旧口径，只为对比，不作默认。
        ref = b.c if p.regime_mode == "price_band" else ctx.ema_slow[i]
        if ref is None:
            continue
        if side == "up":
            if ref < dn_band:
                if above and drop is not None:
                    drop["reset_below_band"] = drop.get("reset_below_band", 0) + 1
                above = False
            elif ref > up_band and slope_ok:
                if not above:
                    above = True
                    regime_i = i
                    count = 0
                    fired = False
        else:
            if ref > up_band:
                if above and drop is not None:
                    drop["reset_below_band"] = drop.get("reset_below_band", 0) + 1
                above = False
            elif ref < dn_band and slope_ok:
                if not above:
                    above = True
                    regime_i = i
                    count = 0
                    fired = False

        if not above or fired:
            continue

        pin = confirm_map.get(i)
        if pin is None:
            continue
        count += 1
        if count < p.pin_count_trigger:
            if drop is not None:
                drop["wait_more_pins"] = drop.get("wait_more_pins", 0) + 1
            continue
        if i + 1 >= n:
            continue
        # 出单时的风控线必须在正确一侧，否则这笔没意义
        line = trail[i]
        if line is None:
            if drop is not None:
                drop["no_stop_line"] = drop.get("no_stop_line", 0) + 1
            continue
        if side == "up" and not (b.c > line):
            if drop is not None:
                drop["stop_wrong_side"] = drop.get("stop_wrong_side", 0) + 1
            continue
        if side == "down" and not (b.c < line):
            if drop is not None:
                drop["stop_wrong_side"] = drop.get("stop_wrong_side", 0) + 1
            continue
        am = atr_max[i]
        if not am:
            if drop is not None:
                drop["no_atr"] = drop.get("no_atr", 0) + 1
            continue
        origin_i, origin_px = leg_origin(bars, pin.i, "up" if side == "up" else "down", p)
        _, ratio = None, 0.0
        _ok, _why, ratio = ctx.volume_gate(i, p)

        if side == "up":
            slope_pct = (lo_line[i] - lo_line[i - k]) / b.c * 100.0 if i >= k else 0.0
        else:
            slope_pct = (b.c and (lo_line[i - k] - lo_line[i]) / b.c * 100.0) if i >= k else 0.0

        out.append(PinStopStrategy(
            side=side, regime_i=regime_i, pin_count=count, trigger_i=pin.i,
            confirm_i=i, order_from_i=i + 1,
            entry_static=origin_px, entry_mid=ctx.band_mid[i],
            stop_line=line, atr_max=am, band_slope_pct=slope_pct,
            vol_ratio=ratio))
        # ★ 一段「站上生命线」只出一次单（fired 标记），不是出完再数 3 根。
        #   两种写法的差别是实测出来的：出完清零会在同一段趋势里连出 3~4 单
        #   （12-12 06:24 那段在 12:48 / 17:33 / 21:33 各出一次，起涨点还越抬越高），
        #   那等于把「第 3 次插针」这个条件重复消费，和用户说的「达到 3 次才开始做」
        #   不是一回事。要复查另一种口径就把 fired 改成 False 清 count。
        fired = True
    return out


# ============================================================ v3 通道内买入
# 2026-12-13 用户第三次澄清（原话）：
#
#   「在一个弱趋势里，3mK线周期，在 EMA144 和 169 通道内买入，EMA144 和 169
#     通道内移动止损，我想不到你统计数据这么大亏钱的理由」
#
# 与前两版的差别：**入场价和止损线都挪进通道内部**。
#
#   v1  起涨点静态单 / 带中间价，止损 3m 或 15m EMA200（在通道下方很远）
#   v2  EMA50 站上通道后数第 3 根针，止损 EMA200
#   v3  价格回踩进 144/169 通道内部买入，止损放在通道下沿（空头是上沿），
#       止损线随通道逐根移动
#
# v3 在结构上是最讲究的一版：止损跟着生命线走，风险口径和趋势定义是同一个东西。
#
# ⚠ 但它有一个先天的算术问题，必须在跑之前就说清，否则结果一定被误读：
#   EMA144 与 EMA169 的间距中位数只有 **0.0347%**，而往返成本是 **0.090%**。
#   止损放在通道另一侧 => 1R ≈ 0.035% => **成本 = 2.6R**。
#   这不是跑出来才知道的，是开跑前就能算死的。所以本工具同时跑
#   「止损放到通道外再加 N 个 ATR」的对照，用来分离「止损太窄」与「信号没优势」。


#: 出场原因码（tools 层与模块层共用一套字符串，不各写一套）
EXIT_TP = "tp"
EXIT_STOP = "stop"
EXIT_TIME = "time"
EXIT_CHAN = "chan"

#: 时间止损的退出原因码（2026-12-13 用户裁决「采用乙」）。
#:
#: 规则：成交后 STALL_BARS 根（15m）收盘时若价格仍停在 144/169 通道内，
#: 说明趋势没有推动、这笔大概率卡在横盘段 —— 市价平掉，不等通道失效。
#:
#: ## 为什么需要它（实测证据，不是直觉）
#:
#: 「成交后 6 根的顺向通道位移」几乎完全决定这笔输赢：位移最小的两档
#: 198 笔合计 -45.6%，最大的两档 199 笔合计 +137.7%；慢组三年 t 值
#: -5.61 / -12.49 / -15.78，快组 +1.86 / +3.08 / +3.20，无一年翻转。
#: 该特征有未来函数（用成交后数据），不能当入场闸，只能用作出场依据。
#:
#: 加上本规则后（15m, wick 0.3xATR, ttl 6, 结构闸；★ 当年那组样本还带着一个
#: 0.15% 的止损下限，该下限于 2026-12-14 随概念一起删除 —— 数字是历史记录，
#: 复现时必须知道这一点）：
#:   基线   n=438 均 +0.1836% 总 +80.4% t=2.60
#:   N=12   n=462 均 +0.1333% 总 +61.6% t=3.61
#:   分年 t：1.43->1.49 / 0.79->1.79 / 2.05->3.28（三年全部改善）
#:   N=9/10/12/15 的 t 都在 3.45~3.61，不挑点。
#: 代价是放弃右尾一部分（总收益 +80.4%->+61.6%），换来逐年可复现。
EXIT_TIME_STALL = "time_stall"

#: 时间止损的观察窗口（根，15m）。12 根 = 3 小时 = 1 天的 1/8。
STALL_BARS = 12


def simulate_exit(bars, band_lo, band_hi, fill_i, entry, stop, side,
                  stall_bars=STALL_BARS, horizon=360):
    """按统一口径走完一笔交易的出场，返回 (exit_i, exit_px, reason)。

    判定顺序（同一根内）：止损 -> 通道失效 -> 时间止损。
    时间止损只在 fill_i + stall_bars 那一根检查一次，条件是「收盘仍在通道内」
    —— 价格已经脱离通道就不平，让它继续走。
    """
    d = 1 if side == "up" else -1
    n = len(bars)
    end = min(fill_i + horizon, n)
    for j in range(fill_i, end):
        x = bars[j]
        lo_j = band_lo[j]
        hi_j = band_hi[j]
        if lo_j is None or hi_j is None:
            continue
        if (side == "up" and x.l <= stop) or (side == "down" and x.h >= stop):
            # 跳空时按开盘价成交（更差），否则按止损价
            px = x.o if d * x.o < d * stop else stop
            return (j, px, EXIT_STOP)
        if (side == "up" and x.c < lo_j) or (side == "down" and x.c > hi_j):
            return (j, x.c, EXIT_CHAN)
        if stall_bars and j == fill_i + stall_bars:
            inside = (x.c >= lo_j) if side == "up" else (x.c <= hi_j)
            if inside:
                return (j, x.c, EXIT_TIME_STALL)
    j = end - 1
    return (j, bars[j].c, EXIT_TIME)


class BandPullback(NamedTuple):
    """v3 的一次出单。"""
    side: str
    regime_i: int          # 进入弱趋势状态的那根
    touch_i: int           # 价格回到通道内的那根
    order_i: int           # 下单根（下一根开盘）
    entry_px: float        # 通道内买入价（做多取通道上沿，回落即成交）
    stop_px: float         # 通道下沿（空头为上沿）
    band_w_pct: float      # 当时通道宽度（%），= 1R 的天然尺度
    atr: float


class BandTrade(NamedTuple):
    side: str
    entry_ts: int
    exit_ts: int
    entry: float
    exit: float
    risk0: float
    risk0_pct: float
    band_w_pct: float
    exit_reason: str
    r_gross: float
    r_net: float
    bars_held: int


def detect_band_pullback(bars: Sequence[Bar], ctx: "Context", p: Params = Params(),
                         side: str = SIDE_LONG,
                         drop: Optional[Dict[str, int]] = None) -> List[BandPullback]:
    """弱趋势 + 回踩通道内买入。

    状态机：
        1. 【弱趋势】ema20 与 ema50 间距在 (0, trend_max_pct] 内，方向对
           （做多要求 ema20 > ema50 但差距 < 1%：有方向、没强度）
        2. 【等回踩】收盘价站在通道上沿之上
        3. 【触发】某根最低价触到通道上沿、但收盘还在通道下沿之上
           -> 在通道上沿挂限价单买入
        4. 【止损】通道下沿，逐根跟随；收盘跌破离场
    """
    out: List[BandPullback] = []
    n = len(bars)
    if n == 0:
        return out
    lo_line, hi_line = ctx.band_lo, ctx.band_hi
    fast, slow = ctx.ema_fast, ctx.ema_slow
    atr = atr_series(bars, p.atr_n)

    armed = False
    regime_i = -1
    for i in range(1, n):
        if not (lo_line[i] and hi_line[i] and fast[i] and slow[i]):
            continue
        b = bars[i]
        up_band = max(lo_line[i], hi_line[i])
        dn_band = min(lo_line[i], hi_line[i])
        width = (up_band - dn_band) / b.c * 100.0
        gap = (fast[i] - slow[i]) / b.c * 100.0

        if side == "up":
            if not (gap > 0 and gap <= p.trend_max_pct):
                armed = False
                continue
            if b.c > up_band:
                if not armed:
                    armed, regime_i = True, i
                continue
            if not armed:
                continue
            if b.l <= up_band and b.c >= dn_band:
                out.append(BandPullback(
                    side=side, regime_i=regime_i, touch_i=i, order_i=i + 1,
                    entry_px=up_band, stop_px=dn_band,
                    band_w_pct=width, atr=atr[i] or 0.0))
                armed = False
        else:
            if not (gap < 0 and -gap <= p.trend_max_pct):
                armed = False
                continue
            if b.c < dn_band:
                if not armed:
                    armed, regime_i = True, i
                continue
            if not armed:
                continue
            if b.h >= dn_band and b.c <= up_band:
                out.append(BandPullback(
                    side=side, regime_i=regime_i, touch_i=i, order_i=i + 1,
                    entry_px=dn_band, stop_px=up_band,
                    band_w_pct=width, atr=atr[i] or 0.0))
                armed = False
    return out


def simulate_band(bars: Sequence[Bar], ctx: "Context",
                  sigs: Sequence[BandPullback], p: Params = Params(),
                  stop_buf_atr: float = 0.0, tp_r: float = 4.0,
                  tp_mode: str = "atr",
                  skip: Optional[Dict[str, int]] = None) -> List[BandTrade]:
    """v3 模拟。stop_buf_atr = 止损放到通道外再加几个 ATR（对照用）。

    出场优先级：同一根里止损与止盈都成立时按**止损**算。
    tp_mode="atr" -> 止盈 = tp_r × ATR；tp_mode="r" -> 止盈 = tp_r × 止损距离。
    """
    out: List[BandTrade] = []
    n = len(bars)
    lo_line, hi_line = ctx.band_lo, ctx.band_hi
    free_from = 0
    for s in sigs:
        d = 1 if s.side == "up" else -1
        if s.order_i < free_from:
            if skip is not None:
                skip["busy"] = skip.get("busy", 0) + 1
            continue
        buf = stop_buf_atr * (s.atr or 0.0)
        fill_i = fill_px = None
        for j in range(s.order_i, min(s.order_i + p.order_ttl_bars, n)):
            if s.side == "up" and bars[j].l <= s.entry_px:
                fill_i, fill_px = j, min(bars[j].o, s.entry_px)
                break
            if s.side == "down" and bars[j].h >= s.entry_px:
                fill_i, fill_px = j, max(bars[j].o, s.entry_px)
                break
        if fill_i is None:
            if skip is not None:
                skip["no_fill"] = skip.get("no_fill", 0) + 1
            free_from = min(s.order_i + p.order_ttl_bars, n)
            continue

        if s.side == "up":
            stop0 = s.stop_px - buf
            risk0 = fill_px - stop0
        else:
            stop0 = s.stop_px + buf
            risk0 = stop0 - fill_px
        if risk0 <= 0:
            if skip is not None:
                skip["stop_wrong_side"] = skip.get("stop_wrong_side", 0) + 1
            free_from = fill_i + 1
            continue
        risk0_pct = risk0 / fill_px * 100.0
        tp = fill_px + d * (tp_r * s.atr if tp_mode == "atr" else tp_r * risk0)

        exit_i = exit_px = reason = None
        for j in range(fill_i, min(fill_i + p.max_hold_bars, n)):
            if not (lo_line[j] and hi_line[j]):
                continue
            line = max(lo_line[j], hi_line[j]) if s.side == "down" else min(lo_line[j], hi_line[j])
            stop_line = line - buf if s.side == "up" else line + buf
            if (s.side == "up" and bars[j].c < stop_line) or \
               (s.side == "down" and bars[j].c > stop_line):
                exit_i, exit_px, reason = j, bars[j].c, EXIT_STOP
                break
            if (s.side == "up" and bars[j].h >= tp) or (s.side == "down" and bars[j].l <= tp):
                exit_i, exit_px, reason = j, tp, EXIT_TP
                break
        if exit_i is None:
            j = min(fill_i + p.max_hold_bars, n) - 1
            exit_i, exit_px, reason = j, bars[j].c, EXIT_TIME

        gross = (exit_px - fill_px) * d
        cost = fill_px * p.cost_pct / 100.0
        out.append(BandTrade(
            side=s.side, entry_ts=bars[fill_i].ts, exit_ts=bars[exit_i].ts,
            entry=fill_px, exit=exit_px, risk0=risk0, risk0_pct=risk0_pct,
            band_w_pct=s.band_w_pct, exit_reason=reason,
            r_gross=gross / risk0, r_net=(gross - cost) / risk0,
            bars_held=exit_i - fill_i))
        free_from = exit_i + 1
    return out
