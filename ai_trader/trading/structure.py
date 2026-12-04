"""左侧结构位：15m 摆动点（swing low / swing high）。

用户口径（2026-12-04）：
    「结构位就是左侧低点，比如 ABCD 四段上涨，A 上涨 B 回调 C 上涨 D 回调，
      我们买在 D 点，结构位低点就是 B 点，D 价格大于 B。有的可能就是做点
      最低结构，那么就没有左侧结构低点。」
    「算结构位是 15m，虽然入场可能是 5m 或其他周期。」

★ 为什么单开一个模块（而不是塞进 `pending_plan.py`）：

    这个判据**不只在挂单路径用**。回测（`tools/bt_structural_r.py`）、
    口径审计（`bt_params`）都必须拿到**同一个**结构位，否则又是
    「同一事实两个来源」—— 回测说 4R、实盘说 2R，而两边都不报错。

★ 「已确认」的定义（本模块最容易被写错的一条）：

    摆动点 i 要等到 i+pivot 那根**也收盘**才能确认 —— 因为那时才知道
    「它右边 pivot 根都不更低/不更高」。所以：

        确认时刻 confirm_ts = bars[i + pivot].ts

    调用方**只能用 confirm_ts <= 决策时刻**的点。拿未确认的点去定价，等于
    用未来数据（i+pivot 那根还没收盘时就知道了「右边不会破」）。
    `swings()` 直接返回 `(confirm_ts, price)`，把「什么时候才知道」和
    「值是多少」绑在一起，调用方没法把它们拆开用错。

★ 为什么返回的是 confirm_ts 而不是 i 的 ts：

    如果返回 i 的 ts，调用方自然会按「i 早于决策时刻」来筛 —— 那是错的，
    i 的 ts 早于决策时刻不代表右边 pivot 根已经收盘。返回 confirm_ts
    让正确用法成为**唯一**用法。

Python 3.9，无第三方依赖。
"""

from typing import Any, List, Optional, Sequence, Tuple, Union

#: 摆动点确认窗口（左右各几根）。三根 = 在 15m 上左右各 45 分钟。
#: ★ 做成参数而不是魔数：调它会改变每一个形态的 R，必须能被回测扫。
PIVOT_DEFAULT = 3

#: `_Bar` 兼容层：真实 bar 有 `.ts/.h/.l`，测试也可以直接给 (ts, high, low)。
_BarLike = Union[Any, Tuple[int, float, float]]


def _ts(bar: _BarLike) -> int:
    return int(bar[0]) if isinstance(bar, (tuple, list)) else int(bar.ts)


def _high(bar: _BarLike) -> float:
    return float(bar[1]) if isinstance(bar, (tuple, list)) else float(bar.h)


def _low(bar: _BarLike) -> float:
    return float(bar[2]) if isinstance(bar, (tuple, list)) else float(bar.l)


def swings(bars: Sequence[_BarLike], pivot: int = PIVOT_DEFAULT,
           ) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    """扫出全部摆动低点/高点。返回 `((confirm_ts, low), ...)`、`((confirm_ts, high), ...)`。

    ★ 边界：`i` 只在 `[pivot, len(bars)-pivot)` 内取。这样 `i+pivot` 一定存在，
      不会出现「右边还没走出来就当成已确认」。

    ★ 相等怎么算：用 `<=` / `>=`（低点可以并列、高点可以并列）。
      用严格 `<` 会漏掉平台底 —— 而平台底恰恰是最常见的结构位形态。
    """
    p = int(pivot)
    if p < 1:
        raise ValueError("pivot 必须 >= 1（窗口为 0 时每根都是摆动点）: %r" % pivot)

    lows: List[Tuple[int, float]] = []
    highs: List[Tuple[int, float]] = []
    n = len(bars)
    for i in range(p, n - p):
        lo = _low(bars[i])
        hi = _high(bars[i])
        left_lo = [_low(bars[i - j]) for j in range(1, p + 1)]
        right_lo = [_low(bars[i + j]) for j in range(1, p + 1)]
        left_hi = [_high(bars[i - j]) for j in range(1, p + 1)]
        right_hi = [_high(bars[i + j]) for j in range(1, p + 1)]
        if all(lo <= x for x in left_lo + right_lo):
            lows.append((_ts(bars[i + p]), lo))
        if all(hi >= x for x in left_hi + right_hi):
            highs.append((_ts(bars[i + p]), hi))
    return lows, highs


def _nearest(swings_list: Sequence[Tuple[int, float]], cutoff_ts: int,
             price: float, *, below: bool) -> Optional[float]:
    """已确认（`confirm_ts <= cutoff_ts`）且满足方向条件的**最近**一个摆动点。

    ★ 「最近」按确认时刻排序，不按价格排序。

      为什么：按价格排会挑到「离得最远的那个低点」—— 那正好是止损最宽、
      仓位最小的选择，等于每次都用最没意义的那个点。用户要的是
      「D 的左边最近那个回调低点 B」，那就是按时间最近的已确认点。

    ★ 最近那个不满足方向条件时返回 None，而**不是继续往左找**。

      为什么：继续往左找会拿到一个早已被跌破的旧结构位。ABCD 里 D 高于 B
      是结构成立的前提；如果最近的摆动低点在入场价**上方**，说明价格已经
      跌破了最近的支撑，那个「结构」不成立了。宁可返回 None（调用方退回
      纯波动率口径），也不要拿一个失效的旧点凑数。
    """
    for confirm_ts, value in reversed(swings_list):
        if confirm_ts > cutoff_ts:
            continue                      # 决策时刻还不知道它成立
        if below and value < price:
            return value
        if not below and value > price:
            return value
        return None
    return None


def left_structure_low(bars: Sequence[_BarLike], cutoff_ts: int, price: float,
                       pivot: int = PIVOT_DEFAULT,
                       swings_list: Optional[Tuple[
                           Sequence[Tuple[int, float]],
                           Sequence[Tuple[int, float]]]] = None
                       ) -> Optional[float]:
    """入场价**下方**最近的已确认摆动低点（做多的结构止损参照）。

    ``swings_list`` 允许调用方传入**预先算好的** ``swings(bars, pivot)`` 结果。
    ★★ 这个参数不是优化装饰，是生产必需：``swings()`` 是 O(全部 15m 根)，
       而生产每轮要判 1000+ 条计划 × 两个方向 × 高低两侧。不传缓存时
       单轮约 4400 万次迭代，会把 asyncio 事件循环饿死 ——
       2026-12-05 上线后就是这么把账户 REST 轮询拖到连续 600 秒无响应的
       （POLL_STALE），最终被 systemd SIGKILL。缓存后是 O(log n)。
    """
    lows, _ = (swings_list if swings_list is not None
               else swings(bars, pivot))
    return _nearest(lows, int(cutoff_ts), float(price), below=True)


def left_structure_high(bars: Sequence[_BarLike], cutoff_ts: int, price: float,
                        pivot: int = PIVOT_DEFAULT,
                        swings_list: Optional[Tuple[
                            Sequence[Tuple[int, float]],
                            Sequence[Tuple[int, float]]]] = None
                        ) -> Optional[float]:
    """入场价**上方**最近的已确认摆动高点（做多的结构止盈参照）。

    ``swings_list`` 语义见 ``left_structure_low``。
    """
    _, highs = (swings_list if swings_list is not None
                else swings(bars, pivot))
    return _nearest(highs, int(cutoff_ts), float(price), below=False)
