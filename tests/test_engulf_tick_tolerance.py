# -*- coding: utf-8 -*-
"""15m反包K 的 c4「开盘跳空」量化容差门禁（2026-12-04）。

## 事故

用户问：「15m反包K为什么：全历史卡在 无吞没形态，最近很多很好的15m反包K」

调查后发现两件事，这里钉的是第二件（真 bug）：

**第一件：数字解释不了，但那是统计口径** —— `no_engulf` 的分母是
「全部 15m K × 方向」（生产两向各约 20200，而生产库 15m 正好 20202 根），
不是候选信号数。所以「90% 卡在无吞没形态」只是基率：90% 的 K 线本来
就不是吞没 K。这一件已由原因码拆分解决（见 `tests/test_engulf.py`）。

**第二件：c4 在判 ±1 档噪声。** `is_up_engulfing` 的第四条原来是
绝对比较 `cur.o <= prev.c`，而 BTC 价格量化到 0.1：

    生产库 20202 根 15m（05-08 ~ 12-04）实测：
      cur.o - prev.c == 0   : 10605 根（52.5%）
      cur.o - prev.c == ±0.1:  9348 根（46.3%）
      |差| 的 p50/p75/p90 全部 ≤ 0.10

也就是说这条判据有一半情况是在问「边界那一笔成交是涨了一档还是跌了一档」。

实测量化后果（前阴 + 当阳 + c3 已满足、仅 c4 失败的那批）：**626 根**，
其中 **612 根（97.8%）差值恰好 1 tick**，只有 14 根是 2~9 tick。
最典型：前收 79586.2、今开 79586.3 —— 在 79,586 上是 0.00013%，
任何图表上一像素都不到，却被判「不是吞没」。

## 第二个坑：浮点减法

    >>> 79586.3 - 79586.2
    0.10000000000582076609

所以 `diff <= 0.1` 对这些根判 **False**。
第一版度量脚本没有 epsilon 时只救回 373 根（59.6%），
加了 epsilon 才露出真值 612 根（97.8%）。
**容差必须连 epsilon 一起用**，否则「加了 1 tick 容差」会有一半不生效，
而且不报任何错 —— 这正是本项目最怕的那类静默失效。
"""
import pytest

from ai_trader.trading import engulf as E


class _B(object):
    __slots__ = ("o", "h", "l", "c")

    def __init__(self, o, h, l, c):
        self.o = float(o)
        self.h = float(h)
        self.l = float(l)
        self.c = float(c)


def _tick():
    return E._TICK_DEFAULT


# ------------------------------------------------ 实盘那几根
def test_一档跳空的完美反包现在成立():
    """11-05 01:30 UTC（生产库）那根：前阴、当阳、实体 342 点，
    唯一的问题是今开比前收高 **0.1 点**。"""
    prev = _B(80488.1, 80488.1, 80214.2, 80357.1)
    cur = _B(80357.2, 80699.4, 80329.3, 80699.3)
    # abs 用 1e-9：浮点减法的误差量级是 1e-11~1e-12，
    # 用 1e-12 会把「就是 0.1」的差分也判成不等（本测试第一版就是这么红的）。
    assert float(cur.o) - float(prev.c) == pytest.approx(0.1, abs=1e-9)
    assert E.is_up_engulfing(prev, cur) is True


def test_浮点减法算出来的_0_1_必须仍被接受():
    """★ 这条是整个修复的**关键**：`79586.3 - 79586.2` 的浮点值
    是 `0.10000000000582076609`，严格 `<= 0.1` 会判 False。

    没有这条测试，容差看起来「加了」，实际有一半根不生效，而且不报错。
    """
    prev = _B(79600.0, 79600.0, 79580.0, 79586.2)
    cur = _B(79586.3, 79650.0, 79580.0, 79640.0)
    diff = float(cur.o) - float(prev.c)
    assert diff > 0.1, "这个夹具的浮点差必须**大于** 0.1，否则测不到本 bug"
    assert diff - 0.1 < 1e-6, "但差额必须小于 epsilon 量级"
    assert E.is_up_engulfing(prev, cur) is True


def test_两档跳空仍然被拒():
    """容差是 1 tick，不是「随便什么跳空都行」。

    放 14 根真实小跳空进来是**改形态定义**，不是修量化误差 —— 不做。
    """
    prev = _B(79600.0, 79600.0, 79580.0, 79586.0)
    cur = _B(79586.5, 79650.0, 79580.0, 79640.0)     # 高 0.5 点 = 5 tick
    assert E.is_up_engulfing(prev, cur) is False


def test_前收之上的大跳空坚决拒绝():
    prev = _B(79600.0, 79600.0, 79580.0, 79586.0)
    cur = _B(79700.0, 79750.0, 79690.0, 79740.0)     # 跳空 114 点
    assert E.is_up_engulfing(prev, cur) is False


def test_做空镜像的容差必须对称():
    """做空是严格镜像。两侧容差不一样就是「同一件事两个口径」。

    做空口径：前一根阳、当根阴，当根开盘在**前一根收盘下方一档**以内，
    且收盘跌穿前一根开盘。
    """
    prev = _B(79600.0, 79680.0, 79600.0, 79650.0)    # 阳
    cur = _B(79649.9, 79655.0, 79500.0, 79510.0)     # 阴，开在前收下方 0.1
    assert float(prev.c) - float(cur.o) == pytest.approx(0.1, abs=1e-9)
    assert E.is_down_engulfing(prev, cur) is True
    # 对称性：做多那侧同样差 0.1 也成立
    prev2 = _B(79650.0, 79660.0, 79580.0, 79590.0)   # 阴
    cur2 = _B(79590.1, 79700.0, 79585.0, 79690.0)    # 阳，开在前收上方 0.1
    assert float(cur2.o) - float(prev2.c) == pytest.approx(0.1, abs=1e-9)
    assert E.is_up_engulfing(prev2, cur2) is True


def test_做空镜像的浮点坑同样要躲过():
    prev = _B(79600.0, 79680.0, 79600.0, 79650.1)
    cur = _B(79650.0, 79650.0, 79500.0, 79510.0)
    diff = float(prev.c) - float(cur.o)
    assert diff > 0.1 and diff - 0.1 < 1e-6
    assert E.is_down_engulfing(prev, cur) is True


# ------------------------------------------------ 容差本身的定义
def test_容差是_一个_tick_加_epsilon():
    """语义必须钉住：容差 = 1 tick（量化单位）+ epsilon（浮点），不许漂。"""
    assert E.OPEN_GAP_TICKS == 1.0
    assert E._gap_tol() == pytest.approx(_tick() + 1e-9)
    assert E._gap_tol() < 2 * _tick(), "容差超过 2 tick 就是在放宽形态定义"


def test_容差跟随配置的_tick_size():
    """tick 只能是**唯一来源**：有配置就用配置，没有才用兜底常量。"""

    class C(object):
        tick_size = 0.5

    assert E._tick_of(C()) == pytest.approx(0.5)
    assert E._gap_tol(C()) > E._gap_tol(None)


def test_tick_配置为_0_或垃圾值时不许让容差失效():
    """0 tick 会让容差归零 → 修复静默失效。必须回落到兜底常量。"""

    class C0(object):
        tick_size = 0.0

    class CN(object):
        tick_size = None

    class CS(object):
        tick_size = "abc"

    for c in (C0(), CN(), CS()):
        assert E._tick_of(c) == pytest.approx(E._TICK_DEFAULT), c


# ------------------------------------------------ 不许把别的条件放松
def test_四条判据的其它三条没有被放松():
    """★ 只该动 c4。c1/c2/c3 是形态的定义，一条都不许松。"""
    ok_prev = _B(79650.0, 79660.0, 79580.0, 79590.0)     # 阴
    ok_cur = _B(79590.0, 79750.0, 79585.0, 79740.0)      # 阳，收穿前开

    # c1：前一根必须阴。改成阳就必须失败（哪怕其它三条全对）
    assert E.is_up_engulfing(_B(79590.0, 79700.0, 79580.0, 79650.0),
                             ok_cur) is False
    # c2：当根必须阳
    assert E.is_up_engulfing(ok_prev,
                             _B(79590.0, 79595.0, 79400.0, 79410.0)) is False
    # c3：收盘必须吃穿前一根开盘
    assert E.is_up_engulfing(ok_prev,
                             _B(79590.0, 79620.0, 79585.0, 79600.0)) is False


def test_做多看下沿_做空看上沿_方向不许反():
    """形态互斥：一个「阴→阳」的对，做多成立时做空必须不成立。"""
    prev = _B(79650.0, 79660.0, 79580.0, 79590.0)
    cur = _B(79590.0, 79750.0, 79585.0, 79740.0)
    assert E.is_up_engulfing(prev, cur) is True
    assert E.is_down_engulfing(prev, cur) is False
