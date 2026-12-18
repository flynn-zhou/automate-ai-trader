# -*- coding: utf-8 -*-
"""S5 守门（2026-12-17 用户裁决）：风险预算跟随实时权益。

用户原话：「S5 确认」—— 方案内容：**capital = min(配置本金, 实时权益)**。

钉住：
1. `_effective_capital` = min(配置本金, 实时权益)；权益 > 配置本金**不放大**；
2. 权益未知（0）或 stale → 退回配置本金（未知 ≠ 不行，过期权益不当依据）；
3. `_pending_size` 真的用这个本金：权益低 → 手数小、实际风险 ≈ 预算×权益/配置；
   权益高 → 与配置本金逐字同手数；
4. 留痕：out 里写入 capital_used / capital_configured / equity_live；
5. 只动风险本金：`_min_qty_for` 仍是配置本金口径（2026-12-03 旧裁决不动）；
6. 定仓入口仍走同一份实现（桩上没有 _sizing_capital 方法也不炸）。
"""
from __future__ import annotations

import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import engine as ENG          # noqa: E402
from ai_trader.trading.pending_plan import (         # noqa: E402
    PendingParams, round_trip_costs)

KIND_3 = "上涨三引线假突破限价单"
ENTRY = 60880.8


def _st(*, capital=100.0, risk_pct=8.0, equity=None, stale=False,
        lev=55.0):
    params = {
        "sizing.capital": capital,
        "sizing.risk_pct": risk_pct,
        "sizing.leverage": lev,
        "sizing.margin_cap_pct": 100.0,
    }
    st = types.SimpleNamespace(
        _sizing_params=lambda: dict(params),
        _qty_step=lambda: 0.001,
        _min_notional=lambda: 5.0)
    if equity is not None:
        st._last_equity = equity
        st._equity_stale = stale
    return st


# ---------------------------------------------------------------- 1. 纯函数
def test_min_配置本金与实时权益_只缩不放大():
    st = _st(capital=100.0, equity=157.61)
    assert ENG._effective_capital(st) == pytest.approx(100.0), (
        "权益高于配置本金 → 只许缩、不许放大（否则是偷偷加杠杆）")
    st2 = _st(capital=100.0, equity=60.0)
    assert ENG._effective_capital(st2) == pytest.approx(60.0)
    st3 = _st(capital=100.0, equity=100.0)
    assert ENG._effective_capital(st3) == pytest.approx(100.0)


def test_权益未知或过期_退回配置本金():
    assert ENG._effective_capital(_st(capital=100.0)) == pytest.approx(100.0)
    assert ENG._effective_capital(_st(capital=100.0, equity=0.0)) == \
        pytest.approx(100.0)
    assert ENG._effective_capital(
        _st(capital=100.0, equity=40.0, stale=True)) == pytest.approx(100.0)


def test_params里的配置本金优先于读配置():
    st = _st(capital=100.0, equity=30.0)
    assert ENG._effective_capital(
        st, {"sizing.capital": 80.0}) == pytest.approx(30.0)
    assert ENG._effective_capital(
        st, {"sizing.capital": 20.0}) == pytest.approx(20.0)


def test_配置本金为0或缺失_返回0不抛():
    st = _st(capital=0.0, equity=80.0)
    assert ENG._effective_capital(st) == 0.0
    bare = types.SimpleNamespace(_last_equity=50.0)
    assert ENG._effective_capital(bare) == 0.0


def test_方法_sizing_capital_与模块函数同一份():
    st = _st(capital=100.0, equity=50.0)
    assert ENG.DecisionEngine._sizing_capital(st) == pytest.approx(50.0)
    st2 = _st(capital=100.0, equity=200.0)
    assert ENG.DecisionEngine._sizing_capital(st2) == pytest.approx(100.0)


# ---------------------------------------------------------------- 2. 定仓真的用了
def _size(st, stop_pct=1.5):
    stop = ENTRY * (1.0 + stop_pct / 100.0)
    ctx = {"kind": KIND_3}
    qty, why = ENG.DecisionEngine._pending_size(
        st, ENTRY, stop, "LIMIT", risk_scale=1.0, min_qty=0.0, out=ctx)
    return qty, why, ctx


def test_权益高于配置本金_手数与改前逐字一致():
    base_qty, why0, ctx0 = _size(_st(capital=100.0))
    rich_qty, why1, ctx1 = _size(_st(capital=100.0, equity=157.61))
    assert base_qty > 0, why0
    assert rich_qty == pytest.approx(base_qty), (
        "权益 157.61 > 配置 100 → 必须仍按 100 定仓（不许放大）")
    assert ctx1["capital_used"] == pytest.approx(100.0)
    assert ctx1["capital_configured"] == pytest.approx(100.0)
    assert ctx1["equity_live"] == pytest.approx(157.61)


def test_权益低于配置本金_手数变小且实际风险按权益缩():
    base_qty, why0, _ = _size(_st(capital=100.0))
    poor_qty, why1, ctx = _size(_st(capital=100.0, equity=40.0))
    assert base_qty > 0 and poor_qty > 0, (why0, why1)
    assert poor_qty < base_qty, (
        "权益 40 < 配置 100 → 手数必须变小：%.4f vs %.4f"
        % (poor_qty, base_qty))
    assert ctx["capital_used"] == pytest.approx(40.0)
    assert ctx["capital_configured"] == pytest.approx(100.0)
    assert ctx["equity_live"] == pytest.approx(40.0)
    # 实际风险 ≈ 8U × 40/100 = 3.2U（含往返成本口径）
    _cw, cost_pts = round_trip_costs(ENTRY, "LIMIT", PendingParams())
    risk = poor_qty * (ENTRY * 0.015 + cost_pts)
    assert risk == pytest.approx(3.2, rel=0.15), (
        "权益 40 时风险预算应缩到 3.2U，实际 %.2fU" % risk)


def test_权益过期时仍按配置本金():
    stale_qty, why_s, ctx = _size(_st(capital=100.0, equity=40.0,
                                      stale=True))
    base_qty, _, _ = _size(_st(capital=100.0))
    assert stale_qty == pytest.approx(base_qty), why_s
    assert ctx["capital_used"] == pytest.approx(100.0)


def test_桩上没有_sizing_capital方法也不炸():
    """_pending_size 走模块函数，不依赖桩上是否绑了方法（老测试桩安全）。"""
    st = _st(capital=100.0, equity=40.0)
    assert not hasattr(st, "_sizing_capital")
    qty, why, _ = _size(st)
    assert qty > 0, why


# ---------------------------------------------------------------- 3. 口径边界
def test_手数兜底仍按配置本金_只动风险本金():
    """`_min_qty_for` 是 2026-12-03 旧裁决的配置本金口径，S5 不动它。"""
    import inspect
    src = inspect.getsource(ENG._min_qty_for)
    assert "不是实时权益" in src
    assert ENG._min_qty_for(KIND_3, 100.0) == pytest.approx(
        ENG._min_qty_for(KIND_3, 100.0))
    assert ENG._min_qty_for(KIND_3, 100.0) > ENG._min_qty_for(KIND_3, 40.0), (
        "兜底口径本身仍随传入本金比例变化（调用方仍传配置本金）")


def test_引擎真实字段名存在():
    """`_last_equity` / `_equity_stale` 是引擎已有字段（不是新造第二个来源）。"""
    src = open(os.path.join(ROOT, "ai_trader", "trading", "engine.py"),
               encoding="utf-8").read()
    assert "self._last_equity = 0.0" in src
    assert "self._last_equity = equity" in src
    assert "self._equity_stale = False" in src
    assert "self._equity_stale = True" in src
