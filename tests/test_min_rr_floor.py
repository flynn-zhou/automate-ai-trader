# -*- coding: utf-8 -*-
"""RR 地板（min_rr）：止盈距离不许小于止损距离的 min_rr 倍。

为什么这条测试必须存在：
  2026-12-07 生产唯一那笔系统单（trade 106）的几何是
      入场 48183.78 / 止损 47961.70（R=222.08，来自 15m 结构位）
      止盈 48332.10（148.32 = 6 × vol5_med 24.72）
  ⇒ R:R = 0.67，赢一次赚 148、输一次亏 222。
  它没有报错、没有告警，只是一直慢慢亏 —— 所以只能靠测试钉住。
"""
from __future__ import annotations

import pytest

from ai_trader.trading import pending_plan as P


def _plan(order, stop, target, direction=P.UP):
    """造一个只带价格字段的计划壳，直接喂 plan_prices 的入口。"""
    return dict(order_price=order, stop_price=stop, target_price=target,
                direction=direction)


def test_默认min_rr是2():
    assert P.PendingParams().min_rr == 2.0


def test_环境变量可以覆盖min_rr(monkeypatch):
    monkeypatch.setenv("AI_MIN_RR", "3.5")
    p = P.PendingParams.from_env()
    assert p.min_rr == 3.5


def test_非法min_rr必须拒绝启动(monkeypatch):
    monkeypatch.setenv("AI_MIN_RR", "0")
    with pytest.raises(ValueError):
        P.PendingParams.from_env()


def test_空环境变量走默认(monkeypatch):
    monkeypatch.setenv("AI_MIN_RR", "  ")
    assert P.PendingParams.from_env().min_rr == 2.0


def test_106那笔的要害是止盈比止损近():
    """把生产事故的几何固化下来：这是缺陷的**定义**。"""
    entry, stop, target = 48183.78, 47961.70, 48332.10
    r = entry - stop
    assert round(r, 2) == 222.08
    assert round(entry - target if False else target - entry, 2) == 148.32
    rr = (target - entry) / r
    assert round(rr, 3) == 0.668
    # 拉到 2R 之后的目标价
    assert round(entry + 2 * r, 2) == 48627.94

def test_结构止损很宽而结构目标取不到时_止盈被拉到2R():
    """生产事故的复现：R 来自 15m 结构位，目标只有 6×vol5_med。

    这就是 trade 106 的形状 —— 它当时算出来的 R:R 是 0.67。
    """
    pp = P.plan_prices(
        48183.78, P.UP, h1_amp=320.0, amp5=25.0,
        params=P.PendingParams(),
        struct_stop_dist=222.08,     # 15m 左侧结构位（占了 max）
        struct_target_dist=None,     # 对侧结构位取不到 —— 事故的关键
        vol5_med=24.72,              # 6 × 24.72 = 148.32
    )
    r = 48183.78 - pp.stop_price
    tgt = pp.target_price - 48183.78
    # 止损仍来自结构位（地板不许动风险侧）
    assert round(r, 2) == 222.08
    # 止盈被拉到 2R，而不是原来的 148.32
    assert tgt >= 2.0 * r - 0.01
    assert round(pp.target_price, 2) == 48627.94


def test_正常计划不受地板影响():
    """vol5_med 与结构位同尺度时，目标/止损 = 6/3 = 2:1，地板不生效。

    这条是防止我把地板写成「永远把目标拉到 2R」—— 那会改动所有
    本来健康的计划，而它们是四倍（target_mult）口径算出来的。
    """
    pp = P.plan_prices(
        48000.0, P.UP, h1_amp=320.0, amp5=300.0,
        params=P.PendingParams(),
        struct_stop_dist=100.0, struct_target_dist=900.0, vol5_med=100.0,
    )
    r = 48000.0 - pp.stop_price
    tgt = pp.target_price - 48000.0
    # 6×100 = 600 > 2×R，所以目标来自公式，没有被地板改写
    assert tgt > 2.0 * r


def test_地板不会缩小已经够远的目标():
    """只许拉远，不许拉近 —— 地板是下限，不是目标价。"""
    pp = P.plan_prices(
        48000.0, P.UP, h1_amp=320.0, amp5=300.0,
        params=P.PendingParams(min_rr=2.0),
        struct_stop_dist=50.0, struct_target_dist=None, vol5_med=10.0,
    )
    r = 48000.0 - pp.stop_price
    tgt = pp.target_price - 48000.0
    assert tgt >= 2.0 * r - 0.01


def test_min_rr调大后目标跟着变远():
    """参数化验证：地板可控，不是硬编码的 2。"""
    kw = dict(h1_amp=320.0, amp5=25.0,
              struct_stop_dist=222.08, struct_target_dist=None,
              vol5_med=24.72)
    p2 = P.plan_prices(48183.78, P.UP, params=P.PendingParams(min_rr=2.0), **kw)
    p3 = P.plan_prices(48183.78, P.UP, params=P.PendingParams(min_rr=3.0), **kw)
    assert p3.target_price > p2.target_price