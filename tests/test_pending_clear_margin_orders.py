"""撤「占保证金」的挂单 —— 为降杠杆腾地方（2026-11-28 用户第二次纠正）。

用户原话：
  「杠杆必须能调下来，把当前管的单子撤了不就下来了？」
  「你为了把杠杆降下来，撤的应该是占用保证金的买单啊！！！」

所以这条链的口径是：
  · 撤 = **占保证金**的进场挂单（多头 BUY LIMIT / 空头 SELL STOP）
  · 不撤 = `reduce_only` 的保护单（它不占保证金，撤了只会制造裸仓）
  · `include_own=True` 时连我方 `AI-pend-*` 进场单一起撤
    （只撤外来单的话保证金腾不干净，重试必然 −2028）

这三条任何一条写错，都会得到「撤了单、杠杆还是没降下来」或者
「把保护单撤了」这两种坏结果之一，而两者都不会报错。
"""

import types
from typing import Any, Dict, List, Optional

import pytest

from ai_trader.trading import engine as ENG


class _Db:
    def __init__(self) -> None:
        self.risks: List[Any] = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, str(detail)))


class _Order:
    def __init__(self, cid: str, reduce_only: bool = False) -> None:
        self.client_id = cid
        self.reduce_only = reduce_only
        self.working = True


class _Ex:
    """只实现 `_clear_foreign_orders` 用得到的那几个接口。"""

    def __init__(self, orders: List[_Order]) -> None:
        self._orders = orders
        self.cancelled: List[str] = []

    async def open_orders(self):
        return list(self._orders)

    async def query_order(self, client_id: str = "", order_id: str = ""):
        for o in self._orders:
            if o.client_id == client_id:
                return o
        return None

    async def cancel_order(self, client_id: str = "", order_id: str = "") -> bool:
        self.cancelled.append(client_id)
        return True


def _engine(orders: List[_Order]):
    st = types.SimpleNamespace(ex=_Ex(orders), db=_Db(), account=None)
    # 把真正的方法绑到假引擎上：这样测的是**生产实现**，不是复制品
    # `_is_ours` 是归属判定的唯一口径（账本优先、前缀兜底），
    # 撤单链路要经过它，所以必须绑真实现 —— 造一个假的就等于绕过了被测逻辑。
    st._is_ours = types.MethodType(ENG.DecisionEngine._is_ours, st)
    st._clear_foreign_orders = types.MethodType(
        ENG.DecisionEngine._clear_foreign_orders, st)
    return st


def _warrant():
    """一条**已授权**的撤单凭证。

    ★ 2026-12-01：降杠杆这条路径现在也必须带凭证（否则它就成了绕过
      「风险超标禁止撤单」红线的后门 —— 09:00 撤掉的第二张单正是从这里走的）。
      这个文件守的是**撤单纪律**（只撤外来 / include_own 口径 / reduceOnly
      永不撤），所以给它一条合规凭证，让断言继续打在纪律上。
    """
    from ai_trader.trading.cancel_warrant import CancelWarrant
    return CancelWarrant(thesis_id="t1", purpose="降杠杆测试",
                         need_margin=100.0, avail_margin=10.0,
                         shortfall=90.0, risk_u=8.0, risk_cap_u=8.0,
                         granted=True)


def _run(st, **kw):
    import asyncio
    kw.setdefault("warrant", _warrant())
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        st._clear_foreign_orders("t1", **kw))


def test_默认只撤外来单_不碰我方挂单():
    st = _engine([
        _Order("AI-pend-abc"),          # 我方进场单
        _Order("aos_manual_x"),         # 人工占位单
    ])
    assert _run(st) == 1
    assert st.ex.cancelled == ["aos_manual_x"], st.ex.cancelled


def test_include_own_连我方进场单一起撤():
    """降杠杆要的是起始保证金 —— 我方进场单同样占着，不撤就腾不干净。"""
    st = _engine([
        _Order("AI-pend-abc"),
        _Order("aos_manual_x"),
    ])
    assert _run(st, include_own=True) == 2
    assert sorted(st.ex.cancelled) == ["AI-pend-abc", "aos_manual_x"]


def test_reduce_only_保护单永不撤_即使_include_own():
    """保护单不占保证金。撤了就是裸仓 —— 这个代价比杠杆错配更大。"""
    st = _engine([
        _Order("AI-pend-abc"),
        _Order("AI-SLP-protect", reduce_only=True),
        _Order("aos_manual_reduce", reduce_only=True),
    ])
    assert _run(st, include_own=True) == 1
    assert st.ex.cancelled == ["AI-pend-abc"], st.ex.cancelled


def test_拉不到挂单列表时返回0不抛():
    """查不到就当作没撤到：调用方据此判定「没腾出保证金」，不会假成功。"""
    st = _engine([])

    async def _boom():
        raise RuntimeError("network down")

    st.ex.open_orders = _boom
    assert _run(st, include_own=True) == 0
