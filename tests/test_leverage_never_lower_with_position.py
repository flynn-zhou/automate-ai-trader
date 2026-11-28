# -*- coding: utf-8 -*-
"""设杠杆的「有持仓/有挂单不调低」保护（2026-11-28 用户裁决）。

用户原话：「有持仓的时候不要调低现有逐仓下的杠杆，不会成功的，
只有调大的可能，也不一定成功！」

## 为什么这条必须存在

逐仓下杠杆一变，交易所按**新杠杆重算**这张仓位的起始保证金。
调低 = 需要更多保证金，而保证金已被**持仓或挂单**占住 → 余下可用不够
→ `-2028 Leverage is smaller than permitted: insufficient margin balance`。
重试一万次也不会成，只会在日志里刷 ERROR。

实测（2026-11-28 上线前）：账户 103x、**空仓**、可用 51.60U，
一张人工 LIMIT BUY 0.09 BTC @57859（名义 5207U，103x 下占 50.6U）
把可用吃光 → 每次启动都报 −2028。

★ 关键点：**空仓但有挂单也一样失败**。所以判据不能只看持仓，
  这就是本文件第 3 条测试存在的理由。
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


def _mk(cur_lev, has_pos=False, orders=()):
    """造一个只够跑 set_leverage 的执行器，并记录所有请求。"""
    e = LiveExecutor.__new__(LiveExecutor)
    e.cfg = _Cfg()
    e._lev_set_int = 0
    e._lev_set = 0.0
    calls = []

    async def _req(method, path, params=None):
        calls.append((method, path, dict(params or {})))
        if path.endswith("/positionRisk"):
            return [{"symbol": SYMBOL, "leverage": str(cur_lev),
                     "positionAmt": "0.001" if has_pos else "0.000"}]
        return {}

    async def open_orders(symbol=None):
        return list(orders)

    e._req = _req
    e.open_orders = open_orders
    return e, calls


def _posts(calls):
    return [c for c in calls if c[0] == "POST" and c[1].endswith("/leverage")]


# ---------------------------------------------------------------- 不该发请求
@pytest.mark.asyncio
async def test_有持仓时不调低杠杆():
    """103x → 55x 且有持仓：跳过，这才是用户明确要求的行为。"""
    e, calls = _mk(103, has_pos=True)
    await e.set_leverage(55)
    assert not _posts(calls), "有持仓时不该发调低杠杆的请求：%r" % (_posts(calls),)
    # 缓存必须记**交易所真实值**，否则下次比较又会以为"早就设好了"
    assert e._lev_set_int == 103
    assert e._lev_set == 103.0


@pytest.mark.asyncio
async def test_空仓但有挂单时也不调低杠杆():
    """★ 这是真实踩到的场景：空仓、有挂单占着保证金，调低必然 −2028。"""
    e, calls = _mk(103, has_pos=False,
                   orders=[{"client_id": "aos_coin_Lu8p8rb0Kx4K1ro"}])
    await e.set_leverage(55)
    assert not _posts(calls), "有挂单占保证金时不该发调低请求"
    assert e._lev_set_int == 103


@pytest.mark.asyncio
async def test_目标等于当前时不重复发请求():
    e, calls = _mk(55, has_pos=True)
    await e.set_leverage(55)
    assert not _posts(calls)


# ---------------------------------------------------------------- 该发请求
@pytest.mark.asyncio
async def test_有持仓时允许调高杠杆():
    """调大可以尝试（不一定成功，失败由调用方回落）。"""
    e, calls = _mk(22, has_pos=True)
    await e.set_leverage(55)
    posts = _posts(calls)
    assert posts, "有持仓时调高应该发出请求"
    assert posts[0][2]["leverage"] == 55
    assert e._lev_set_int == 55


@pytest.mark.asyncio
async def test_空仓无挂单时允许调低杠杆():
    """干净账户下调低是合法的（能成功），不该被一刀切拦掉。"""
    e, calls = _mk(103, has_pos=False, orders=[])
    await e.set_leverage(55)
    posts = _posts(calls)
    assert posts, "空仓且无挂单时降杠杆应放行"
    assert posts[0][2]["leverage"] == 55


@pytest.mark.asyncio
async def test_杠杆向下取整不向上():
    """既有契约：向下取整。22.9 → 22（向上取整会让爆仓早于止损）。"""
    e, calls = _mk(10, has_pos=False, orders=[])
    await e.set_leverage(22.9)
    posts = _posts(calls)
    assert posts and posts[0][2]["leverage"] == 22


@pytest.mark.asyncio
async def test_查不到挂单时保守跳过降杠杆():
    """查询失败按"有挂单"处理：宁可保持现状，也不要在启动时刷 −2028 噪音。"""
    e, calls = _mk(103, has_pos=False, orders=[])

    async def boom(symbol=None):
        raise RuntimeError("网络失败")

    e.open_orders = boom
    await e.set_leverage(55)
    assert not _posts(calls), "查不到挂单时应保守跳过降杠杆"
