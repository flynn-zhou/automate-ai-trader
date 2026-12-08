# -*- coding: utf-8 -*-
"""跌破左侧未测试支撑 → 反抽到突破 K 的 X% 挂限价单。

★★ 用户 2026-12-04 四条口径（我逐条问过，不是猜的）：

    ① **「回踩 ema20 不破」= 反抽不过**。做空：价格在 ema20 下方运行，
       某根 K 的 high 冲到 ema20 上（甚至穿过）但**收盘压回下方**，
       并且从那根之后到突破根之前**再没有任何一根收盘站上 ema20**。
       做多镜像。
       ★ 为什么不是「最近 N 根收盘全在 ema20 下方」：金标准 12-03 13:00
         那单用这个口径**不成立** —— 12-02 15:00 收盘 60156.80 在 ema20
         (60119.58) 上方。真正成立的是「09:00 冲到 59593.30 穿过 ema20
         (59574.29)、收 59504.10 被压回，之后 10/11/12 点全在下方」。
    ② **左侧支撑 = 单点**（那个摆动低点的价格），不做区间。
    ③ **回撤比例 retr 与容差 tol 参数化**，不写死 50%。
       ★ 金标准实测：严格 50% 那一单**不成交**（14:00 最高 57611.40，
         需要 57765.75）。要成交至少 7.9% 容差。所以这个值必须由回测决定，
         不许我在这里拍。
    ④ **止损 = 突破 K 的高点**（做空）。价格若又回到突破 K 的起点上方，
       说明「破位」这件事本身不成立 —— 这是最硬的一条认错线。

★★ 另一个必须写死的口径：**左侧支撑必须取「从近到远第一个仍然未被测试的
   摆动低点」**，不是「最近的那个」。

   12-03 13:00 那单：最近的摆动低点是 12-03 07:00 的 58758，但 12:00 的
   低点 58619.90 已经踩穿它 —— 它已不再是「左侧待破的支撑」。用户说的是
   再往左、两天半没被碰过的 **57831**（= 12-01 04:00 的低点）。
   我第一版写成「最近的那个」，结果**用户给的金标准例子直接扫不出来**。
   编码顺序必须是：从近到远遍历 → 跳过已测试的 → 取第一个未测试且
   在突破根收盘价上方（做空）的。
"""

from __future__ import annotations

import bisect
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import structure as _S
# ★ B4：只借家族常量，不借任何判定逻辑（thesis 不反向 import 本模块，无环）。
from . import thesis as T

#: 做空/做多的方向字面量。与 ``pending_plan`` 保持一致（小写）。
UP = "up"
DOWN = "down"

#: 基准形态名（镜像版会在前面加「上涨」/「下跌」）。
KIND = "跌破左侧支撑回撤挂单"
KIND_MIRROR = "突破左侧阻力回撤挂单"

#: 两个周期常量。**必须是具名的**，不许在下面写 `3600000 - 900000` ——
#: 「1h 桶收盘时，最新一根已收盘 15m 是哪个」是这条策略的时钟定义，
#: 一个裸数字没人能看出它在表达什么。
H1_MS = 3_600_000
M15_MS = 900_000

#: ★★ 生产口径（唯一来源）。plan_source 与回测都从这里取，**不许各写一份**。
#:
#: 取值依据：`docs/REPORT-跌破支撑策略-第二轮.md` 的口径行
#: （`retr=0.50 tol=0.20 target=2.0R pivot=3`），其中 `tol` 从 0.10 抬到 0.20
#: 的理由是金标准那一单：严格 50% 不成交（14:00 最高 57611.40，需要 57765.75），
#: 「要成交至少 7.9% 容差」。tol=0.10 会让计划看起来正常但永远填不上。
#:
#: `wait=3`：挂单在突破根之后 3 根 1h 内有效（= 3 小时）。
#: ★ 与引擎的 `PendingParams.horizon_min=90` 不同口径 —— 见
#:   `plan_source._break_support_plans` 里对这一点的显式处理，不要以为它会自动生效。
PRODUCTION = dict(pivot=3, ema_n=20, ema_lookback=24, retr=0.50, tol=0.20,
                  target_r=2.0, wait=3, order_type="LIMIT",
                  adjacent=True, adj_bounce_cap=0.50, adj_amp_ceiling=4.0)


class BreakSupportParams(object):
    """全部可扫参数集中在这里，别散到判断里。"""

    __slots__ = ("pivot", "ema_n", "ema_lookback", "retr", "tol",
                 "big_mult", "big_window", "wait", "target_r",
                 "order_type", "min_risk_pct", "vol_mult", "target_mode",
                 "min_struct_r",
                 "adjacent", "adj_bounce_cap", "adj_amp_ceiling")

    def __init__(self, pivot: int = 3, ema_n: int = 20,
                 ema_lookback: int = 24, retr: float = 0.5,
                 tol: float = 0.10, big_mult: float = 2.0,
                 big_window: int = 24, wait: int = 3,
                 target_r: float = 2.0, order_type: str = "LIMIT",
                 min_risk_pct: float = 0.0, vol_mult: float = 0.0,
                 target_mode: str = "r", min_struct_r: float = 0.5,
                 adjacent: bool = True, adj_bounce_cap: float = 0.5,
                 adj_amp_ceiling: float = 4.0):
        if int(pivot) < 1:
            raise ValueError("pivot 必须 >= 1：%r" % (pivot,))
        if not 0.0 < float(retr) < 1.0:
            raise ValueError("retr 必须在 (0,1) 内：%r" % (retr,))
        if float(tol) < 0.0:
            raise ValueError("tol 不能为负：%r" % (tol,))
        self.pivot = int(pivot)
        self.ema_n = int(ema_n)
        self.ema_lookback = int(ema_lookback)
        self.retr = float(retr)
        self.tol = float(tol)
        self.big_mult = float(big_mult)
        self.big_window = int(big_window)
        self.wait = int(wait)
        self.target_r = float(target_r)
        self.order_type = str(order_type)
        self.min_risk_pct = float(min_risk_pct)
        #: 突破 K 的量能必须 >= 前 big_window 根量能中位数的多少倍。
        #: 0 = 不过滤（默认，保证历史结论不变）。
        self.vol_mult = float(vol_mult)
        #: 止盈口径："r" = target_r × 风险；"structure" = 对侧最近的未破摆动点。
        if str(target_mode) not in ("r", "structure"):
            raise ValueError("target_mode 只能是 r / structure：%r"
                             % (target_mode,))
        self.target_mode = str(target_mode)
        #: 结构位目标离入场太近（< min_struct_r × 风险）时退回 R 倍数口径。
        #: 否则会出现「目标只有 0.1R、手续费就吃掉一半」的档，那种档没有意义。
        self.min_struct_r = float(min_struct_r)
        #: 相邻两根口径（2026-12-09 用户裁定）：允许「破位大K」与「反抽不过」
        #: 落在相邻两根上，而不是必须同一根。True = 与单根口径**并存**（放宽）。
        #: 回测（3018 根 1h）：单根 n=74 净 +0.1047R；本口径 n=24 净 +0.1314R。
        #: 两者 CI 都跨 0，属「不可确认」—— 它补的是形态盲区，不是可确认的边际。
        self.adjacent = bool(adjacent)
        #: 第二根反抽深度的上限，尺子是**两根实体之和**（用户指定）。
        #: 0.5 = 反抽不超过两根实体之和的一半。
        self.adj_bounce_cap = float(adj_bounce_cap)
        #: 第一根振幅上限 = 该值 × 中位振幅。专挑最猛的那根会让回撤挂单价
        #: 离确认K收盘过远（实测中位 0.62% vs 单根 0.29%），wait 内填不上。
        #: 回测里 4.0 是唯一单调改善的一档，且**不会**筛掉 12-08 那个案例
        #: （该根振幅 2.05× 中位，远在门内）。
        self.adj_amp_ceiling = float(adj_amp_ceiling)

    def describe(self) -> Dict[str, Any]:
        return {k: getattr(self, k) for k in self.__slots__}


# ------------------------------------------------------------------ 基础

def ema(values: Sequence[float], n: int) -> List[float]:
    """指数均线。首个值直接取第一个样本（不打折扣，与生产 ema 口径一致）。"""
    if int(n) < 1:
        raise ValueError("ema 周期必须 >= 1")
    k = 2.0 / (float(n) + 1.0)
    out: List[float] = []
    cur = None
    for v in values:
        cur = float(v) if cur is None else (float(v) - cur) * k + cur
        out.append(cur)
    return out


def _ts(b) -> int:
    return int(getattr(b, "ts"))


def _h(b) -> float:
    return float(getattr(b, "h"))


def _l(b) -> float:
    return float(getattr(b, "l"))


def _c(b) -> float:
    return float(getattr(b, "c"))


def _o(b) -> float:
    return float(getattr(b, "o"))


def _v(b) -> float:
    """成交量。缺字段按 0 返回 —— 传了 vol_mult 却没量就当成「没有量」（被过滤掉），
    不许当成「量很大」而放行。"""
    return float(getattr(b, "v", 0.0) or 0.0)


def median_volume(bars: Sequence[Any], i: int, n: int) -> Optional[float]:
    """前 ``n`` 根（不含第 i 根）成交量的中位数。样本不足 3 根返回 None。"""
    a = sorted(_v(bars[k]) for k in range(max(0, i - int(n)), i))
    if len(a) < 3:
        return None
    m = len(a) // 2
    return a[m] if len(a) % 2 else 0.5 * (a[m - 1] + a[m])


def median_amp(bars: Sequence[Any], i: int, n: int) -> Optional[float]:
    """前 ``n`` 根（不含第 i 根）振幅 (h-l) 的中位数。"""
    a = sorted(_h(bars[k]) - _l(bars[k])
               for k in range(max(0, i - int(n)), i))
    if len(a) < 3:
        return None
    m = len(a) // 2
    return a[m] if len(a) % 2 else 0.5 * (a[m - 1] + a[m])


def swing_index(sw: Sequence[Tuple[int, float]],
                ts_list: Sequence[int]) -> Tuple[List[int], List[float]]:
    """把 ``structure.swings`` 的 ``(confirm_ts, value)`` 转成下标 + 值。

    ★ ``confirm_ts`` = 摆动根之后第 ``pivot`` 根的 ts —— 也就是「这根 K 走完
      才敢说它是摆动点」的那个时刻。未测试判定的起点必须用它，不能用摆动根
      本身：摆动根左右那几根本来就含更低点，那是定义的一部分。
    """
    idx: List[int] = []
    val: List[float] = []
    for cts, v in sw:
        j = bisect.bisect_left(ts_list, int(cts))
        if j < len(ts_list) and ts_list[j] == int(cts):
            idx.append(j)
            val.append(float(v))
    return idx, val


def first_untested(sw_idx: Sequence[int], sw_val: Sequence[float],
                   bars: Sequence[Any], i: int, *, below: bool,
                   price: float) -> Optional[Tuple[float, int]]:
    """从近到远找第一个「仍未测试」且在 ``price`` 正确一侧的摆动点。

    ``below=True``（找支撑，做空）：值要 **< price**，且确认之后没有更低点。
    ``below=False``（找阻力，做多）：值要 **> price**，且确认之后没有更高点。

    ★ 顺序是「从近到远逐个检查」，**不是**「取最近那个再检查」。
      两者的差别就是 12-03 13:00 那一单能不能被扫出来（见模块 docstring）。
    """
    k = bisect.bisect_right(sw_idx, i - 1) - 1
    while k >= 0:
        v = float(sw_val[k])
        ok_side = (v < price) if below else (v > price)
        if ok_side:
            start = int(sw_idx[k])
            if below:
                tested = any(_l(bars[x]) < v for x in range(start, i))
            else:
                tested = any(_h(bars[x]) > v for x in range(start, i))
            if not tested:
                return v, start
        k -= 1
    return None


def ema_rejected(bars: Sequence[Any], ema_series: Sequence[float],
                 i: int, lookback: int, *, short: bool) -> Optional[int]:
    """「反抽不过」判定。成立返回那根反抽 K 的下标，否则 None。

    做空（``short=True``）要求：
      · 在 ``[i-lookback, i-1]`` 内存在一根 ``high >= ema`` 且 ``close < ema``
        （冲到均线上/穿过，但收盘压回下方）
      · 取**最后一根**这样的 K，记 j
      · ``j+1 .. i-1`` 每一根都 ``close < ema``（反抽之后没再站上去）
      · 突破前一根 ``close < ema``
    做多完全镜像。
    """
    lo = max(0, i - int(lookback))
    j = None
    for x in range(i - 1, lo - 1, -1):
        if short:
            if _h(bars[x]) >= ema_series[x] and _c(bars[x]) < ema_series[x]:
                j = x
                break
        else:
            if _l(bars[x]) <= ema_series[x] and _c(bars[x]) > ema_series[x]:
                j = x
                break
    if j is None:
        return None
    for x in range(j + 1, i):
        if short:
            if _c(bars[x]) >= ema_series[x]:
                return None          # 反抽之后又站上去了 → 不算「不过」
        else:
            if _c(bars[x]) <= ema_series[x]:
                return None
    if i - 1 >= 0:
        if short and _c(bars[i - 1]) >= ema_series[i - 1]:
            return None
        if (not short) and _c(bars[i - 1]) <= ema_series[i - 1]:
            return None
    return j


# ------------------------------------------------------------------ 探测

def structure_target(short: bool, entry: float, risk: float,
                     low_val: Sequence[float], high_val: Sequence[float],
                     min_struct_r: float):
    '''结构位目标：对侧**最近**的摆动点；太近则返回 None（调用方退回 R 倍数）。

    ★ 抽成独立函数是为了能被单测钉住：这条分支在真实数据上很少触发，
      留在 detect 里就成了「没有测试守着的代码」—— 变异测试一验就露馅
      （我第一版就是这样：2 个变异全部存活）。
    '''
    if risk <= 0:
        return None
    if short:
        cands = [v for v in low_val if v < entry]
        cand = max(cands) if cands else None
        if cand is not None and (entry - cand) >= float(min_struct_r) * risk:
            return float(cand)
        return None
    cands = [v for v in high_val if v > entry]
    cand = min(cands) if cands else None
    if cand is not None and (cand - entry) >= float(min_struct_r) * risk:
        return float(cand)
    return None


def detect(bars: Sequence[Any],
           params: Optional[BreakSupportParams] = None,
           ema_series: Optional[Sequence[float]] = None) -> List[Any]:
    """扫出全部信号，产出 ``pending_plan.Plan`` 列表（做空 + 做多镜像）。

    ★ 返回 Plan 而不是自定义结构：这样臂区/挂单/结算整条生产链路都能复用，
      不需要为这个策略写第二套执行与对账。

    ★ ``ema_series`` 允许外部传入已算好的 EMA 序列，两个用途：
        · 回测时算一次复用，不必每窗口重算；
        · 用**生产真实 ema20 值**做金标准测试 —— EMA 需要预热，58 根的夹具
          自己算出来的 ema20 与生产（2930 根历史）差好几千点，那样测的
          就不是真实的「反抽不过」了。
    """
    p = params or BreakSupportParams()
    n = len(bars)
    if n < max(p.pivot * 2 + 2, p.big_window + 2, p.ema_n + 2):
        return []
    from .pending_plan import Plan, PricePlan      # 延迟导入，避免环

    ts_list = [_ts(b) for b in bars]
    if ema_series is None:
        ema_s = ema([_c(b) for b in bars], p.ema_n)
    else:
        if len(ema_series) != n:
            raise ValueError("ema_series 长度 %d 与 bars 长度 %d 不一致"
                             % (len(ema_series), n))
        ema_s = list(ema_series)
    lows, highs = _S.swings(bars, p.pivot)
    low_idx, low_val = swing_index(lows, ts_list)
    high_idx, high_val = swing_index(highs, ts_list)

    out: List[Any] = []
    start = max(p.pivot, p.big_window, p.ema_n) + 1
    for i in range(start, n):
        b = bars[i]
        rng = _h(b) - _l(b)
        if rng <= 0:
            continue
        med = median_amp(bars, i, p.big_window)
        if not med or rng < p.big_mult * med:
            continue                       # 必须是大 K
        # 量能过滤（默认关）：突破要有人跟，否则是无人区里的一根假突破。
        # ★ 为什么用中位数而不是均值：单根巨量会把均值抬起来，于是被过滤后
        #   剩下的恰好就是本来就会被大 K 条件选中的样本 —— 那是自我重复。
        # ★ 量比**总是**算出来并记进证据（它是个测量值），过滤只在
        #   vol_mult > 0 时才用。否则「有量/无量的分桶分析」永远拿不到数，
        #   而那正是判断「量能到底有没有信息」的唯一办法。
        vol_rel = 0.0
        vmed = median_volume(bars, i, p.big_window)
        if vmed:
            vol_rel = _v(b) / vmed
        if p.vol_mult > 0:
            if not vmed:
                continue                   # 没有量能基准 → 无法证明「有人跟」，不放行
            if vol_rel < p.vol_mult:
                continue
        for short in (True, False):
            # ★★ 参照价必须是**突破前一根的收盘价**，不是突破根的收盘价。
            #    做空时被跌破的支撑在突破根收盘价的**上方**（57831 > 56795.80），
            #    拿突破根收盘价当参照会把唯一正确的支撑筛掉 —— 我第一版就是
            #    这么写的，金标准直接返回空表。语义上正确的是：
            #    「突破之前价格在支撑上方、突破之后收盘到了支撑下方」。
            ref = _c(bars[i - 1]) if i >= 1 else _o(b)
            sup = first_untested(low_idx, low_val, bars, i, below=True,
                                 price=ref) if short else \
                first_untested(high_idx, high_val, bars, i, below=False,
                               price=ref)
            if sup is None:
                continue
            level_v, _cfg = sup
            # 收盘必须真的越过去（影线破不算破）
            if short and not (_c(b) < level_v):
                continue
            if (not short) and not (_c(b) > level_v):
                continue
            if ema_rejected(bars, ema_s, i, p.ema_lookback,
                            short=short) is None:
                continue
            # 挂单：从突破 K 的极值往回撤 retr 比例
            if short:
                entry = _l(b) + rng * p.retr
                stop = _h(b)
                risk = stop - entry
            else:
                entry = _h(b) - rng * p.retr
                stop = _l(b)
                risk = entry - stop
            if risk <= 0:
                continue
            if p.min_risk_pct > 0 and risk / entry * 100.0 < p.min_risk_pct:
                continue
            target = (entry - p.target_r * risk) if short else \
                     (entry + p.target_r * risk)
            target_from = "r_multiple"
            # 结构位目标（默认关）：止盈放在**对侧最近的未破摆动点**上。
            # 为什么值得一试：R 倍数是按「风险距离」外推的几何量，与真实
            # 阻力/支撑无关；而震荡里价格经常在结构位停下，提前或永远到不了。
            # ★ 太近的结构位没有意义（0.1R 的目标，手续费就吃掉一半），
            #   离入场不足 min_struct_r × 风险时退回 R 倍数口径。
            if p.target_mode == "structure":
                st = structure_target(short, entry, risk, low_val, high_val,
                                      p.min_struct_r)
                if st is not None:
                    target = float(st)
                    target_from = "structure"
            pp = PricePlan(
                order_price=float(entry), stop_price=float(stop),
                target_price=float(target), stop_distance=float(risk),
                h1_amp=float(rng), amp5=float(med), used_wide=False,
                cost_win_points=0.0, cost_loss_points=0.0,
                cost_win_r=0.0, cost_loss_r=0.0, net_win_r=p.target_r,
                net_loss_r=-1.0, breakeven_win_rate=0.0,
                evidence={"pricing": "break_support",
                          "stop_from": "breakout_bar_extreme",
                          "target_from": target_from,
                          "vol_rel": float(vol_rel),
                          "support_level": float(level_v),
                          "breakout_range": float(rng),
                          "median_amp": float(med),
                          "ema20": float(ema_s[i]),
                          "retr": p.retr, "tol": p.tol,
                          "target_r": p.target_r})
            kind = KIND if short else KIND_MIRROR
            out.append(Plan(
                kind=kind,
                direction=DOWN if short else UP,
                order_type=p.order_type,
                bar_index=int(i),
                bar_ts=int(_ts(b)),
                order_price=float(entry),
                stop_price=float(stop),
                target_price=float(target),
                bar_space="1h",
                evidence=dict(pp.evidence, price_plan=pp,
                              wait_bars=p.wait,
                              retr_abs=float(rng * p.tol)),
                # ★★ 2026-12-08 修（A2）：`claim_ts` / `claim_on_entry` 原来
                #   是 `None` + `True`，等于把声明时刻解析成**突破那根 1h 的
                #   开盘时刻**（`pending_plan` 的 `effective_claim_ts = claim_ts
                #   or bar_ts`），而 `claim_on_entry=True` 又让引擎去比 `cur5`。
                #
                #   事实链：`bars_1h` 只写已收盘桶 → 这根 1h 在
                #   `bar_ts + 1h` 之前根本不存在；而引擎比的是 5m/15m 时钟。
                #   两者相差 ≥45 分钟，**永不相等**，于是全部落进
                #   `clock_mismatch`，日志上写作「历史计划」—— 看起来像
                #   「全历史扫描的正常产物」，实际是「一条也挂不出去」。
                #   生产实证：76 条 `pending_theses` 里本形态 **0 条**。
                #
                #   修法：声明时刻 = 「这根 1h 收盘时，最新一根已收盘 15m
                #   的开盘 ts」= `bar_ts + 1h - 15m`。那一刻 1h 桶刚发布、
                #   15m 序列刚走到 `bar_ts+45m`，两个时钟严格重合。
                #
                #   `claim_on_entry=False`：这个形态的决策单位是 15m
                #   （入场可能是 5m，但状态机按 15m 推进），不是 5m。
                claim_ts=int(_ts(b)) + H1_MS - M15_MS,
                claim_on_entry=False,
                # ★ B4（2026-12-08 审计）：原来手写 "break_support"，未登记在
                #   `thesis.FAMILIES` 里 → 任何 `family == FAMILY_TREND` 的判断
                #   都会静默漏掉它。它的语义是趋势延续（大 K 顺向打穿左侧支撑/
                #   压力后回撤挂单），所以登记成 FAMILY_TREND。当前行为等价，
                #   改的是「不让第三个值存在」。
                family=T.FAMILY_TREND))
    # 相邻两根口径（并集）：单根命中照旧，只在两条判据分落相邻两根时补一条。
    if p.adjacent:
        out.extend(_detect_adjacent(bars, p, ema_s, ts_list,
                                    low_idx, low_val, high_idx, high_val,
                                    set((int(x.bar_ts), str(x.direction))
                                        for x in out)))
    return out


def _detect_adjacent(bars, p, ema_s, ts_list, low_idx, low_val,
                     high_idx, high_val, seen):
    """「大K」与「反抽不过」允许落在**相邻两根**上（用户 2026-12-09 裁定）。

    现行单根口径要求同一根 1h 同时满足两条判据。实测 12-08 22:00 那根
    「大K ✓ 反抽 ✗」、23:00 那根「反抽 ✓ 大K ✗」，于是两边都不成立、
    一条单也挂不出去。两条判据存在结构性矛盾：崩得最猛的那根，前一根
    通常还在均线上方；等反抽成立时，中位振幅已被崩盘那根抬高，下一根
    很难再算「大K」。

    本函数只在**第一根是破位大K、第二根是反抽不过**时补一条计划；
    单根口径原样保留 —— 用户说的是「允许落在相邻两根」= 放宽，不是替换。

    ★ `bar_ts` 取**第二根**（确认K），不是第一根。理由：只有第二根收盘，
      「反抽不过」才成立；而 `fill_at` 从 `bar_ts` 的**下一根**开始找成交
      —— 取第一根的 ts 会让成交搜索覆盖到第二根本身，那是前视。

    ★ `adj_bounce_cap` 的尺子是**两根实体之和**（用户指定），不是第一根
      振幅。两种读法只在第二根收成反向实体时才分叉。

    ★ `adj_amp_ceiling`：第一根振幅不得超过「中位振幅 × 该值」。这是
      机制修正，不是拟合 —— 第一根越猛，回撤挂单价离确认K收盘越远，
      `wait` 小时内的成交概率越低。回测里这是唯一单调有效的一轴。
    """
    from .pending_plan import Plan, PricePlan
    out: List[Any] = []
    n = len(bars)
    start = max(p.pivot, p.big_window, p.ema_n) + 2
    for i in range(start, n):
        j = i - 1
        b1 = bars[j]
        b2 = bars[i]
        rng1 = _h(b1) - _l(b1)
        if rng1 <= 0:
            continue
        med = median_amp(bars, j, p.big_window)
        if not med or rng1 < p.big_mult * med:
            continue                      # 第一根必须是大 K
        if rng1 > p.adj_amp_ceiling * med:
            continue                      # 太猛：挂单价会飞到 wait 内填不到的位置
        vol_rel = 0.0
        vmed = median_volume(bars, j, p.big_window)
        if vmed:
            vol_rel = _v(b1) / vmed
        if p.vol_mult > 0 and (not vmed or vol_rel < p.vol_mult):
            continue
        ref = _c(bars[j - 1]) if j >= 1 else _o(b1)
        for short in (True, False):
            sup = first_untested(low_idx, low_val, bars, j, below=True,
                                 price=ref) if short else \
                first_untested(high_idx, high_val, bars, j, below=False,
                               price=ref)
            if sup is None:
                continue
            level_v, _cfg = sup
            # 收盘必须真的越过去（影线破不算破），判据落在**第一根**上
            if short and not (_c(b1) < level_v):
                continue
            if (not short) and not (_c(b1) > level_v):
                continue
            # 反抽不过：判据落在**第二根**上（ema_rejected 内部会校验
            # 前一根收盘已在均线另一侧，正好把两根绑成一对）
            if ema_rejected(bars, ema_s, i, p.ema_lookback, short=short) is None:
                continue
            # 用户加的限制：第二根反抽不超过**两根实体之和**的指定比例
            depth = (_h(b2) - _l(b1)) if short else (_h(b1) - _l(b2))
            base = abs(_c(b1) - _o(b1)) + abs(_c(b2) - _o(b2))
            if base <= 0:
                continue
            if depth > p.adj_bounce_cap * base:
                continue
            # 入场/止损/目标仍然全部基于**第一根**（破位那根）
            if short:
                entry = _l(b1) + rng1 * p.retr
                stop = _h(b1)
                risk = stop - entry
            else:
                entry = _h(b1) - rng1 * p.retr
                stop = _l(b1)
                risk = entry - stop
            if risk <= 0:
                continue
            if p.min_risk_pct > 0 and risk / entry * 100.0 < p.min_risk_pct:
                continue
            dirn = DOWN if short else UP
            if (int(_ts(b2)), str(dirn)) in seen:
                continue          # 单根口径已在同一根上出过同向计划，不许重复
            target = (entry - p.target_r * risk) if short else \
                     (entry + p.target_r * risk)
            target_from = "r_multiple"
            if p.target_mode == "structure":
                st = structure_target(short, entry, risk, low_val, high_val,
                                      p.min_struct_r)
                if st is not None:
                    target = float(st)
                    target_from = "structure"
            pp = PricePlan(
                order_price=float(entry), stop_price=float(stop),
                target_price=float(target), stop_distance=float(risk),
                h1_amp=float(rng1), amp5=float(med), used_wide=False,
                cost_win_points=0.0, cost_loss_points=0.0,
                cost_win_r=0.0, cost_loss_r=0.0, net_win_r=p.target_r,
                net_loss_r=-1.0, breakeven_win_rate=0.0,
                evidence={"pricing": "break_support_adjacent",
                          "stop_from": "breakout_bar_extreme",
                          "target_from": target_from,
                          "vol_rel": float(vol_rel),
                          "support_level": float(level_v),
                          "breakout_range": float(rng1),
                          "median_amp": float(med),
                          "ema20": float(ema_s[i]),
                          "retr": p.retr, "tol": p.tol,
                          "target_r": p.target_r,
                          "bounce_cap": float(p.adj_bounce_cap),
                          "bounce_depth": float(depth),
                          "bounce_base": float(base),
                          "amp_ceiling": float(p.adj_amp_ceiling)})
            out.append(Plan(
                kind=KIND if short else KIND_MIRROR,
                direction=dirn,
                order_type=p.order_type,
                bar_index=int(i),
                bar_ts=int(_ts(b2)),
                order_price=float(entry),
                stop_price=float(stop),
                target_price=float(target),
                bar_space="1h",
                evidence=dict(pp.evidence, price_plan=pp,
                              wait_bars=p.wait,
                              retr_abs=float(rng1 * p.tol)),
                claim_ts=int(_ts(b2)) + H1_MS - M15_MS,
                claim_on_entry=False,
                family=T.FAMILY_TREND))
            seen.add((int(_ts(b2)), str(dirn)))
    return out


def fill_at(plan: Any, bars: Sequence[Any], params=None):
    """限价单是否在 ``wait`` 根内成交。返回 ``(成交根下标, 成交价)`` 或 ``None``。

    ★★ 成交价必须取**真实可得的价**，不许直接返回挂单价。

       容差 ``tol`` 的含义是「差一点也算到」—— 那就等于**接受一个更差的价**。
       做空挂卖单在 ``level``：价格冲上 ``level`` 才会按 ``level`` 成交；
       若只冲到 ``level - band``，你能拿到的最好价格就是那根 K 的**最高价**，
       而不是 ``level``。

       我第一版两者都返回 ``level``。后果极其严重：``retr=0.85, tol=0.40``
       时挂单价在突破 K 的 85% 位置、容差覆盖到 45% 位置，于是「成交」记在
       从未触及的高价上，止损又在突破 K 高点（只有 0.15×振幅），
       结果 87.2% 胜率、毛 +2.49R、t=+11.47 —— **好到不真实就是有 bug**。
       这是纯粹的前视：在跌势里假装在高位卖出。修正后容差只会让成交价变差。
    """
    p = params or BreakSupportParams()
    ts_list = [_ts(b) for b in bars]
    i = bisect.bisect_left(ts_list, int(plan.bar_ts))
    if i >= len(bars):
        return None
    ev = getattr(plan, "evidence", None) or {}
    rng = float(ev.get("breakout_range") or 0.0)
    band = rng * float(ev.get("tol", p.tol))
    level = float(plan.order_price)
    short = str(plan.direction).lower() == DOWN
    wait = int(ev.get("wait_bars", p.wait))
    for j in range(i + 1, min(len(bars), i + 1 + wait)):
        if short:
            if _h(bars[j]) >= level:
                return j, level                  # 真到过挂单价
            if _h(bars[j]) >= level - band:
                return j, _h(bars[j])            # 容差内：按当根最高价成交
        else:
            if _l(bars[j]) <= level:
                return j, level
            if _l(bars[j]) <= level + band:
                return j, _l(bars[j])            # 容差内：按当根最低价成交
    return None


def fill_check(plan: Any, bars: Sequence[Any], params=None) -> Optional[int]:
    """只看「有没有成交」，返回成交根下标。成交价请用 :func:`fill_at`。"""
    got = fill_at(plan, bars, params)
    return None if got is None else got[0]
