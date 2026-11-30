# -*- coding: utf-8 -*-
"""端到端：接管人工仓时，交易所侧**不许**出现系统挂的止损单。

★ 2026-11-30 用户裁决（本测试随之**反转**）：
  用户原话「我希望系统对我的手工单，止损不要动我的，我自己管理，止盈你来接管。」

  这条测试原来守的是 11-25 的另一条裁决（原话：「我们做的是抄底行为，可能在
  10 分钟内发生超级大波动」）：接管人工仓的那一瞬，交易所侧**必须**已经有
  reduceOnly 的 STOP_MARKET，不许等一根已收盘 15m。

  为什么反转：那张单是**派生**出来的（止损距离 = 配置杠杆下的爆仓距离/安全倍数），
  而账户实际杠杆远高于配置（实测 69× vs 22×），派生止损落在真实爆仓价**外面**，
  一次都不会成交——看板显示「保护已设好」，实际是一句永不兑现的话，
  比不挂更糟（本仓库硬规矩：禁止静默伪造状态）。用户也明确要求人工单的止损归他自己。

  所以现在的判据是：
      · 接管仓 `stop` 精确 == 0.0（不派生）；
      · 交易所侧**没有**带 `AI-` 前缀的 STOP/STOP_MARKET 保护单，
        也没有任何条件单下单请求；
      · 必须留下 `adopted_no_stop` 风险事件（禁止静默消失）。

  ★ 不要把它改回「必须有保护单」：那是被推翻的旧政策。

用真实的 `LiveExecutor` + `FakeBinance` 跑，而不是桩：桩能证明"调用了"，
证明不了"交易所上真的没有那张单"。
"""
from __future__ import annotations

import os
import sys
import types

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.config import AppCfg                       # noqa: E402
from ai_trader.exchange.live import LiveExecutor          # noqa: E402
from ai_trader.trade_db import TradeDB                    # noqa: E402
from ai_trader.trading import engine as E                 # noqa: E402
from tools.fake_binance import FakeBinance                # noqa: E402


class _Feed(object):
    """够用的行情替身：`_sync_adopted_stop_order` 只读 last_price。"""

    def __init__(self, px):
        self.last_price = px
        self.cfg = AppCfg()
        self.bar_hooks = []
        self.hub = types.SimpleNamespace(publish=lambda m: None)
        self.src = "ws"
        self.agg = types.SimpleNamespace(current=lambda iv: None)


def _cfg(fake):
    cfg = AppCfg()
    cfg.trading.symbol = "BTCUSDT"
    cfg.trading.exec_market = "live"
    cfg.trading.strategy = "pending"
    cfg.trading.api_key = fake.api_key
    cfg.trading.api_secret = fake.api_secret
    cfg.trading.testnet = False
    return cfg


@pytest_asyncio.fixture
async def fake():
    srv = FakeBinance(usdt=1000.0, btc=0.0, price=60000.0)
    await srv.start()
    try:
        yield srv
    finally:
        await srv.stop()


@pytest.mark.asyncio
async def test_adoption_places_no_system_stop_order_without_any_bars(fake, tmp_path):
    """接管人工仓后：交易所侧不得有系统挂的止损单，stop 精确 == 0.0，且留痕。

    （旧名字 `test_adoption_places_protection_at_once_without_any_bars`，
      守的是 11-25「接管那一刻必须挂上 STOP_MARKET」；该政策被 2026-11-30
      的用户裁决推翻，理由见模块 docstring。）
    """
    cfg = _cfg(fake)
    px = 60000.0
    feed = _Feed(px)
    ex = LiveExecutor(feed, cfg, fake.api_key, fake.api_secret,
                      base=fake.base())
    tdb = TradeDB(str(tmp_path / "t.db"))
    tdb.start()
    # 记录引擎到底记了哪些风险事件（log_risk 是异步入队，抢读表会读到空）。
    risks = []
    _real_log_risk = tdb.log_risk

    def _spy_log_risk(kind, detail=""):
        risks.append((kind, detail))
        return _real_log_risk(kind, detail)

    tdb.log_risk = _spy_log_risk
    try:
        # 交易所上先有一笔"人工仓"（用真实下单造出来，带交易所生成的 id）
        fill = await ex.market_order("buy", 0.01, reason="模拟人工开仓")
        assert fill.ok, fill.reason

        eng = E.DecisionEngine(cfg, feed, ex, tdb, guard=None)
        # 引擎不知道这笔仓（数据库为空），所以对账会把它接管进 adopted_pos
        await eng._reconcile_positions()

        adopted = getattr(eng, "adopted_pos", None)
        assert adopted, "对账没有接管手工仓（前置条件不成立，测试无意义）"

        # ★ 核心断言 1：接管仓不派生止损，stop 精确为 0.0。
        assert adopted["stop"] == 0.0, (
            "接管仓 stop=%r —— 按 11-30 裁决系统不派生止损，必须精确为 0.0"
            % (adopted["stop"],))

        # ★ 核心断言 2：这一刻还没有任何 K 线，而交易所侧**不许**有系统挂的止损单。
        orders = await ex.open_orders()
        ai_stops = [o for o in orders
                    if str(getattr(o, "client_id", "") or "").startswith("AI-")
                    and "STOP" in str(getattr(o, "type", "") or "").upper()]
        assert not ai_stops, (
            "接管之后交易所侧仍挂着系统止损单（%r）—— 用户要求人工单的止损归他自己，"
            "系统不许替他挂/改。" % ([
                (getattr(o, "client_id", ""), getattr(o, "type", ""),
                 getattr(o, "stop_price", None)) for o in ai_stops],))
        # 更彻底一层：整张挂单簿（普通 + 条件单）里都不该有 reduceOnly 的保护单。
        prot = [o for o in orders
                if "STOP" in str(getattr(o, "type", "") or "").upper()]
        assert not prot, (
            "接管之后交易所侧出现了止损类挂单（%r）—— 系统不该再挂任何保护单。"
            % ([(getattr(o, "client_id", ""), getattr(o, "type", ""))
                for o in prot],))
        # 并且**没有任何条件单下单请求**（条件单走 /fapi/v1/algoOrder）。
        assert ("POST", "/fapi/v1/algoOrder") not in fake.calls, (
            "接管流程向交易所发了条件单下单请求（%r）—— 按裁决不得派生止损"
            % ([c for c in fake.calls if c[0] == "POST"],))

        # ★ 核心断言 3：必须留下「无系统侧保护」的证据（禁止静默消失）。
        hits = [d for (k, d) in risks if k == "adopted_no_stop"]
        assert hits, (
            "接管出 stop=0 的仓却没记 adopted_no_stop —— 保护静默消失了。"
            "实际记录：%r" % ([k for k, _ in risks],))
        assert ("不派生" in hits[0]) and ("用户" in hits[0]), (
            "adopted_no_stop 的文本没说清「不派生止损 / 止损由用户管理」：%r" % (hits[0],))
        # 手数仍然要接管对（保护/止盈都作用在这个量上）
        assert abs(float(adopted["qty"]) - 0.01) < 1e-9
    finally:
        tdb.stop()
        await ex.close()
