# -*- coding: utf-8 -*-
"""降杠杆收敛不了 → **放弃这一笔开仓**，且一张挂单都不许撤（2026-12-09 裁决）。

用户原话：
  「授权收紧的前提是无论如何系统的决策不要停止，如果挂不出单，
    执行链路写明原因」

裁定选项 **(b)**：降不了杠杆就放弃这一笔，原因写进执行链路；
**不撤销任何挂单**（尤其是用户手工挂的那些）。

历史（为什么这条必须钉住）：
  · 2026-12-01 为了降杠杆把这个账户所有外来挂单全清，一秒内撤光两张；
  · 2026-12-09 14:45 又撤了两张（aos_GI5MEXNwirS9jlmjtdUt /
    aos_zxig2CdFd2wy0vsKIHl9）。
  那两张是**用户的**低位做多单。代价不该由用户的挂单承担。

所以本文件锁三件事：
  1. 未收敛 → 返回失败 + 原因（含「未收敛」「不撤销任何挂单」）+ 风险事件；
  2. 整条路径**一次都不调用** _clear_foreign_orders（行为 + 源码双保险）；
  3. 收敛成功时照常下单（证明「放弃」只在未收敛时发生，不是把路径整个掐了）。
"""
import asyncio
import io
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import engine as E

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TID = "突破左侧阻力回撤挂单|up|1796802300000|48077.3000"


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


class _FakeDB(object):
    def __init__(self):
        self.risks = []
        self.orders = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def log_order(self, row):
        self.orders.append(row)

    def risk_kinds(self):
        return [k for k, _ in self.risks]


class _Warrant(object):
    def __init__(self, granted=True, deny_reason=""):
        self.granted = granted
        self.deny_reason = deny_reason
        self.purpose = "降杠杆到 21 倍（为挂单腾起始保证金）"


def _engine(lev_status="skipped_orders", placed=None):
    """够 _place_pending_order 跑完的替身；_clear_foreign_orders 是**间谍**。"""
    st = SimpleNamespace()
    st.db = _FakeDB()
    st.tcfg = SimpleNamespace(symbol="BTCUSDT", strategy="pending")
    st.pushes = []
    st._push = lambda title, body, key="", min_gap_s=0: st.pushes.append(
        (title, body, key))
    st.clear_calls = []

    async def _clear_foreign_orders(*a, **kw):
        st.clear_calls.append((a, kw))
        return 0

    st._clear_foreign_orders = _clear_foreign_orders

    class _Ex(object):
        def __init__(self):
            self.place_calls = []
            self.lev_calls = []

        async def set_leverage(self, lev, symbol=None):
            self.lev_calls.append(lev)
            return lev_status

        async def place_order(self, side, qty, order_type="LIMIT", price=0.0,
                              stop_price=None, client_id=""):
            self.place_calls.append((side, qty, order_type, price, client_id))
            return (placed or SimpleNamespace(order_id="X1", status="NEW")), ""

    st.ex = _Ex()
    return st


def _intent():
    return SimpleNamespace(thesis_id=TID, side="LONG", order_type="LIMIT",
                           entry=48077.3, stop=47577.8, client_id="AI-pend-deadbeef",
                           bar_ts=1796802300000)


def _ctx():
    return {"qty": 0.01, "leverage": 21.0, "need_margin": 100.0,
            "avail_margin": 40.0, "risk_actual": 1.0, "risk_cap": 5.0,
            "stop_pct": 1.5}


def test_降杠杆收敛不了就放弃这一笔且一张挂单都不撤(monkeypatch):
    """★★ 2026-12-09 裁决 (b) 的正身。"""
    monkeypatch.setattr(E, "judge_cancel_warrant",
                        lambda **kw: _Warrant(granted=True))
    st = _engine(lev_status="skipped_orders")

    ok, order, why = _run(E.DecisionEngine._place_pending_order(
        st, _intent(), _ctx()))

    assert ok is False, "杠杆没降到系统要求时不许开仓"
    assert order is None, "放弃开仓时不许返回订单"
    assert "未收敛" in why, "失败原因要写清「杠杆未收敛」，实际：%r" % (why,)
    assert "不撤销任何挂单" in why, (
        "失败原因必须写明「按裁决不撤销任何挂单」，实际：%r" % (why,))
    assert "放弃" in why, "原因要写清后果是放弃这一笔，实际：%r" % (why,)
    # 核心断言：一张挂单都没撤，也没下单。
    assert st.clear_calls == [], (
        "2026-12-09 裁决：降杠杆**不许撤销任何挂单**，实际调用 "
        "_clear_foreign_orders %d 次" % len(st.clear_calls))
    assert st.ex.place_calls == [], "放弃开仓却还是下了单"
    # 留痕：执行链路能查到（风险事件 + 推送各一条）。
    assert "leverage_not_converged" in st.db.risk_kinds(), (
        "必须落 leverage_not_converged，实际：%s" % (st.db.risk_kinds(),))
    assert any(k == "leverage_not_converged" for _, _, k in st.pushes), (
        "推送也要带上这条（看板靠它），实际：%r" % (st.pushes,))
    # 决策没有停：整个过程没有抛异常，且《放弃》是显式返回值。
    assert st.ex.lev_calls == [21.0], "必须真的尝试过把杠杆设到目标值"


def test_撤单授权被拒时同样一张都不撤(monkeypatch):
    """授权被拒 ≠ 可以随便撤。这条路径本来就该「不接受→不动任何单」。"""
    monkeypatch.setattr(E, "judge_cancel_warrant",
                        lambda **kw: _Warrant(granted=False,
                                             deny_reason="证据不足"))
    st = _engine(lev_status="skipped_orders")

    ok, order, why = _run(E.DecisionEngine._place_pending_order(
        st, _intent(), _ctx()))
    assert ok is False
    assert "证据不足" in why, "要把拒因原样传出去，实际：%r" % (why,)
    assert st.clear_calls == [], "授权被拒时更不许撤单"
    assert st.ex.place_calls == []
    assert "cancel_warrant_denied" in st.db.risk_kinds()


def test_杠杆收敛成功时照常下单(monkeypatch):
    """控制组：证明「放弃」只在未收敛时发生，这条路径没有被整个掐断。"""
    monkeypatch.setattr(E, "judge_cancel_warrant",
                        lambda **kw: _Warrant(granted=True))
    st = _engine(lev_status="set")

    ok, order, err = _run(E.DecisionEngine._place_pending_order(
        st, _intent(), _ctx()))
    assert ok is True, "杠杆收敛成功时必须照常下单，实际 err=%r" % (err,)
    assert order is not None
    assert len(st.ex.place_calls) == 1, "应当只下一张单"
    assert st.clear_calls == [], "收敛成功时也不该撤任何挂单"
    assert "pending_placed" in st.db.risk_kinds()


def test_源码里这条路径不再调用_clear_foreign_orders():
    """结构守卫：把「不撤任何挂单」钉在源码层。

    行为测试只覆盖了 skipped_orders 这一条分支；如果哪天有人把
    _clear_foreign_orders 加回别的分支（比如 skipped_position），
    行为测试未必红。函数体里出现这个调用名就当场失败。
    """
    src = io.open(os.path.join(ROOT, "ai_trader", "trading", "engine.py"),
                  encoding="utf-8").read()
    i = src.find("async def _place_pending_order")
    assert i > 0, "找不到 _place_pending_order"
    j = src.find("async def _pending_cancel(", i)
    assert j > i, "找不到 _place_pending_order 的结束边界"
    body = src[i:j]
    # ★ 只查**代码行**：注释里记录历史（「以前这里是 _clear_foreign_orders」）
    #   是好事，不该被这条守卫判红。
    code = "\n".join(ln for ln in body.splitlines()
                     if not ln.lstrip().startswith("#"))
    assert "_clear_foreign_orders(" not in code, (
        "_place_pending_order 里又出现了 _clear_foreign_orders 调用 —— "
        "2026-12-09 裁决明确不许为了降杠杆撤任何挂单")
    assert "leverage_not_converged" in body, (
        "未收敛必须落 leverage_not_converged（执行链路要能查到原因）")
