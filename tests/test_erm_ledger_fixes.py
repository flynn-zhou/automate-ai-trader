# -*- coding: utf-8 -*-
"""ERM-A1 ~ A4 的回归测试。

这四条都是 2026-11-27 那单（#41，空 0.035 @ 61848）暴露出来的：

  A1  平仓价查不到就按入场价占位 → 真实亏 12.558U 被记成 0
  A2  交易所真实止损 62200，库里还是 62848.81 → 1R 差 2.8 倍
  A3  MFE/MAE 恒 0（best/worst 不落库，重启即丢）
  A4  系统仓被接管后显示成「人工 · 接管」

每条只钉住一个可证伪的行为，不测实现细节。

★ 两个踩过的坑，写在这里免得下次重犯：
  1. **不能**用 `object.__new__(DecisionEngine)` 造替身 —— 那是
     isinstance 为真的活实例，别的测试的 teardown 会扫到它并调用
     `load_guard_state` / `peak_equity`，把无关测试搞挂。
  2. **不能**用 `asyncio.run()` —— 它会关掉共享事件循环，
     导致 test_executor_halt_alert 的 5 条用例连锁失败。
     统一用 pytest-asyncio 的 marker。
"""
from __future__ import annotations

import inspect

import pytest

from ai_trader.live_ledger import mark_source
from ai_trader.trading import engine as eng


# --------------------------------------------------------------------------
# 替身
# --------------------------------------------------------------------------
class _Ex:
    def __init__(self, fills):
        self._fills = fills or []

    async def user_trades(self, days_back=30):
        return list(self._fills)


class _Db:
    def __init__(self, orders):
        self._orders = orders or []
        self.risks = []

    def working_orders(self, active_only=True, limit=0):
        return list(self._orders)

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))


class _Stub:
    """普通对象 + 真实类方法（不是 DecisionEngine 实例）。"""

    def __init__(self, fills=None, orders=None):
        self.ex = _Ex(fills)
        self.db = _Db(orders)
        self.tcfg = type("C", (), {"symbol": "BTCUSDT", "strategy": "pending"})()
        self.pos = None
        self.adopted_pos = None
        for name in ("_close_from_user_trades", "_bridge_real_stop",
                     "_norm_side", "_mfe_mae_from_bars"):
            setattr(self, name,
                    eng.DecisionEngine.__dict__[name].__get__(self))


def _stop_order(stop, qty=0.035, side="BUY", purpose="stop"):
    return {"purpose": purpose, "reduce_only": 1, "side": side,
            "qty": qty, "stop_price": stop}


# ==========================================================================
# A1 · 从交易所成交流水还原真实平仓价
# ==========================================================================
@pytest.mark.asyncio
async def test_a1_还原真实平仓价_11月27日那单():
    """#41 真实成交：13:30 SELL 0.035@61848 → 16:19 BUY 0.035@62206.80。

    以前查不到我方 client_id 就按入场价占位，盈亏记 0。
    现在必须还原出 62206.80。
    """
    s = _Stub(fills=[
        {"ts": 1000, "side": "SELL", "qty": 0.035, "price": 61848.0,
         "commission": 0.43294},
        {"ts": 2000, "side": "BUY", "qty": 0.035, "price": 62206.80,
         "commission": 1.08862},
    ])
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    got = await s._close_from_user_trades(slot)
    assert got is not None
    px, fee, src = got
    assert px == pytest.approx(62206.80, abs=1e-6)
    assert fee == pytest.approx(1.08862, abs=1e-9)
    assert "成交流水" in src
    # 真实净盈亏必须能被算出来，而不是 0
    assert (px - 61848.0) * 0.035 * -1 < -12.0


@pytest.mark.asyncio
async def test_a1_忽略入场之前的成交():
    """入场前的同向成交不属于这笔仓，混进来会把均价拉错。"""
    s = _Stub(fills=[
        {"ts": 100, "side": "BUY", "qty": 0.035, "price": 50000.0,
         "commission": 1.0},
        {"ts": 2000, "side": "BUY", "qty": 0.035, "price": 62206.80,
         "commission": 1.08862},
    ])
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    px, _fee, _src = await s._close_from_user_trades(slot)
    assert px == pytest.approx(62206.80, abs=1e-6)


@pytest.mark.asyncio
async def test_a1_只覆盖一部分时拒绝还原():
    """流水只覆盖一半 → 剩下的不是这些成交平的，不许拿它当整笔的价。"""
    s = _Stub(fills=[
        {"ts": 2000, "side": "BUY", "qty": 0.010, "price": 62206.80,
         "commission": 0.3},
    ])
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    assert await s._close_from_user_trades(slot) is None


@pytest.mark.asyncio
async def test_a1_多笔成交按量加权():
    s = _Stub(fills=[
        {"ts": 2000, "side": "BUY", "qty": 0.020, "price": 62000.0,
         "commission": 0.6},
        {"ts": 2001, "side": "BUY", "qty": 0.015, "price": 62500.0,
         "commission": 0.4},
    ])
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    px, fee, _src = await s._close_from_user_trades(slot)
    assert px == pytest.approx((62000 * 0.020 + 62500 * 0.015) / 0.035, abs=1e-6)
    assert fee == pytest.approx(1.0, abs=1e-9)


@pytest.mark.asyncio
async def test_a1_多单平仓看_SELL():
    """做多的平仓方向是 SELL，不能拿 BUY 去凑。"""
    s = _Stub(fills=[
        {"ts": 2000, "side": "BUY", "qty": 0.035, "price": 1.0,
         "commission": 0.0},
        {"ts": 2001, "side": "SELL", "qty": 0.035, "price": 63000.0,
         "commission": 0.5},
    ])
    slot = {"side": "long", "qty": 0.035, "entry": 61000.0, "entry_ts": 500}
    px, _fee, _src = await s._close_from_user_trades(slot)
    assert px == pytest.approx(63000.0, abs=1e-6)


@pytest.mark.asyncio
async def test_a1_没有流水接口时返回_None():
    """纸面执行器没有 user_trades —— 必须安静地退回原逻辑。"""

    class _NoEx:
        pass

    s = _Stub()
    s.ex = _NoEx()
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    assert await s._close_from_user_trades(slot) is None


# ==========================================================================
# A2 · 把交易所真实止损价桥回持仓
# ==========================================================================
def test_a2_真实止损覆盖过期的本地值():
    """11-27 那单：本地 62848.81，交易所真实 62200 → 必须改成 62200。"""
    s = _Stub()
    s.adopted_pos = {"side": "short", "qty": 0.035, "entry": 61848.0,
                     "stop": 62848.81}
    s.db = _Db([_stop_order(62200.0)])
    s._bridge_real_stop()
    assert s.adopted_pos["stop"] == pytest.approx(62200.0)
    # R 距离必须跟着重算：|61848 - 62200| = 352
    assert s.adopted_pos["r_dist"] == pytest.approx(352.0)
    assert any(k == "stop_price_drift" for k, _ in s.db.risks)


def test_a2_止损没变时不刷噪声():
    s = _Stub()
    s.adopted_pos = {"side": "short", "qty": 0.035, "entry": 61848.0,
                     "stop": 62200.0}
    s.db = _Db([_stop_order(62200.0)])
    s._bridge_real_stop()
    assert s.db.risks == []


def test_a2_数量对不上的单不算():
    """别的仓的止损单，数量不匹配时绝不能拿来改这个仓的止损。"""
    s = _Stub()
    s.adopted_pos = {"side": "short", "qty": 0.035, "entry": 61848.0,
                     "stop": 62848.81}
    s.db = _Db([_stop_order(61000.0, qty=0.010)])
    s._bridge_real_stop()
    assert s.adopted_pos["stop"] == pytest.approx(62848.81)


def test_a2_开仓单不能当止损():
    s = _Stub()
    s.adopted_pos = {"side": "short", "qty": 0.035, "entry": 61848.0,
                     "stop": 62848.81}
    s.db = _Db([_stop_order(61000.0, purpose="entry")])
    s._bridge_real_stop()
    assert s.adopted_pos["stop"] == pytest.approx(62848.81)


def test_a2_多单的平仓方向是_SELL():
    s = _Stub()
    s.pos = {"side": "long", "qty": 0.02, "entry": 60000.0, "stop": 59000.0}
    s.db = _Db([_stop_order(59500.0, qty=0.02, side="SELL")])
    s._bridge_real_stop()
    assert s.pos["stop"] == pytest.approx(59500.0)


def test_a2_系统仓也要桥接():
    """不只接管仓：系统自己的仓被手动改止损后同样会失真。"""
    s = _Stub()
    s.pos = {"side": "short", "qty": 0.035, "entry": 61848.0, "stop": 62848.81}
    s.db = _Db([_stop_order(62200.0)])
    s._bridge_real_stop()
    assert s.pos["stop"] == pytest.approx(62200.0)


# ==========================================================================
# A4 · 来源三态（系统仓被接管 ≠ 人工仓）
# ==========================================================================
def test_a4_origin_system_显示为策略():
    """系统开的仓即使被接管过（open_reason=实盘对账接管），也必须是策略。"""
    rounds = [{"entry_ts": 1000, "source": "manual"}]
    mark_source(rounds, {1000: {"id": 1, "open_reason": "实盘对账接管",
                                "strategy": "donchian", "origin": "system"}})
    assert rounds[0]["source"] == "system"


def test_a4_origin_manual_显示为手工():
    rounds = [{"entry_ts": 1000, "source": "strategy"}]
    mark_source(rounds, {1000: {"id": 1, "open_reason": "实盘对账接管",
                                "strategy": "pending", "origin": "manual"}})
    assert rounds[0]["source"] == "manual"


def test_a4_老数据没有_origin_时退回旧启发式():
    rounds = [{"entry_ts": 1000, "source": "manual"}]
    mark_source(rounds, {1000: {"id": 1, "open_reason": "实盘对账接管",
                                "strategy": "pending", "origin": ""}})
    assert rounds[0]["source"] == "adopted"


def test_a4_unknown_不猜成策略():
    rounds = [{"entry_ts": 1000, "source": "manual"}]
    mark_source(rounds, {1000: {"id": 1, "open_reason": "实盘对账接管",
                                "strategy": "pending", "origin": "unknown"}})
    assert rounds[0]["source"] == "unknown"


def test_a4_挂单成交仍是策略():
    rounds = [{"entry_ts": 1000, "source": "manual"}]
    mark_source(rounds, {1000: {"id": 1, "open_reason": "挂单成交",
                                "strategy": "pending", "origin": ""}})
    assert rounds[0]["source"] == "strategy"


# ==========================================================================
# A3 · MFE/MAE 覆盖参数
# ==========================================================================
def test_a3_settle_close_支持_mfe_覆盖():
    """重启后 best/worst 会从入场价重来，必须允许调用方直接给准值。"""
    sig = inspect.signature(eng.DecisionEngine._settle_close)
    assert "mfe_override" in sig.parameters
    assert "mae_override" in sig.parameters


@pytest.mark.asyncio
async def test_a3_按行情回算_mfe_mae_短单():
    """短单：MFE 看最低、MAE 看最高，且符号必须正确。"""
    import ai_trader.market.official as off

    s = _Stub()
    fake = [[0, 61848.0, 61900.0, 61800.0, 61850.0, 1.0],
            [0, 61850.0, 62206.9, 61468.4, 62000.0, 1.0]]
    orig_fetch = off.fetch_range
    orig_parse = off.parse_ohlcv
    try:
        off.fetch_range = lambda *a, **k: fake
        off.parse_ohlcv = lambda raw, iv, now_ms=None: (
            int(raw[0]), raw[1], raw[2], raw[3], raw[4], raw[5])
        slot = {"side": "short", "qty": 0.035, "entry": 61848.0,
                "entry_ts": 1000}
        mfe, mae = await s._mfe_mae_from_bars(slot, 2000)
    finally:
        off.fetch_range = orig_fetch
        off.parse_ohlcv = orig_parse
    assert mfe == pytest.approx(61848.0 - 61468.4, abs=1e-6)   # +379.6
    assert mae == pytest.approx(61848.0 - 62206.9, abs=1e-6)   # -358.9
