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
         "commission": 0.43294, "realized_pnl": 0.0},          # 开仓
        {"ts": 2000, "side": "BUY", "qty": 0.035, "price": 62206.80,
         "commission": 1.08862, "realized_pnl": -12.558},      # 平仓
    ])
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    got = await s._close_from_user_trades(slot)
    assert got is not None
    px, fee, src, xts = got
    assert px == pytest.approx(62206.80, abs=1e-6)
    assert fee == pytest.approx(1.08862, abs=1e-9)
    assert "成交流水" in src
    # ★ B3：必须带回真实成交时间，供 MFE 窗口与 exit_ts 使用
    assert xts == 2000
    # 真实净盈亏必须能被算出来，而不是 0
    assert (px - 61848.0) * 0.035 * -1 < -12.0


@pytest.mark.asyncio
async def test_a1_忽略入场之前的成交():
    """入场前的同向成交不属于这笔仓，混进来会把均价拉错。"""
    s = _Stub(fills=[
        {"ts": 100, "side": "BUY", "qty": 0.035, "price": 50000.0,
         "commission": 1.0, "realized_pnl": -1.0},
        {"ts": 2000, "side": "BUY", "qty": 0.035, "price": 62206.80,
         "commission": 1.08862, "realized_pnl": -12.558},
    ])
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    px, _fee, _src, _x = await s._close_from_user_trades(slot)
    assert px == pytest.approx(62206.80, abs=1e-6)


@pytest.mark.asyncio
async def test_a1_只覆盖一部分时拒绝还原():
    """流水只覆盖一半 → 剩下的不是这些成交平的，不许拿它当整笔的价。"""
    s = _Stub(fills=[
        {"ts": 2000, "side": "BUY", "qty": 0.010, "price": 62206.80,
         "commission": 0.3, "realized_pnl": -3.5},
    ])
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    assert await s._close_from_user_trades(slot) is None


@pytest.mark.asyncio
async def test_a1_多笔成交按量加权():
    s = _Stub(fills=[
        {"ts": 2000, "side": "BUY", "qty": 0.020, "price": 62000.0,
         "commission": 0.6, "realized_pnl": -3.0},
        {"ts": 2001, "side": "BUY", "qty": 0.015, "price": 62500.0,
         "commission": 0.4, "realized_pnl": -9.8},
    ])
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    px, fee, _src, _x = await s._close_from_user_trades(slot)
    assert px == pytest.approx((62000 * 0.020 + 62500 * 0.015) / 0.035, abs=1e-6)
    assert fee == pytest.approx(1.0, abs=1e-9)


@pytest.mark.asyncio
async def test_a1_多单平仓看_SELL():
    """做多的平仓方向是 SELL，不能拿 BUY 去凑。"""
    s = _Stub(fills=[
        {"ts": 2000, "side": "BUY", "qty": 0.035, "price": 1.0,
         "commission": 0.0, "realized_pnl": 0.0},
        {"ts": 2001, "side": "SELL", "qty": 0.035, "price": 63000.0,
         "commission": 0.5, "realized_pnl": 70.0},
    ])
    slot = {"side": "long", "qty": 0.035, "entry": 61000.0, "entry_ts": 500}
    px, _fee, _src, _x = await s._close_from_user_trades(slot)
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
def test_a2_真实止损记进_user_stop_而不夺走用户的止损():
    """11-27 那单：本地 62848.81，交易所真实 62200 → 必须学到 62200。

    ★ 2026-11-30 裁决 C 之后，学到的**位置**变了：不再是
      `adopted_pos["stop"]`，而是只读字段 `user_stop`。

      为什么必须换位置：裁决 C 把接管仓的止损交还用户，系统那侧 `stop`
      恒为 0。桥接若还往 `stop` 写，下一秒 `_sync_adopted_stop_order`
      又会清零并记一条 `adopted_no_stop` —— 每 5 分钟一条噪声，而且等于
      系统拐个弯又把止损管回去了（11-25 有过 1725 条/小时的先例）。

      但 11-27 这条修法的**目的不能丢**：用户改了止损而引擎还在用旧值，
      1R 会差 2.8 倍（352 vs 1000.8 点），MFE 从 1.08R 被算成 0.38R，
      所有「该不该出、回吐了多少」的判断全部失真。
      所以真实值仍然要进来，只是走 `user_stop` 这条只读线，
      再由 `_guard_position_for_adopted` 优先拿它当 1R 基准。
    """
    s = _Stub()
    s.adopted_pos = {"side": "short", "qty": 0.035, "entry": 61848.0,
                     "stop": 0.0}          # 裁决 C 之后系统侧止损恒为 0
    s.db = _Db([_stop_order(62200.0)])
    s._bridge_real_stop()
    assert s.adopted_pos["stop"] == 0.0, (
        "桥接把止损写回了 stop —— 下一秒会被清零，且等于系统又接管了止损")
    assert s.adopted_pos["user_stop"] == pytest.approx(62200.0)
    # R 距离必须跟着重算：|61848 - 62200| = 352
    assert s.adopted_pos["r_dist"] == pytest.approx(352.0)
    assert any(k == "adopted_user_stop" for k, _ in s.db.risks)


def test_a2_止损没变时不刷噪声():
    s = _Stub()
    s.adopted_pos = {"side": "short", "qty": 0.035, "entry": 61848.0,
                     "stop": 0.0, "user_stop": 62200.0}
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


# ==========================================================================
# B1 · 开仓成交不能当平仓成交
# ==========================================================================
@pytest.mark.asyncio
async def test_b1_开仓成交被排除():
    """实测反例：11-26 那两笔 BUY 是开多仓，不是平仓。

    真实流水：
      22:16:24 BUY 0.0100 @60758.40 realizedPnl=0     ← 开多仓
      22:26:01 BUY 0.0110 @60702.80 realizedPnl=0     ← 开多仓
      22:30:12 SELL 0.0210 @60728.00 realizedPnl=-0.0268 ← 平仓

    某空单的真实平仓成交若缺失，旧实现会吃掉那两笔开仓 BUY，
    把 60758.40/60702.80 的加权价当成平仓价。
    """
    s = _Stub(fills=[
        {"ts": 3000, "side": "BUY", "qty": 0.010, "price": 60758.40,
         "commission": 0.12, "realized_pnl": 0.0},
        {"ts": 4000, "side": "BUY", "qty": 0.011, "price": 60702.80,
         "commission": 0.13, "realized_pnl": 0.0},
    ])
    slot = {"side": "short", "qty": 0.021, "entry": 61210.0, "entry_ts": 1000}
    # 全是开仓成交 → 不许还原
    assert await s._close_from_user_trades(slot) is None


@pytest.mark.asyncio
async def test_b1_有平仓成交时只取它():
    """同一段流水里既有开仓也有平仓 → 只能取平仓那笔的价。"""
    s = _Stub(fills=[
        {"ts": 2000, "side": "BUY", "qty": 0.021, "price": 60000.0,
         "commission": 0.1, "realized_pnl": 0.0},        # 开多仓，排除
        {"ts": 3000, "side": "BUY", "qty": 0.021, "price": 61200.0,
         "commission": 0.2, "realized_pnl": -1.0},      # 平仓，采用
    ])
    slot = {"side": "short", "qty": 0.021, "entry": 61210.0, "entry_ts": 1000}
    px, fee, _src, xts = await s._close_from_user_trades(slot)
    assert px == pytest.approx(61200.0, abs=1e-6)
    assert fee == pytest.approx(0.2, abs=1e-9)
    assert xts == 3000


@pytest.mark.asyncio
async def test_b1_只有开仓成交时宁可返回_None():
    """宁可退回占位记账，也不能用错价 —— 错价看着像真的，更危险。"""
    s = _Stub(fills=[
        {"ts": 2000, "side": "BUY", "qty": 0.035, "price": 62206.80,
         "commission": 1.0, "realized_pnl": 0.0},
    ])
    slot = {"side": "short", "qty": 0.035, "entry": 61848.0, "entry_ts": 500}
    assert await s._close_from_user_trades(slot) is None


# ==========================================================================
# B2 · origin 必须活在持仓对象上
# ==========================================================================
def test_b2_pos_from_row_带回_origin():
    """重启恢复必须把 origin 带进持仓，否则减仓重记那行又变空串。"""
    s = _Stub()
    # `_pos_from_row` 会调这两个做止损合理性检查，跟本用例无关，打桩即可
    s._fallback_stop = lambda *a, **k: 0.0
    s._warn_if_stop_unreachable = lambda *a, **k: None
    row = {"side": "short", "qty": 0.035, "entry_price": 61848.0,
           "stop_price": 62200.0, "entry_ts": 1000, "id": 41,
           "max_hold_bars": 100, "open_reason": "实盘对账接管",
           "paper": 0, "fee": 0.0, "origin": "system"}
    pos = eng.DecisionEngine.__dict__["_pos_from_row"].__get__(s)(row)
    assert pos["origin"] == "system"


def test_b2_ours_映射成_system():
    """`_classify_position_delta` 返回 ours，落库必须翻成 system。

    否则看板三态匹配不上 → 又按 open_reason 判成「接管」，
    ERM-A4 对系统仓等于没修。
    """
    assert eng._prov_to_origin(eng.PROV_OURS) == "system"
    assert eng._prov_to_origin(eng.PROV_MANUAL) == "manual"
    assert eng._prov_to_origin(eng.PROV_UNKNOWN) == "unknown"
    assert eng._prov_to_origin("") == "unknown"


def test_b2_open_trade_查得出_origin():
    """`open_trade()` 的 SELECT 必须带上 origin 列。"""
    import inspect as _i

    src = _i.getsource(eng.TradeDB.open_trade) if hasattr(eng, "TradeDB") else ""
    # 走真实实现所在模块
    from ai_trader import trade_db as tdb

    src = _i.getsource(tdb.TradeDB.open_trade)
    assert "origin" in src
    src2 = _i.getsource(tdb.TradeDB.open_trades)
    assert "origin" in src2


# ==========================================================================
# B8 · 差额方向决定成交语义（#42 生产事故）
# ==========================================================================
def test_b8_仓变小只认平仓成交():
    """#42：本地 +0.08、交易所 0 → delta=-0.08。

    解释它的必须是那笔平仓 SELL（realizedPnl=-37.84），
    不能被同期的开仓 BUY 顶替。
    """
    fills = [                                   # 时间倒序
        {"ts": 5000, "side": "SELL", "qty": 0.08, "realized_pnl": -37.84,
         "client_id": "aos_manual"},
    ]
    used, ok = eng.fills_explaining_delta(fills, -0.08)
    assert ok is True
    assert used[0]["side"] == "SELL"


def test_b8_仓变大不认平仓成交():
    """反向同理：仓变大只能由开仓成交解释。"""
    fills = [
        {"ts": 5000, "side": "BUY", "qty": 0.08, "realized_pnl": -37.84},
        {"ts": 4000, "side": "BUY", "qty": 0.08, "realized_pnl": 0.0},
    ]
    used, ok = eng.fills_explaining_delta(fills, 0.08)
    assert ok is True
    assert used[0]["realized_pnl"] == 0.0       # 必须取开仓那笔


def test_b8_仓变小遇到开仓成交时不匹配():
    """只有开仓成交、却要求解释「仓变小」→ 凑不出，按未知处理。

    宁可 unknown 硬停，也不能拿开仓成交去冒充平仓。
    """
    fills = [{"ts": 5000, "side": "BUY", "qty": 0.08, "realized_pnl": 0.0}]
    used, ok = eng.fills_explaining_delta(fills, -0.08)
    assert ok is False


def test_b8_无realizedPnl时退回旧行为():
    """纸面/现货流水不带 realizedPnl（全 0）→ 不做语义过滤。

    否则一笔都匹配不上，正常对账全变 unknown 硬停。
    """
    fills = [{"ts": 5000, "side": "SELL", "qty": 0.08, "realized_pnl": 0.0}]
    used, ok = eng.fills_explaining_delta(fills, -0.08)
    assert ok is True


def _code_lines(fn) -> list:
    """只取真正的代码行（去掉注释与空行）。"""
    import inspect as _i

    out = []
    for ln in _i.getsource(fn).splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        out.append(s)
    return out


def test_b8_空仓分支必须收口不再落到接管():
    """回归：#42 的根因是空仓分支关完账没 return，
    继续走进「交易所有仓」分支，把已平掉的仓又"接管"一次。
    那一步让真实平仓价从未被查询，-37.84U 记成 0。

    ★ 但也不能一走了之：「仓库凭空消失」必须硬停
      （tests/test_guard_position_mismatch.py 钉着这条）。
      所以正确形态是：空仓分支在**分支内**做完硬停/接管判定后 return，
      而不是把控制流漏给下面的 else。
    """
    lines = _code_lines(eng.DecisionEngine._reconcile_positions)
    # 锚点改用「兜底（占位）分支撤残留地板单」那句。
    # ★ HALT-2（2026-12-04）之后这里不再是 `self._system_stop = {}`：
    #   价未知 = 不知道怎么消失的，必须**撤交易所侧**地板单而不是只清本地，
    #   所以锚点从「清记录」换成「撤记录」。判据（收口 + 硬停）不变。
    idx = max(i for i, s in enumerate(lines)
              if "撤掉残留地板单" in s)
    tail = lines[idx + 1:idx + 60]
    assert "return" in tail, "空仓分支没有收口，会漏进接管分支"
    # 收口之前必须已经把「仓库消失」的硬停判定做掉
    assert any("position_mismatch" in s for s in tail), \
        "空仓分支必须在 return 之前完成硬停判定，否则仓位凭空消失不会停"


def test_b8_接管判据必须覆盖交易所空仓():
    """`delta * ex_qty < 0` 在 ex_qty==0 时恒为假，必须显式覆盖。"""
    lines = _code_lines(eng.DecisionEngine._reconcile_positions)
    hit = [s for s in lines if s.startswith("if db_qty != 0 and (")]
    assert hit, "找不到那条判据"
    assert "abs(ex_qty) < 1e-9" in hit[0], \
        "缺『交易所空仓』这一条，本地有仓/交易所空仓会走进接管：%r" % (hit[0],)
