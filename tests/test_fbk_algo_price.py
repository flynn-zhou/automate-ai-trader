# -*- coding: utf-8 -*-
"""FBK-1：STOP（止损**限价**）单必须带 `price`，否则交易所 -1102 拒。

## 事故

2026-12-03 生产日志，反包（`fbk_continue`，用 `T.ORDER_STOP`）连续 4 次：

    HTTP 400 /fapi/v1/algoOrder:
    {"code":-1102,"msg":"Mandatory parameter 'price' was not sent, ..."}

反包 tag 117 天发生 **51 次、零成交**。看上去像"交易所抽风"，
实际是这张单从第一天起就长错了参数：`place_order` 收下 `price`，
但在改走 Algo 端点时**把它丢了**（`_place_algo` 的老签名里没有 price）。

## 为什么测试必须钉在「发给交易所的报文」上

这条 bug 能活这么久，是因为下游每一层都"看起来正常"：
引擎传了 price ✔、`place_order` 签名里有 price ✔、日志只说"下单失败" ✔。
**只有最后的 HTTP body 是错的。** 所以断言必须落在 `POST` 的 payload 上，
不能只断言"没报错"或"返回了 REJECTED"。

同理，`STOP_MARKET` 必须**不带** price（市价条件单没有委托价，
硬塞会被拒）—— 这条反向对照同样要有，否则修 A 会弄坏 B。
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.exchange import live as L          # noqa: E402


class _FakeFeed:
    last_price = 60000.0


class _FakeCfg:
    class trading:
        symbol = "BTCUSDT"


def _mk():
    """造一个只测 `_place_algo` 报文的最小执行器（不连网）。"""
    ex = L.LiveExecutor.__new__(L.LiveExecutor)
    ex.feed = _FakeFeed()
    ex.cfg = _FakeCfg()
    ex.halted = ""
    ex._sent = []

    async def _req(method, path, params=None, **kw):
        ex._sent.append((method, path, dict(params or {})))
        # 回一个够 `_as_algo_pending` 解析的最小响应
        return {"algoId": 3000000000000001, "algoStatus": "NEW",
                "symbol": "BTCUSDT", "side": params.get("side"),
                "type": params.get("type"), "quantity": params.get("quantity"),
                "triggerPrice": params.get("triggerPrice")}

    ex._req = _req
    ex._maybe_clear_halt = lambda: None
    return ex


SPEC = {"price_precision": 1, "qty_precision": 3, "step": 0.001,
        "tick": 0.1, "min_notional": 5.0}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# ------------------------------------------------------------------ 核心

def test_STOP_限价条件单必须发_price():
    """事故本体：`type=STOP` 不带 price → 交易所 -1102。"""
    ex = _mk()
    _run(ex._place_algo("BUY", 0.01, "STOP", 58955.0, False, "c1",
                        "CONTRACT_PRICE", SPEC, price=58661.7))
    assert ex._sent, "必须真的发出去一次"
    method, path, payload = ex._sent[0]
    assert method == "POST" and path == "/fapi/v1/algoOrder"
    assert "price" in payload, (
        "STOP 是止损**限价**单，交易所要求 price 必填；"
        "漏了就是 -1102（FBK-1 反包 51 次 tag 零成交的真因）")
    assert payload["price"] == "58661.7"
    assert payload["triggerPrice"] == "58955.0"
    assert payload["timeInForce"] == "GTC", "限价条件单必须带 timeInForce"


def test_STOP_MARKET_不许发_price():
    """反向对照：市价条件单没有委托价，硬塞会被拒。

    修 A 不能弄坏 B —— 这一条如果失败，说明修法变成了"给所有条件单塞 price"。
    """
    ex = _mk()
    _run(ex._place_algo("BUY", 0.01, "STOP_MARKET", 58955.0, False, "c2",
                        "CONTRACT_PRICE", SPEC, price=58661.7))
    payload = ex._sent[0][2]
    assert "price" not in payload, (
        "STOP_MARKET 的成交价由市场决定，没有委托价；发 price 会被交易所拒")
    assert payload["triggerPrice"] == "58955.0"


def test_没登记的类型不许假装要_price():
    """判据必须与实际支持的类型一致，不许有"声称支持但走不到"的分支。

    `TAKE_PROFIT`（限价止盈）不在 `_ALGO_TYPES` 里 —— 它根本不会被路由到
    algo 端点。若把它写进 `_ALGO_LIMIT_TYPES`，就会造出一个永远执行不到
    的分支，读代码的人会误以为系统支持它。
    """
    assert L.LiveExecutor._algo_needs_price("TAKE_PROFIT") is False
    assert L.LiveExecutor._needs_algo("TAKE_PROFIT") is False
    for t in L.LiveExecutor._ALGO_LIMIT_TYPES:
        assert L.LiveExecutor._needs_algo(t), (
            "%s 登记成「要 price 的限价条件单」，却没被路由到 algo 端点" % t)


def test_没给_price_时退回触发价而不是不发():
    """调用方没给 price 时，按项目既定口径（price 与触发价同值）退回。

    ★ 关键是**不许不发**：不发就是 -1102。宁可用同值也不能留空。
    """
    ex = _mk()
    _run(ex._place_algo("BUY", 0.01, "STOP", 58955.0, False, "c4",
                        "CONTRACT_PRICE", SPEC, price=None))
    payload = ex._sent[0][2]
    assert payload.get("price") == "58955.0", (
        "没给 price 时必须退回触发价，绝不能不发")


# ---------------------------------------------------- 接线：place_order 不得丢参

def test_place_order_把_price_透传到_algo_端点():
    """上一层的接线也要钉：`place_order` 收下 price 后必须传下去。

    事故就发生在这一层 —— 引擎传了、place_order 签名里有，
    但调 `_place_algo` 时把它丢了。只测 `_place_algo` 抓不到这个。
    """
    ex = _mk()
    ex._PENDING_TYPES = L.LiveExecutor._PENDING_TYPES
    ex.halted = ""
    ex.spec = lambda: _af(lambda: SPEC)
    ex.round_qty = lambda q, step: float(q)

    async def _go():
        return await ex.place_order("BUY", 0.01, order_type="STOP",
                                    price=58661.7, stop_price=58955.0,
                                    client_id="c5")

    _run(_go())
    payload = ex._sent[0][2]
    assert payload.get("price") == "58661.7", (
        "place_order 必须把 price 透传给 _place_algo，否则 STOP 单永远 -1102")


async def _af(fn):
    return fn()


def test_place_order_的_algo_分流判据覆盖_STOP():
    """判据本身：STOP 必须走 algo 端点（旧端点已下线 -4120）。"""
    assert L.LiveExecutor._needs_algo("STOP") is True
    assert L.LiveExecutor._needs_algo("STOP_MARKET") is True
    assert L.LiveExecutor._needs_algo("TAKE_PROFIT_MARKET") is True
    assert L.LiveExecutor._needs_algo("LIMIT") is False
    # 哪种要 price：只有限价型的
    assert L.LiveExecutor._algo_needs_price("STOP") is True
    assert L.LiveExecutor._algo_needs_price("STOP_MARKET") is False
    assert L.LiveExecutor._algo_needs_price("TAKE_PROFIT_MARKET") is False
