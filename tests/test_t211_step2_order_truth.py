# -*- coding: utf-8 -*-
"""T211 第二步：订单状态也走「交易所事实 + 带 TTL 的缓存」，不再等 5 分钟。

## 缺口（T212 的根因）

`on_exchange_order_update` 原来只处理 `x == "TRADE"`（成交），且只处理
**我方**的单。于是：

  · 用户撤单/改单 → 报文被直接丢弃；
  · 我方挂单被撤/过期（非成交）→ 同样丢弃；
  · 结果：本地视图最长 **5 分钟**不收敛（只靠周期对账逐张 REST 查单）。

而这段时间里状态机会继续按「它还挂着」判断 —— 甚至用 K 线推断出一次
并不存在的成交（`fill_bar_ts` 的老坑）。

## 改法

· 引擎新增 `_order_truth` 缓存：推流里**任何**报文的最终状态都记下来
  （不分 x 类型、不分归属），带 `ORDER_TRUTH_TTL_MS = 15min`；
· `pending_own_order_probe()` 优先读它，只有拿不到/已过期才走 REST 查单；
· 读不到仍退回原路径 —— 缓存是**加速**，不是新的真相来源。
"""
from __future__ import annotations

import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import engine as E                     # noqa: E402

TID = "15m反包K|down|1796430600000|44622.8800"


class _Ex:
    """执行器替身：记录查单次数。"""

    name = "live"

    def __init__(self, status="NEW", qty=0.0):
        self.status = status
        self.qty = qty
        self.queries = []

    async def query_order(self, client_id=""):
        self.queries.append(client_id)
        return types.SimpleNamespace(status=self.status,
                                     executed_qty=self.qty)


def _eng():
    eng = types.SimpleNamespace()
    eng._order_truth = {}
    eng._order_truth_note = types.MethodType(E.DecisionEngine._order_truth_note, eng)
    eng._order_truth_status = types.MethodType(
        E.DecisionEngine._order_truth_status, eng)
    eng.on_exchange_order_update = types.MethodType(
        E.DecisionEngine.on_exchange_order_update, eng)
    eng._is_ours = lambda cid: str(cid).startswith("AI-")
    eng._system_stop_cid = lambda: ""
    eng._pending_fills = []
    return eng


def _msg(x="CANCELED", status="CANCELED", cid=None, qty=0.0, ap=0.0, ours=True):
    _cid = cid if cid is not None else E.pending_client_id(TID)
    # l = 本次成交量。TRADE 报文里它必须 > 0，否则引擎正确地提前返回
    # （原来这里恒为 "0"，于是"成交进队列"那条测试测的是空路径）。
    _last = qty if x == "TRADE" else 0.0
    return {"e": "ORDER_TRADE_UPDATE", "E": 1796430600000,
            "o": {"c": _cid, "x": x, "X": status, "S": "BUY",
                  "l": str(_last), "z": str(qty), "L": str(ap), "ap": str(ap),
                  "n": "0", "R": False}}


# ---------------------------------------------------------------- 秒级生效

@pytest.mark.asyncio
async def test_cancelled_order_is_known_without_a_rest_call():
    """★ 核心：推流说撤了，查单就必须立刻知道，且**不再问交易所**。"""
    eng = _eng()
    ex = _Ex(status="NEW")           # REST 那边还会说 NEW（旧视图）
    eng.on_exchange_order_update(_msg(x="CANCELED", status="CANCELED"))
    st, qty = await E.pending_own_order_probe(
        ex, TID, truth=eng._order_truth_status)
    assert st == "CANCELED", "推流已经说撤单，查单却拿到 %r" % (st,)
    assert ex.queries == [], (
        "明明有新鲜事实还要去问交易所（%d 次）—— 5 分钟不收敛的根就在这里"
        % len(ex.queries))


@pytest.mark.asyncio
async def test_filled_order_returns_the_filled_qty_from_the_stream():
    """成交也走同一条快路径：状态 + 已成交量都来自推流。"""
    eng = _eng()
    ex = _Ex(status="NEW")
    eng.on_exchange_order_update(_msg(x="TRADE", status="FILLED", qty=0.002, ap=44600))
    got = await E.pending_own_filled_qty(ex, TID, truth=eng._order_truth_status)
    assert got == pytest.approx(0.002), "推流说成交 0.002，却拿到 %r" % (got,)
    assert ex.queries == [], "有新鲜成交事实还去问交易所"


@pytest.mark.asyncio
async def test_fresh_truth_beats_a_stale_rest_answer():
    """两侧矛盾时以**推流**为准（它更近），这正是"事实优先于缓存"的对偶。"""
    eng = _eng()
    ex = _Ex(status="NEW")           # REST 仍在说 NEW
    eng.on_exchange_order_update(_msg(x="TRADE", status="FILLED", qty=0.003, ap=1.0))
    q = await E.pending_own_filled_qty(ex, TID, truth=eng._order_truth_status)
    assert q == pytest.approx(0.003)
    assert ex.queries == []


# ---------------------------------------------------------------- 回落与边界

@pytest.mark.asyncio
async def test_expired_truth_falls_back_to_rest():
    """超过 TTL 的事实不可信 → 退回 REST 查单（宁可多一次请求）。"""
    eng = _eng()
    ex = _Ex(status="CANCELED")
    eng.on_exchange_order_update(_msg(x="CANCELED", status="CANCELED"))
    # 手动把它变旧
    for row in eng._order_truth.values():
        row["seen_ms"] -= E.ORDER_TRUTH_TTL_MS + 1000
    st, _ = await E.pending_own_order_probe(ex, TID, truth=eng._order_truth_status)
    assert st == "CANCELED", "过期后仍应拿到 REST 的答案"
    assert len(ex.queries) == 1, "过期后必须真的去问交易所"


@pytest.mark.asyncio
async def test_no_truth_falls_back_to_rest():
    """没有任何推流事实时行为完全不变（缓存是加速，不是新的依赖）。"""
    eng = _eng()
    ex = _Ex(status="NEW")
    st, _ = await E.pending_own_order_probe(ex, TID, truth=eng._order_truth_status)
    assert st == "NEW"
    assert len(ex.queries) == 1


@pytest.mark.asyncio
async def test_probe_without_truth_reader_still_works():
    """老调用方式（不传 truth）必须照旧可用 —— 不改既有契约。"""
    ex = _Ex(status="NEW")
    st, _ = await E.pending_own_order_probe(ex, TID)
    assert st == "NEW"
    assert len(ex.queries) == 1


# ---------------------------------------------------------------- 覆盖面

def test_user_orders_are_recorded_too():
    """★ 用户手挂的单（非 AI- 前缀）以前被直接丢弃，现在也要记下状态。

    这是"用户改单后系统 5 分钟才知道"的另一半：账户挂单里有人家的单，
    引擎以前对它们完全瞎着。
    """
    eng = _eng()
    eng.on_exchange_order_update(_msg(x="NEW", status="NEW", cid="aos_coin_abc"))
    st, qty, age = eng._order_truth_status("aos_coin_abc")
    assert st == "NEW", "用户单的状态没有被记下来（以前直接 return 了）"
    assert age >= 0


def test_order_truth_is_capped():
    """缓存不能无限长（推流是长期运行的）。"""
    eng = _eng()
    for i in range(500):
        eng.on_exchange_order_update(_msg(x="NEW", status="NEW", cid="AI-%d" % i))
    assert len(eng._order_truth) <= 400, (
        "订单事实缓存没有上限：%d 条" % len(eng._order_truth))


def test_trade_messages_still_queue_a_fill():
    """回归：TRADE 报文仍然要进 `_pending_fills`（不能被新逻辑吃掉）。"""
    eng = _eng()
    eng.on_exchange_order_update(
        _msg(x="TRADE", status="FILLED", qty=0.001, ap=44600.0))
    assert eng._pending_fills, "成交报文没有进待记账队列"