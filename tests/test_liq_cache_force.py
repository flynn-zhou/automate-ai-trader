"""爆仓价缓存策略：**观察可以吃缓存，动手必须重新问**（11-30 事故回归）。

事故现场：2026-11-30 16:00，一笔 0.060 BTC 的手工单在 19 秒内被判 4 次
「结构性缓冲 0.64 倍 < 2.50 倍，减仓 74.6%」，实际减仓
0.044 / 0.011 / 0.003 / 0.001，合计 0.059，只剩 0.001 粉尘。

根因不是判定公式（那个公式在它自己的前提内是对的），而是
`_liq_cache` 的 TTL = 300 秒，而接管仓的判定循环是 3 秒：
19 秒里的 4 次判定读的是**同一份爆仓价**，于是
`structural_buffer()` 恒为 0.64、`_reduce_fraction_for_buffer()` 恒返 74.6%，
每一轮都砍在**已经变小**的仓上 —— 几何衰减。

这组测试钉住的不是「缓存要多快刷新」，而是「**执行不可逆动作前必须
看到新鲜值**」这条纪律。
"""
from __future__ import annotations

import types

import pytest

from ai_trader.trading import engine as E


class _Ex(object):
    """交易所替身：只实现引擎会调的 `position()`，并数调用次数。"""

    def __init__(self, liq=1234.0, fail=False):
        self.calls = 0
        self.liq = liq
        self.fail = fail

    async def position(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("接口挂了")
        return {"liq_price": self.liq}


def _eng(ex):
    return types.SimpleNamespace(ex=ex, _liq_cache=None)


def _fn():
    return E.DecisionEngine._live_liq_price


@pytest.mark.asyncio
async def test_节流内复用缓存():
    ex = _Ex()
    eng = _eng(ex)
    assert await _fn()(eng) == 1234.0
    assert await _fn()(eng) == 1234.0
    assert ex.calls == 1, "5 分钟节流内不该重复问交易所（限频）"


@pytest.mark.asyncio
async def test_force必须绕过缓存():
    """★ 事故回归：这是 4 次减仓读到同一个 0.64 的直接原因。"""
    ex = _Ex()
    eng = _eng(ex)
    await _fn()(eng)
    ex.liq = 2000.0                     # 交易所那边爆仓价已经变了
    assert await _fn()(eng) == 1234.0, "不 force 时必须仍读缓存（慢变量走节流）"
    assert await _fn()(eng, force=True) == 2000.0, "force 必须重新问一次"
    assert ex.calls == 2


@pytest.mark.asyncio
async def test_取不到时明确返回0而不是推算值():
    ex = _Ex(fail=True)
    eng = _eng(ex)
    assert await _fn()(eng) == 0.0
    assert await _fn()(eng) == 0.0
    assert ex.calls == 1, "失败也要缓存 60 秒：不拿限频去撞一个正在故障的接口"


@pytest.mark.asyncio
async def test_没有position能力时返回0():
    eng = types.SimpleNamespace(ex=types.SimpleNamespace(), _liq_cache=None)
    assert await _fn()(eng) == 0.0
