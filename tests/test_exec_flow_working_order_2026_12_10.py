# -*- coding: utf-8 -*-
"""T224（2026-12-10）：执行链路必须看得见「交易所上那张单」，并给得出终止。

## 来源（用户原话）

    「生产有一条 47870.8 的挂单，但是在执行链路看不到？我想取消来着！」

查下去：那是我们自己挂的 SELL **STOP** —— 条件单（clientAlgoId=AI-pend-…），
躺在交易所的 `/fapi/v1/openAlgoOrders` 里，普通挂单列表查不到。
而执行链路当时只显示**计划的入场价**，于是看到 47870.8 的人：

  · 认不出它属于哪条计划（面板上那一行只写着「入场 4788x」），
  · 不知道它是条件单（撤法不同：DELETE /fapi/v1/algoOrder 而不是 cancelOrder 的普通端点），
  · 更找不到撤它的按钮（人工终止按钮只在决策页，且执行链路没显示过这张单）。

这份测试钉死三条，任何一条退回去，用户就会第二次「看不到想撤的单」：

  ① **认单**：只认 client_id 的精确匹配（`pending_client_id(tid)`）。
     绝不用前缀/模糊匹配，也绝不拿计划价冒充挂单价 ——
     那两个「差不多」正是把排查拖成两轮的东西。
  ② **说清类型**：条件单/普通单的判定必须问**下单那一层**
     （`is_algo_order_type`），展示层不许自己写 `== "STOP"`。
     判不了时给 None（「类型未知」），不许默认成普通单。
  ③ **查不到就说没有**：返回 None，不返回 0 价占位 ——
     「0.00 着挂着」和「没挂」是两件完全相反的事。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.exchange.live import LiveExecutor, is_algo_order_type
from ai_trader.trading.engine import pending_client_id
from ai_trader.web.app import _stoppable_of, _working_order_of

TID = "下跌中继EMA多次拒绝上引线突破限价单|down|1796909400000|47870.8000"


def _idx(tid=TID, **rec):
    """按 client_id 造一份「交易所快照里的挂单」索引（值即交易所事实）。"""
    out = {"order_id": "3000002533609992", "type": "STOP",
           "price": 47870.8, "stop_price": 47870.8, "qty": 0.02}
    out.update(rec)
    return {str(pending_client_id(tid)): out}


# --------------------------------------------------------------- ① 认单

def test_working_order_is_matched_by_exact_client_id():
    """那张单必须能被认出来，且带的是**交易所上的价**，不是计划的入场价。"""
    w = _working_order_of(TID, _idx(), pending_client_id)
    assert w is not None
    assert w["client_id"] == str(pending_client_id(TID))
    assert w["price"] == 47870.8
    assert w["qty"] == 0.02
    assert w["order_id"] == "3000002533609992"


def test_working_order_ignores_orders_that_are_not_exactly_ours():
    """前缀相同但不是这一条计划的单，不许被认成它的。"""
    other = _idx("下跌中继EMA多次拒绝上引线突破限价单|down|1796909400000|47870.9000")
    assert _working_order_of(TID, other, pending_client_id) is None
    # 别人的单（用户手工单前缀 aos_coin_）也一样
    assert _working_order_of(
        TID, {"aos_coin_icb953CA9QkiF5zjrVPt": {"price": 1429.73}},
        pending_client_id) is None


# --------------------------------------------------------- ② 说清类型

def test_conditional_order_is_reported_as_conditional():
    """这是本次事故的主角：STOP 条件单必须被标成条件单。"""
    w = _working_order_of(TID, _idx(), pending_client_id)
    assert w["is_algo"] is True


def test_plain_limit_order_is_not_called_conditional():
    """对照组：普通限价单不许被说成条件单（否则撤单会走错端点）。"""
    w = _working_order_of(TID, _idx(type="LIMIT", stop_price=0.0),
                          pending_client_id)
    assert w["is_algo"] is False


def test_algo_type_judgement_has_exactly_one_source():
    """下单层与展示层必须用同一个判据（否则界面与交易所会各说各话）。"""
    for t in ("STOP", "stop", " STOP ", "LIMIT", "STOP_MARKET", "LIMIT", "", None):
        assert bool(is_algo_order_type(t)) == bool(LiveExecutor._algo_needs_price(t)), repr(t)


# ----------------------------------------------------- ③ 查不到就说没有

def test_no_order_on_exchange_says_none():
    """查不到就返回 None。**不许**返回 0 价占位。"""
    assert _working_order_of(TID, {}, pending_client_id) is None
    assert _working_order_of(TID, None, pending_client_id) is None


def test_missing_account_module_returns_none_instead_of_raising():
    """账户模块没起（纸面/只采集）时 pcd 为 None —— 不许抛。"""
    assert _working_order_of(TID, _idx(), None) is None


def test_broken_pcd_returns_none_instead_of_raising():
    """pcd 抛异常也不许把整条执行链路打成 500。"""
    def _boom(_tid):
        raise RuntimeError("no store")
    assert _working_order_of(TID, _idx(), _boom) is None


# --------------------------------------------------------- 终止按钮的判据

def test_stoppable_follows_filled_fact_not_state_word():
    """按钮判据是**成交事实**，不是状态字串。"""
    assert _stoppable_of({"filled_ts": 0, "state": "ARMED"}) is True
    assert _stoppable_of({"filled_ts": 0, "state": "EXPECTED"}) is True
    assert _stoppable_of({"filled_ts": 1796909400000, "state": "FILLED"}) is False
    # 状态写着已终止，但没成交过 —— 仍然不是「能不能终止」的依据
    assert _stoppable_of({"filled_ts": 0, "state": "CANCELLED"}) is True
    assert _stoppable_of({}) is True


# ============================================ 端到端：真的打一次 /api/trade/exec-flow
#
# ★ 为什么必须有这一条：上面那些只钉了纯函数。路由里少一个变量名
#   （`_pcd` / `_order_by_cid`）纯函数测试**全绿**，而生产上面板一打开就是
#   500 —— 用户看到的仍然是「看不到那张单」。这个项目吃过太多次这种亏。

def _cfg():
    from types import SimpleNamespace as _S
    return _S(web=_S(auth_token=""),
              store=_S(path="data/x.db"),
              trading=_S(mode="paper", strategy="pending", symbol="BTCUSDT",
                         exec_market="perp", risk_pct=8.0, leverage=22.0,
                         api_key="", api_secret=""),
              strategies={}, market=_S(http_proxy=""))


def _feed():
    from types import SimpleNamespace as _S
    return _S(store=None, snapshot=lambda: {"src": "test", "bars": {}})


class _Acct:
    """账户镜像替身：orders 里放那张**条件单**（交易所事实）。"""

    def __init__(self, orders):
        self._orders = orders
        from types import SimpleNamespace as _S
        self.hub = _S(subscribe=lambda: None, unsubscribe=lambda q: None)
        self.mirror = _S(stats=lambda: {"poller_ok": 0})
        self.store = _S(recent=lambda limit=0: [], since=lambda seq, limit=0: [],
                        search=lambda q, limit=0: [])

    def snapshot(self):
        return {"ts": 1, "balance": 117.0, "equity": 106.94, "available": 52.72,
                "stale": False, "stale_reason": "", "age_ms": 0,
                "positions": [], "orders": self._orders}

    def recent(self, limit=0):
        return []

    def state(self):
        return {"snapshot": self.snapshot(), "stats": {},
                "stream_connected": False, "stream_reconnects": 0,
                "poller_rounds": 0}


def test_exec_flow_route_exposes_the_conditional_order(tmp_path):
    """端到端：面板那一行必须带着「交易所上那张条件单」+ 可终止。"""
    from types import SimpleNamespace as _S
    from ai_trader.trading.pending_thesis_store import PendingThesisStore
    from ai_trader.web.app import create_app

    cid = str(pending_client_id(TID))
    orders = [{"client_id": cid, "qty": 0.02, "price": 47870.8,
               "stop_price": 47870.8, "type": "STOP",
               "order_id": "3000002533609992"}]

    st = PendingThesisStore(str(tmp_path / "p.db"))
    try:
        st.upsert_thesis({"thesis_id": TID,
                          "kind": "下跌中继EMA多次拒绝上引线突破限价单",
                          "direction": "down", "side": "SELL",
                          "order_type": "STOP", "order_price": 47870.8,
                          "stop_price": 48388.15, "bar_ts": 1796910600000,
                          "updated_ts": 1796911110642, "state": "ARMED",
                          "horizon_min": 90})
        eng = _S(pending=st, cfg=_cfg())
        app = create_app(_cfg(), _feed(), engine=eng, account=_Acct(orders))
        app.config["TESTING"] = True
        r = app.test_client().get("/api/trade/exec-flow?limit=8")
        assert r.status_code == 200, r.get_data(as_text=True)[:300]
        items = r.get_json()["items"]
        mine = [i for i in items if i["id"] == TID]
        assert mine, "这条计划没出现在执行链路里"
        it = mine[0]
        assert it["working"] is not None, "交易所上那张单没被带出来"
        assert it["working"]["client_id"] == cid
        assert it["working"]["type"] == "STOP"
        assert it["working"]["price"] == 47870.8
        assert it["working"]["qty"] == 0.02
        assert it["working"]["is_algo"] is True, "条件单没被标成条件单"
        assert it["stoppable"] is True
        assert it["manual_stop_ts"] == 0
    finally:
        try:
            st.close()
        except Exception:                      # noqa: BLE001
            pass


def test_exec_flow_route_says_no_order_when_exchange_has_none(tmp_path):
    """端到端对照组：交易所上没有它 → working 必须是 None，不许编一个 0 价。"""
    from types import SimpleNamespace as _S
    from ai_trader.trading.pending_thesis_store import PendingThesisStore
    from ai_trader.web.app import create_app

    st = PendingThesisStore(str(tmp_path / "p2.db"))
    try:
        st.upsert_thesis({"thesis_id": TID, "kind": "k", "direction": "down",
                          "order_type": "STOP", "order_price": 47870.8,
                          "bar_ts": 1796910600000, "updated_ts": 1796911110642,
                          "state": "EXPECTED"})
        eng = _S(pending=st, cfg=_cfg())
        app = create_app(_cfg(), _feed(), engine=eng,
                         account=_Acct([{"client_id": "aos_coin_other",
                                         "qty": 2.0, "price": 1429.73,
                                         "type": "LIMIT"}]))
        app.config["TESTING"] = True
        r = app.test_client().get("/api/trade/exec-flow?limit=8")
        assert r.status_code == 200
        it = [i for i in r.get_json()["items"] if i["id"] == TID][0]
        assert it["working"] is None
        assert it["stoppable"] is True
    finally:
        try:
            st.close()
        except Exception:                      # noqa: BLE001
            pass
