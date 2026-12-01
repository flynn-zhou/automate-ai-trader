# -*- coding: utf-8 -*-
"""订单网关的**集成**测试：判定 + 留痕 + 状态回写 + 装配链。

## 这一批在防什么（2026-12-01 审查发现的 6 处缺陷）

它们有一个共同特征：**单元测试全绿，生产里那层保护根本没接上**。

  · 网关用原始执行器覆盖了 `engine.ex`，生产边界被整个挤掉
  · `engine._is_ours()` 调 `self.account.ledger_ids()`，而那个方法不存在
  · 账本状态机不闭合：成交了账本永远是 NEW
  · `thesis_id` 读一个从不被赋值的 `_thesis_hint`

前两处之所以能活下来，是因为测试替身**比生产多一个能力**
（`tests/test_account_decision.py` 的假对象自己定义了 `ledger_ids`）。
所以这里刻意用**真实类**（真 store、真 gateway、真 boundary），
不用替身 —— 替身能通过的事，生产未必能。
"""
import asyncio

import pytest

from ai_trader.account import consistency as CN
from ai_trader.account import events as EV
from ai_trader.account import provenance
from ai_trader.account.gateway import OrderGateway
from ai_trader.account.store import AccountStore


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Order:
    """与 `exchange.base.PendingOrder` 同名同义的字段（不许多、不许少）。"""
    def __init__(self, client_id="AI-x", status="NEW", qty=1.0, price=100.0):
        self.client_id = client_id
        self.status = status
        self.qty = qty
        self.price = price


class Exec:
    """**真实形状**的执行器替身：只实现执行器真正有的方法。

    ★ 刻意不实现生产类没有的东西 —— 上一轮的事故正是
      「测试对象比生产类多一个方法」造成的。
    """
    def __init__(self):
        self.placed, self.cancelled, self.markets = [], [], []
        self.lev = []
        self.err = ""
        self.cancel_ok = True
        self.written = {}

    async def place_order(self, side, qty, order_type="LIMIT", price=None,
                          stop_price=None, reduce_only=False, client_id="",
                          working_type="CONTRACT_PRICE", thesis_id=""):
        self.placed.append(dict(side=side, qty=qty, price=price,
                                client_id=client_id, thesis_id=thesis_id,
                                stop_price=stop_price,
                                reduce_only=reduce_only))
        if self.err:
            return None, self.err
        return _Order(client_id=client_id or "AI-x"), ""

    async def market_order(self, side, qty, reason="", reduce_only=False,
                           client_id="", thesis_id=""):
        self.markets.append(dict(side=side, qty=qty, reason=reason,
                                 client_id=client_id))
        from ai_trader.exchange.base import FillResult
        return FillResult(ok=True, price=100.0, qty=qty, status="filled")

    async def cancel_order(self, order_id="", client_id="", symbol=None,
                           warrant=None, reason=""):
        self.cancelled.append(dict(client_id=client_id, order_id=order_id,
                                   reason=reason, warrant=warrant))
        return self.cancel_ok

    async def set_leverage(self, lev):
        self.lev.append(lev)

    # 读侧
    def equity(self):
        return 100.0

    async def available_margin(self):
        return 100.0


@pytest.fixture()
def env(tmp_path):
    store = AccountStore(str(tmp_path / "a.db"))
    ex = Exec()
    evs = []
    #: 覆盖用：设成非 None 就让判定吃一份指定的事实（造陈旧等场景）。
    facts = {"v": None}

    def _facts():
        """默认**从真实 store 推事实**，而不是给一份空 Facts。

        ★ 为什么这很重要（2026-12-01 变异门禁抓到）：第一版这里写死
          `CN.Facts()`（空账本），于是「账本视图漏 origin 列」这个变异
          活了下来 —— 因为测试根本没让判定读到账本。
          测试替身**比生产少一个能力**（生产会从 store 取 origin），
          它就没在守任何东西。

          事实的取法与 `AccountService.facts()` 保持一致：
          账本来自 store，交易所侧来自挂单视图。
        """
        if facts["v"] is not None:
            return facts["v"]
        ledger = store.ledger_view()
        alive = {cid for cid, row in ledger.items()
                 if str(row.get("status") or "").upper() in CN.ALIVE_CONFIRMED}
        return CN.Facts(ledger=ledger, exchange_alive=alive)

    gw = OrderGateway(ex, store, on_event=evs.append,
                      purpose_of=lambda cid, kw: provenance.guess_purpose(cid),
                      facts_provider=_facts)
    return dict(store=store, ex=ex, gw=gw, evs=evs, facts=facts)


# --------------------------------------------------------------- 留痕

def test_下单写账本并带thesis_id(env):
    gw, store, ex = env["gw"], env["store"], env["ex"]
    order, err = run(gw.place_order("BUY", 1.0, price=100.0,
                                    client_id="AI-pend-t1", thesis_id="t1"))
    assert err == "" and order is not None
    row = store.ledger_row("AI-pend-t1")
    assert row["thesis_id"] == "t1", "thesis_id 没写进账本（缺陷 #4 复发）"
    assert row["status"] in ("NEW", "SENT")
    # ★ thesis_id 的归属地是**账本**，不是订单参数：交易所没有这个概念，
    #   所以断言的是「账本记住了这条计划」，而不是「执行器收到了它」。
    assert ex.placed[0]["client_id"] == "AI-pend-t1"


def test_下单的client_id进了归属账本(env):
    """归属切换的**真实**链路：走真 store，不靠替身。"""
    gw, store = env["gw"], env["store"]
    run(gw.place_order("BUY", 1.0, price=100.0, client_id="AI-pend-t1"))
    assert "AI-pend-t1" in store.ledger_ids()
    assert provenance.classify("AI-pend-t1", store.ledger_ids()) == "SYSTEM"


def test_账本写失败不拦下单(tmp_path):
    """不对称 1：观察坏了，动作照做。"""
    class BadStore:
        def ledger_upsert(self, **kw):
            raise IOError("disk full")
        def op(self, **kw):
            raise IOError("disk full")
        def ledger_ids(self):
            return set()
    ex = Exec()
    gw = OrderGateway(ex, BadStore())
    order, err = run(gw.place_order("BUY", 1.0, price=100.0,
                                    client_id="AI-1"))
    assert err == "" and order is not None, "账本故障把下单拦住了"
    assert gw.stats["ledger_fail"] >= 1


def test_交易所失败也留痕(env):
    gw, store, ex = env["gw"], env["store"], env["ex"]
    ex.err = "insufficient margin"
    _o, err = run(gw.place_order("BUY", 1.0, price=100.0, client_id="AI-1"))
    assert err == "insufficient margin"
    assert store.ledger_row("AI-1")["status"] == "REJECTED"


def test_交易所回填client_id时以交易所的为准(env):
    """预写那条占位行必须标 SUPERSEDED，否则账本永远躺一个幽灵 SENDING。"""
    gw, store = env["gw"], env["store"]

    class Renaming(Exec):
        async def place_order(self, side, qty, **kw):
            return _Order(client_id="EXCHANGE-ID-9"), ""

    gw2 = OrderGateway(Renaming(), store)
    run(gw2.place_order("BUY", 1.0, price=100.0, client_id="AI-1"))
    assert store.ledger_row("AI-1")["status"] == "SUPERSEDED"
    assert store.ledger_row("EXCHANGE-ID-9")["status"] == "NEW"


# --------------------------------------------------------------- 判定接入

def test_重复下单在网关被拦且不发往交易所(env):
    gw, ex = env["gw"], env["ex"]
    env["facts"]["v"] = CN.Facts(
        ledger={"AI-pend-t1": {"status": "NEW", "thesis_id": "t1"}},
        exchange_alive={"AI-pend-t1"})
    order, err = run(gw.place_order("BUY", 1.0, price=100.0,
                                    client_id="AI-pend-t1", thesis_id="t1"))
    assert order is None
    assert CN.is_reject(err), err
    assert "DUP_CLIENT_ID" in err
    assert ex.placed == [], "被拦的单还是发给交易所了"
    assert any(e.kind == EV.ORDER_CONFLICT for e in env["evs"]), \
        "矛盾没有落成事件（用户要求「判断结果出来」）"


def test_同计划重复挂单被拦(env):
    gw, ex = env["gw"], env["ex"]
    env["facts"]["v"] = CN.Facts(
        ledger={"AI-pend-old": {"status": "NEW", "thesis_id": "t1"}},
        exchange_alive={"AI-pend-old"})
    order, err = run(gw.place_order("BUY", 1.0, price=100.0,
                                    client_id="AI-pend-new", thesis_id="t1"))
    assert order is None and "DUP_THESIS" in err
    assert ex.placed == []


def test_判定器抛异常时放行(env):
    """不对称 3：判据自己坏了，绝不拦（用户点名的风险）。"""
    gw, ex = env["gw"], env["ex"]
    env["facts"]["v"] = None

    def boom():
        raise RuntimeError("judge broke")
    object.__setattr__(gw, "_facts_provider", boom)
    order, err = run(gw.place_order("BUY", 1.0, price=100.0,
                                    client_id="AI-1"))
    assert err == "" and order is not None, "判定器故障把下单拦住了"
    assert len(ex.placed) == 1


def test_视图陈旧时增风险被拦且留事件(env):
    gw, ex = env["gw"], env["ex"]
    env["facts"]["v"] = CN.Facts(stale=True, stale_reason="轮询超时")
    order, err = run(gw.place_order("BUY", 1.0, price=100.0,
                                    client_id="AI-1"))
    assert order is None and "STALE_VIEW" in err
    assert ex.placed == []


def test_视图陈旧时平仓仍可达(env):
    """不对称 2：陈旧时拒绝开仓，但**允许平仓**。"""
    gw, ex = env["gw"], env["ex"]
    env["facts"]["v"] = CN.Facts(stale=True, stale_reason="轮询超时")
    fill = run(gw.market_order("SELL", 1.0, reduce_only=True,
                              client_id="AI-close-1"))
    assert getattr(fill, "ok", False), fill
    assert len(ex.markets) == 1


def test_市价单被拦时返回符合契约的拒单对象(env):
    """不能返回字符串：调用方到处写 `getattr(fill, "ok", False)`。"""
    gw = env["gw"]
    env["facts"]["v"] = CN.Facts(stale=True)
    fill = run(gw.market_order("BUY", 1.0, client_id="AI-1"))
    assert getattr(fill, "ok", None) is False
    assert CN.is_reject(getattr(fill, "reason", ""))


# --------------------------------------------------------------- 撤单

def test_撤单成功回写账本终态(env):
    """缺陷 #3 的直接回归：撤掉的单不能永远停在 NEW。"""
    gw, store = env["gw"], env["store"]
    run(gw.place_order("BUY", 1.0, price=100.0, client_id="AI-pend-t1"))
    assert store.ledger_row("AI-pend-t1")["status"] == "NEW"
    ok = run(gw.cancel_order(client_id="AI-pend-t1", reason="state"))
    assert ok
    assert store.ledger_row("AI-pend-t1")["status"] == "CANCELED"


def test_撤单把真实结论写进事件措辞(env):
    """「本来就不在」与「撤掉了」必须是两句话。"""
    gw, store = env["gw"], env["store"]
    run(gw.place_order("BUY", 1.0, price=100.0, client_id="AI-pend-t1"))
    env["facts"]["v"] = CN.Facts(
        ledger={"AI-pend-t1": {"status": "NEW"}}, exchange_alive=set())
    run(gw.cancel_order(client_id="AI-pend-t1", reason="state"))
    texts = [e.text for e in env["evs"] if e.kind == EV.ORDER_CANCELED]
    assert texts and "目的达成" in texts[-1], texts


def test_撤人工单无凭证被网关拦下且不发往交易所(env):
    gw, ex = env["gw"], env["ex"]
    env["facts"]["v"] = CN.Facts(exchange_alive={"MANUAL-9"})
    ok = run(gw.cancel_order(client_id="MANUAL-9", reason="leverage"))
    assert ok is False
    assert ex.cancelled == [], "红线被绕过：没有凭证还是去撤人工单了"
    assert any(e.kind == EV.ORDER_CONFLICT for e in env["evs"])


def test_撤人工单带凭证放行(env):
    gw, ex = env["gw"], env["ex"]
    env["facts"]["v"] = CN.Facts(exchange_alive={"MANUAL-9"})

    class W:
        granted = True
    ok = run(gw.cancel_order(client_id="MANUAL-9", reason="leverage",
                             warrant=W()))
    assert ok and len(ex.cancelled) == 1


def test_撤自己的单不需要凭证(env):
    gw, store, ex = env["gw"], env["store"], env["ex"]
    run(gw.place_order("BUY", 1.0, price=100.0, client_id="AI-pend-t1"))
    ok = run(gw.cancel_order(client_id="AI-pend-t1", reason="state"))
    assert ok and ex.cancelled[-1]["client_id"] == "AI-pend-t1"


# --------------------------------------------------------------- 改杠杆

def test_改杠杆留痕(env):
    gw, ex = env["gw"], env["ex"]
    run(gw.set_leverage(7))
    assert ex.lev == [7]


# --------------------------------------------------------------- 装配链

def test_网关包在边界外面时保护仍在链上():
    """★ 缺陷 #1 的直接回归测试。

    网关必须包 `engine.ex`（可能是 BoundaryExecutor），不能包原始执行器。
    """
    from ai_trader.trading.boundary import Boundary, BoundaryCfg, BoundaryExecutor
    inner = Exec()
    b = Boundary(BoundaryCfg(max_notional_ratio=100.0, kill_path="x"))
    boundary_ex = BoundaryExecutor(inner, b)
    store = AccountStore(":memory:")
    gw = OrderGateway(boundary_ex, store)

    from ai_trader.main import _describe_ex_chain
    chain, has_boundary = _describe_ex_chain(gw)
    assert has_boundary, "装配链里没有边界：%s" % chain
    assert chain.startswith("OrderGateway"), chain


def test_装配链能识别边界被挤掉():
    """反面：网关包原始执行器时，链上就没有边界 —— 这个也是这条断言的价值。"""
    store = AccountStore(":memory:")
    gw = OrderGateway(Exec(), store)
    from ai_trader.main import _describe_ex_chain
    _chain, has_boundary = _describe_ex_chain(gw)
    assert not has_boundary


def test_属性写穿到最内层执行器():
    """★ 代理套代理时，写必须一路到底（BoundaryExecutor 原来只有 __getattr__）。"""
    from ai_trader.trading.boundary import Boundary, BoundaryCfg, BoundaryExecutor
    inner = Exec()
    b = Boundary(BoundaryCfg(kill_path="x"))
    boundary_ex = BoundaryExecutor(inner, b)
    gw = OrderGateway(boundary_ex, AccountStore(":memory:"))
    gw.pos_side = "LONG"
    assert inner.written.get("pos_side") is None        # Exec 未定义该字段
    assert getattr(inner, "pos_side", None) == "LONG", \
        "属性只写在代理上，真实执行器没收到"


def test_边界写穿也不落私有字段():
    from ai_trader.trading.boundary import Boundary, BoundaryCfg, BoundaryExecutor
    inner = Exec()
    b = Boundary(BoundaryCfg(kill_path="x"))
    boundary_ex = BoundaryExecutor(inner, b)
    boundary_ex._custom = 1
    assert not hasattr(inner, "_custom"), "私有字段被写到执行器上了"


def test_边界代理自己就写穿_不靠网关():
    """★ 直接测 `BoundaryExecutor.__setattr__`，绕开网关。

    变异门禁抓到过：上面那条测试走的是 `OrderGateway.__setattr__`，
    它会自己沿 `_inner` 走到最内层 —— 于是**根本不经过**边界代理的
    `__setattr__`。删掉边界那份写穿，测试照样绿。

    「通过另一层间接验证」是本仓库反复出现的假绿形状：
    验证路径与要保护的那行代码不是同一条。
    """
    from ai_trader.trading.boundary import Boundary, BoundaryCfg, BoundaryExecutor
    inner = Exec()
    b = Boundary(BoundaryCfg(kill_path="x"))
    boundary_ex = BoundaryExecutor(inner, b)
    boundary_ex.pos_side = "SHORT"          # 必须落到真实执行器
    assert getattr(inner, "pos_side", None) == "SHORT", \
        "边界代理只写自己 —— 真实执行器永远收不到（读却穿得过去）"


# --------------------------------------------------------------- 账本回写

def test_推流成交回写账本状态():
    """★ 缺陷 #3 的**直接**回归：推流收到成交必须推进账本状态。

    变异门禁抓到过：上面 `test_撤单成功回写账本终态` 走的是
    `gateway.cancel_order`，而这条修的是 `on_stream_message` 里的
    `_writeback_order_status`。两条路完全不同 —— 撤单那条绿，
    推流那条可以整行删掉而没人发现。
    """
    from ai_trader.account.service import AccountService

    class Svc:
        _writeback_order_status = AccountService._writeback_order_status

        def __init__(self, store):
            self.store = store

    store = AccountStore(":memory:")
    store.ledger_upsert(client_id="AI-pend-t1", origin="SYSTEM",
                        purpose="engine", thesis_id="t1", symbol="BTCUSDT",
                        side="BUY", otype="LIMIT", qty=0.002, price=100.0,
                        stop_price=95.0, reduce_only=False, status="NEW",
                        ts=1, raw={})
    svc = Svc(store)
    svc._writeback_order_status({"X": "FILLED", "T": 1700000000000},
                                "AI-pend-t1")
    row = store.ledger_row("AI-pend-t1")
    assert row["status"] == "FILLED", "推流成交没有回写账本（幽灵活单）"
    # ★ 只改状态：订单参数必须原样保留
    assert row["qty"] == pytest.approx(0.002)
    assert row["price"] == pytest.approx(100.0)
    assert row["stop_price"] == pytest.approx(95.0)
    assert row["thesis_id"] == "t1"


def test_账本回写不凭空建行():
    """外来单/手单的成就不该让我们凭空建一条 SYSTEM 行。"""
    store = AccountStore(":memory:")
    assert store.ledger_set_status("MANUAL-9", "FILLED") is False
    assert store.ledger_row("MANUAL-9") == {}


def test_推流入口把成交推进账本():
    """★ 走**真实入口** `AccountService.on_stream_message`。

    变异门禁抓到过：上面 `test_推流成交回写账本状态` 直接调
    `_writeback_order_status`，于是把 `on_stream_message` 里那一行
    调用删掉（改成 pass），测试照样绿 —— 方法还在，只是没人调它。

    这是本仓库最经典的一族：**写好了但零调用**。
    所以必须从入口喂一条真实的 ORDER_TRADE_UPDATE。
    """
    from types import SimpleNamespace

    from ai_trader.account.service import AccountService

    tmp = __import__("tempfile").mkdtemp()
    cfg = SimpleNamespace(
        store=SimpleNamespace(path=tmp + "/market.db"),
        market=SimpleNamespace(http_proxy=""))
    ex = SimpleNamespace()

    async def _req(*a, **k):
        raise RuntimeError("no network in test")
    ex._req = _req
    svc = AccountService(cfg, ex, hub=SimpleNamespace(publish=lambda m: None),
                         store_path=tmp + "/account.db", enable_stream=False)

    # 先让账本里有一条我方单（NEW），模拟「刚挂出去」
    svc.store.ledger_upsert(
        client_id="AI-pend-t1", origin="SYSTEM", purpose="engine",
        thesis_id="t1", symbol="BTCUSDT", side="BUY", otype="LIMIT",
        qty=0.002, price=100.0, stop_price=95.0, reduce_only=False,
        status="NEW", ts=1, raw={})

    # 交易所推来「已成交」
    svc.on_stream_message({
        "e": "ORDER_TRADE_UPDATE",
        "o": {"c": "AI-pend-t1", "X": "FILLED", "T": 1700000000000,
              "s": "BTCUSDT", "S": "BUY", "q": "0.002",
              "ap": "100.0", "i": 42},
    })

    row = svc.store.ledger_row("AI-pend-t1")
    assert row["status"] == "FILLED", (
        "推流入口没有把成交推进账本 —— 账本里这张单永远是 NEW（幽灵活单），"
        "回溯工具会报出错误的生命周期")
    assert row["qty"] == pytest.approx(0.002), "回写状态时把订单参数抹掉了"


def test_下单崩在HTTP中间_账本仍留痕(env):
    """★ 不对称 2 的验收：**先记账再下单**。

    变异门禁抓到过：把「预写 SENDING 行」删掉，测试全绿 —— 因为成功
    路径上后面那次 `_ledger` 会把行写出来。可是预写的全部意义就在
    **失败/崩溃路径**：进程崩在 HTTP 请求中间时，那张单已经挂在交易所
    上了，而账本里一条痕迹都没有，于是没人知道它存在。

    所以必须让执行器**抛异常**，再检查账本。
    """
    class Exploding(Exec):
        async def place_order(self, side, qty, **kw):
            raise ConnectionError("网络在请求中途断了")

    gw = OrderGateway(Exploding(), env["store"])
    with pytest.raises(ConnectionError):
        run(gw.place_order("BUY", 1.0, price=100.0, client_id="AI-crash-1"))

    row = env["store"].ledger_row("AI-crash-1")
    assert row, "崩在 HTTP 中间 → 账本里什么都没有，而单可能已经挂上了"
    assert row["status"] == "SENDING", (
        "预写行的状态必须是 SENDING（不知道交易所收没收到），"
        "写成别的就是在替交易所下结论：%r" % (row["status"],))


# --------------------------------------------------------------- 漂移扫描

def _svc_with_drift(tmp_path, ledger=None, alive=None):
    """造一个只关心漂移扫描的服务。"""
    from types import SimpleNamespace

    from ai_trader.account.service import AccountService

    cfg = SimpleNamespace(
        store=SimpleNamespace(path=str(tmp_path / "market.db")),
        market=SimpleNamespace(http_proxy=""))
    ex = SimpleNamespace()

    async def _req(*a, **k):
        raise RuntimeError("no network in test")
    ex._req = _req
    svc = AccountService(cfg, ex, hub=SimpleNamespace(publish=lambda m: None),
                         store_path=str(tmp_path / "account.db"),
                         enable_stream=False)
    for cid, st in (ledger or {}).items():
        svc.store.ledger_upsert(client_id=cid, origin="SYSTEM",
                                purpose="engine", thesis_id="", symbol="BTCUSDT",
                                side="BUY", otype="LIMIT", qty=1.0, price=1.0,
                                stop_price=0.0, reduce_only=False,
                                status=st, ts=1, raw={})
    svc.mirror.apply_orders([
        {"client_id": c, "status": "NEW", "symbol": "BTCUSDT"} for c in (alive or [])
    ])
    return svc


def test_漂移扫描能发现未留痕单(tmp_path):
    """交易所上有、账本里没有 = 归属风险（09:00 红线的输入）。

    ★ 用 `emit=False` 看**纯探测结果**：默认的 emit=True 会顺手把这单纳管
      （见下面那条测试），于是 unknown 立刻归零。两件事必须分开测，
      否则「探测对不对」会被「纳管了没有」盖住。
    """
    svc = _svc_with_drift(tmp_path, ledger={}, alive=["MANUAL-1"])
    out = svc.verify_invariants(emit=False)
    assert out["unknown"] == ["MANUAL-1"]
    assert not out["ok"]


def test_未留痕单会被纳管成人工单_但归属判据不变(tmp_path):
    """★ 用户要求：「交易所上还有 1 张未留痕外来单，是我挂的，
    你要把我的单子同步进系统」。

    纳管的红线：**必须以 MANUAL 登记，不能变成我方单**。
    登记成 SYSTEM 等于把用户的单认成自己的 —— 系统从此会以主人的身份
    去撤它、改它，比看不见更危险（§13.2 裁决 C：止损归用户）。
    """
    svc = _svc_with_drift(tmp_path, ledger={}, alive=["MANUAL-1"])
    out = svc.verify_invariants()               # emit=True → 会纳管
    assert out["manual_registered"] == ["MANUAL-1"]
    assert out["unknown"] == [], "纳管之后它就不该再算漂移"

    row = svc.store.ledger_row("MANUAL-1")
    assert row, "没纳管 —— 账户视角里缺一张真实存在、真实占保证金的单"
    assert row["origin"] == "MANUAL", (
        "外来单被登记成 %r —— 归属判据被污染，系统会把用户的单当自己的"
        % (row["origin"],))
    assert "MANUAL-1" not in (svc.store.ledger_ids() or set()), (
        "`ledger_ids()` 是归属判据，人工单绝不能出现在里面")

    kinds = [e["kind"] for e in svc.recent(50)]
    assert "ORDER_ADOPTED_MANUAL" in kinds, "纳管必须留痕，否则是静默改账"


def test_纳管之后不重复登记也不刷屏(tmp_path):
    """纳管是一次性的：第二轮开始它已经在账本里了。"""
    svc = _svc_with_drift(tmp_path, ledger={}, alive=["MANUAL-1"])
    svc.verify_invariants()
    for _ in range(4):
        out = svc.verify_invariants()
        assert out["manual_registered"] == []
        assert out["unknown"] == []
    n = len([e for e in svc.recent(50) if e["kind"] == "ORDER_ADOPTED_MANUAL"])
    assert n == 1, "同一次纳管被反复上报（%d 条）" % n


def test_幽灵单只报一次_不刷屏(tmp_path):
    """★ 上线后发现：每 45 秒一条事件，一天 1900+ 条。

    这是本项目反复付代价的形状：一个**正常状态**被报成告警，人很快学会
    无视它，之后真出事没人看。所以只在漂移特征变化时发。

    这里必须用 `ghost`（账本说活、交易所没有）—— 未留痕单会被纳管，
    纳管之后就不算漂移了，用它测去重测不到东西。
    """
    svc = _svc_with_drift(tmp_path, ledger={"AI-g1": "NEW"}, alive=[])
    svc.verify_invariants()
    n1 = len([e for e in svc.recent(50) if e["kind"] == "LEDGER_DRIFT"])
    for _ in range(5):                      # 再扫 5 轮，什么都没变
        svc.verify_invariants()
    n2 = len([e for e in svc.recent(50) if e["kind"] == "LEDGER_DRIFT"])
    assert n2 == n1 == 1, "同一个幽灵单被反复上报（%d → %d）" % (n1, n2)


def test_幽灵单变化时会重新报(tmp_path):
    """去重不能让新的问题被静默吞掉。"""
    svc = _svc_with_drift(tmp_path, ledger={"AI-g1": "NEW"}, alive=[])
    svc.verify_invariants()
    svc.store.ledger_upsert(client_id="AI-g2", origin="SYSTEM",
                            purpose="engine", thesis_id="", symbol="BTCUSDT",
                            side="BUY", otype="LIMIT", qty=1.0, price=1.0,
                            stop_price=0.0, reduce_only=False,
                            status="NEW", ts=1, raw={})
    svc.verify_invariants()
    n = len([e for e in svc.recent(50) if e["kind"] == "LEDGER_DRIFT"])
    assert n == 2, "幽灵单集合变了（多了 AI-g2）却没有再报"


def test_幽灵单恢复后清空签名(tmp_path):
    """恢复正常 → 下次再出现必须重新报，不能因为「报过」而永久静默。

    ★ 这里必须用**同一张单**再出现。用另一张单会被「签名不同所以必发」
      这条路径救回来 —— 变异门禁当场抓到过：写成另一张单时，把
      「恢复后清空签名」删掉，测试照样绿。
      而真实场景恰恰是「同一张单出现、消失、又出现」。
    """
    svc = _svc_with_drift(tmp_path, ledger={"AI-g1": "NEW"}, alive=[])
    svc.verify_invariants()
    svc.store.ledger_set_status("AI-g1", "CANCELED")   # 账本闭合了 → 恢复正常
    svc.verify_invariants()
    svc.store.ledger_set_status("AI-g1", "NEW")        # 同一张单又变回活单
    svc.verify_invariants()
    texts = [e["text"] for e in svc.recent(50) if e["kind"] == "LEDGER_DRIFT"]
    assert len(texts) == 2, (
        "同一张单恢复后再次出现没有重新报 —— 去重变成了永久静默")


# --------------------------------------------------------------- 撤单措辞

def test_撤一张不存在的单_措辞是矛盾不是撤销(env):
    """用户举的第一个例子：账本与交易所都没有这张单。

    变异门禁抓到过：只测了 `ALREADY_GONE`（本来就不在）那一条，
    `NO_SUCH_ORDER`（根本不存在）那一条没人守 —— 而它才是「矛盾」。
    """
    gw = env["gw"]
    ok = run(gw.cancel_order(client_id="AI-ghost-404", reason="state"))
    assert ok, "撤单请求应当照发（幂等）"
    texts = [e.text for e in env["evs"] if e.kind == EV.ORDER_CANCELED]
    assert texts, "撤单没有留下事件"
    assert "矛盾" in texts[-1] and "非撤销" in texts[-1], texts[-1]
    assert "撤单成功" not in texts[-1], (
        "撤一张根本不存在的单被记成「撤单成功」—— 系统对现实的认知错了")


# --------------------------------------------------------------- 判据故障

def test_判定算到一半抛异常也放行(env):
    """★ 不对称 3 的另一半：`facts` 拿得到，但**判定过程**抛异常。

    变异门禁抓到过：上面 `test_判定器抛异常时放行` 让 `_facts()` 抛，
    于是在取事实那一步就被兜住了，`_judge` 的 except 根本没执行 ——
    把那个 except 改成「拒绝」也不会红。
    """

    class Exploding(CN.Facts):
        def ledger_row(self, client_id):
            raise RuntimeError("judge blew up mid-way")

    env["facts"]["v"] = Exploding()
    order, err = run(env["gw"].place_order("BUY", 1.0, price=100.0,
                                          client_id="AI-1"))
    assert err == "" and order is not None, (
        "判定过程中途抛异常时拒绝了下单 —— 判据坏了必须放行")
    assert len(env["ex"].placed) == 1


# --------------------------------------------------------------- 装配源码

def test_装配代码包的是engine_ex不是executor():
    """★ 直接钉住 `main.py` 那一行的**语义**。

    变异门禁抓到过：上面 `test_网关包在边界外面时保护仍在链上` 是手工
    搭的链，`main.py` 里把 `engine.ex` 换成 `executor` 它照样绿。

    为什么用源码断言而不是真跑 `run()`：`run()` 需要行情、库、执行器、
    信号处理器等一整个世界，为一行装配起一个完整运行时，成本高到没人
    会维护它。这一行的语义可以逐字检查，那就逐字检查 —— 但要写明
    它守的**不是字符串**，而是「网关必须包住已经装配好的出站链」。
    """
    import io
    import os as _os
    root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    src = io.open(_os.path.join(root, "ai_trader", "main.py"),
                  encoding="utf-8").read()
    assert "_before = engine.ex" in src, (
        "网关没有包 engine.ex —— 生产边界会被整个挤掉（KILL/名义上限/日亏损闸失效）")
    assert "OrderGateway(\n                    _before," in src, (
        "网关的第一个参数必须是 _before（engine.ex），不能是原始 executor")

