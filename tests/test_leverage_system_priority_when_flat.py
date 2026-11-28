# -*- coding: utf-8 -*-
"""空仓时「系统优先」：杠杆被外来挂单挡住 → 撤单腾保证金 → 重设 → 再下单。

用户 2026-11-28 原话：
「没有持仓时，以系统优先，合约金额和杠杆不对的时候，可以撤掉之前的
限价挂单，调整杠杆到系统要求的杠杆倍数，再下单」

## 为什么这条是保命的，不只是"顺手"

真实账户停在 103x（人工在 App 里设的），系统按 22x 算仓位与止损：
    22x  → 爆仓距离 4.045%%（要求 ≥3.867%%）✓
    103x → 爆仓距离 0.471%%               ✗
止损距离是 1.547%%，而 0.471%% < 1.547%% —— **止损单永远不会触发，
仓位先被强平**。所以"带着错配杠杆开仓"不是小事，是止损保护直接失效。

## 边界（同样重要）

有持仓时**绝不能**撤单：那张挂单可能正是保护这张仓位的止损单，
撤掉就是裸仓。所以本文件同时钉住"有持仓时不撤"。
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.exchange.live import LiveExecutor   # noqa: E402

SYMBOL = "BTCUSDT"


class _Cfg:
    class trading:
        max_leverage = 55.0
        symbol = SYMBOL


def _ex(cur_lev, has_pos=False, orders=()):
    e = LiveExecutor.__new__(LiveExecutor)
    e.cfg = _Cfg()
    e._lev_set_int = 0
    e._lev_set = 0.0
    posts = []

    async def _req(method, path, params=None):
        if method == "POST" and path.endswith("/leverage"):
            posts.append(int((params or {}).get("leverage") or 0))
        if path.endswith("/positionRisk"):
            return [{"symbol": SYMBOL, "leverage": str(cur_lev),
                     "positionAmt": "0.001" if has_pos else "0.000"}]
        return {}

    async def open_orders(symbol=None):
        return list(orders)

    e._req = _req
    e.open_orders = open_orders
    e.posts = posts
    return e


@pytest.mark.asyncio
async def test_空仓且有挂单时返回_skipped_orders_让调用方去撤单():
    """这是"可以撤掉之前的限价挂单"的触发信号。

    如果这里返回 skip 却不给出**原因分类**，调用方就分不清
    「该撤单」还是「绝不能撤单」—— 那正是把保命逻辑和亏钱逻辑
    混成一个布尔值的老毛病。
    """
    e = _ex(103, has_pos=False, orders=[{"client_id": "aos_coin_x"}])
    status = await e.set_leverage(22)
    assert status == "skipped_orders", "空仓+挂单必须报 skipped_orders，实际 %r" % (status,)
    assert not e.posts, "跳过时不该发设杠杆请求"


@pytest.mark.asyncio
async def test_有持仓时返回_skipped_position_由调用方尽力先降():
    """有持仓时执行器只报状态，**怎么处理由调用方决定**。

    ★ 2026-11-28 用户第二次纠正：调用方**不再**「绝不撤单、放弃降杠杆」，
      而是 `_clear_foreign_orders(include_own=True)` 撤掉占保证金的进场单
      （排除 reduceOnly 保护单）后重试，降不下来才跳过开仓。
      这条只钉执行器的契约：执行器自己不撤单（撤单是 engine 的职责，
      因为它要区分"外来单"与"我方 AI-pend-*"）。
    """
    e = _ex(103, has_pos=True, orders=[{"client_id": "aos_coin_x"}])
    status = await e.set_leverage(22)
    assert status == "skipped_position", "有持仓必须报 skipped_position，实际 %r" % (status,)
    assert not e.posts


@pytest.mark.asyncio
async def test_撤掉挂单后重试即可成功降杠杆():
    """撤单 → 再设一次：这才是"再下单"之前的完整动作。"""
    e = _ex(103, has_pos=False, orders=[{"client_id": "aos_coin_x"}])
    first = await e.set_leverage(22)
    assert first == "skipped_orders"
    # 模拟 engine._clear_foreign_orders 撤完单之后的账户状态
    async def _empty(symbol=None):
        return []
    e.open_orders = _empty
    second = await e.set_leverage(22)
    assert second == "set", "撤完挂单后应能降杠杆，实际 %r" % (second,)
    assert e.posts == [22]
