# -*- coding: utf-8 -*-
"""2026-12-01 用户裁决 A：手工**平仓**与手工**开仓**必须对称对待。

用户原话：

> 有一个持仓不一致硬停正在挡住所有开仓，这个还有必要吗？
> 这个不就是账户模块范围内的职责吗？

`engine._reconcile_positions` 里有一条判据：交易所比本地账**少** →
`guard.position_mismatch()` 硬停并 return。而同一个函数里，手工**开仓**
早就有来源分流（`_classify_position_delta` → PROV_MANUAL → 接管、不硬停）。
同一个用户行为、同一个 §13.2 约定，两个方向待遇相反：
手工开仓只记事件，手工平仓永久停手。

而且硬停的实际效果比「保护」更糟：持仓还在交易所上跑，系统不再管它
（止损/止盈全停摆），同时所有新开仓被挡死。

修法：硬停之前**先问来源**。
  * 差额全由系统外成交解释 → 按真实成交把本地账对齐 → **不硬停**
  * 差额里有我们自己的单   → 我们漏了成交回报 → **照旧硬停**
  * 查不到 / 凑不出差额     → 不许猜 → **照旧硬停**

本文件钉住的是「不对称已经消除」，同时钉住「不许因此放过真漏账」。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.config import AppCfg                     # noqa: E402
from ai_trader.guard import Guard                       # noqa: E402
from ai_trader.trading import engine as E               # noqa: E402
from ai_trader.trading.trend import TrendStrategy       # noqa: E402

PX = 60000.0


# ======================================================================
# 第一组：`_align_manual_shrink` 本身
# ======================================================================

class _Guard:
    def __init__(self):
        self.mismatch = []
        self.closed = []
        self.adopted = []

    def position_mismatch(self, why):
        self.mismatch.append(why)

    def manual_position_closed(self, detail):
        self.closed.append(detail)

    def manual_position_adopted(self, detail):
        self.adopted.append(detail)


class _DB:
    def __init__(self):
        self.risk = []
        self.closed_trades = []

    def log_risk(self, kind, detail=""):
        self.risk.append((kind, detail))

    def close_trade(self, row):
        self.closed_trades.append(row)


def _engine(slots):
    """造一个只跑 `_align_manual_shrink` 的引擎。

    `_settle_close` 用的是**真实实现** —— 否则测的就不是"按真实成交对齐"，
    而只是"函数被调过"。
    """
    eng = E.DecisionEngine.__new__(E.DecisionEngine)
    eng.pos = slots.get("pos")
    eng.adopted_pos = slots.get("adopted")
    eng.db = _DB()
    eng.guard = _Guard()
    eng.tcfg = type("T", (), {"symbol": "BTCUSDT", "strategy": "s"})()
    return eng


def _slot(qty, entry=PX, side="long"):
    return {"qty": qty, "entry": entry, "side": side,
            "entry_ts": 1000, "fee": 0.0,
            "lots": [{"qty": qty, "entry": entry, "fee": 0.0, "ts": 1000}]}


def _fill(q, p, c=0.0, ts=2000, cid="aos_x"):
    return {"qty": q, "price": p, "commission": c, "ts": ts, "cid": cid}


@pytest.mark.asyncio
async def test_手工平仓_按真实成交对齐_不硬停():
    """用户手工平掉 0.004（本地 0.01 → 交易所 0.006）：
    必须按成交流水把本地账改到 0.006，且**不硬停**。"""
    eng = _engine({"pos": _slot(0.01)})
    ok = await eng._align_manual_shrink(0.004, [_fill(0.004, 61000.0, 0.05)], "why")
    assert ok is True
    assert abs(float(eng.pos["qty"]) - 0.006) < 1e-9, eng.pos
    assert eng.guard.mismatch == [], "手工平仓不该硬停"
    assert eng.guard.closed, "手工平仓必须留下事件+通知"
    assert any(k == "manual_position_closed" for k, _ in eng.db.risk)


@pytest.mark.asyncio
async def test_手工平仓_平光后槽要清空():
    """平光不清槽 → 重启后本地还记着这笔仓，变成幽灵仓。"""
    eng = _engine({"pos": _slot(0.01)})
    ok = await eng._align_manual_shrink(0.01, [_fill(0.01, 61000.0)], "why")
    assert ok is True
    assert eng.pos is None, "平光之后 self.pos 必须清掉"


@pytest.mark.asyncio
async def test_手工平仓先吃人工仓再吃系统仓():
    """归属顺序：用户手工平的是他自己的那部分。

    反过来的话，用户的动作会**悄悄改小系统仓** —— 策略的持仓量被一个
    它不知道的动作改变，之后所有出场计算都建立在错的数量上。
    """
    eng = _engine({"adopted": _slot(0.004, 59000.0), "pos": _slot(0.01)})
    ok = await eng._align_manual_shrink(0.004, [_fill(0.004, 61000.0)], "why")
    assert ok is True
    assert eng.adopted_pos is None, "应先平掉人工仓"
    assert abs(float(eng.pos["qty"]) - 0.01) < 1e-9, "系统仓不该被动到"


@pytest.mark.asyncio
async def test_差额比槽还大_不许糊过去():
    """槽里只有 0.01，差额 0.02 —— 这笔减少另有来源，必须返回 False 交给硬停。"""
    eng = _engine({"pos": _slot(0.01)})
    ok = await eng._align_manual_shrink(0.02, [_fill(0.02, 61000.0)], "why")
    assert ok is False, "量对不上时不许当成人工平仓糊过去"


@pytest.mark.asyncio
async def test_平仓价未知时不编价_记0且盈亏为空():
    """成交流水没有价格 → 传 0 给 `_settle_close`：**价未知就别假装有价**。

    ★★ 2026-12-09 改了这里的口径（原来是"用入场价占位、盈亏记 0"）：
      事故 trades#129 的真实净亏是 -7.0979，而账本记成 -0.5092（只有手续费）
      —— 因为平仓价被入场价占位，价差盈亏恒为 0，只剩手续费。
      「占位」在报表里看起来像真数据，比留空更危险。
      现在：exit_price=0（价未知）、盈亏列 NULL（没有结论）、标的价照记不进。
    """
    eng = _engine({"pos": _slot(0.01, PX)})
    ok = await eng._align_manual_shrink(
        0.004, [{"qty": 0.004, "price": 0.0, "ts": 2000}], "why")
    assert ok is True
    rows = eng.db.closed_trades
    assert rows, "应该有关账记录"
    for r in rows:
        assert float(r["exit_price"]) == 0.0, (
            "价未知时把入场价 %.2f 写进了 exit_price —— 又造了一条假平仓价" % PX)
        assert int(r["exit_price_known"]) == 0, "价未知却标成可信"
        assert r.get("pnl_net") is None, (
            "价未知时盈亏列必须为空（写 0/-fee 都会被读成真实结果），实际 %r"
            % (r.get("pnl_net"),))


# ======================================================================
# 第二组：端到端真的跑 `reconcile_live()`
#
# 上面测的是 `_align_manual_shrink` 本身。而用户报的问题发生在**调用点**：
# `_reconcile_positions` 那个分支有没有在硬停之前问来源。
# 只测被调函数、不测调用点，正是这个仓库吃过多次亏的形状
# （变异门禁 27 条里 7 条第一版存活，全都是这个原因）。
# ======================================================================

class _Hub:
    def publish(self, *a, **k):
        pass


class _Feed:
    def __init__(self, px=PX):
        self.last_price = px
        self.cfg = AppCfg()
        self.hub = _Hub()
        self.src = "WS"

        class _Agg:
            def current(self, iv):
                class _B:
                    close = px
                return _B()
        self.agg = _Agg()


class _DB2:
    def __init__(self):
        self.risks = []
        self.closed = []

    def log_risk(self, k, m):
        self.risks.append((k, m))

    def log_decision(self, *a, **k):
        pass

    def log_order(self, d):
        pass

    def log_fill(self, d):
        pass

    def log_trade(self, d):
        return 1

    def log_equity(self, d):
        pass

    def close_trade(self, d):
        self.closed.append(d)

    def open_trade(self, d):
        return None


class _ExFill:
    """带成交历史能力的执行器替身。

    `PROV_MANUAL` / `PROV_OURS` 由 `classify_delta` 按 cid 判 ——
    `aos_*` 是用户手工单（系统外），`AI-*` 是我们的单。
    """

    name = "live"
    supports_fill_history = True

    def __init__(self, qty, fills):
        self.qty = qty
        self.fills = fills

    async def equity(self):
        return {"balance": 100.0, "unrealized": 0.0,
                "equity": 100.0 + self.qty * PX,
                "position_qty": self.qty,
                "position_side": "long" if self.qty else ""}

    async def mark_price(self):
        return PX

    async def position(self):
        return {"qty": self.qty, "entry": PX,
                "side": "long" if self.qty else ""}

    async def recent_fills(self, days_back=7):
        return self.fills


def _eng2(ex, db_qty):
    cfg = AppCfg()
    cfg.trading.strategy = "trend"
    cfg.trading.exec_market = "live"
    cfg.trading.sma_lookback = 5
    db = _DB2()
    g = Guard(cfg)
    e = E.DecisionEngine(cfg, _Feed(), ex, db, guard=g)
    e.trend = TrendStrategy(cfg.trading, symbol="BTCUSDT")
    e.trend.seeded = True
    e.trend.need_reconcile = False
    e.pos = {"side": "long", "qty": db_qty, "entry": PX,
             "stop": PX * 0.75, "target": 0.0, "entry_ts": 1, "bars": 0,
             "best": PX, "worst": PX, "trade_id": 1,
             "max_hold_bars": 10 ** 9, "open_reason": "", "fee": 0.1,
             "signal": "trend", "dust": 0.0}
    return e, db, g


@pytest.mark.asyncio
async def test_端到端_用户手工平掉一部分_不硬停且账被对齐():
    """本地 0.01 / 交易所 0.006，解释差额的成交是用户的 `aos_*` 单。

    修之前：这里会 `position_mismatch()` 硬停，`can_open()` 变假，
            从此所有新开仓被挡死（用户 2026-12-01 实际遇到的状态）。
    修之后：按成交流水把本地对齐到 0.006，继续交易。
    """
    ex = _ExFill(0.006, [{"client_id": "aos_manual_close", "qty": 0.004,
                          "price": 61000.0, "commission": 0.02,
                          "ts": 2000, "side": "SELL"}])
    e, db, g = _eng2(ex, db_qty=0.01)
    await e.reconcile_live()
    ok, why = g.can_open()
    assert ok, "用户手工平仓不该让系统停止开仓，实际 can_open=%r（%s）" % (ok, why)
    assert g.st.halted_hard is False
    assert e.pos is not None and abs(float(e.pos["qty"]) - 0.006) < 1e-9, \
        "本地账必须对齐到交易所真实量，实际 %r" % (e.pos,)
    assert any(k == "manual_position_closed" for k, _ in db.risks), \
        "对齐必须留痕（risk=manual_position_closed）"


@pytest.mark.asyncio
async def test_端到端_我们自己漏了成交回报_必须硬停():
    """★ 安全阀的端到端版本：差额由**我们自己的单**解释（AI- 前缀，
    生产上是账本登记过的 client_id）→ 仍然硬停，一条都不许放过。"""
    ex = _ExFill(0.006, [{"client_id": "AI-pend-1796107500000", "qty": 0.004,
                          "price": 61000.0, "commission": 0.02,
                          "ts": 2000, "side": "SELL"}])
    e, db, g = _eng2(ex, db_qty=0.01)
    await e.reconcile_live()
    ok, why = g.can_open()
    assert not ok, ("这笔减少里有我们自己的成交——说明我们漏了成交回报，"
                    "必须硬停，实际 can_open=%r" % (ok,))
    assert g.st.halted_hard is True
    assert "对账" in (why or "")
    # ★ 还必须**说清为什么停**：`position_shrunk_by_own_fill` 这条 risk
    #   是人事后唯一能区分「我们自己漏了回报」和「来源根本查不到」的地方。
    #   变异门禁抓到过：不写这条时测试全绿 —— 硬停本身照旧发生，
    #   少了的是「停下来之后人知不知道该去查什么」。
    kinds = [k for k, _ in db.risks]
    assert "position_shrunk_by_own_fill" in kinds, (
        "硬停了却没留下「是我们的单造成的」这条线索 —— 人只能看到"
        "「账实不符」，不知道该去查漏掉的成交回报。实际 risk=%r" % (kinds,))


@pytest.mark.asyncio
async def test_端到端_查不到成交来源_仍然硬停():
    """执行器查不到成交历史时不许放宽：放宽等于赌没人动过仓位。"""
    ex = _ExFill(0.006, [])
    e, _db, g = _eng2(ex, db_qty=0.01)
    await e.reconcile_live()
    ok, _why = g.can_open()
    assert not ok, "凑不出差额来源时必须硬停（不许猜）"
    assert g.st.halted_hard is True
