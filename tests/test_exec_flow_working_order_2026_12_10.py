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
