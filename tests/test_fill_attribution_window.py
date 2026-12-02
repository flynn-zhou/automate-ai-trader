# -*- coding: utf-8 -*-
"""成交归属必须**查得全**（2026-12-02 生产事故：手工做 T 必硬停）。

要守的不变量
------------
1. **早挂晚成**的手工限价单也能补上 `client_id`。
   下单时间远早于成交时间，窗口只取「成交前 1 分钟」就查不到它。
2. 单量超过一页（1000 条）时必须**往回翻页**，否则后面的永远查不到。
3. allOrders 仍查不到的，逐笔问交易所补（限次）；**查不到保持 None**。
4. 查询失败保持 None（unknown → 硬停），绝不猜成 manual。
5. 已经有 `client_id` 的成交不被覆盖。

为什么这些"查不到"必须修
------------------------
`client_id is None` 在 `classify_delta` 里是**一票否决**：
只要解释差额的成交里有一笔是 None，整笔判 unknown → 硬停，
而 `mismatch` **永不自动解除**（要人按按钮/复位）。

生产实测对照（同一账号、同一小时）：
  07:37 差 0.035 / 49 笔解释 → unknown → 硬停
  07:44 差 0.015 / 1 笔解释  → manual  → 只记事件

差额越大，要凑的成交越多，越容易碰上一张「早挂晚成」的单 ——
也就是说：**用户手工做 T 做得越勤，越必然踩中**。

★ 修的是「把事实查清楚」，不是「放宽判据」：
  None 仍然等于 unknown、仍然硬停；只是让它**只表示真的查不到**。
"""
import os
import sys
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.exchange import live as L

FILL_TS = 1796168240000
DAY_MS = 86400000


class _FakeEx:
    """最小执行器替身：只提供归属查询真正用到的东西。

    ★ 必须挂**真方法**而不只是一个 `_req` 属性：`_attach_client_ids`
      现在会调 `self._orders_client_ids` / `self._lookup_client_ids_by_order`。
      （第一版我只塞了 `_req`，8 条测试全挂在 AttributeError 上 ——
      「测试替身比生产少一个能力」正是这个仓库反复踩的坑。）
    """

    cfg = NS(trading=NS(symbol="BTCUSDT"))
    _attach_client_ids = L.LiveExecutor._attach_client_ids
    _orders_client_ids = L.LiveExecutor._orders_client_ids
    _lookup_client_ids_by_order = L.LiveExecutor._lookup_client_ids_by_order

    def __init__(self, handler):
        self._req = handler

    async def attach(self, fills):
        await self._attach_client_ids(fills)


def _ex(handler):
    return _FakeEx(handler)


def _fills(*pairs):
    return [{"ts": ts, "client_id": "", "order_id": oid} for ts, oid in pairs]


@pytest.mark.asyncio
async def test_早挂晚成的单也能补上归属():
    """★ 本文件最重要的一条 —— 直接对应生产事故。

    用户两天前挂的限价单今天成交：窗口若只从「成交时间 - 60 秒」开始，
    这张单根本不在里面 → orderId 查不到 → client_id=None → unknown → 硬停。
    """
    order_time = FILL_TS - 2 * DAY_MS
    seen_start = []

    async def handler(method, path, params=None):
        if path != "/fapi/v1/allOrders":
            raise AssertionError("不该走到逐笔兜底：%s" % path)
        seen_start.append(params["startTime"])
        return [{"orderId": 11, "clientOrderId": "aos_coin_x",
                 "time": order_time}]

    fills = _fills((FILL_TS, 11))
    await _ex(handler).attach(fills)

    assert seen_start and seen_start[0] <= order_time, (
        u"查询窗口没有往回覆盖到下单时间：start=%s order_time=%s"
        % (seen_start[:1], order_time))
    assert fills[0]["client_id"] == "aos_coin_x", (
        u"早挂晚成的单没补上归属，会被判 unknown 并硬停")


@pytest.mark.asyncio
async def test_单页截断时会往回翻页():
    """allOrders 一页 1000 条；单量超过一页时必须翻页。

    ★ 假服务器必须**按时间窗过滤并按时间倒序截断**，否则测不到翻页：
      第一版我让它「第二次调用就返回目标单」，结果连「不翻页」的实现
      也能过 —— 外层的时间分块恰好给了它第二次机会。
      变异门禁当场揪出来（存活：归属查询_满页也不再往回翻），
      证明一个不忠实的桩会让整条判据失去守卫。
    """
    order_time = FILL_TS - 1001                     # 比 1000 条都早一点
    all_orders = ([{"orderId": 11, "clientOrderId": "AI-pend-x",
                    "time": order_time}] +
                  [{"orderId": 1000 + i, "clientOrderId": "",
                    "time": FILL_TS - 1 - i} for i in range(1000)])
    pages = []

    async def handler(method, path, params=None):
        if path != "/fapi/v1/allOrders":
            raise AssertionError("不该走到逐笔兜底：%s" % path)
        lo, hi = params["startTime"], params["endTime"]
        pages.append((lo, hi))
        hit = [o for o in all_orders if lo <= o["time"] <= hi]
        hit.sort(key=lambda o: o["time"], reverse=True)   # 交易所按时间倒序
        return hit[:int(params.get("limit") or 1000)]     # 满页就截断

    fills = _fills((FILL_TS, 11))
    await _ex(handler).attach(fills)

    assert len(pages) >= 2, (
        u"满一页之后没有往回翻，第二页之后的单永远查不到（%d 次请求）"
        % len(pages))
    assert pages[1][1] < pages[0][1], u"翻页没有把 endTime 往前挪"
    assert fills[0]["client_id"] == "AI-pend-x"


@pytest.mark.asyncio
async def test_allOrders查不到时逐笔问交易所():
    """allOrders 窗口可能仍覆盖不到（挂超过 7 天），逐笔查是最后一道。"""
    order_calls = []

    async def handler(method, path, params=None):
        if path == "/fapi/v1/allOrders":
            return []
        if path == "/fapi/v1/order":
            order_calls.append(params.get("orderId"))
            return {"orderId": 77, "clientOrderId": "aos_coin_y"}
        raise AssertionError(path)

    fills = _fills((FILL_TS, 77))
    await _ex(handler).attach(fills)

    assert order_calls == [77]
    assert fills[0]["client_id"] == "aos_coin_y"


@pytest.mark.asyncio
async def test_逐笔也查不到就保持None绝不猜成manual():
    """★ 保守方向不能破：查不到 ≠ 不是我们的。

    把 None 猜成 manual 会让「我们漏了成交回报」这种真故障**不再硬停**，
    代价是我们不知道自己的敞口还在不在。
    """
    async def handler(method, path, params=None):
        if path == "/fapi/v1/allOrders":
            return []
        raise L.LiveError("查单失败")

    fills = _fills((FILL_TS, 88))
    await _ex(handler).attach(fills)

    assert fills[0]["client_id"] is None, (
        u"查不到被猜成了 manual/空串 —— 真漏账将不再硬停")


@pytest.mark.asyncio
async def test_allOrders整个失败时保持None而不是抛出去():
    """对账链路不能因为归属查询失败就崩掉（那会让整轮对账作废）。"""
    async def handler(method, path, params=None):
        raise L.LiveError("网络抖动")

    fills = _fills((FILL_TS, 99))
    await _ex(handler).attach(fills)

    assert fills[0]["client_id"] is None


@pytest.mark.asyncio
async def test_已经有归属的成交不被覆盖():
    """只处理 client_id == "" 的成交；已判定过的不许重查、不许改写。"""
    calls = []

    async def handler(method, path, params=None):
        calls.append(path)
        return []

    fills = [{"ts": FILL_TS, "client_id": "AI-pend-abc", "order_id": 5}]
    await _ex(handler).attach(fills)

    assert calls == [], u"已经有归属的成交不该再触发查询"
    assert fills[0]["client_id"] == "AI-pend-abc"


@pytest.mark.asyncio
async def test_同一张单的多笔部分成交只问一次():
    """逐笔兜底必须去重：49 笔成交可能来自同一张单，问 49 次是浪费配额。"""
    order_calls = []

    async def handler(method, path, params=None):
        if path == "/fapi/v1/allOrders":
            return []
        order_calls.append(params.get("orderId"))
        return {"orderId": 42, "clientOrderId": "aos_coin_z"}

    fills = _fills(*[(FILL_TS - i, 42) for i in range(5)])
    await _ex(handler).attach(fills)

    assert order_calls == [42], u"同一张单被问了 %d 次" % len(order_calls)
    assert all(f["client_id"] == "aos_coin_z" for f in fills)


@pytest.mark.asyncio
async def test_逐笔补查有次数上限():
    """上限存在的理由：这是对账链路，不能为一个归属把配额打光。"""
    order_calls = []

    async def handler(method, path, params=None):
        if path == "/fapi/v1/allOrders":
            return []
        order_calls.append(params.get("orderId"))
        return {"orderId": params.get("orderId"), "clientOrderId": ""}

    fills = _fills(*[(FILL_TS - i, 1000 + i) for i in range(40)])
    await _ex(handler).attach(fills)

    assert len(order_calls) <= L._ORDER_MAX_LOOKUPS, (
        u"逐笔补查没有上限：发了 %d 次" % len(order_calls))


@pytest.mark.asyncio
async def test_响应里没有clientOrderId字段时保持None():
    """形状不对时宁可未知。

    `cur.get('clientOrderId') or ''` 会把「缺字段」静默变成空串，
    而空串的语义是「交易所明确说这是手单」—— 那是猜出来的事实。
    """
    async def handler(method, path, params=None):
        if path == "/fapi/v1/allOrders":
            return []
        return {"orderId": 7, "status": "FILLED"}   # 没有 clientOrderId

    fills = _fills((FILL_TS, 7))
    await _ex(handler).attach(fills)

    assert fills[0]["client_id"] is None
