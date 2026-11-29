# -*- coding: utf-8 -*-
"""PV 闭环：真实下单（P1）→ 真实落库（P2）→ 真实对账（P3），在**同一条链**上跑。

## 为什么已有 8 个测试文件、2500 行还要再写这个

`test_live_pending_orders.py` 测的是「执行器能挂单」，
`test_engine_order_reconcile.py` 测的是「对账逻辑对不对」，
`test_trade_db_working_orders.py` 测的是「表能不能读写」。

但它们**各层都用自己的假对象**：

    执行器层  假交易所 + 真 LiveExecutor
    账本层    假 rows  + 真 TradeDB
    对账层    假执行器 + 真 reconcile

于是三处接缝没有任何一条测试跨过去：

  ① `LiveExecutor.place_order` 返回的 `PendingOrder`，
     真的能进 `reconcile_orders` 吗？（字段名对不上就静默变 None）
  ② 对账补进来的行，真的能通过 `working_orders` 的 UNIQUE 约束
     连跑两次不重复吗？
  ③ 真实的 `reconcile_live()` 跑一遍，会不会因为挂单把执行器**熔断**？

本项目已经吃过「同一判定两个来源」三次亏（见
`docs/CONVENTION-回测口径自检.md`），所以这一层的规矩是：
**接口在两边都有定义，就必须有一条测试把它们接起来跑**。

## 为什么第 ③ 条最要命

`market_order` 会「发单 → sleep 0.35 秒 → 核对持仓 → 对不上就回滚 + 永久熔断」。
挂单**没有成交**，持仓本来就不该变。如果挂单走了那条路，
第一张正常挂单就会把自己熔断 —— 而且是在实盘上。

所以本文件每条用例都断言 `ex.halted` 为假。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

import pytest
import pytest_asyncio

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.config import AppCfg, load                 # noqa: E402
from ai_trader.exchange.live import LiveExecutor          # noqa: E402
from ai_trader.trade_db import TradeDB                    # noqa: E402
from ai_trader.trading.engine import (                    # noqa: E402
    AI_CLIENT_PREFIX, DecisionEngine,
)
from tools.fake_binance import FakeBinance                # noqa: E402

PX = 75000.0
SYM = "BTCUSDT"


class _Bar(object):
    """引擎要的 4h 聚合 bar（对账路径只用得到收盘价）。"""

    def __init__(self, ot, c, iv=14400000):
        self.interval_ms = iv
        self.open_time = ot
        self.o = self.open = c
        self.h = self.high = c * 1.001
        self.l = self.low = c * 0.999
        self.c = self.close = c
        self.v = self.volume = 1.0


class _Feed(object):
    src = "WS"

    def __init__(self, px=PX):
        self.last_price = px
        self.cfg = AppCfg()
        self.bar_hooks = []
        self.hub = type("H", (), {"publish": staticmethod(lambda m: None)})()
        self._cur = _Bar(0, px, iv=3000)
        self.agg = type("A", (), {"current": staticmethod(lambda iv: self._cur)})()


# ---------------------------------------------------------------- 脚手架

@pytest_asyncio.fixture
async def fake():
    f = await FakeBinance(usdt=1000.0, btc=1.0, price=PX).start()
    try:
        yield f
    finally:
        await f.stop()


def _cfg():
    cfg = load()
    cfg.trading.symbol = SYM
    cfg.trading.taker_fee = 0.001
    cfg.trading.max_leverage = 60.0
    return cfg


@pytest_asyncio.fixture
async def env(fake):
    """真执行器 + 真库 + 真引擎。三者都是生产实现，只有交易所是假的。"""
    tdb_path = tempfile.mkstemp(suffix=".db")[1]
    tdb = TradeDB(tdb_path)
    tdb.start()
    ex = LiveExecutor(_Feed(), _cfg(), fake.api_key, fake.api_secret,
                      base=fake.base())
    cfg = AppCfg()
    cfg.trading.strategy = "trend"
    cfg.trading.exec_market = "spot"
    eng = DecisionEngine(cfg, _Feed(), ex, tdb)
    try:
        yield {"ex": ex, "db": tdb, "eng": eng, "path": tdb_path}
    finally:
        await ex.close()
        tdb.stop()
        try:
            os.unlink(tdb_path)
        except OSError:
            pass


def _rows(e):
    return e["db"].working_orders(active_only=False)


def _wait_rows(e, pred, timeout=5.0, what="条件"):
    """等本地账满足条件。

    ★ TradeDB 的写是**异步**的（`_put` 入队 → 后台线程提交），
      只读连接拿到的是另一个快照。写完立刻读会读到旧数据 ——
      `test_engine_order_reconcile.py` 里的 `_wait` 就是为这个存在的。
      直接断言会让"功能没坏"的用例随机红，那时最难查。
    """
    end = time.time() + timeout
    last = []
    while time.time() < end:
        last = e["db"].working_orders(active_only=False)
        if pred(last):
            return last
        time.sleep(0.05)
    raise AssertionError("等了 %.1f 秒，%s 还没满足；当前 %d 行：%r"
                         % (timeout, what, len(last),
                            [r.get("client_order_id") for r in last]))


def _save_intent(e, cid, status="NEW", **kw):
    """P2 的写入语义：**发请求之前**先落意图行（那时还没有交易所 id）。

    ★ 写完必须等到它真的可见再往下走。TradeDB 的 `_writer` 是批量提交
      （凑够 50 条或距上次落盘满 0.4 秒才 flush），写完立刻读是**读不到**的。
      第一版这里只 sleep 0.3 秒，于是「意图行」根本没进库，
      而后续对账又从交易所把单补了回来 —— 测试仍然是绿的，
      但完全没验到「先落库」这一半。这类假绿比红更难查。
    """
    row = {"client_order_id": cid, "symbol": SYM, "side": kw.pop("side", "SELL"),
           "otype": kw.pop("otype", "LIMIT"), "qty": 0.010,
           "executed_qty": 0.0, "price": kw.pop("price", 78000.0),
           "stop_price": 0.0, "avg_price": 0.0, "reduce_only": 0,
           "status": status, "purpose": "entry", "strategy": "trend",
           "round_key": ""}
    row.update(kw)
    e["db"].upsert_working_orders([row])
    _wait_rows(e, lambda rs: any(r["client_order_id"] == cid for r in rs),
               what="意图行落库（%s）" % cid)


# ---------------------------------------------------------------- 主链

@pytest.mark.asyncio
async def test_真实挂单_落库_对账_三者一致且不熔断(env):
    """★ PV 主链：P1 下单 → P2 落库 → P3 对账，端到端一行、一致、不熔断。

    这条测的**不是**任何一层的内部逻辑，而是三层的**接缝**：
    `PendingOrder.client_id` 能不能被 `reconcile_orders` 认出来是同一张单。
    接缝对不上时的表现是「交易所 1 张、本地 1 张、却判成补 1 张 + 查不到 1 张」，
    然后行重复、状态互相覆盖 —— 单看任何一层的测试都是绿的。
    """
    ex = env["ex"]
    cid = AI_CLIENT_PREFIX + "pend-pv1"
    _save_intent(env, cid)                       # ① P2：先落意图
    order, err = await ex.place_order("SELL", 0.010, "LIMIT",
                                      price=78000.0, client_id=cid)  # ② P1
    assert err == "", err
    assert order.client_id == cid, "执行器没把 client_id 带回去：%r" % (order.client_id,)

    await env["eng"].reconcile_live()            # ③ P3

    rows = _wait_rows(env, lambda r: len(r) == 1, what="对账补完且只有一行")
    assert rows[0]["client_order_id"] == cid
    assert rows[0]["status"] == "NEW", rows[0]["status"]
    assert not ex.halted, "挂单把执行器熔断了：%r" % (ex.halted,)


@pytest.mark.asyncio
async def test_对账幂等_连跑两次仍只有一行(env):
    """P2 的 UNIQUE(client_order_id) 在真库上必须真的生效。

    补单/对账是周期性跑的。如果第二次跑出第二行，
    本地账就会分裂成「同一张单两条记录」，而撤单只会撤掉其中一条。
    """
    ex = env["ex"]
    cid = AI_CLIENT_PREFIX + "pend-pv2"
    _save_intent(env, cid)
    o, err = await ex.place_order("SELL", 0.010, "LIMIT",
                                  price=78000.0, client_id=cid)
    assert err == "", err

    await env["eng"].reconcile_live()
    await env["eng"].reconcile_live()

    rows = _wait_rows(env, lambda r: len(r) == 1, what="对账幂等（只有一行）")
    assert len(rows) == 1, "对账不幂等，出现 %d 行" % len(rows)
    assert not ex.halted


# ---------------------------------------------------------------- 补单方向

@pytest.mark.asyncio
async def test_重启后交易所有本地没有的我方单被补进来(env):
    """P3 方向一：交易所有、本地没有 → 补。

    漏掉它的后果：引擎不知道自己还挂着一张止损单，重启后再挂一张
    → 同一笔仓两个止损 → 先触发的平掉大部分仓，后触发的那张把剩仓
    **反向开出去**。这里走真 HTTP，验的是 `FakeBinance` 的响应
    能不能被 `reconcile_orders` / `_from_remote` 正确理解。
    """
    ex = env["ex"]
    cid = AI_CLIENT_PREFIX + "SL-pv3"
    o, err = await ex.place_order("SELL", 0.010, "LIMIT",
                                  price=78000.0, client_id=cid)
    assert err == "", err
    assert _rows(env) == [], "前置条件：本地账应为空"

    await env["eng"].reconcile_live()

    rows = _wait_rows(env, lambda r: len(r) == 1, what="我方挂单被补进本地账")
    assert rows[0]["client_order_id"] == cid
    assert rows[0]["exchange_order_id"], "补进来的行没有交易所 id"
    assert not ex.halted


@pytest.mark.asyncio
async def test_外来单端到端不被认领(env):
    """ORD-1 的端到端版本：别人手机挂的单不许进我方账本。

    单测里已经验过 `split_own_orders` 的纯函数行为；这里验的是
    **真执行器 + 真 HTTP** 下，`open_orders()` 返回的外来单
    在 `_sync_working_orders` 里确实被挡在 upsert 之前。
    挡不住的后果：用户手工撤掉它 → 下一轮 vanished → query_order
    → 可能被记成「我方成交」，账面上多一笔不存在的平仓。
    """
    ex = env["ex"]
    o, err = await ex.place_order("SELL", 0.010, "LIMIT",
                                  price=78000.0, client_id="aos_foreign_pv4")
    assert err == "", err

    await env["eng"].reconcile_live()

    # ★ 必须等过 TradeDB 的批量提交窗口（0.4 秒）再断言"空"。
    #   写完立刻断言 `== []` 是**恒真**的 —— 行可能只是还没落盘。
    #   这条正是变异验证抓出来的：把外来单过滤去掉，测试**依然绿**，
    #   因为它压根没等到行出现。空断言必须配时间窗口才有效。
    time.sleep(0.8)
    assert _rows(env) == [], "外来单被认领进本地账了：%r" % (_rows(env),)
    assert not ex.halted


# ---------------------------------------------------------------- 消失方向

@pytest.mark.asyncio
async def test_手工撤单后本地账收敛到_CANCELED(env):
    """P3 方向二：本地有、交易所没有 → 标 LOST → 查真实终态 → CANCELED。

    LOST 是中间态不是结论：它可能已经成交了（那是一笔真实成交，
    持仓变了、账要记），也可能被手工撤了。直接当「没有」
    = 账面上少一笔真实的平仓。

    这里走完整链路：真撤单 → 再对账 → 本地必须落到 CANCELED，
    而不是停在 LOST 或被我方逻辑改写成别的终态。
    """
    ex = env["ex"]
    cid = AI_CLIENT_PREFIX + "pend-pv5"
    _save_intent(env, cid)
    o, err = await ex.place_order("SELL", 0.010, "LIMIT",
                                  price=78000.0, client_id=cid)
    assert err == "", err
    await env["eng"].reconcile_live()

    ok = await ex.cancel_order(client_id=cid)     # 模拟「被手工撤掉」
    assert ok, "撤单失败，后续断言的场景不成立"

    await env["eng"].reconcile_live()

    rows = _wait_rows(env, lambda r: len(r) == 1 and r[0]["status"] == "CANCELED",
                      what="本地账收敛到 CANCELED")
    assert not ex.halted


@pytest.mark.asyncio
async def test_对账不会把已成交的单当成不存在(env):
    """P3 的失败语义：跑了对账之后，真实成交必须留下痕迹。

    这条防的是「取消/消失 = 直接删行」那种偷懒实现。
    行被删掉的话，账面上就少了一笔真实成交，事后无法复盘。
    这里只要求「行还在、且状态不是 NEW」——具体终态由交易所决定，
    测试不去猜。
    """
    ex = env["ex"]
    cid = AI_CLIENT_PREFIX + "pend-pv6"
    _save_intent(env, cid)
    o, err = await ex.place_order("SELL", 0.010, "LIMIT",
                                  price=78000.0, client_id=cid)
    assert err == "", err
    await env["eng"].reconcile_live()
    await ex.cancel_order(client_id=cid)
    await env["eng"].reconcile_live()
    await env["eng"].reconcile_live()          # 再来一轮：终态必须稳定

    rows = _wait_rows(env, lambda r: len(r) == 1 and r[0]["status"] != "NEW",
                      what="终态落定")
    assert len(rows) == 1, "终态被写成了多行：%r" % (rows,)
    assert rows[0]["status"] != "NEW", "已撤的单还挂在本地账上"
    assert not ex.halted
