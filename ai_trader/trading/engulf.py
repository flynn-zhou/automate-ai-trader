# -*- coding: utf-8 -*-
"""15m反包K（单档限价）—— 独立于原有「窗口闸」三条形态。

★ 策略名：**15m反包K**（`KIND_ENGULF`）。规格见
  `docs/SPEC-15m反包K策略.md`；本模块是它的唯一实现。

这是什么
--------

15m 上出现**实体反包**（前一根阴、当根阳，且当根实体**包住**前一根实体），
并且满足三道背景/强度闸时，挂**一张**限价单吃回调：

    入场   实体 90% 位置（= 开盘 + 0.9 × 实体）
    止损   反包K 最低点 − 1 tick
    止盈   入场 + 0.6 × **振幅**（振幅 = 最高 − 最低）
    1R     系统口径 = 入场 − 止损（真实亏钱距离）
    R      用户口径 = **振幅**（止盈基数的单位）

★★★ 两个 R 已定案，不要重新讨论（权威定义见 `sizing.py` 模块 docstring）
---------------------------------------------------------------------

  A. 系统 R = 入场 − 止损。用于**定仓 / 记 PnL / net_r / 费-R**。
  B. 用户 R = 振幅 = 最高 − 最低。**只**用于本模块的止盈基数。

  换算（实测中位）：`0.6 × 振幅 ≈ 0.71 × 止损距离`。
  所以本策略的止盈兑现时，`net_r`（止损口径）读到约 **+0.71R**；
  回测里「净 +0.333R」也是同一个口径，可以直接与其它策略比。

  为什么止盈必须用振幅：入场是限价在实体 90% 位置，比收盘价靠下。
  若用止损距离当止盈基数，等于「因为买得便宜所以目标也压近」。

★ 止盈基数是**振幅**，不是「收盘 − 最低」。
  这是 2026-11-26 用户当面纠正的口径错位：

    「止盈1R的R不是止损距离啊，是最低点到最高点！反包K振幅300点…
      你不能因为我们在更好的位置买到了，就缩短止盈距离」

  旧实现用 `r1 = c - l`（收盘−最低），中位只有 138 点，而振幅中位 178 点 ——
  目标一直被定近了约 22%。已改为 `amp = h - l`。

三道闸分别解决什么问题
----------------------

毛期望为正、净期望为负，死因是手续费。三个改动按贡献排序：

① **背景闸（G3）**：价格必须在 `ema50@15m` **之上 ≥ 0.6%**。
   这是本轮最大单项收益。用户最初的假设是「只在下跌趋势里做上涨反包」，
   数据**否决**了它（下跌趋势毛值 −0.057R，反而更差），真结构是
   「价格站在中期均线之上」——距 ema50 分档是单调的：

       < −1.0%  毛 −0.035R      −0.3~+0.3%（贴均线）毛 −0.142R  ← 最差
       +0.3~+1.0% 毛 +0.069R     > +1.0%           毛 +0.224R

② **收盘强度闸（G4）**：`上影 ≤ 0.20 × 振幅`，即收盘价必须落在
   这根K最上面的 20%。**这是唯一有强区分力的形态特征**，且与波动率无关：

       特征                    大亏组中位   盈利组中位
       上影占振幅              0.238       0.145     ← 最强
       实体占振幅              0.580       0.664
       近20根区间高度          1467        1412      ← 无区分力
       距 ema50（%）           0.871       0.881     ← 无区分力

   含义：反包K 冲到高点却收不回去 = 大亏来源。波动率完全不含这个信息。

③ **振幅下限（G2）**：`振幅 ≥ 180 点`。同时满足可行性 ——
   止损距离中位 0.364%，刚好越过 0.200% 的保证金可行性下限。

回测证据（本地 183.9 天 15m K 库，`tools/_final_local.py`）
----------------------------------------------------------

    形态+背景过滤后候选 119 根（0.65 根/天）
    通过全部闸并成交     64 笔（0.35 笔/天）
    胜率 84.4%   单笔净 +0.311R ± 0.084   大亏(<−0.8R) 16%
    前半段 +0.274R / 后半段 +0.330R
    含成本：滑点 2bp −0.009R，资金费 −0.001R

★ 必须知道的四个限制（写在这里，防止后来者把它当成"已证明赚钱"）：

  1. **三个参数都是尖峰**：入场 0.9（0.85→+0.302 / 0.95→+0.149）、
     上影 0.20（0.15→+0.267 / 0.25→+0.168）、止盈 0.6（0.5→+0.236 /
     0.7→+0.161）。邻域都明显劣化 → 有数据窥探成分。
  2. **样本小**：n=64，其中 10 笔大亏。去掉最好的 2 笔数字会明显变化。
     服务器 202 天数据里 11-08 之后那 18 天**尚未验证**。
  3. **高胜率很脆弱**：84.4% 建立在「限价单精确成交在 o+0.9×body」和
     「限价止盈精确成交」两个回测假设上。实盘成交率不足则胜率会崩。
  4. **最坏单笔 −1.72R**（跳空穿越止损单）。任何结构都改不了它，
     只有交易所侧 STOP_MARKET + 控制单笔风险能兜。

被数据否决、**不要重新引入**的四个想法
--------------------------------------

  · 「振幅 × 2 止盈」：净 −0.194R。倍数越大胜率越低、大亏越多。
  · 「按近期波动率差异化 R 倍数」：点数相关 +0.172 但 R 倍数相关只有 +0.049
    —— 振幅本身就是波动率度量，再乘一次是重复计算。
  · 「移动保本止损」：期望 +0.094→+0.040，且**挡不住最坏情况**
    （最差恒为 −1.72R，跳空直接越过保本单位）。
  · 「分批止盈留仓博 2R+」：全部劣于全仓一次平掉（−0.006 ~ −0.149R）。
    能走到 2×振幅的只有 9.9%，养不起留仓。

为什么单独一个模块、而不是加进 `pending_plan.detect_all`
-------------------------------------------------------

`detect_all` 里三条形态都强制过**开仓窗口闸**（`WINDOW_GATE`），而反包是
**无背景**的价格形态，不需要窗口。硬塞进去要么放开窗口闸（那会让原有三条
形态的计划数暴涨，正是历史上踩过的坑），要么写一堆 `if kind == ...` 分支。

所以这里独立实现，在 `plan_source.plans()` 里**追加**在 `detect_all` 之后。
对已上线的 VOL-1 三条形态**零改动、零回归**。

★ 单档意味着一条信号产出**一条** Plan（旧版是三档三条）。
  `RISK_SCALE = 1/len(TRANCHE_LEVELS) = 1.0`，引擎按它反推档数 → 手数兜底
  自动走「单笔」口径（0.03/100U），不需要给引擎加分支。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import pending_plan as P
from . import thesis as T

#: 形态名。**不要**加「下跌/上涨」前缀 —— 它是纯价格形态，与背景方向无关；
#: 加上前缀会被 `_variant_name` 当成镜像版改名，统计表会分不清。
KIND_ENGULF = "15m反包K"

# ---------------------------------------------------------------- 核心参数
#: 入场位置：实体的 90%。★ 数据最优（0.85→+0.302R，0.95→+0.149R）。
#:
#: 0.9 = 要求价格从收盘小幅回抽约 0.1×实体 才成交。比 0.8 档更靠近收盘价，
#: 成交率更高（117/119 → 119/119 候选），且是唯一三段切分全正的入场位。
ENTRY_BODY_RATIO = 0.90

#: 止盈倍数：**以振幅为单位**。0.6×振幅 在真实 R 口径下约 0.71R。
TARGET_AMP_MULTIPLE = 0.60

#: 单档。保留 `TRANCHE_*` 元组结构，让引擎的「档数 = 1/risk_scale」自动成立。
TRANCHE_LEVELS: Tuple[float, ...] = (ENTRY_BODY_RATIO,)
TRANCHE_TARGETS: Tuple[float, ...] = (TARGET_AMP_MULTIPLE,)

#: 每档承担的风险占比。单档 → 1.0（不再摊分）。
RISK_SCALE = 1.0 / float(len(TRANCHE_LEVELS))

#: G2 振幅下限（点）。同时满足保证金可行性（止损中位 0.364% > 0.200% 下限）。
MIN_AMPLITUDE_PTS = 180.0

#: G4 收盘强度：上影占振幅的上限。★ 本轮核心发现，见模块 docstring。
MAX_UP_SHADOW = 0.20

#: G5 可选：反包K振幅 ÷ 被包线振幅的上限。
#: 数据支持 `1.5`（净 +0.246R，三段全正，大亏 23%）—— 对应客户最早的
#: 「振幅不能超过被包线的 50%」直觉。但会把 n 从 64 降到约 45，
#: 所以**默认关闭**，等做多版本跑稳后再评估。
MAX_AMP_RATIO: Optional[float] = None

#: G3 背景线：`ema50@15m`（唯一来源是 thesis 的常量，不在这里写字面量）。
REGIME_LINE_KEY: str = T.TREND_SLOW_KEY

#: G3 阈值：上一根收盘价必须在 ema50 之上这么多 %。
REGIME_MIN_DISTANCE_PCT = 0.6

#: 1R 至少要等于几倍往返手续费。
MIN_R_COST_MULT = 6.0

#: 往返手续费率：入场限价 maker 0.02% + 出场**限价** maker 0.02%。
#:
#: ★ 这是本策略**预期路径**的费率（止盈走限价单）。
#:   止损被打时出场是 taker（往返 0.0007），那一笔会更贵 ——
#:   回测里已按「止盈 maker / 止损 taker」分别计费，净 +0.311R 是含这笔的。
ROUND_TRIP_FEE = 0.0002 + 0.0002

#: 止损被打时的往返费率（taker 出场）。只用于文档与回测对照，不进闸门。
ROUND_TRIP_FEE_TAKER = 0.0002 + 0.0005

#: 波动率近期性窗口。★ **已从闸门移除**（数据未验证），保留常量供实验。
VOL_WIN = 20
VOL_RECENT = 10

#: 止损距最低点几个 tick。
STOP_TICKS = 1.0

#: 声明那根 K 属于哪条序列。
BAR_SPACE = "15m"


def _check_tranches() -> None:
    """import 时校验档位配置自洽 —— 配置错位会让风险敞口静默翻倍。"""
    if len(TRANCHE_LEVELS) != len(TRANCHE_TARGETS):
        raise ValueError("TRANCHE_LEVELS 与 TRANCHE_TARGETS 长度必须相同")
    if not all(0.0 < lv < 2.0 for lv in TRANCHE_LEVELS):
        raise ValueError("档位必须在 (0,2) 开区间内：%r" % (TRANCHE_LEVELS,))
    if len(set(TRANCHE_LEVELS)) != len(TRANCHE_LEVELS):
        raise ValueError("档位不能重复：%r" % (TRANCHE_LEVELS,))
    if not all(t > 0 for t in TRANCHE_TARGETS):
        raise ValueError("止盈倍数必须为正：%r" % (TRANCHE_TARGETS,))


_check_tranches()


def risk_scale_for(kind: Any) -> float:
    """这条计划的手数要乘的风险系数。**唯一来源**。

    单档策略恒返回 1.0；引擎按 `tranches = 1 / risk_scale` 反推档数，
    于是手数兜底自动走「单笔」口径（0.03/100U），不需要引擎加分支。

    Args:
        kind: `Plan.kind` 或 `Thesis.kind`。给 ``None`` / 其它形态 → 1.0。
    """
    return float(RISK_SCALE) if kind == KIND_ENGULF else 1.0


# ---------------------------------------------------------------- 形态判定
#: 判「今开 vs 前收」时允许的量化误差（tick 的倍数）。
#:
#: ★★ 2026-12-04 修：c4 原来是**严格比较** `cur.o <= prev.c`，没有任何容差。
#:
#:   而 BTC 的 tick 是 0.1，`cur.o − prev.c` 在真实数据里退化到 tick 网格：
#:   生产库 20202 根 15m（05-08 ~ 12-04）实测
#:     == 0   : 10605 根（52.5%）
#:     ±0.1   : 9348 根（46.3%）
#:     > 0.2  : 只有几百根
#:   `|差|` 的 p50/p75/p90 都 ≤ 0.10 —— 也就是说 c4 有一半情况下
#:   是在判「边界那一笔成交是涨了一档还是跌了一档」，**不是在判有没有跳空**。
#:
#:   实测量化后果（前阴 + 当阳 + c3 已满足、仅 c4 失败的那批）：626 根，
#:   其中 **612 根（97.8%）差值恰好是 1 tick**，只有 14 根是 2~9 tick。
#:   最典型的一根：前收 79586.2、今开 79586.3 —— 差 0.1 点，在 79,586 上
#:   是 0.00013%，任何图表上一像素都不到，却被判「不是吞没」。
#:
#:   ★ 还有一个更隐蔽的坑：**浮点减法**。
#:     `79586.3 - 79586.2 = 0.10000000000582076609`，因此
#:     `diff <= 0.1` 对这些根判 **False**。第一版度量脚本没有 epsilon 时
#:     只救回 373 根（59.6%），加了 epsilon 才露出真值 612 根（97.8%）。
#:     所以容差必须连 `_EPS` 一起用，否则「加了 1 tick 容差」这件事
#:     会有一半不生效，而且不报错。
#:
#: 为什么取 1 tick 而不是更多：1 tick 是**量化单位本身**，
#: 语义就是「开盘价等于前收（允许一档量化误差）」。
#: 再往上（0.5 点 = 5 tick）会把 9 根真实小跳空也放进来，
#: 那是改形态定义，不是修量化误差。
OPEN_GAP_TICKS = 1.0

#: 浮点比较的 epsilon。见 `OPEN_GAP_TICKS` 的说明。
_EPS = 1e-9

#: 默认 tick（BTCUSDT 永续）。调用方有 `PendingParams.tick_size` 时优先用它 ——
#: 口径只能有一个来源，这里的常量只是没有配置时的兜底。
_TICK_DEFAULT = 0.1


def _tick_of(params=None) -> float:
    """取 tick：配置优先，兜底 `_TICK_DEFAULT`。永不返回 0/负（那会让容差失效）。"""
    try:
        if params is not None:
            t = float(getattr(params, "tick_size", 0.0) or 0.0)
            if t > 0:
                return t
    except (TypeError, ValueError):
        pass
    return float(_TICK_DEFAULT)


def _gap_tol(params=None) -> float:
    """c4 / c4' 的容差（价格单位）= OPEN_GAP_TICKS × tick + epsilon。"""
    return OPEN_GAP_TICKS * _tick_of(params) + _EPS


def is_up_engulfing(prev: Any, cur: Any, params: Any = None) -> bool:
    """实体反包（做多）：前一根阴、当根阳，且当根实体**包住**前一根实体。

    ★★ 用 `<=` / `>=` 而不是 `<` / `>`。

      连续市场里「今开 == 前一根收盘」是**常态**，不是例外。用严格不等号
      会把下面这两根标准反包全部漏掉（实测由用户人工核对发现）：

          11-25 22:45  前收 57357.3  今开 57357.3  ← 相等
          11-26 09:00  前收 60496.0  今开 60496.0  ← 相等

      判定条件（四条缺一不可）：
        1. 前一根收 < 开（阴）
        2. 当根  收 > 开（阳）
        3. 当根  收 >= 前一根开（向上吃穿上沿）
        4. 当根  开 <= 前一根收 + 容差（向下吃穿下沿）

    ★★ 2026-12-04：第 4 条加了 `OPEN_GAP_TICKS` 容差。

      这条以前是**绝对**比较，而价格是量化到 0.1 的 —— 于是它有一半情况
      在判「±1 档噪声」，把 612 根（占本该成立的反包的 97.8% 的那部分）
      肉眼完美的反包判成了「不是吞没」。详见 `OPEN_GAP_TICKS` 的注释。

    Args:
        params: 可选，用来取 `tick_size`。不给就用 `_TICK_DEFAULT`。
    """
    return (float(prev.c) < float(prev.o)
            and float(cur.c) > float(cur.o)
            and float(cur.c) >= float(prev.o)
            and float(cur.o) <= float(prev.c) + _gap_tol(params))


def is_down_engulfing(prev: Any, cur: Any, params: Any = None) -> bool:
    """实体反包（做空）：镜像。

    ★ 毛值对称成立（做空 +0.236R vs 做多 +0.232R），但净值 ≈ 0
      （+0.006R ± 0.119），样本外换符号（−0.022 / +0.025）→ 暂不启用。
    ★ 2026-12-04：c4' 同样加了容差，与做多严格镜像（否则两侧口径不一致）。
    """
    return (float(prev.c) > float(prev.o)
            and float(cur.c) < float(cur.o)
            and float(cur.c) <= float(prev.o)
            and float(cur.o) >= float(prev.c) - _gap_tol(params))


# ---------------------------------------------------------------- 度量
def amplitude(bar: Any) -> float:
    """振幅 = 最高 − 最低。★ 本策略的「R」单位（用户口径）。"""
    return float(bar.h) - float(bar.l)


def up_shadow_ratio(bar: Any) -> float:
    """上影占振幅的比例 = (高 − 收) / 振幅。★ G4 的判据。

    振幅为 0（一字板）时返回 1.0 = **不通过**（无法判断收盘强度，
    宁可不出单 —— 这也是「没有波动率就不用这个策略」的口径）。
    """
    amp = amplitude(bar)
    if amp <= 0:
        return 1.0
    return (float(bar.h) - float(bar.c)) / amp


def down_shadow_ratio(bar: Any) -> float:
    """下影占振幅的比例 = (收 − 低) / 振幅。★ 做空方向的镜像 G4。

    做多要求「上影短」= 收在高位（多头掌控收盘）；
    做空镜像要求「下影短」= 收在低位（空头掌控收盘）。

    振幅为 0 时返回 1.0 = **不通过**（无法判断收盘强度，宁可不出单）。
    """
    amp = amplitude(bar)
    if amp <= 0:
        return 1.0
    return (float(bar.c) - float(bar.l)) / amp


def amp_ratio(prev: Any, cur: Any) -> float:
    """反包K 振幅 ÷ 被包线振幅。被包线振幅为 0 时返回 inf = 不通过。"""
    pamp = amplitude(prev)
    if pamp <= 0:
        return float("inf")
    return amplitude(cur) / pamp


def amplitude_ok(bar: Any, minimum: float = MIN_AMPLITUDE_PTS) -> bool:
    """G2 振幅下限。"""
    return amplitude(bar) >= float(minimum)


def closed_strong_ok(bar: Any, max_shadow: float = MAX_UP_SHADOW) -> bool:
    """G4 收盘强度：上影不超过振幅的 `max_shadow`。"""
    return up_shadow_ratio(bar) <= float(max_shadow)


def amp_ratio_ok(prev: Any, cur: Any,
                 limit: Optional[float] = MAX_AMP_RATIO) -> bool:
    """G5 反包K 振幅相对被包线的上限。`limit is None` → 恒通过（默认关闭）。"""
    if limit is None:
        return True
    return amp_ratio(prev, cur) <= float(limit)


def regime_distance_pct(prev_close: float, line_price: float) -> float:
    """上一根收盘价相对背景线的百分比距离。正 = 在均线之上。"""
    if line_price <= 0:
        return float("-inf")
    return (float(prev_close) - float(line_price)) / float(line_price) * 100.0


def regime_ok(ctx: P.PlanContext, i: int,
              min_pct: float = REGIME_MIN_DISTANCE_PCT,
              line_key: str = REGIME_LINE_KEY,
              direction: str = "UP"
              ) -> Tuple[Optional[bool], float]:
    """G3 背景闸：上一根**已收盘**的收盘价必须在背景线**同向** ≥ `min_pct`%。

    做多：价格在均线**之上** ≥ min_pct（顺势回调后的反包）
    做空：价格在均线**之下** ≤ −min_pct（顺势反弹后的反包）

    ★ 2026-11-28：做空方向按用户要求打开。判据是做多的镜像，
      不是另定一个阈值 —— 对称才可比。

    ★ 取的是 **i−1 根**（`prev`）而不是 i 根 —— i 根的均线值需要 i 根
      **收盘后**才算得出来，用它就是未来函数。

    Returns:
        ``(ok, distance_pct)``。背景线取不到时返回 ``(None, nan)`` ——
        调用方必须据此**拒绝**（fail-closed），不允许静默放行。
    """
    bars = ctx.bars15
    if i - 1 < 0 or i - 1 >= len(bars):
        return None, float("nan")
    prev = bars[i - 1]
    line = ctx.book.at(line_key, int(prev.ts) + _space_ms(BAR_SPACE)) if ctx.book else None
    if line is None:
        return None, float("nan")
    dist = regime_distance_pct(float(prev.c), float(line.price))
    if str(direction).upper() == "DOWN":
        return (dist <= -float(min_pct)), dist
    return (dist >= float(min_pct)), dist


def _space_ms(space: str) -> int:
    return {"15m": 900_000, "5m": 300_000, "1h": 3_600_000}.get(
        str(space), 900_000)


def vol_recency_ok(bars: Sequence[Any], i: int,
                   win: int = VOL_WIN,
                   recent: int = VOL_RECENT) -> bool:
    """波动率近期性：近 `win` 根里**最大的那根振幅**必须出现在最近 `recent` 根内。

    ★★ **已从出单闸门移除**（2026-11-26）。原因：本轮全部验证
      （n=64 / 净 +0.311R）都是在**不带这道闸**的条件下跑出来的；
      把它留在闸门里会让实现与回测口径不一致。

      函数保留是因为它是一条有独立语义的纯判定，将来若要重新评估
      「波动率扩张是否新鲜」可以直接复用，不必重写。

      判据是**最大振幅所在的位置**，不是「分位数阈值比较」：第一版写成
      「排序取分位当阈值，最近 N 根里有没有振幅 >= 阈值」，结果退化成
      几乎恒真的过滤器（通过率 76.3%）。
    """
    lo = max(0, int(i) - int(win) + 1)
    if int(i) - lo + 1 < win:
        return False
    amps = [float(bars[k].h) - float(bars[k].l) for k in range(lo, int(i) + 1)]
    if not amps or max(amps) <= 0:
        return False
    idx_max = lo + amps.index(max(amps))
    r0 = int(i) - int(recent) + 1
    return idx_max >= r0


def r_cost_ok(price: float, r_points: float,
              mult: float = MIN_R_COST_MULT,
              fee: float = ROUND_TRIP_FEE) -> bool:
    """① 1R 是否至少是 `mult` 倍往返手续费。

    ★ 费率用 **maker 往返 0.0004**（止盈走限价单 = 预期路径）。

      代价：止损被打时实际是 taker（0.0007），那笔更贵。我们**不**用贵的
      那一侧设闸，因为止损是少数情形，用它会误杀大量合规信号。

      当前这条闸实际上被 G2（振幅 ≥ 180 点）覆盖：
      0.0004 × 6 × 60950 ≈ 146 点 < 180。保留它是为了防未来的价格区间
      （价格越高，固定手续费折算的点数越大，届时它会变成有效闸）。
    """
    if price <= 0 or r_points <= 0:
        return False
    return float(r_points) >= float(mult) * float(price) * float(fee)


# ---------------------------------------------------------------- 定价
def _tick(params: Optional[P.PendingParams]) -> float:
    t = float(getattr(params, "tick_size", 0.0) or 0.0)
    return t if t > 0 else 0.1


def tranche_prices(bar: Any, params: Optional[P.PendingParams] = None,
                   direction: str = "UP") -> List[Dict[str, float]]:
    """把一根反包K 拆成 ``(档位, 挂单价, 止损, 止盈, 振幅)``。单档 → 一条。

    做多口径（`bar` 必须是阳线，即 `c > o`）：

        振幅   = 最高 − 最低                    ← 止盈基数（用户口径的 R）
        止损   = 最低点 − 1 tick
        挂单   = 开盘 + 0.9 × 实体
        止盈   = 挂单 + 0.6 × 振幅

    做空口径（`direction=DOWN`，`bar` 必须是阴线，即 `c < o`）——**完全镜像**：

        振幅   = 最高 − 最低                    ← 同一个量，不取反
        止损   = 最高点 + 1 tick                ← 上方的尖
        挂单   = 开盘 − 0.9 × |实体|            ← 实体 90% 位置的限价卖单
        止盈   = 挂单 − 0.6 × 振幅

    ★ 2026-11-28 用户要求打开做空，并明确「标记打开原因是我要求，
      但回测数据很差」。所以这里是**按做多口径镜像**实现的，
      没有另外调参——镜像本身才是可比的，改参数会让"回测很差"
      分不清是形态问题还是调参问题。

    ★ 返回的 `amp` 是**振幅**；旧版的 `r1`（= 收盘 − 最低）已废弃。
      两者中位差 22%，用错会让止盈一直定近，而且不会报错。
    """
    o, h, l, c = (float(bar.o), float(bar.h),
                  float(bar.l), float(bar.c))
    body = c - o
    amp = h - l
    if amp <= 0:
        return []
    tick = _tick(params)
    out = []
    if str(direction).upper() == "DOWN":
        if -body <= 0:          # 必须是阴线（实体向下）
            return []
        stop = h + STOP_TICKS * tick
        for level, mult in zip(TRANCHE_LEVELS, TRANCHE_TARGETS):
            # level=0.9 → 从开盘往下走实体 90%（更靠近最低点 = 更好的卖价）
            entry = o - float(level) * (-body)
            target = entry - float(mult) * amp
            out.append({"level": float(level), "amp_mult": float(mult),
                        "entry": entry, "stop": stop, "target": target,
                        "amp": amp, "tick": tick})
        return out
    if body <= 0:               # 做多需要阳线
        return []
    stop = l - STOP_TICKS * tick
    for level, mult in zip(TRANCHE_LEVELS, TRANCHE_TARGETS):
        entry = o + float(level) * body
        target = entry + float(mult) * amp
        out.append({"level": float(level), "amp_mult": float(mult),
                    "entry": entry, "stop": stop, "target": target,
                    "amp": amp, "tick": tick})
    return out


# ---------------------------------------------------------------- 产出计划
def detect_engulf(i: int, ctx: P.PlanContext,
                  params: Optional[P.PendingParams] = None,
                  direction: str = T.UP) -> Tuple[List[P.Plan], str]:
    """在第 `i` 根 15m 上产出反包单档计划。返回 ``(plans, why)``。

    **两个方向都支持**（2026-11-28 用户要求打开做空）：
      · `T.UP`   做多：阳线反包阴线，价格在 ema50@15m **上方** ≥0.6%
      · `T.DOWN` 做空：阴线反包阳线，价格在 ema50@15m **下方** ≤−0.6%

    ★★ 打开原因：**用户要求**。原文档（SPEC-15m反包K策略 §5.7 X7）
      记录做空「暂不启用」：毛值对称（+0.236R vs +0.232R）但净值≈0
      （+0.006R ± 0.119）、样本外换符号（−0.022 / +0.025）。
      用户 2026-11-28 明确指示打开并回测，且预判「回测数据很差」。
      所以这里的实现**严格镜像做多口径、不另调参** —— 改动参数会让
      "回测很差"这件事分不清是形态本身的问题还是调参的问题。

    ``why`` 是**未成立原因**（项目纪律：禁止静默过滤）。成立时为空串。

    闸门顺序即统计口径，改动会让 `stats` 的分布变化 ——
    顺序按「成本最低的判定在前」：形态 → 形态特征 → 背景 → 成本。
    """
    bars = ctx.bars15
    n = len(bars)
    if i < 1 or i >= n:
        return [], "no_bar"
    prev, cur = bars[i - 1], bars[i]
    up = str(direction).upper() != "DOWN"
    # G1 形态
    #
    # ★★ 2026-12-04：`no_engulf` 拆成 4 个原因码。
    #
    #   在这之前，四种**完全不同**的前因共用一个 `no_engulf`：
    #     ① 前一根根本不是阴线           —— 这根 K 连方向翻转都不是
    #     ② 前阴但当根不是阳线           —— 同上
    #     ③ 红→绿但收盘没吃穿前开        —— 形态真的不成立
    #     ④ 红→绿、吃穿了、只因开盘比前收高一档 —— **量化误判**（见 OPEN_GAP_TICKS）
    #
    #   生产实测（20202 根 15m）：① 9932 根、② 10289 根、③ 2612 根、④ 626 根。
    #   前两类合计 74.3%，它们和真·形态失败混在同一个计数器里，
    #   于是那个数字**永远解释不了** —— 看到「90% 卡在无吞没形态」
    #   只能得出「探测器坏了」，而其实探测器工作正常，
    #   只是 90% 的 K 线本来就不是吞没 K（这是基率，不是故障）。
    #
    #   另一个口径问题也记在这里（**未改**）：
    #   `no_engulf` 的分母是「全部 15m K × 方向」（生产两向各约 20200
    #   ≈ 15m 总根数），不是「候选信号数」。所以 90% 这个比例本身没有意义。
    # ★★ 2026-12-08 修（A3）：这里原来是 `params = getattr(ctx, "params", None)`，
    #   把**形参 params 直接覆盖掉**了。而 `PlanContext` 根本没有 `params` 字段
    #   （`__dataclass_fields__` 里没有它），所以结果恒为 None —— 调用方传进来的
    #   params 被静默丢弃。
    #
    #   后果：`_gap_tol(params)` 与 `tranche_prices(cur, params)` 全部吃兜底
    #   `tick = 0.1`。BTC 的 tick 恰好是 0.1，所以线上完全看不出来；
    #   换成 ETH（tick 0.01）止损会多让 0.09，c4 的缺口容差放大 10 倍。
    #   `plan_source.py` 里那段「必须传 params，否则对别的品种就错」的注释
    #   因此一直没有生效。
    #
    #   修法：**形参优先**，ctx 只作兜底（现在恒 None，但保留是为了将来
    #   `PlanContext` 真的挂上 params 时不会又反过来盖掉形参）。
    if params is None:
        params = getattr(ctx, "params", None)
    if up:
        c1 = float(prev.c) < float(prev.o)
        c2 = float(cur.c) > float(cur.o)
        c3 = float(cur.c) >= float(prev.o)
        c4 = float(cur.o) <= float(prev.c) + _gap_tol(params)
    else:
        c1 = float(prev.c) > float(prev.o)
        c2 = float(cur.c) < float(cur.o)
        c3 = float(cur.c) <= float(prev.o)
        c4 = float(cur.o) >= float(prev.c) - _gap_tol(params)
    if not (c1 and c2 and c3 and c4):
        if not c1:
            return [], ("prev_not_yin" if up else "prev_not_yang")
        if not c2:
            return [], ("cur_not_yang" if up else "cur_not_yin")
        if not c3:
            return [], "close_not_through_prev_open"
        return [], "open_gap_over_tick"
    # G2 振幅下限（两向同口径）
    if not amplitude_ok(cur, MIN_AMPLITUDE_PTS):
        return [], "amp_too_small"
    # G4 收盘强度：做多看"上影短"，做空镜像看"下影短"
    if up:
        if not closed_strong_ok(cur, MAX_UP_SHADOW):
            return [], "up_shadow_too_long"
    else:
        if down_shadow_ratio(cur) > MAX_UP_SHADOW:
            return [], "down_shadow_too_long"
    # G5 相对被包线振幅（默认关闭）
    if not amp_ratio_ok(prev, cur, MAX_AMP_RATIO):
        return [], "amp_ratio_too_large"
    # G3 背景：做多在背景线之上，做空在之下（镜像）
    regime, dist = regime_ok(ctx, i, direction=direction)
    if regime is None:
        # ★ 背景线取不到 → 拒绝（fail-closed），并把原因写出去。
        #   静默放行等于在缺数据的行情里裸奔，而这条闸是本策略最大的单项收益。
        return [], "regime_line_missing"
    if not regime:
        return [], ("regime_not_up" if up else "regime_not_down")
    # 成本闸
    amp = amplitude(cur)
    if not r_cost_ok(float(cur.c), amp):
        return [], "r_too_small_vs_fee"
    prices = tranche_prices(cur, params, direction=direction)
    if not prices:
        return [], "bad_bar"
    plans: List[P.Plan] = []
    for t in prices:
        plan = P.Plan(
            kind=KIND_ENGULF,
            direction=T.UP if up else T.DOWN,
            order_type=T.ORDER_LIMIT,
            bar_index=int(i),
            bar_ts=int(cur.ts),
            order_price=float(t["entry"]),
            stop_price=float(t["stop"]),
            target_price=float(t["target"]),
            bar_space=BAR_SPACE,
            # 反包是**反转族**（大跌抄底做多），失效判据只看止损价。
            family=T.FAMILY_REVERSAL,
            claim_ts=0,          # 0 = 用 bar_ts
            claim_on_entry=False,  # 15m 收盘声明
            evidence={
                "pattern": "entity_engulfing_15m",
                "tranche_level": t["level"],
                # ★ 止盈基数是振幅（用户口径的 R），不是收盘−最低。
                "target_amp_multiple": t["amp_mult"],
                "amp_points": t["amp"],
                "up_shadow": up_shadow_ratio(cur),
                "down_shadow": down_shadow_ratio(cur),
                "direction": "UP" if up else "DOWN",
                "enabled_by_user": True,
                "reason": "2026-11-28 用户要求打开做空（原文档记录净值≈0）",
                "amp_ratio": amp_ratio(prev, cur),
                "regime_line": REGIME_LINE_KEY,
                "regime_distance_pct": dist,
                "regime_min_pct": REGIME_MIN_DISTANCE_PCT,
                # ★★ 必填：`to_thesis()` 用 `stop_distance` 算挂单期的
                #    **跑偏撤销距离**（`stale_distance = stop_distance x
                #    stale_stop_mult`）。漏了它 → stale_distance = 0 →
                #    「挂单期跑偏永不撤销」，计划一直挂着直到 horizon 过期，
                #    价格早就跑掉了还照价成交。这是 2026-11-17 修过的同一个洞，
                #    别再漏第三次。
                #
                #    口径：**价格点数**（abs(挂单价 - 止损价)），不是百分比。
                "stop_distance": abs(float(t["entry"]) - float(t["stop"])),
                "r_cost_mult": MIN_R_COST_MULT,
                "round_trip_fee": ROUND_TRIP_FEE,
                # ★★ 生产安全红线：引擎按这个系数摊风险。
                #    单档恒 1.0，但字段必须留着 —— 引擎靠它反推档数。
                "risk_scale": RISK_SCALE,
                "prev_bar": {"o": float(prev.o), "h": float(prev.h),
                             "l": float(prev.l), "c": float(prev.c)},
            })
        plan.validate(ref_price=float(cur.c))
        plans.append(plan)
    return plans, ""


def detect(ctx: P.PlanContext,
           params: Optional[P.PendingParams] = None,
           direction: Optional[str] = None
           ) -> Tuple[List[P.Plan], Dict[str, int]]:
    """扫全 15m 序列，返回 ``(计划列表, 未成立原因计数)``。

    Args:
        direction: ``None`` = **两个方向都跑**（做多 + 做空镜像）。
            2026-11-28 用户要求打开做空后改成这个默认值。
            传 ``"UP"``/``"DOWN"`` 则只跑一个方向（回测做 A/B 用）。

    ★ 不去重：单档，同一根 K 每个方向只出一条；跨根去重由引擎的
      `_pending_harvest`（按 `claim_ts == 当前15m`）负责。
      ★ 注意两个方向各自去重：同一根 K 不可能同时是阳线反包和阴线反包，
        所以不会重复出单（`is_up_engulfing` 与 `is_down_engulfing` 互斥）。
    """
    plans: List[P.Plan] = []
    stats: Dict[str, int] = {}
    bars = ctx.bars15 or []
    if direction is None:
        dirs = (T.UP, T.DOWN)
    else:
        dirs = (direction,)
    for d in dirs:
        # ★ 2026-12-17：从 i=1 起（i=0 没有前一根，detect_engulf 必然返回
        #   `no_bar`；从 0 起扫会让 scan_stats 每轮恒出现一条误导性的
        #   `15m反包K:no_bar: 1`，看起来像「没有 K 线」，其实只是首根跳过）。
        for i in range(1, len(bars)):
            sub, why = detect_engulf(i, ctx, params, d)
            key = "%s:%s" % (KIND_ENGULF, why or "ok")
            if d == T.DOWN:
                key = "%s:空:%s" % (KIND_ENGULF, why or "ok")
            stats[key] = stats.get(key, 0) + 1
            plans.extend(sub)
    return plans, stats
