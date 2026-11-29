# -*- coding: utf-8 -*-
"""止损价必须按交易所的 tick 量化后再比较 —— 否则每次重启都白撤白挂一次。

## 这个 bug 是怎么发现的

`risk_events` 里 `adopted_stop_ordered` 只有 5 条，其中 3 条是**同一笔仓、
同一个 clientOrderId**（`AI-SL-1795757682391`）、同样的止损价和手数：

    11-27 13:34:42
    11-27 15:16:36
    11-27 15:23:21

后两条正好在 `Stopped/Started automate-ai-trader` 之后 **3 秒**
（15:16:33、15:23:19）—— 也就是**每次重启就重挂一张**。

代码里明明有「重启幂等」分支（按 clientOrderId 查一次，查到就接管，
避免挂出第二张）。它没生效，原因是**价格比较**：

    意图止损价      62848.81        ← 人工仓给出的价
    交易所取整后    62848.80        ← tickSize 0.1，executor 自己按 tick 取整
    接管判据        abs(62848.80 - 62848.81) < 1e-9  →  False（差 0.01）

判为「参数已变」→ 撤旧挂新。而且挂完记录的还是未量化的 62848.81，
下一 tick 又对不上 —— 只是那一轮恰好用内存记录避免了重复请求。

## 为什么两条路径都要测

「策略仓地板单」和「接管仓止损单」是**孪生实现**，两份代码里各有
一模一样的两处 `abs(px - stop) < 1e-9`。生产上先暴露的是接管那条
（因为它跟着人工仓走），地板单那条缺陷相同、只是还没被踩到。
按本项目「同一判定两个来源」的规矩，两处都要修、都要测。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time

import pytest
import pytest_asyncio

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.config import AppCfg, load                  # noqa: E402
from ai_trader.exchange.live import LiveExecutor           # noqa: E402
from ai_trader.trade_db import TradeDB                     # noqa: E402
from ai_trader.trading.engine import DecisionEngine        # noqa: E402
from tools.fake_binance import FakeBinance                 # noqa: E402

PX = 75000.0
#: 当前价：**必须在空单止损价下方**，否则 BUY 条件单会立即触发成 FILLED，
#: `open_orders()` 就查不到它了（第一版就是这么错的）。
NOW = 61000.0
#: 一个**故意不落在 tick 上**的止损价：BTCUSDT 永续 tick = 0.1。
#: 62848.81 挂上去会被交易所取整成 62848.80 —— 这正是 bug 的触发条件。
STOP_RAW = 62848.81
STOP_TICK = 62848.8


class _Bar(object):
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


@pytest_asyncio.fixture
async def env():
    fake = await FakeBinance(usdt=1000.0, btc=1.0, price=NOW).start()
    path = tempfile.mkstemp(suffix=".db")[1]
    tdb = TradeDB(path)
    tdb.start()
    cfg_ex = load()
    cfg_ex.trading.symbol = "BTCUSDT"
    cfg_ex.trading.taker_fee = 0.001
    cfg_ex.trading.max_leverage = 60.0
    ex = LiveExecutor(_Feed(NOW), cfg_ex, fake.api_key, fake.api_secret,
                      base=fake.base())
    cfg = AppCfg()
    cfg.trading.strategy = "trend"
    cfg.trading.exec_market = "spot"
    eng = DecisionEngine(cfg, _Feed(NOW), ex, tdb)
    try:
        yield {"fake": fake, "ex": ex, "db": tdb, "eng": eng, "path": path}
    finally:
        await ex.close()
        tdb.stop()
        await fake.stop()
        try:
            os.unlink(path)
        except OSError:
            pass


def _short_pos():
    """一笔人工空单：止损在现价**上方**，所以不会"已触发"。"""
    return {"side": "short", "qty": 0.035, "entry": 61848.0,
            "stop": STOP_RAW, "entry_ts": 1795757682391}


def _risk_count(path, kind, wait=1.0):
    """等过 TradeDB 的批量提交窗口再数 risk 条数。

    ★ 断言「没有新增」时必须配时间窗口，否则空断言恒真
      （`test_pending_chain_e2e.py` 里记过同一个坑）。
    """
    time.sleep(wait)
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT COUNT(*) FROM risk_events WHERE kind=?",
                         (kind,)).fetchone()[0]
    finally:
        c.close()


# ---------------------------------------------------------------- 量化本身

@pytest.mark.asyncio
async def test_round_price_给出交易所会承认的那个值(env):
    """`round_price` 必须和交易所的取整结果一致（tick 0.1）。"""
    got = await env["ex"].round_price(STOP_RAW)
    assert got == pytest.approx(STOP_TICK), (
        "执行器量化成 %r，期望 %r" % (got, STOP_TICK))


# ---------------------------------------------------------------- 接管仓

@pytest.mark.asyncio
async def test_接管止损_重启后认回同一张单而不是重挂(env):
    """★ 核心回归：重启一次不许在交易所多出一张止损单。

    旧行为：量化后的 62848.8 与意图价 62848.81 判为不等 →
    撤旧挂新 → `adopted_stop_ordered` 多一条、交易所侧白折腾一次
    （且那几百毫秒里仓是没有交易所侧保护的）。
    """
    eng, ex = env["eng"], env["ex"]
    pos = _short_pos()

    await eng._sync_adopted_stop_order(pos, NOW)
    first = await ex.open_orders()
    assert len(first) == 1, "首次没挂上：%r" % (first,)
    assert _risk_count(env["path"], "adopted_stop_ordered") == 1

    # ★ 模拟重启：内存状态清空，交易所那张单还在。
    eng._adopted_stop = {}

    await eng._sync_adopted_stop_order(pos, NOW)

    again = await ex.open_orders()
    assert len(again) == 1, (
        "重启后重挂了，交易所现在有 %d 张止损单：%r"
        % (len(again), [(o.client_id, o.order_id) for o in again]))
    assert again[0].order_id == first[0].order_id, (
        "重启后换了一张单（旧 %s → 新 %s），说明没认回而是撤旧挂新"
        % (first[0].order_id, again[0].order_id))
    assert _risk_count(env["path"], "adopted_stop_ordered") == 1, (
        "重启后多写了一条 adopted_stop_ordered → 又挂了一次")


@pytest.mark.asyncio
async def test_接管止损_止损价真的变了才撤旧挂新(env):
    """反例：止损价确实变了时必须换单 —— 不能为了"不重挂"把新止损丢掉。

    这条防的是"把比较放宽到永远相等"那种错误修法。
    """
    eng, ex = env["eng"], env["ex"]
    pos = _short_pos()
    await eng._sync_adopted_stop_order(pos, NOW)
    old_id = (await ex.open_orders())[0].order_id

    pos2 = dict(pos, stop=63400.0)
    await eng._sync_adopted_stop_order(pos2, NOW)

    now = await ex.open_orders()
    assert len(now) == 1, "换单时应先撤旧，实际 %d 张" % len(now)
    assert now[0].order_id != old_id, "止损价变了却没换单"
    assert now[0].stop_price == pytest.approx(63400.0)


# ---------------------------------------------------------------- 策略仓地板单

@pytest.mark.asyncio
async def test_策略仓地板单_重启后认回同一张单而不是重挂(env):
    """孪生路径同测：地板单那条有一模一样的比较，缺陷相同。"""
    eng, ex = env["eng"], env["ex"]
    eng.pos = _short_pos()

    await eng._maintain_system_protection(61000.0)
    first = await ex.open_orders()
    assert len(first) == 1, "地板单首次没挂上：%r" % (first,)
    assert _risk_count(env["path"], "system_stop_ordered") == 1

    eng._system_stop = {}          # 模拟重启

    await eng._maintain_system_protection(61000.0)

    again = await ex.open_orders()
    assert len(again) == 1, (
        "重启后地板单被重挂，交易所现在 %d 张" % len(again))
    assert again[0].order_id == first[0].order_id, (
        "地板单换了 id（旧 %s → 新 %s）" % (first[0].order_id, again[0].order_id))
    assert _risk_count(env["path"], "system_stop_ordered") == 1, (
        "重启后多写了一条 system_stop_ordered")
