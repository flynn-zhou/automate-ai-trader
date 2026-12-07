# -*- coding: utf-8 -*-
"""2026-12-08 全策略审计的四个 A 级修复回归测试。

每个修复都对应一次「生产上真的错了」，不是理论洁癖：
  A1 窗口闭区间   —— 倒V/EMA 从未被评估过（生产 0 条 thesis）
  A2 break_support —— 声明时刻恒错位，一条也挂不出去（生产 0 条）
  A3 仓位镜像归一  —— 上涨方向按 2 倍仓位下单
  A5 止盈 cap     —— 实测出现 0.70R 止盈，日志却写「地板 2.0R」
  （A4 engulf params 在 test_engulf.py 里另测）
"""
from __future__ import annotations

import inspect

import pytest

from ai_trader.trading import break_support as B
from ai_trader.trading import pending_plan as P


# ------------------------------------------------------------ A3 镜像归一

def test_仓位系数对镜像方向同值() -> None:
    """★ 核心：同一个形态，上涨/下跌必须拿到**同一个**系数。"""
    for base in (P.KIND_WICKS, P.KIND_INVERSE_V, P.KIND_EMA_REJECT):
        mirror = P.mirror_kind(base)
        assert mirror != base
        assert P.position_mult_for(mirror) == P.position_mult_for(base), (
            "%s 与它的镜像 %s 拿到了不同仓位系数：%r vs %r" % (
                base, mirror, P.position_mult_for(base),
                P.position_mult_for(mirror)))


def test_三引线镜像必须是半仓() -> None:
    """生产实测：三引线下跌 37 条 / 上涨 16 条，两边都在出单。"""
    assert P.position_mult_for(P.KIND_WICKS) == 0.5
    assert P.position_mult_for(P.mirror_kind(P.KIND_WICKS)) == 0.5


def test_倒V镜像必须是半仓() -> None:
    assert P.position_mult_for(P.KIND_INVERSE_V) == 0.5
    assert P.position_mult_for(P.mirror_kind(P.KIND_INVERSE_V)) == 0.5


def test_EMA两方向都是全额() -> None:
    assert P.position_mult_for(P.KIND_EMA_REJECT) == 1.0
    assert P.position_mult_for(P.mirror_kind(P.KIND_EMA_REJECT)) == 1.0


def test_反包K必须保持全额() -> None:
    """用户裁决「反包不用减半」，两方向都 1.0。"""
    assert P.position_mult_for("15m反包K") == 1.0


def test_未登记形态仍然全额() -> None:
    for k in (None, "", "不存在的形态", 123):
        assert P.position_mult_for(k) == 1.0


# ------------------------------------------------------------ A1 窗口闭区间

def test_窗口末端那根算在窗口内() -> None:
    """★★ 这根就是「1h 桶收盘时最新一根已收盘 15m」，必须算在窗口里。

    原来的严格 `<` 把它排除，导致窗口里剩下的每一根都比当前时钟旧，
    engine 的 claim 检查永远不成立 —— 倒V/EMA 生产 0 条 thesis。
    """
    w = P.OpenWindow(1000, 4_600_000, P.DOWN)
    assert w.contains(4_600_000) is True
    assert w.contains(4_599_999) is True
    assert w.contains(4_600_001) is False
    assert w.contains(1000) is True


def test_window_at_与_contains_口径一致() -> None:
    """两处各写一份比较式，口径必须逐字一致。"""
    ctx = P.PlanContext.__new__(P.PlanContext)
    w = P.OpenWindow(1000, 4_600_000, P.DOWN)
    ctx.windows = [w]
    for ts in (999, 1000, 4_599_999, 4_600_000, 4_600_001):
        got = ctx.window_at(ts) is not None
        assert got == w.contains(ts), "ts=%d 两处判定不一致" % ts


def test_窗口不重叠时首命中仍是先出现的() -> None:
    """闭区间后若两窗首尾相接，只允许命中前一个。"""
    ctx = P.PlanContext.__new__(P.PlanContext)
    a = P.OpenWindow(1000, 5_000, P.DOWN)
    b = P.OpenWindow(5_000, 9_000, P.DOWN)
    ctx.windows = [a, b]
    assert ctx.window_at(5_000) is a


# ------------------------------------------------------------ A2 声明时刻

def test_break_support_声明时刻对齐最新15m() -> None:
    """★★ 声明时刻 = 1h 桶发布时刻 − 15m = 那一刻最新已收盘 15m 的开盘 ts。

    这正是 engine 的 `cur15`，两边必须严格相等，否则永远 clock_mismatch。
    """
    bar_ts = 1_796_600_000_000
    claim = bar_ts + B.H1_MS - B.M15_MS
    assert claim == bar_ts + 3_600_000 - 900_000
    # 1h 桶发布时刻
    assert bar_ts + B.H1_MS == claim + B.M15_MS
    # 声明时刻必须落在「这根 1h 之内」，不能早于 bar_ts
    assert bar_ts < claim < bar_ts + B.H1_MS


def test_break_support_计划不再用claim_on_entry() -> None:
    """原来 claim_on_entry=True 会让引擎去比 `cur5`，而声明单位是 15m。"""
    src = inspect.getsource(B.detect)
    assert "claim_on_entry=False," in src
    assert "claim_on_entry=True," not in src
    assert "claim_ts=None" not in src


def test_break_support_声明时刻不是bar_ts() -> None:
    """★ 只要还是 `claim_ts=None`，effective_claim_ts 就会回落成 bar_ts。"""
    src = inspect.getsource(B.detect)
    assert "claim_ts=int(_ts(b)) + H1_MS - M15_MS" in src


# ------------------------------------------------------------ A5 止盈 cap

def _base_kwargs(**over):
    kw = dict(order_price=78240.90, direction=P.DOWN, h1_amp=500.0,
              amp5=60.0, vol5_med=40.0, struct_stop_dist=1796.90,
              params=P.PendingParams())
    kw.update(over)
    return kw


def test_cap不允许把盈亏比压到地板以下() -> None:
    """★★ 实测形态：结构 R=1796.90、min_rr=2.0，cap 只给 1257 点。

    修之前止盈落在 **0.70R**，而 evidence 仍写着「RR地板(2.0R)」。
    修之后 cap 整条不施加，目标回到 2.0R 地板。
    """
    kw = _base_kwargs()
    pp = P.plan_prices(target_cap=kw["order_price"] - 1257.04, **kw)
    r = abs(pp.stop_price - pp.order_price)
    t = abs(pp.target_price - pp.order_price)
    assert t / r >= kw["params"].min_rr - 1e-9, (
        "cap 把 R:R 压到 %.3f，低于 min_rr %.1f" % (
            t / r, kw["params"].min_rr))
    assert pp.evidence["target_cap_line"] is None


def test_cap被地板挡住时必须留痕() -> None:
    """不给痕，下次又要靠猜「关键线明明更近，为什么没收紧」。"""
    kw = _base_kwargs()
    pp = P.plan_prices(target_cap=kw["order_price"] - 1257.04, **kw)
    assert "不施加 cap" in pp.evidence["target_from"]


def test_cap在允许范围内仍然生效() -> None:
    """只收紧不放宽的语义不能被这条修复废掉。"""
    kw = _base_kwargs(struct_stop_dist=100.0, vol5_med=400.0)
    pp0 = P.plan_prices(**kw)
    far = kw["order_price"] - 3_000.0
    pp1 = P.plan_prices(target_cap=far, **kw)
    t0 = abs(pp0.target_price - pp0.order_price)
    t1 = abs(pp1.target_price - pp1.order_price)
    assert t1 <= t0 + 1e-6, "cap 反而放远了目标"


def test_legacy分支不会因为floor未定义而炸() -> None:
    """cap 那段会读 `_floor`，legacy 分支必须显式赋值。"""
    kw = _base_kwargs(struct_stop_dist=None)
    pp = P.plan_prices(**kw)
    assert pp.target_price > 0

def test_detect_engulf_不再覆盖形参params() -> None:
    """★ A4：原来 `params = getattr(ctx, "params", None)` 直接盖掉形参。

    而 `PlanContext` 没有 `params` 字段（下面断言），所以传进来的 params
    被静默丢弃，tick 恒取兜底 0.1。BTC 恰好对，换 ETH 止损会多让 0.09。
    """
    from ai_trader.trading import engulf as EG
    src = inspect.getsource(EG.detect_engulf)
    assert "if params is None:" in src, "形参优先的保护被删了"
    # PlanContext 确实没有 params —— 证明这行覆盖一定是 None 而不是真参数
    fields = getattr(P.PlanContext, "__dataclass_fields__", {})
    assert "params" not in fields
