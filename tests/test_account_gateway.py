"""订单网关：系统对账户的一切写操作都必须经过这里。

用户的原话是判据：

> 「系统要增删改查单子必须走账户模块！如果你这做不到，那么我觉得毫无意义。」

这个文件证明三件事：

1. **包装器真的拦得住** —— 引擎里任何一处 `self.ex.place_order(...)`
   都会穿过网关，不需要改调用点（改调用点就会漏，漏的那处不报错）。
2. **主键以交易所回填的为准** —— 用我们编的 id 落账，后面查/撤都查不到。
3. **落账本失败不许拦住下单** —— 观察坏了，动作照做；
   尤其平仓：不让平仓是无限风险。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_trader.account import events as EV
from ai_trader.account import provenance
from ai_trader.account.gateway import OrderGateway
from ai_trader.account.store import AccountStore


class _Order:
    def __init__(self, status="NEW", client_id="", qty=0.02, price=59640.0):
        self.status = status
        self.client_id = client_id
        self.qty = qty
        self.price = price
        self.order_id = "123456"


class _Live:
    """最小执行器替身：属性、读方法、写方法都要有。"""

    def __init__(self):
        self.cfg = SimpleNamespace(trading=SimpleNamespace(symbol="BTCUSDT"))
        self.halted = ""
        self.placed = []
        self.cancelled = []
        self.leverage = 21.0
        self.backfill_cid = ""      # 非空 = 模拟交易所回填 clientOrderId

    # 读
    async def equity(self):
        return {"equity": 106.94}

    async def position(self):
        return {"qty": 0.02}

    async def open_orders(self):
        return []

    # 写
    async def place_order(self, side, qty, order_type="LIMIT", price=None,
                          stop_price=None, reduce_only=False, client_id="",
                          working_type="CONTRACT_PRICE"):
        cid = self.backfill_cid or client_id
        self.placed.append((side, qty, order_type, price, reduce_only, cid))
        return _Order("NEW", cid, qty, price or 0.0), ""

    async def market_order(self, side, qty, reason="", reduce_only=False,
                           client_id=""):
        self.placed.append((side, qty, "MARKET", None, reduce_only, client_id))
        return _Order("FILLED", client_id, qty, 0.0)

    async def cancel_order(self, order_id="", client_id="", symbol=None):
        self.cancelled.append((order_id, client_id))
        return True

    async def set_leverage(self, lev):
        self.leverage = lev


@pytest.fixture()
def env(tmp_path):
    store = AccountStore(str(tmp_path / "account.db"))
    live = _Live()
    evs = []
    gw = OrderGateway(live, store, on_event=evs.append)
    yield gw, live, store, evs
    store.close()


# --------------------------------------------------------------- 透传

@pytest.mark.asyncio
async def test_读操作原样透传_网关不做任何缓存(env):
    gw, live, _store, _evs = env
    assert (await gw.equity())["equity"] == pytest.approx(106.94)
    assert (await gw.position())["qty"] == pytest.approx(0.02)
    assert await gw.open_orders() == []


def test_属性写回内层执行器_不产生第二个影子副本(env):
    gw, live, _store, _evs = env
    gw.halted = "熔断中"
    assert live.halted == "熔断中", (
        "网关截住了属性写，引擎读到的是网关自己的副本 —— 两份状态")


def test_未定义的属性名照样能读到内层(env):
    gw, live, _store, _evs = env
    live.some_future_field = 42
    assert gw.some_future_field == 42, "新增执行器属性被网关挡掉了"


# --------------------------------------------------------------- 归属

@pytest.mark.asyncio
async def test_下单先记入账本_再认归属(env):
    gw, live, store, _evs = env
    assert store.ledger_ids() == set()
    await gw.place_order("SELL", 0.02, "LIMIT", 59640.0,
                         client_id="AI-pend-abc")
    assert "AI-pend-abc" in store.ledger_ids(), "下了单却没进账本"
    assert provenance.classify("AI-pend-abc", store.ledger_ids()) == provenance.SYSTEM


@pytest.mark.asyncio
async def test_归属改由账本决定_前缀不带AI也能认出是我方(env):
    """第 3 期的目标状态：前缀退出判定。"""
    gw, live, store, _evs = env
    await gw.place_order("BUY", 0.01, "LIMIT", 59000.0, client_id="mybot-7")
    assert provenance.classify("mybot-7", store.ledger_ids()) == provenance.SYSTEM, (
        "账本里有的单必须判为我方，与名字长什么样无关")


@pytest.mark.asyncio
async def test_交易所回填的client_id才是账本主键(env):
    gw, live, store, _evs = env
    live.backfill_cid = "X-BACKFILLED-1"
    await gw.place_order("SELL", 0.02, "LIMIT", 59640.0, client_id="AI-pend-x")
    assert "X-BACKFILLED-1" in store.ledger_ids(), (
        "用我们编的 id 落账，后面按交易所 id 查/撤会查不到")
    # 预写的占位行不许永远停在 SENDING（一个从不变化的幽灵状态）
    with store._lock:
        rows = store._conn.execute(
            "SELECT client_id, status FROM order_ledger ORDER BY client_id"
        ).fetchall()
    got = {r[0]: r[1] for r in rows}
    assert got["AI-pend-x"] == "SUPERSEDED", got
    assert got["X-BACKFILLED-1"] == "NEW", got


# --------------------------------------------------------------- 不对称

@pytest.mark.asyncio
async def test_账本写失败不许拦住下单(tmp_path):
    """★ 观察坏了，动作照做。不让平仓是无限风险。"""

    class _BrokenStore:
        def ledger_upsert(self, **k):
            raise OSError("磁盘满了")

        def op(self, **k):
            raise OSError("磁盘满了")

        def ledger_ids(self):
            raise OSError("磁盘满了")

    live = _Live()
    gw = OrderGateway(live, _BrokenStore())
    order, err = await gw.place_order("SELL", 0.02, "LIMIT", 59640.0,
                                      client_id="AI-pend-1")
    assert err == "" and order.status == "NEW"
    assert live.placed, "账本崩了导致单没下出去"
    assert gw.stats["ledger_fail"] >= 1, "落账失败必须可观测"
    assert gw.ledger_ids() == set(), "账本崩了要返回空集，不能抛"


@pytest.mark.asyncio
async def test_崩在下单请求中间也留下痕迹(env):
    """先写账本再发请求：进程崩在 HTTP 中间，账本里也有这条「SENDING」。"""
    gw, live, store, _evs = env

    async def _boom(**k):
        raise RuntimeError("连接被重置")

    live.place_order = _boom
    with pytest.raises(RuntimeError):
        await gw.place_order("SELL", 0.02, "LIMIT", 59640.0,
                             client_id="AI-pend-crash")
    assert "AI-pend-crash" in store.ledger_ids(), (
        "先下单后记账 → 崩在中间就什么都没有，而那张单已经在交易所上了")


# --------------------------------------------------------------- 留痕

@pytest.mark.asyncio
async def test_下单成功发ORDER_NEW事件(env):
    gw, live, _store, evs = env
    await gw.place_order("SELL", 0.02, "LIMIT", 59640.0, client_id="AI-pend-1")
    kinds = [e.kind for e in evs]
    assert EV.ORDER_NEW in kinds
    assert "SELL" in evs[-1].text and "59640" in evs[-1].text


@pytest.mark.asyncio
async def test_撤单成功发ORDER_CANCELED事件(env):
    gw, live, _store, evs = env
    assert await gw.cancel_order(order_id="123456") is True
    assert EV.ORDER_CANCELED in [e.kind for e in evs]


@pytest.mark.asyncio
async def test_被拒的单不谎报成功事件(env):
    gw, live, _store, evs = env
    live.place_order = lambda **k: _reject()
    order, err = await gw.place_order("SELL", 0.02, "LIMIT", 59640.0,
                                      client_id="AI-pend-1")
    assert err and EV.ORDER_NEW not in [e.kind for e in evs], (
        "挂单被拒却发了 ORDER_NEW —— 事件流开始撒谎，以后全不可信")


async def _reject():
    return _Order("REJECTED"), "余额不足"


@pytest.mark.asyncio
async def test_操作流水记录了动前与动后(env):
    gw, live, store, _evs = env
    await gw.place_order("SELL", 0.02, "LIMIT", 59640.0, client_id="AI-pend-1")
    with store._lock:
        rows = store._conn.execute(
            "SELECT stage, action FROM order_ops WHERE client_id=? ORDER BY id",
            ("AI-pend-1",)).fetchall()
    actions = [r[1] for r in rows]
    assert "place" in actions and "place_ok" in actions, (
        "没有「动之前」的流水，事后就分不清「没发出去」和「发出去了没回」")
