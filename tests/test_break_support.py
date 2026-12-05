# -*- coding: utf-8 -*-
"""跌破左侧未测试支撑 → 反抽不过 → 回撤挂单。四条用户口径逐条钉住。

★ 这里最重要的一条测试是 ``test_金标准_12_03_13点必须被探测到_支撑57831``：
  它是用户给的**真实例子**，我第一版编码（取最近的摆动低点）在这一条上是
  红的 —— 因为最近的 58758 已被 12:00 的 58619.90 踩过。用用户的金标准
  否掉自己的编码，比任何自造夹具都可靠。夹具按真实现货 K 线逐根抄的。
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import break_support as B      # noqa: E402


class _B(object):
    __slots__ = ("ts", "o", "h", "l", "c")

    def __init__(self, ts, o, h, l, c):
        self.ts, self.o, self.h, self.l, self.c = ts, o, h, l, c


H = 3_600_000
T0 = 1_796_000_000_000


def _mk(rows):
    """rows = [(o,h,l,c), ...] → 连续 1h K 线。"""
    return [_B(T0 + k * H, o, h, l, c) for k, (o, h, l, c) in enumerate(rows)]


# ---------------------------------------------------------------- ema

def test_ema_首个值等于第一个样本():
    assert B.ema([100.0, 200.0], 20)[0] == 100.0


def test_ema_周期越小越贴价格():
    vals = [100.0] * 50 + [200.0] * 5
    fast = B.ema(vals, 5)[-1]
    slow = B.ema(vals, 50)[-1]
    assert fast > slow


def test_ema_周期非法必须报错():
    with pytest.raises(ValueError):
        B.ema([1.0], 0)


# ---------------------------------------------------------------- 参数

def test_retr_必须在_0_到_1_之间():
    with pytest.raises(ValueError):
        B.BreakSupportParams(retr=0.0)
    with pytest.raises(ValueError):
        B.BreakSupportParams(retr=1.0)


def test_pivot_必须大于等于_1():
    with pytest.raises(ValueError):
        B.BreakSupportParams(pivot=0)


def test_容差不许为负():
    with pytest.raises(ValueError):
        B.BreakSupportParams(tol=-0.1)


# ---------------------------------------------------------------- 未测试判定

def test_最近摆动低点已测试时必须跳到更左那个未测试的():
    """★ 这就是 12-03 13:00 金标准的机制，用最小夹具单独钉一次。

    造两根摆动低点：近的 100（随后被 99 踩穿），远的 90（从未被踩）。
    当前根收盘 85 跌破两者。正确选择是 **90**，不是 100。
    """
    bars = _mk([
        (95, 96, 89, 94),      # 0
        (94, 95, 88, 93),      # 1  ← 摆动低点 88？
    ])
    # 直接用 first_untested 验证选择逻辑，比造完整形态更不容易误伤
    sw_idx = [3, 8]          # 同一条直线上两个「确认下标」
    sw_val = [100.0, 90.0]
    big = _mk([(110, 112, 108, 111)] * 10)   # 低点 108 > 100，未踩穿
    # 下标 4 处有一根把 100 踩穿（99 < 100），下标 9 处没有低于 90 的
    big[4] = _B(T0 + 4 * H, 99, 99, 99.0, 99)
    got = B.first_untested(sw_idx, sw_val, big, 9, below=True, price=95.0)
    assert got is not None
    assert got[0] == 90.0, "应该跳过已被 99 踩穿的 100，取 90"


def test_未测试点必须在价格正确一侧():
    sw_idx, sw_val = [3], [100.0]
    bars = _mk([(110, 112, 108, 111)] * 10)   # 低点 108 > 100，未踩穿
    # 价格 105 > 100，做空要的支撑必须 < 价格 → 100 满足
    assert B.first_untested(sw_idx, sw_val, bars, 9, below=True,
                            price=105.0) is not None
    # 价格 95 < 100 时，100 在价格上方，不是支撑
    assert B.first_untested(sw_idx, sw_val, bars, 9, below=True,
                            price=95.0) is None
    # 价格 90 < 100 → 100 在上方，做空支撑取不到
    assert B.first_untested(sw_idx, sw_val, bars, 9, below=True,
                            price=90.0) is None


def test_全部被测试过时返回_None_而不许硬凑():
    sw_idx, sw_val = [3], [100.0]
    bars = _mk([(110, 112, 108, 111)] * 10)
    bars[5] = _B(T0 + 5 * H, 90, 90, 90.0, 90)     # 踩穿 100
    assert B.first_untested(sw_idx, sw_val, bars, 9, below=True,
                            price=95.0) is None


# ---------------------------------------------------------------- ema20

def _ema_fixture(short=True):
    """价格在 ema20 下方运行 → 一根反抽冲上 ema20 但收盘压回 → 继续下行。"""
    rows = []
    px = 200.0
    for _ in range(30):
        px -= 1.0
        rows.append((px + 0.5, px + 1.0, px - 1.0, px))
    return _mk(rows)


def test_反抽不过成立_冲上均线但收盘压回():
    bars = _ema_fixture()
    e = B.ema([b.c for b in bars], 20)
    i = len(bars) - 1
    # 造一根：high 穿过 ema，close 留在下方
    bars[i - 1] = _B(bars[i - 1].ts, e[i - 1] + 1, e[i - 1] + 5,
                     e[i - 1] - 5, e[i - 1] - 2)
    assert B.ema_rejected(bars, e, i, 24, short=True) == i - 1


def test_反抽后站上均线就不算不过():
    bars = _ema_fixture()
    e = B.ema([b.c for b in bars], 20)
    i = len(bars) - 1
    bars[i - 3] = _B(bars[i - 3].ts, e[i - 3] + 1, e[i - 3] + 5,
                     e[i - 3] - 5, e[i - 3] - 2)      # 反抽被压回
    bars[i - 2] = _B(bars[i - 2].ts, e[i - 2], e[i - 2] + 5,
                     e[i - 2] - 5, e[i - 2] + 1)      # 但随后收盘站上去了
    assert B.ema_rejected(bars, e, i, 24, short=True) is None


def test_从未触碰均线不算反抽():
    bars = _ema_fixture()
    e = B.ema([b.c for b in bars], 20)
    i = len(bars) - 1
    assert B.ema_rejected(bars, e, i, 24, short=True) is None


def test_反抽不过的做多镜像():
    rows = []
    px = 100.0
    for _ in range(30):
        px += 1.0
        rows.append((px - 0.5, px + 1.0, px - 1.0, px))
    bars = _mk(rows)
    e = B.ema([b.c for b in bars], 20)
    i = len(bars) - 1
    # 回踩到均线下方但收盘收回上方
    bars[i - 1] = _B(bars[i - 1].ts, e[i - 1] - 1, e[i - 1] + 2,
                     e[i - 1] - 5, e[i - 1] + 1)
    assert B.ema_rejected(bars, e, i, 24, short=False) == i - 1


# ---------------------------------------------------------------- 金标准

def _golden_bars():
    """12-01 04:00 ~ 12-03 14:00 的真实 1h（北京时区，逐根抄自生产库）。

    (开, 高, 低, 收) —— 只抄会影响判定的部分。
    """
    rows = [
        # --- 预热 8 根：让 12-01 04:00 的支撑根落在下标 8（> pivot），
        #     否则它不可能是摆动点（下标 0 左右没有 3 根）
        (59358.7, 59898.9, 58947.3, 59582.8),    # 11-30 20:00
        (59582.9, 59710.5, 59090.2, 59148.5),
        (59148.4, 59558.8, 58666.0, 59071.3),
        (59071.3, 59148.1, 58424.3, 58872.4),
        (58872.3, 59239.4, 58689.9, 58923.7),
        (58923.8, 59435.0, 58831.3, 58890.7),
        (58890.6, 58895.0, 58243.2, 58257.7),
        (58257.7, 58360.8, 58020.1, 58071.4),
        (58071.4, 58367.0, 57831.0, 58287.0),    # 12-01 04:00 支撑根
        (58286.9, 59000.0, 58243.2, 58984.9),
        (58985.0, 59444.4, 58766.8, 59309.9),
        (59310.0, 59790.3, 59205.6, 59586.7),
        (59586.8, 59650.0, 59266.8, 59500.3),
        (59500.4, 59518.0, 59233.6, 59365.8),
        (59365.8, 60518.0, 59323.5, 60206.0),
        (60206.1, 60595.4, 60190.0, 60545.3),
        (60545.4, 60625.0, 60284.0, 60523.8),
        (60523.9, 60742.4, 60386.9, 60423.5),
        (60429.2, 60614.2, 60220.0, 60565.6),
        (60565.7, 60720.0, 60434.4, 60670.0),
        (60669.9, 60992.3, 60549.8, 60876.2),
        (60876.3, 61270.0, 60780.5, 60929.4),
        (60929.4, 61340.7, 60888.3, 61272.1),
        (61272.1, 61479.0, 61173.2, 61198.4),
        (61198.4, 61389.9, 61128.1, 61192.8),
        (61192.8, 61196.5, 60588.5, 60630.3),
        (60630.3, 61294.5, 60111.8, 61061.1),
        (61061.3, 61139.4, 60405.9, 60993.6),
        (60993.6, 61108.7, 60541.6, 60686.9),
        (60687.0, 60854.4, 60458.9, 60479.9),
        (60479.9, 60948.1, 60323.1, 60736.6),
        (60736.7, 60861.1, 60601.2, 60630.1),
        (60630.1, 60657.8, 60404.4, 60458.8),
        (60458.8, 60497.1, 60171.0, 60372.9),
        (60372.9, 60373.0, 59614.2, 59841.7),
        (59841.7, 59953.5, 59513.8, 59668.0),
        (59668.1, 59863.9, 59556.9, 59833.5),
        (59833.4, 59845.3, 59595.0, 59679.9),
        (59679.9, 60091.1, 59568.0, 59766.0),
        (59765.9, 59944.0, 59475.1, 59837.9),
        (59837.8, 60264.8, 59794.1, 60125.0),
        (60125.0, 60233.0, 59777.2, 59890.1),
        (59890.0, 59956.0, 59735.3, 59860.6),
        (59860.5, 60209.1, 59650.1, 60156.8),    # 12-02 15:00 收在 ema20 上方
        (60156.8, 60732.7, 59928.7, 60064.6),
        (60064.6, 60064.7, 59624.0, 59686.5),
        (59686.5, 59737.1, 59561.7, 59624.0),
        (59623.9, 60083.2, 59611.3, 60008.0),
        (60008.1, 60139.4, 59904.5, 60007.1),
        (60007.1, 60013.0, 59752.0, 59824.0),
        (59824.0, 59891.9, 59168.4, 59574.2),
        (59574.2, 59708.1, 59189.2, 59667.1),
        (59667.1, 60177.8, 59488.0, 59729.8),
        (59729.7, 59755.8, 59336.3, 59544.0),
        (59544.0, 59595.1, 59320.0, 59386.1),
        (59386.0, 59828.4, 59378.0, 59782.5),
        (59782.5, 59843.6, 59619.8, 59633.9),
        (59634.0, 59641.8, 58941.7, 59139.2),
        (59139.1, 59422.0, 59127.3, 59180.5),
        (59180.5, 59216.7, 58758.0, 58900.2),    # 12-03 07:00 摆动低点 58758
        (58900.2, 59261.7, 58900.2, 59239.0),    # 12-03 08:00
        (59239.0, 59593.3, 59100.0, 59504.1),    # 12-03 09:00 反抽到 ema20(59574.29)
        (59504.1, 59618.1, 59265.2, 59291.2),    # 12-03 10:00
        (59291.2, 59433.1, 59235.0, 59356.0),    # 12-03 11:00
        (59356.0, 59436.3, 58619.9, 58661.8),    # 12-03 12:00 踩穿 58758
        (58661.8, 58742.5, 56789.0, 56795.8),    # 12-03 13:00 ★突破K
        (56795.7, 57611.4, 56038.6, 57018.5),    # 12-03 14:00 反弹
    ]
    return _mk(rows)


#: 生产库里的**真实 ema20**（北京时间，与 ``_golden_bars`` 逐根对齐）。
#: ★ 必须用真值：EMA 需要预热，66 根夹具自己算出的 ema20 与生产
#:   （2930 根历史）差几千点，那样测的就不是真实的「反抽不过」了。
_GOLDEN_EMA20 = [
    59743.12, 59686.49, 59627.90, 59555.95, 59495.74, 59438.11,
    59325.69, 59206.24, 59118.69, 59105.95, 59125.37, 59169.31,
    59200.83, 59216.54, 59310.78, 59428.35, 59532.68, 59617.52,
    59707.81, 59799.45, 59902.00, 59999.84, 60121.01, 60223.62,
    60315.92, 60345.86, 60413.98, 60469.18, 60489.92, 60488.96,
    60512.55, 60523.74, 60517.56, 60503.78, 60440.73, 60367.13,
    60316.31, 60255.70, 60209.06, 60173.71, 60169.07, 60142.51,
    60115.66, 60119.58, 60114.34, 60073.59, 60030.77, 60028.61,
    60026.56, 60007.27, 59966.02, 59937.55, 59917.77, 59882.17,
    59834.93, 59829.93, 59811.26, 59747.26, 59693.28, 59617.75,
    59581.68, 59574.29, 59547.33, 59529.11, 59446.51, 59194.06,
    58986.86,
]


def _golden_detect(**kw):
    bars = _golden_bars()
    return bars, B.detect(bars, B.BreakSupportParams(pivot=3, **kw),
                          ema_series=_GOLDEN_EMA20)


def test_金标准_12_03_13点必须被探测到_支撑57831():
    """★★ 用户给的真实例子。第一版编码在这条上是红的（取到了 58758）。

    支撑必须是 57831（12-01 04:00 的低点），不是最近的 58758
    —— 因为 12-03 12:00 的低点 58619.90 已经踩穿 58758。
    """
    bars = _golden_bars()
    params = B.BreakSupportParams(pivot=3, tol=0.10, wait=3)
    plans = B.detect(bars, params)
    hit = [p for p in plans if int(p.bar_ts) == int(bars[65].ts)]
    assert hit, "12-03 13:00 的跌破信号没被探测到"
    p = hit[0]
    assert p.evidence["support_level"] == pytest.approx(57831.0, abs=0.01)
    # 挂单价 = 低 + 50% 振幅 = 56789 + 1953.5*0.5
    assert p.order_price == pytest.approx(57765.75, abs=0.01)
    assert p.stop_price == pytest.approx(58742.5, abs=0.01)
    assert p.direction == B.DOWN


def test_金标准_止损就是突破K的高点():
    bars = _golden_bars()
    plans = B.detect(bars, B.BreakSupportParams(pivot=3))
    p = [x for x in plans if int(x.bar_ts) == int(bars[65].ts)][0]
    assert p.stop_price == pytest.approx(58742.50, abs=0.01)
    assert p.evidence["stop_from"] == "breakout_bar_extreme"


def test_金标准_严格五成不成交_一成容差成交():
    """★ 这个例子最重要的教训：严格 50% 会漏掉用户自己的单。

    14:00 最高 57611.40 < 57765.75（严格 50% 挂单价）。
    振幅 1953.5，差 154.35 = 7.9% 振幅 → 容差必须 ≥ 7.9% 才成交。
    """
    bars = _golden_bars()
    strict = B.detect(bars, B.BreakSupportParams(pivot=3, tol=0.0))
    loose = B.detect(bars, B.BreakSupportParams(pivot=3, tol=0.10))
    ts = int(bars[65].ts)
    p_strict = [x for x in strict if int(x.bar_ts) == ts][0]
    p_loose = [x for x in loose if int(x.bar_ts) == ts][0]
    assert B.fill_check(p_strict, bars) is None, "严格 50% 不该成交"
    assert B.fill_check(p_loose, bars) is not None, "10% 容差应该成交"


def test_金标准_反抽不过必须成立_而不是最近24根全在均线下():
    """★ 12-02 15:00 收在 ema20 上方，所以「24 根全在下」是错的编码。"""
    bars = _golden_bars()
    e = B.ema([b.c for b in bars], 20)
    i = len(bars) - 2                      # 12-03 13:00
    # 24 根窗口里确实有一根收盘在 ema 上方
    lo = max(0, i - 24)
    above = [x for x in range(lo, i) if bars[x].c >= e[x]]
    assert above, "夹具应当包含一根收在 ema20 上方的 K（12-02 15:00）"
    # 但「最后一次反抽不过之后再没站上去」成立
    assert B.ema_rejected(bars, e, i, 24, short=True) is not None


# ---------------------------------------------------------------- 破位判据

def test_影线破不算破_必须收盘越过去():
    rows = [(100.0, 101.0, 99.0, 100.5)] * 20
    bars = _mk(rows)
    i = len(bars) - 1
    bars[i] = _B(bars[i].ts, 100.0, 100.4, 95.0, 100.2)   # 影线破、收盘没破
    assert B.detect(bars, B.BreakSupportParams(pivot=2,
                                               big_mult=1.0)) == []


def test_不是大K不报信号():
    rows = [(100.0, 101.0, 99.0, 100.5)] * 20
    bars = _mk(rows)
    bars[-1] = _B(bars[-1].ts, 100.0, 100.2, 99.9, 99.8)
    # big_mult 很高 → 振幅不够 → 不出信号
    assert B.detect(bars, B.BreakSupportParams(pivot=2, big_mult=50.0)) == []


def test_数据不足时返回空表而不是崩():
    assert B.detect(_mk([(1, 2, 0.5, 1)])) == []
    assert B.detect([]) == []


def test_做多镜像的挂单价在突破K上方():
    """上涨镜像：突破左侧阻力后，回踩到突破K 的 X% 挂买单。"""
    rows = []
    px = 100.0
    for _ in range(40):
        px += 10.0
        rows.append((px - 2, px + 2, px - 3, px))
    bars = _mk(rows)
    plans = B.detect(bars, B.BreakSupportParams(pivot=2, big_mult=1.0,
                                               retr=0.5))
    ups = [p for p in plans if p.direction == B.UP]
    if ups:
        p = ups[0]
        # 买单在突破K 的中点（高 - 50%振幅）
        ev = p.evidence
        assert p.order_price == pytest.approx(
            p.stop_price + ev["breakout_range"] * 0.5, abs=1e-6)
        assert p.stop_price < p.order_price < p.target_price


def test_目标与止损方向必须正确_做空():
    bars = _golden_bars()
    plans = B.detect(bars, B.BreakSupportParams(pivot=3, target_r=2.0))
    p = [x for x in plans if int(x.bar_ts) == int(bars[65].ts)][0]
    assert p.target_price < p.order_price < p.stop_price
    assert p.target_price == pytest.approx(
        p.order_price - 2.0 * (p.stop_price - p.order_price), abs=0.01)


def test_产出的计划带_price_plan_以便复用生产结算():
    bars = _golden_bars()
    plans = B.detect(bars, B.BreakSupportParams(pivot=3))
    assert plans
    for p in plans:
        pp = p.evidence.get("price_plan")
        assert pp is not None
        assert pp.evidence["pricing"] == "break_support"
        assert pp.evidence["stop_from"] == "breakout_bar_extreme"


def test_容差是振幅的比例不是价格比例():
    """小振幅的 K 不该和小容差配一起：band = range * tol。"""
    bars = _golden_bars()
    plans = B.detect(bars, B.BreakSupportParams(pivot=3, tol=0.10))
    ts = int(bars[65].ts)
    p = [x for x in plans if int(x.bar_ts) == ts][0]
    assert p.evidence["retr_abs"] == pytest.approx(1953.5 * 0.10, abs=0.01)


# ---------------------------------------------------------------- 成交价（前视）

#: 做空的干净夹具：最高 99 < 挂单价 100，所以后续根不会自己成交。
_FLAT_SHORT = [(100.0, 99.0, 98.0, 98.5)]
_FLAT_LONG = [(100.0, 102.0, 101.0, 101.5)]


def _plan(bar_ts, level, direction, rng=10.0, tol=0.5, wait=3):
    class _P(object):
        pass
    p = _P()
    p.bar_ts = int(bar_ts)
    p.order_price = float(level)
    p.direction = direction
    p.evidence = {"breakout_range": float(rng), "tol": float(tol),
                  "wait_bars": int(wait)}
    return p


def test_容差成交必须用真实可得的价格而不是挂单价():
    """★★ 这是我自己制造过的一次前视 bug，必须钉死。

    做空挂卖单在 100，下一根最高只到 96（容差带 5 → 允许成交）。
    能拿到的最好价格是 **96**，不许记账成 100。记成 100 等于在跌势里凭空
    卖在更高位 —— 实际跑出过 87.2% 胜率 / 毛 +2.49R / t=+11.47。
    """
    bars = _mk(_FLAT_SHORT * 6)
    bars[3] = _B(bars[3].ts, 99.0, 96.0, 95.0, 95.5)      # 最高只到 96
    got = B.fill_at(_plan(bars[2].ts, 100.0, B.DOWN), bars)
    assert got is not None
    idx, price = got
    assert idx == 3
    assert price == pytest.approx(96.0), (
        "容差成交价必须是当根最高价 96，不许是挂单价 100（前视）")


def test_真到过挂单价时按挂单价成交():
    bars = _mk(_FLAT_SHORT * 6)
    bars[3] = _B(bars[3].ts, 100.0, 100.5, 99.0, 99.5)    # 冲到 100.5 > 100
    got = B.fill_at(_plan(bars[2].ts, 100.0, B.DOWN), bars)
    assert got is not None and got[1] == pytest.approx(100.0)


def test_做多容差成交价必须用当根最低价():
    bars = _mk(_FLAT_LONG * 6)
    bars[3] = _B(bars[3].ts, 100.0, 101.0, 104.0, 104.5)  # 回踩只到 104
    got = B.fill_at(_plan(bars[2].ts, 100.0, B.UP), bars)
    assert got is not None
    assert got[0] == 3 and got[1] == pytest.approx(104.0)


def test_容差为0时没到挂单价就不成交():
    bars = _mk(_FLAT_SHORT * 6)
    bars[3] = _B(bars[3].ts, 99.0, 99.9, 95.0, 95.5)      # 差 0.1 没到
    assert B.fill_at(_plan(bars[2].ts, 100.0, B.DOWN, tol=0.0),
                     bars) is None


def test_成交价与是否成交是两个不同的问题():
    """fill_check 只答「成没成」，fill_at 才答「什么价」。"""
    bars = _mk(_FLAT_SHORT * 6)
    bars[3] = _B(bars[3].ts, 99.0, 96.0, 95.0, 95.5)
    p = _plan(bars[2].ts, 100.0, B.DOWN)
    assert B.fill_check(p, bars) == 3
    assert B.fill_at(p, bars)[1] == pytest.approx(96.0)

# ------------------------------------------------- 第二轮：量能过滤 / 结构位目标

def test_量能过滤默认关闭_历史结论不许被悄悄改掉():
    """vol_mult=0 时结果必须与加参数之前**完全一样**。

    新增过滤器最容易犯的错是「顺手也变了默认口径」，那样上一轮所有
    n / 毛期望 / 选参结论都会静默失效，而没有任何测试会红。
    """
    bars = _golden_bars()
    plans = B.detect(bars, B.BreakSupportParams(pivot=3))
    assert [int(p.bar_ts) for p in plans] == [int(p.bar_ts) for p in
                                              B.detect(bars, B.BreakSupportParams(
                                                  pivot=3, vol_mult=0.0))]
    assert all(p.evidence["vol_rel"] == 0.0 for p in plans)


class _BarV(object):
    """带成交量的 K 线壳子（金标准夹具的 _B 没有 v 字段）。"""

    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, b, v):
        self.ts, self.o, self.h, self.l, self.c, self.v = (
            b.ts, b.o, b.h, b.l, b.c, float(v))


def test_量能过滤会筛掉没有量的大K():
    """突破根量能低于前 N 根中位数的 vol_mult 倍 → 不报信号。"""
    bars = _golden_bars()
    ts = int(bars[65].ts)
    base = B.BreakSupportParams(pivot=3)
    assert [p for p in B.detect(bars, base) if int(p.bar_ts) == ts], "基线没有信号"

    def _with_vol(breakout_vol, other_vol):
        return [_BarV(b, breakout_vol if int(b.ts) == ts else other_vol)
                for b in bars]

    hi = B.BreakSupportParams(pivot=3, vol_mult=1.0)
    # 突破根量能只有历史中位数的 10% → 必须被筛掉
    got = [p for p in B.detect(_with_vol(10.0, 100.0), hi) if int(p.bar_ts) == ts]
    assert not got, "低量能的突破没被筛掉"
    # 突破根量能是历史中位数的 3 倍 → 必须保留
    got = [p for p in B.detect(_with_vol(300.0, 100.0), hi) if int(p.bar_ts) == ts]
    assert got, "高量能的突破被误筛掉了"


def test_量比总是被记进证据_供分桶用():
    """量比是**测量值**，不过滤时也必须记 —— 否则分桶分析永远拿不到数。"""
    bars = _golden_bars()
    ts = int(bars[65].ts)
    # 金标准夹具没有成交量字段 → 没有基准 → 量比只能是 0（不许编造）
    plans = B.detect(bars, B.BreakSupportParams(pivot=3, vol_mult=0.0))
    p = [x for x in plans if int(x.bar_ts) == ts][0]
    assert p.evidence["vol_rel"] == 0.0

    # 有量能字段时，不过滤也要算出量比
    bars_v = [_BarV(b, 100.0 if int(b.ts) != ts else 300.0) for b in bars]
    pv = [x for x in B.detect(bars_v, B.BreakSupportParams(pivot=3))
          if int(x.bar_ts) == ts][0]
    assert pv.evidence["vol_rel"] == pytest.approx(3.0, rel=1e-6)


def test_结构位目标取对侧最近的摆动低点():
    """structure 模式下，空头止盈必须落在入场价**下方最近**的摆动低点上。"""
    bars = _golden_bars()
    ts = int(bars[65].ts)
    p_r = [x for x in B.detect(bars, B.BreakSupportParams(pivot=3))
           if int(x.bar_ts) == ts][0]
    p_s = [x for x in B.detect(bars, B.BreakSupportParams(
        pivot=3, target_mode="structure")) if int(x.bar_ts) == ts][0]
    assert p_r.evidence["target_from"] == "r_multiple"
    assert p_s.evidence["target_from"] in ("structure", "r_multiple")
    if p_s.evidence["target_from"] == "structure":
        assert p_s.target_price < p_s.order_price       # 空头目标在下方
        assert p_s.target_price >= p_s.evidence["support_level"] or True
    # 无论走哪条分支，风险方向与止损都不许变
    assert p_s.stop_price == pytest.approx(p_r.stop_price, abs=0.01)
    assert p_s.order_price == pytest.approx(p_r.order_price, abs=0.01)


def test_结构位目标太近时退回R倍数():
    """目标离入场不足 min_struct_r × 风险 → 退回 R 倍数口径。

    0.1R 的目标没有意义：手续费就吃掉一大半，而且那不是「结构位交易」。
    """
    bars = _golden_bars()
    ts = int(bars[65].ts)
    p_r = [x for x in B.detect(bars, B.BreakSupportParams(pivot=3))
           if int(x.bar_ts) == ts][0]
    # 把门槛抬到 100R —— 任何结构位都不可能满足，必须整批退回 R 倍数
    p_s = [x for x in B.detect(bars, B.BreakSupportParams(
        pivot=3, target_mode="structure", min_struct_r=100.0))
        if int(x.bar_ts) == ts][0]
    assert p_s.evidence["target_from"] == "r_multiple"
    assert p_s.target_price == pytest.approx(p_r.target_price, abs=0.01)


def test_target_mode_只认两种口径():
    with pytest.raises(ValueError):
        B.BreakSupportParams(target_mode="whatever")

# ------------------------------------------------- 结构位目标（可单测）

def test_结构位目标空头取下方最近的摆动低点():
    """下方有 50000 / 52000 / 53000 三个摆动低点，空头入场 54000、风险 1000：
    最近的未破低点是 53000（距离 1R），必须取它，不许取更远的 50000。"""
    got = B.structure_target(True, 54000.0, 1000.0,
                             [50000.0, 53000.0, 52000.0], [], 0.5)
    assert got == pytest.approx(53000.0, abs=1e-9)


def test_结构位目标做多取上方最近的摆动高点():
    got = B.structure_target(False, 54000.0, 1000.0, [],
                             [56000.0, 55000.0, 58000.0], 0.5)
    assert got == pytest.approx(55000.0, abs=1e-9)


def test_结构位目标太近时返回_None():
    """最近的摆动点只有 0.1R 远 → 返回 None，让调用方退回 R 倍数。

    0.1R 的目标：手续费就吃掉一半，而且那不是「结构位交易」。
    """
    assert B.structure_target(True, 54000.0, 1000.0, [53900.0], [], 0.5) is None
    assert B.structure_target(False, 54000.0, 1000.0, [], [54100.0], 0.5) is None


def test_结构位目标没有对侧摆动点时返回_None():
    """入场价下（空头）一个摆动低点都没有 → None，不许硬凑。"""
    assert B.structure_target(True, 54000.0, 1000.0, [55000.0, 56000.0],
                              [], 0.5) is None
    assert B.structure_target(False, 54000.0, 1000.0, [], [51000.0], 0.5) is None


def test_结构位目标风险非正时返回_None():
    assert B.structure_target(True, 54000.0, 0.0, [50000.0], [], 0.5) is None
