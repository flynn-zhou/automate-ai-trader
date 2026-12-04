# -*- coding: utf-8 -*-
"""P0-b / P0-c：成交回报接进账本 + 断线强制对账。

12-04 事故的上游：`ORDER_TRADE_UPDATE` 这条**快通道**一直在，
但只喂给了「账户流场」页面，`trading/` 目录零引用 ——
于是引擎只能靠 5 分钟全量对账才知道自己的单成交了。

这里钉住四件事：
  1. 我们的平仓成交会**补记**（不再等对账）
  2. ★ 引擎自己记过的那笔**不许再记一次**（双重记账）
  3. 外来单（用户手单）**不抢跑**，仍归对账接管逻辑
  4. 断线 → 强制全量对账
"""
from types import SimpleNamespace

import pytest

from ai_trader.trading import engine as E


def _eng(pos=None, close_calls=None):
    """最小引擎替身：只装本组测试需要的方法。"""
    st = SimpleNamespace()
    st.pos = pos
    st._pending_fills = []
    st._force_reconcile_now = False
    st._system_stop = {}
    st.risks = []
    st.pushed = []
    st.booked = []
    st.db = SimpleNamespace(log_risk=lambda k, d="": st.risks.append((k, d)))
    st._push = lambda title, body, key="", min_gap_s=0: st.pushed.append(
        (title, body))
    st._is_ours = lambda cid: str(cid or "").startswith("AI-")
    st._system_stop_state = lambda: st._system_stop
    st._system_stop_cid = lambda: E.DecisionEngine._system_stop_cid(st)

    def _settle(pos, qty, px, fee, reason, exit_ts=0):
        st.booked.append((qty, px, reason))
        return (10.0, 1.0, 9.0)

    st._settle_close = _settle
    for n in ("on_exchange_order_update", "_apply_pending_fills",
              "_apply_one_fill"):
        setattr(st, n, lambda *a, _n=n, **kw:
                getattr(E.DecisionEngine, _n)(st, *a, **kw))
    return st


def _order(cid="AI-pend-1", side="SELL", status="FILLED", qty=0.01,
           px=52000.0, reduce_only=True, xtype="TRADE", fee=0.5):
    return {"e": "ORDER_TRADE_UPDATE", "T": 1796367300000,
            "o": {"c": cid, "S": side, "X": status, "x": xtype,
                  "l": str(qty), "L": str(px), "ap": str(px),
                  "z": str(qty), "R": reduce_only, "n": str(fee)}}


def _pos(side="long", qty=0.01):
    return {"side": side, "qty": qty, "entry": 51000.0, "stop": 50000.0,
            "target": 53000.0, "entry_ts": 1796000000000, "fee": 0.5,
            "paper": 0}


# ---------------------------------------------------------------- 1 补记
def test_close_fill_is_booked_from_stream():
    """我们的平仓成交、而账上还有仓 → 必须补记。"""
    st = _eng(pos=_pos())
    E.DecisionEngine.on_exchange_order_update(st, _order(side="SELL"))
    n = E.DecisionEngine._apply_pending_fills(st)
    assert n == 1, "平仓成交没有补记"
    assert st.booked and st.booked[0][0] == pytest.approx(0.01)
    assert st.pos is None, "全平之后持仓没清空"


def test_short_close_fill_books_on_buy():
    st = _eng(pos=_pos(side="short"))
    E.DecisionEngine.on_exchange_order_update(st, _order(side="BUY"))
    assert E.DecisionEngine._apply_pending_fills(st) == 1


def test_partial_close_fill_keeps_remaining_position():
    st = _eng(pos=_pos(qty=0.03))
    E.DecisionEngine.on_exchange_order_update(st, _order(qty=0.01))
    assert E.DecisionEngine._apply_pending_fills(st) == 1
    assert st.pos is not None
    assert st.pos["qty"] == pytest.approx(0.02), "部分平仓后剩余量算错了"


# ---------------------------------------------------------------- 2 幂等
def test_engine_already_booked_fill_is_not_double_counted():
    """★★ 最重要的一条：引擎自己记过的成交不许再记一次。

    `_close()` 成功后 `self.pos` 已清空，同一笔成交随后从推流回来 ——
    此时账上无仓，必须跳过。否则每笔平仓都会变成两笔。
    """
    st = _eng(pos=None)                       # 已经平了、已记过
    E.DecisionEngine.on_exchange_order_update(st, _order())
    assert E.DecisionEngine._apply_pending_fills(st) == 0
    assert st.booked == [], "重复记账了：同一笔平仓被记了两次"


def test_same_fill_twice_books_only_once():
    st = _eng(pos=_pos())
    E.DecisionEngine.on_exchange_order_update(st, _order())
    E.DecisionEngine.on_exchange_order_update(st, _order())
    # 第一批把它们都消费掉，但同一批里第二条会因为 pos 已空而跳过
    n = E.DecisionEngine._apply_pending_fills(st)
    assert n == 1, "同一条报文的重复投递被记了 %d 次" % n


# ---------------------------------------------------------------- 3 外来单
def test_foreign_order_is_ignored():
    """用户手单不归这里管（归属与 origin 由对账的接管逻辑决定）。"""
    st = _eng(pos=_pos())
    E.DecisionEngine.on_exchange_order_update(
        st, _order(cid="web_abc123"))          # 不带 AI- 前缀
    assert E.DecisionEngine._apply_pending_fills(st) == 0
    assert st.booked == []


def test_floor_stop_order_is_accepted_by_cid():
    """地板单的 cid 不在 `_is_ours` 里，必须单独认。"""
    st = _eng(pos=_pos())
    st._system_stop = {"oid": "9", "cid": "AI-SLP-1"}
    E.DecisionEngine.on_exchange_order_update(st, _order(cid="AI-SLP-1"))
    assert E.DecisionEngine._apply_pending_fills(st) == 1


# ---------------------------------------------------------------- 4 只认成交
def test_non_trade_exec_type_ignored():
    st = _eng(pos=_pos())
    E.DecisionEngine.on_exchange_order_update(
        st, _order(xtype="NEW", qty=0))
    assert E.DecisionEngine._apply_pending_fills(st) == 0


def test_entry_fill_is_not_booked_as_close():
    """开仓成交（方向与持仓相同）不需要在这里记账。"""
    st = _eng(pos=_pos(side="long"))
    E.DecisionEngine.on_exchange_order_update(st, _order(side="BUY"))
    assert E.DecisionEngine._apply_pending_fills(st) == 0


def test_zero_price_fill_forces_reconcile():
    """成交没有价格：不猜，交给对账。"""
    st = _eng(pos=_pos())
    E.DecisionEngine.on_exchange_order_update(st, _order(px=0.0))
    assert E.DecisionEngine._apply_pending_fills(st) == 0
    assert st._force_reconcile_now is True


def test_malformed_message_never_raises():
    """推流解析失败绝不许影响交易主流程。"""
    st = _eng(pos=_pos())
    for bad in (None, {}, {"o": {}}, {"o": {"x": "TRADE"}},
                {"o": {"x": "TRADE", "l": "abc"}}):
        E.DecisionEngine.on_exchange_order_update(st, bad)


# ---------------------------------------------------------------- 5 断线
def test_stream_gap_forces_full_reconcile():
    """★ 断线期间的成交不补发 → 必须强制全量对账。"""
    st = _eng()
    st._force_reconcile_now = False
    E.DecisionEngine.on_exchange_stream_gap(st, "推流断开")
    assert st._force_reconcile_now is True
    assert "stream_gap_force_reconcile" in [k for k, _ in st.risks]


def test_gap_is_forwarded_from_account_service():
    """服务侧断开必须转给引擎（否则引擎永远不知道该对账）。"""
    import inspect
    from ai_trader.account.service import AccountService
    src = inspect.getsource(AccountService.on_stream_gap)
    body = "\n".join(l for l in src.splitlines()
                     if not l.strip().startswith("#"))
    assert "on_exchange_stream_gap(" in body


def test_main_binds_engine_to_account():
    """main.py 必须真的绑定，否则这一整套都是死代码。"""
    import inspect
    import ai_trader.main as M
    assert "bind_engine" in inspect.getsource(M)


def _run(coro):
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())
