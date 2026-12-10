# -*- coding: utf-8 -*-
"""实盘启动对账：现货必须能对账；接管仓**不派生**止损（stop == 0，留 adopted_no_stop）。

事故背景（2026-11-01 代码审查发现）：
reconcile_live() 对 name in ("live","spot") 都会调用 self.ex.position()，
但 SpotExecutor 根本没实现 position()——实盘现货启动时必然抛 AttributeError，
被 except 吞掉后带着可能过期的数据库记录继续跑，
正是这段代码注释里自己警告的"止损打在不存在/错误仓位"的情形。

第二个坑：现货查不到开仓价（交易所只记余额）。如果拿 0 兜底，
止损价会被算成 0，"现价 <= 0" 永远不成立……但反过来如果写成 0 又当成本，
任何价格都会触发止损。总之 entry 不能是 0。

★★ 2026-11-30 用户裁决（推翻了 11-24 的政策）：
  用户原话「我希望系统对我的手工单，止损不要动我的，我自己管理，止盈你来接管。」
  于是「接管必须派生止损」这条不再成立：接管仓 `stop` 精确为 0.0，
  并记一条 `adopted_no_stop` 留痕，系统侧不再在交易所挂 STOP_MARKET。
  本文件下面那条接管测试已按新政策改写——`stop == 0` 是裁决，不是回归。
  （entry 仍然不能是 0：成本必须真实，否则盈亏与看板全错。）
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.config import AppCfg
from ai_trader.exchange.spot import SpotExecutor
from ai_trader.trading.engine import DecisionEngine


class FakeSpot:
    def __init__(self, usdt=0.0, btc=0.0, px=30000.0):
        self.usdt, self.btc, self.px = usdt, btc, px

    async def __call__(self, method, path, params, signed):
        if path.endswith("/exchangeInfo"):
            return {"symbols": [{
                "baseAssetPrecision": 8, "baseAsset": "BTC", "quoteAsset": "USDT",
                "filters": [{"filterType": "LOT_SIZE", "stepSize": "0.00001000",
                             "minQty": "0.00001000"},
                            {"filterType": "NOTIONAL", "minNotional": "5.0"}]}]}
        if path.endswith("/account"):
            return {"balances": [
                {"asset": "USDT", "free": str(self.usdt), "locked": "0"},
                {"asset": "BTC", "free": str(self.btc), "locked": "0"}]}
        raise AssertionError("未预期端点 " + path)


class Feed:
    def __init__(self, px=30000.0):
        self.last_price = px
        self.cfg = AppCfg()


def _env(btc=0.0, px=30000.0):
    cfg = AppCfg()
    cfg.trading.strategy = "trend"
    cfg.trading.exec_market = "spot"
    feed = Feed(px)
    ex = SpotExecutor(feed, cfg, "k", "s")
    ex._transport = FakeSpot(btc=btc, px=px)

    # ★ 「最小 guard 桩」是个陷阱（第 115 轮踩到）。
    #
    # 这个桩原先只有 notify/notify_decision，于是当引擎给对账不一致
    # 接上 position_mismatch()（第 6 条闸：硬停）时，这两个测试
    # 直接 AttributeError —— 而它们真正要验的东西（接管仓位、清仓记账）
    # 和 guard 毫无关系。桩越是最小，越会在别人加接线时先崩，
    # 且崩得像是"新功能坏了"。
    #
    # 现在的处理不是"补个空方法让它闭嘴"，而是让桩把调用【记下来】，
    # 这样这两个测试顺便也钉住了"不一致时会真的踩闸"。
    class _Guard:
        def __init__(self):
            self.mismatches = []

        def notify(self, *a, **k): pass
        def notify_decision(self, *a, **k): pass

        def position_mismatch(self, detail):
            self.mismatches.append(detail)

        def position_adopted_unknown_origin(self, detail):
            # 真实 Guard 有这个方法（T215）：来源不明的账外持仓 → 纳管+标注，
            # 不硬停。桩缺了它，引擎里的 try/except 会吞成一条 ERROR 日志，
            # 测试就对着「想象的行为」通过了。
            self.mismatches_unknown = getattr(self, "mismatches_unknown", [])
            self.mismatches_unknown.append(detail)

    # 桩必须和【真实 TradeDB】接口一致，否则测试会对着想象通过。
    # 历史教训：这里原先只实现了 open_trade(d)，而真实 TradeDB 的
    # open_trade() 是无参读取方法；引擎里也错误地调用了 open_trade({...})。
    # 两边同时错，测试就一直绿——直到用真实接口的集成测试把它戳穿。
    class _DB:
        def __init__(self):
            self.closed, self.logged, self.risks = [], [], []

        def close_trade(self, d):            # 真实签名：close_trade(self, t: dict)
            self.closed.append(d)

        def log_trade(self, t):              # 真实签名：log_trade(self, t: dict) -> None
            self.logged.append(t)

        def open_trade(self):                # 真实签名：open_trade(self) -> Optional[dict]
            return None

        def log_risk(self, kind, detail=""):
            self.risks.append((kind, detail))

        @property
        def opened(self):                    # 兼容旧断言：把写入的记录当"开过的仓"
            return self.logged

    return DecisionEngine(cfg, feed, ex, None, guard=_Guard()), ex, feed, _DB()


@pytest.mark.asyncio
async def test_spot_executor_has_position():
    """方法必须存在，否则实盘启动对账直接抛 AttributeError。"""
    eng, ex, feed, _ = _env(btc=0.003)
    p = await ex.position()
    assert p["qty"] == pytest.approx(0.003)
    assert p["side"] == "long"
    assert p["entry"] is None, "现货查不到开仓价，必须显式返回 None 而不是 0"


@pytest.mark.asyncio
async def test_reconcile_passes_when_matched():
    eng, ex, feed, db = _env(btc=0.003)
    eng.pos = {"side": "long", "qty": 0.003, "entry": 30000.0, "stop": 22500.0,
               "target": 0.0, "entry_ts": 1, "bars": 0, "best": 30000.0,
               "trade_id": None, "max_hold_bars": 10**9, "open_reason": "",
               "fee": 0.0, "signal": "trend"}
    eng.db = db
    await eng.reconcile_live()
    assert eng.last_error == ""
    assert eng.pos is not None, "对账一致时不能动仓位"


@pytest.mark.asyncio
async def test_reconcile_adopts_unknown_position_without_system_stop():
    """交易所有币、数据库没有：必须接管；但系统**不派生**止损（stop 精确 == 0.0）。

    ── 旧名字 / 旧不变量（11-24 政策）──
    旧名字 `test_reconcile_adopts_unknown_position_without_zero_stop`，
    断言「接管要成功，但止损绝不能算成 0（会变成一开机就平仓）」，
    也就是要求系统替人工仓派生一个止损价并记进成交记录（`stop_price > 0`）。

    ── 为什么被 2026-11-30 的用户裁决推翻 ──
    用户原话：「我希望系统对我的手工单，止损不要动我的，我自己管理，
    止盈你来接管。」另外，派生出来的那个止损在实盘杠杆下落在爆仓价外面，
    永远不会成交——那是「伪造保护状」，比没有止损更糟。

    ── 现在守什么 ──
      1. 接管本身必须成功，来源不明的仓不许进系统仓槽；
      2. `stop` **精确 == 0.0**，成交记录里的 `stop_price` 也是 0.0；
      3. 必须留痕：`log_risk("adopted_no_stop", ...)`，文本能看出
         「不派生 / 止损由用户管理」——旧政策「禁止静默消失」的精神延续；
      4. 账实不符**不再**无条件硬停（T215 改判，2026-12-10）：
         来源判得出来 → 纳管、不硬停；判不出来 → 纳管 + 标注 needs_confirm，
         也不硬停；只有「差额里有我方 AI- 单」才硬停。
         本测试只钉「纳管本身成立、且不派生止损」，闸门行为见
         test_guard_position_mismatch.py 的两个方向。

    ★ 不要改回 `stop > 0`：0 是裁决结果，不是漏算。
    """
    eng, ex, feed, db = _env(btc=0.003, px=30000.0)
    eng.pos = None
    eng.db = db
    await eng.reconcile_live()
    assert eng.adopted_pos is not None, "必须接管交易所的持仓"
    assert eng.pos is None, "来源不明的仓不许进系统仓槽（会被当成策略仓管理）"
    assert eng.adopted_pos["stop"] == 0.0, (
        "接管仓 stop=%r —— 按 11-30 裁决不派生止损，必须精确为 0.0（让守卫走 "
        "_no_stop 分流：关闭 P0/P1/棘轮，只保留止盈）" % (eng.adopted_pos["stop"],))
    assert eng.adopted_pos["qty"] == pytest.approx(0.003)

    # 接管必须【真的写入一条成交记录】。
    # 原先只断言 eng.pos 有值——而引擎调的是不存在的方法签名，
    # 异常被吞掉后 pos 照样被赋值，测试因此一直是绿的。
    # 记账没写进去，事后复盘时这笔仓就像不存在，边际统计直接少一笔。
    assert len(db.logged) == 1, "接管持仓没有写入成交记录（实际 %d 条）" % len(db.logged)
    rec = db.logged[0]
    assert rec["qty"] == pytest.approx(0.003)
    assert rec["entry_price"] > 0, "成本必须是真实的正数（0 成本会让盈亏全错）"
    assert rec["stop_price"] == 0.0, (
        "成交记录里的 stop_price=%r —— 不该有系统派生的止损" % (rec["stop_price"],))
    assert rec["paper"] == 0, "实盘接管的记录必须标记为非纸面"
    assert rec["strategy"] == "trend", "接管记录必须带上策略名"

    # 必须留下「无系统侧保护」的证据（禁止静默消失）。
    hits = [d for (k, d) in db.risks if k == "adopted_no_stop"]
    assert hits, (
        "接管出 stop=0 的仓却没记 adopted_no_stop —— 保护静默消失了。"
        "实际记录：%r" % ([k for k, _ in db.risks],))
    assert ("不派生" in hits[0]) and ("用户" in hits[0]), (
        "adopted_no_stop 的文本没说清「不派生止损 / 止损由用户管理」：%r" % (hits[0],))

    # ★ T215（2026-12-10）改判：接管之后**不再**无条件踩第 6 条闸。
    #
    #   旧断言要求「必须硬停」，理由写的是「以前这里只接管不停，
    #   等于不一致？修正一下继续交易」。生产 12 小时的实证推翻了它：
    #   账已经被修正对了、敞口就是交易所那个数，停下来惩罚的只是交易能力
    #   （12-09 21:34 停到 12-10 09:40，一张新仓没开）。
    #
    #   现在守三件事，缺一不可：接管成立、**不硬停**、且**必须标注**
    #   （来源未知 + 需人工确认）。只放行不标注才是真的把闸拆了。
    assert not eng.guard.mismatches, (
        "来源不明的账外持仓又把机器人停了（T215 改判）：%r"
        % (eng.guard.mismatches,))
    assert getattr(eng.guard, "mismatches_unknown", None), (
        "既没硬停也没标注 —— 这是最糟的一态：放行了却没人知道这件事")
    assert "无法归因" in eng.guard.mismatches_unknown[0]
    assert eng.adopted_pos.get("needs_confirm") is True, (
        "没在持仓上标注「需人工确认」")


@pytest.mark.asyncio
async def test_reconcile_clears_db_pos_when_exchange_flat():
    """交易所空仓但数据库有仓：以交易所为准，把数据库的仓标记为已平。"""
    eng, ex, feed, db = _env(btc=0.0)
    eng.pos = {"side": "long", "qty": 0.003, "entry": 30000.0, "stop": 22500.0,
               "target": 0.0, "entry_ts": 1, "bars": 0, "best": 30000.0,
               "trade_id": None, "max_hold_bars": 10**9, "open_reason": "",
               "fee": 0.0, "signal": "trend"}
    eng.db = db
    await eng.reconcile_live()
    assert eng.pos is None, "交易所已空仓，数据库的仓必须清掉"
