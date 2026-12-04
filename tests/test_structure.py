# -*- coding: utf-8 -*-
"""左侧结构位（15m 摆动点）的单元测试。

★ 这一组测试钉的是「什么时候才知道一个摆动点成立」，不是「哪个数最小」。
  拿未确认的点去定价等于用未来数据 —— 那是回测最典型的一类假阳性来源。
"""

import pytest

from ai_trader.trading import structure as S


def _b(ts, high, low):
    """测试专用最小 bar：只带检测需要的三个字段。"""
    return (int(ts), float(high), float(low))


def _make(bars_hl, step=900000, t0=1000000):
    """把 [(high, low), ...] 展开成带 ts 的 bar 列表。"""
    return [_b(t0 + i * step, hl[0], hl[1]) for i, hl in enumerate(bars_hl)]


# --------------------------------------------------------------- swings 基本


def test_摆动低点在右边pivot根收盘后才确认():
    """i 的摆动低点，确认时刻是 bars[i+pivot] 的 ts，不是 bars[i] 的 ts。"""
    bars = _make([
        (10.0, 9.0), (10.0, 9.0), (10.0, 9.0),
        (10.0, 5.0),                      # i=3：摆动低点 5.0
        (10.0, 9.0), (10.0, 9.0), (10.0, 9.0),
    ])
    lows, _ = S.swings(bars, pivot=3)
    assert len(lows) == 1
    assert lows[0][1] == 5.0
    assert lows[0][0] == bars[6][0], "确认时刻必须是 i+pivot 那根的 ts"


def test_确认时刻之前不得使用该摆动点():
    """决策时刻落在确认之前 → 拿不到（不许用未来数据）。"""
    bars = _make([
        (10.0, 9.0), (10.0, 9.0), (10.0, 9.0),
        (10.0, 5.0),
        (10.0, 9.0), (10.0, 9.0), (10.0, 9.0),
    ])
    # 恰好在确认那一刻：可以用（那根刚刚收盘）
    assert S.left_structure_low(bars, bars[6][0], 8.0, pivot=3) == 5.0
    # 差一根不能用 —— 那时右边还没走完，「右边不破」还是猜的
    early = bars[:6]
    assert S.left_structure_low(early, early[-1][0], 8.0, pivot=3) is None


def test_平台底_并列低点也要算结构位():
    """相等用 <= 而不是 <，否则平台底（最常见的结构形态）全被漏掉。"""
    bars = _make([
        (10.0, 9.0), (10.0, 9.0), (10.0, 9.0),
        (10.0, 5.0), (10.0, 5.0), (10.0, 5.0),   # 平台底
        (10.0, 9.0), (10.0, 9.0), (10.0, 9.0),
    ])
    lows, _ = S.swings(bars, pivot=3)
    assert lows, "平台底必须被识别成摆动低点"
    assert min(v for _, v in lows) == 5.0


def test_pivot为零必须报错不能静默():
    """窗口为 0 时每根都是摆动点 —— 等于没有过滤，必须拒绝而不是照做。"""
    with pytest.raises(ValueError):
        S.swings(_make([(10.0, 9.0)]), pivot=0)
    with pytest.raises(ValueError):
        S.swings(_make([(10.0, 9.0)]), pivot=-1)


# --------------------------------------------------------------- ABCD 场景
# 只用 pivot=2 做场景测试，让夹具一眼能数出「左右各两根」。

def _abcd_bull():
    """A 上涨 → B 回调 → C 上涨 → D 回调（买在 D）。

    索引:  0     1     2(B)  3     4     5     6(C)  7(D)  8     9    10    11    12
    """
    return _make([
        (128.0, 120.0),   # 0
        (130.0, 122.0),   # 1  A 上涨
        (126.0, 115.0),   # 2  B 回调 → 结构低点 115（确认于 4）
        (124.0, 118.0),   # 3
        (122.0, 116.0),   # 4
        (135.0, 120.0),   # 5  C 上涨
        (145.0, 130.0),   # 6  C 顶 → 结构高点 145（确认于 8）
        (140.0, 132.0),   # 7  D 回调，我们买在这附近
        (138.0, 134.0),   # 8
        (136.0, 135.0),   # 9  决策时刻
        (142.0, 136.0),   # 10
        (146.0, 140.0),   # 11
        (150.0, 145.0),   # 12
    ])


def test_ABCD_做多_结构低点取B点():
    """用户口径：买在 D，结构位低点就是 B —— 不是 A 的起点。"""
    bars = _abcd_bull()
    low = S.left_structure_low(bars, bars[9][0], 134.0, pivot=2)
    assert low == 115.0, "必须是 B 那个回调低点"


def test_ABCD_做多_结构高点取C顶():
    """做多的止盈参照是 D **上方**最近的已确认摆动高点（C 的顶）。"""
    bars = _abcd_bull()
    high = S.left_structure_high(bars, bars[9][0], 134.0, pivot=2)
    assert high == 145.0


def test_ABCD_做多_结构位早于入场必须已确认():
    """如果 C 顶还没确认（决策在索引 7），止盈结构位必须取不到 C 顶。"""
    bars = _abcd_bull()
    high = S.left_structure_high(bars, bars[7][0], 134.0, pivot=2)
    assert high != 145.0, "C 顶要到索引 8 才确认，索引 7 时还不知道"


def test_下跌镜像_结构高点在上方_结构低点在下方():
    """做空是严格镜像：止损看上方最近摆动高点，止盈看下方最近摆动低点。"""
    bars = _make([
        (120.0, 112.0),   # 0
        (118.0, 110.0),   # 1  A 下跌
        (125.0, 112.0),   # 2  B 反弹 → 结构高点 125（确认于 4）
        (124.0, 118.0),   # 3
        (122.0, 116.0),   # 4
        (118.0, 108.0),   # 5  C 下跌
        (110.0, 100.0),   # 6  C 底 → 结构低点 100（确认于 8）
        (112.0, 105.0),   # 7  D 反弹，我们空在这附近
        (109.0, 107.0),   # 8
        (106.0, 102.0),   # 9  决策时刻
        (103.0, 99.0),    # 10
    ])
    cutoff = bars[9][0]
    assert S.left_structure_high(bars, cutoff, 107.5, pivot=2) == 125.0
    assert S.left_structure_low(bars, cutoff, 107.5, pivot=2) == 100.0


def test_最近那个摆动点不在正确一侧时返回None_不许往左翻旧账():
    """价格已跌破最近的摆动低点 → 那个结构失效，返回 None 而不是找更早的。"""
    bars = _make([
        (10.0, 8.0),
        (10.0, 9.5),          # 最近的摆动低点 9.5
        (10.0, 9.8),
    ])
    # 入场价 9.0 低于最近的摆动低点 9.5 → 结构已破
    assert S.left_structure_low(bars, bars[-1][0], 9.0, pivot=1) is None


def test_查不到任何结构位时返回None而不是零():
    """返回 0/负数会被下游当成「止损距离 0」直接除零，必须是 None。"""
    # 高低点都单调下降 → 没有任何一根「左右两边都不更低/不更高」
    bars = _make([(9.0 - i, 8.0 - i) for i in range(8)])
    assert S.left_structure_low(bars, bars[-1][0], 9.5, pivot=2) is None
    assert S.left_structure_high(bars, bars[-1][0], 9.5, pivot=2) is None


def test_空序列不炸():
    assert S.swings([], pivot=3) == ([], [])
    assert S.left_structure_low([], 0, 1.0, pivot=3) is None
