# -*- coding: utf-8 -*-
"""三引线四个缺陷的修复门禁（2026-12-11）。

修的是四个读代码读出来的问题，每一个都必须证明「去掉修复会红」：

  T232  why 报最远候选 → 改为最近候选
  T233  两个 docstring 与实现矛盾 → 对齐
  T234  定价 min()/max() 死分支 → 直取 A 的极值 + 断言前提
  T235  wick_tolerance_bars 一参两义 → 拆出 sweep_lookback_bars

★ 本文件自包含夹具，不 import 其它测试模块：跨文件 import 在
  「单独跑这个文件」时会断，而那恰恰是排查时最常见的跑法。
"""
from collections import namedtuple

from ai_trader.trading import pending_plan as P
from ai_trader.trading import thesis as T

M5 = 300_000
M15 = T.BAR_INTERVAL_MS
H1 = 3_600_000
T0 = 1_700_000_000_000 - (1_700_000_000_000 % H1)

PX = 100_000.0

Bar = namedtuple("Bar", "ts o h l c v")


def b5(i, o, h, l, c):
    return Bar(T0 + i * M5, float(o), float(h), float(l), float(c), 1.0)


class FakeBook(object):
    """只认一条水平线的 LineBook 替身；两条趋势线错开 400/800 点。"""

    _OFFSETS = {T.TREND_FAST_KEY: 400.0, T.TREND_SLOW_KEY: 800.0}

    def __init__(self, price):
        self.price = float(price)

    def at(self, key, ts):
        return T.LinePoint(price=self.price + self._OFFSETS.get(key, 0.0),
                           src_ts=int(ts), ready_ms=int(ts))


A_IDX = 5
I1_IDX = 6
I2_IDX = 7
B_IDX = 8


def _ctx(bars5, level=101_000.0, h1_amp=320.0):
    """1h 与 15m 都要铺到 T0 之前，否则 h1_prev2_amp 取不到 → no_amp。"""
    end = int(bars5[-1].ts) + M5
    h1_start = T0 - 6 * H1
    n1h = int((end - h1_start) // H1) + 2
    b1h = [Bar(h1_start + i * H1, PX, PX + h1_amp / 2, PX - h1_amp / 2, PX, 1.0)
           for i in range(n1h)]
    m15_start = T0 - 2 * H1
    n15 = int((end - m15_start) // M15) + 2
    b15 = [Bar(m15_start + i * M15, PX, PX + h1_amp / 2, PX - h1_amp / 2, PX, 1.0)
           for i in range(n15)]
    return P.PlanContext(bars15=b15, book=FakeBook(level), bars_1h=b1h,
                         bars_5m=bars5)


def _wicks_5m(*, low_at_idx2=None, n=40):
    """一组 5m 三引线：A(5) 扫出新低 PX-200，两根 inside bar，B(8) 回到口袋。

    low_at_idx2: 给第 2 根一个更低的低点。用来区分「扫新低回看 2 根」与
                  「回看 3 根」：给了 PX-250 之后，A 的 PX-200 在回看 3 根时
                  就不再是新低，回看 2 根时仍然是。
    """
    bars = []
    for i in range(n):
        if i == A_IDX:
            bars.append(b5(i, PX, PX + 20.0, PX - 200.0, PX - 50.0))
        elif i == I1_IDX:
            bars.append(b5(i, PX - 40.0, PX + 10.0, PX - 120.0, PX - 60.0))
        elif i == I2_IDX:
            bars.append(b5(i, PX - 60.0, PX + 0.0, PX - 100.0, PX - 70.0))
        elif i == B_IDX:
            bars.append(b5(i, PX - 70.0, PX - 60.0, PX - 190.0, PX - 80.0))
        elif i == 2 and low_at_idx2 is not None:
            bars.append(b5(i, PX - 20.0, PX + 30.0, low_at_idx2, PX + 10.0))
        else:
            bars.append(b5(i, PX - 20.0, PX + 30.0, PX - 30.0, PX + 10.0))
    return bars


def _run(bars, **kw):
    ctx = _ctx(bars)
    return P.detect_wicks_false_break(B_IDX, ctx, P.PendingParams(**kw))


# ---------------------------------------------------------------- T234

def test_wicks_order_price_is_a_extreme_plus_tolerance():
    """挂单价 = A.low + 10。T234 把 min(A.low,B.low) 直写成 A.low 后必须不变。"""
    plan, why = _run(_wicks_5m())
    assert why == "ok", why
    assert plan.order_price == PX - 190.0, plan.order_price
    assert plan.bar_space == "5m"


def test_wicks_pricing_no_longer_uses_dead_min_branch():
    """T234：源码里不许再有 min(A.low, B.low)，且前提要用断言钉住。"""
    import inspect
    src = inspect.getsource(P.detect_wicks_false_break)
    assert "min(float(a.l), float(bar.l))" not in src
    assert "max(float(a.h), float(bar.h))" not in src
    assert "base = float(a.l)" in src
    assert "base = float(a.h)" in src
    # 前提如果被放宽，断言必须炸（而不是算出一个看着合法的错价）
    assert "float(bar.l) > float(a.l)" in src
    assert "float(bar.h) < float(a.h)" in src


# ---------------------------------------------------------------- T235

def test_sweep_lookback_is_its_own_parameter():
    """T235：把「扫新低回看」与「inside bar 容忍」拆开。

    三组参数只差一个维度（夹具给了第 2 根更低的低点 PX-250）：

      a) tol=2 sweep=2 → 回看 2 根（第3,4根，低点 PX-30）→ A 的 PX-200 是新低 → 出计划
      b) tol=2 sweep=3 → 回看 3 根（第2根 PX-250）→ A 不再是新低 → 不出这条
      c) tol=3 sweep=2 → ★ 关键：回看仍然只能是 2 根 → 必须和 (a) 一样出计划

    拆分前 (c) 会跟着 tol 变成回看 3 根 → 这条就红。
    """
    bars = _wicks_5m(low_at_idx2=PX - 250.0)
    a_plan, a_why = _run(bars, wick_tolerance_bars=2, sweep_lookback_bars=2)
    b_plan, b_why = _run(bars, wick_tolerance_bars=2, sweep_lookback_bars=3)
    c_plan, c_why = _run(bars, wick_tolerance_bars=3, sweep_lookback_bars=2)

    assert a_why == "ok", ("回看 2 根时 A 仍应是新低：%s" % a_why)
    assert b_plan is None, "回看 3 根时 A 已不是新低，不该出计划"
    assert "ref_not_a_sweep" in (b_why, ""), b_why
    assert c_why == "ok", (
        "把 wick_tolerance_bars 调到 3 改动了扫新低窗口 —— 一参两义没拆干净：%s"
        % c_why)
    assert c_plan.order_price == a_plan.order_price


def test_sweep_lookback_defaults_to_the_old_equivalent():
    """默认值必须等于拆分前的等价值，否则这是一次静默行为变更。"""
    pr = P.PendingParams()
    assert pr.sweep_lookback_bars == 2
    assert pr.wick_tolerance_bars == 2
    # 默认参数下的产出必须与显式写 2 完全一致
    d_plan, d_why = _run(_wicks_5m())
    e_plan, e_why = _run(_wicks_5m(), sweep_lookback_bars=2)
    assert (d_why, d_plan.order_price) == (e_why, e_plan.order_price)


# ---------------------------------------------------------------- T233

def test_wicks_docstring_no_longer_denies_the_percentage():
    """T233：docstring 曾写「没有可调百分比」，与 min_wick_ratio=0.10 矛盾。"""
    doc = P.detect_wicks_false_break.__doc__ or ""
    # ★ 不能只写 `not in`：docstring 里**必须引用**那句原话才说得清改了什么。
    #   所以判据是「只出现一次，且只能出现在『本段以前写』这个校正标记里」。
    #   将来谁把假话当现状重新写进去，次数会变成 2 —— 当场红。
    assert doc.count("没有可调百分比") == 1, (
        "那句话只能以『这是以前的错』出现一次；出现 %d 次"
        % doc.count("没有可调百分比"))
    assert "本段以前写「没有可调百分比」" in doc
    assert "min_wick_ratio" in doc
    assert "0.10" in doc
    assert "以**函数体为准**" in doc or "以函数体为准" in doc


def test_inverse_v_docstring_states_the_dual_clock():
    """T233：倒V docstring 曾把「推到下一根 15m」写成现行口径。"""
    doc = P.detect_inverse_v.__doc__ or ""
    assert "决策/声明" in doc or "声明" in doc
    assert "claim_on_entry" in doc
    assert "decision_ts" in doc
    assert "已修" in doc, "旧行为必须标注为已修，而不是写成现状"


def test_param_comment_no_longer_denies_the_percentage():
    """T233 同源：PendingParams 的字段注释里也有同一句假话。"""
    src = open(P.__file__.replace(".pyc", ".py"), encoding="utf-8").read()
    assert "判据**全部是位置关系**，没有" not in src
    assert "sweep_lookback_bars" in src
