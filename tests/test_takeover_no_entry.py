# -*- coding: utf-8 -*-
"""实盘对账接管「查不到开仓价」的持仓：成本兜底 + 接管本身的不变量。

★ 2026-11-30 起「接管必须派生止损」已被用户裁决推翻，详见下方说明。

为什么单独写（第 104 轮）：
  第 100 轮覆盖率审计显示 reconcile_live 的 251-252、260-265、267-268 从未执行，
  正是「现货查不到开仓价」那一段。已有的一批测试（test_cost_basis / test_position_drift /
  test_spot_reconcile / test_startup_reconcile）都直接调 _cost_basis_from_trades 或
  ex.cost_basis()，【没有一条走 reconcile_live 自己的兜底分支】。

  而这段代码里记着两个真实事故：

  1) engine.py:239-246 —— 绝不能留 entry=0：
       "entry=0 会让止损价也变成 0，等于\"永远满足止损\"，一开机就把仓位平掉。"
     也不能随便拿当前市价顶替：
       40000 买入 -> 进程崩了 -> 在 28000 重启。
       拿 28000 当成本，止损就成了 21000——可这仓已经浮亏 30% 了，
       而这道止损还要再跌 25% 才动，等于保护失效。
       而且平仓时 pnl 按 28000 算，把真实亏损记小了，边际统计全废。

  2) engine.py:281-287 —— 这里必须 log_trade（写），不是 open_trade（读）：
       "原先误写 open_trade(...) 并传了 dict，签名不匹配直接抛 TypeError，
        而 reconcile_live() 的调用方吞掉了异常，结果是：
        孤儿仓位每一轮都抛错、从不被真正接管，系统始终认为自己空仓，
        然后在\"有持仓\"的状态下还可能再买一次。
        这个错误只在【交易所有币、数据库没仓】时才触发，
        正常流程不会走到——所以纸面跑了半个月也没暴露。"

  所以这轮要钉住的不变量是：**接管出来的仓位，止损价绝不能是 0；
  放弃接管时，绝不能留下一个假的 pos。**

★★ 2026-11-30 用户裁决：上面最后一句「止损价绝不能是 0」**已被推翻**。

  用户原话：「我希望系统对我的手工单，止损不要动我的，我自己管理，
  止盈你来接管。」所以现在接管人工仓时**不派生止损**，`stop` 精确为 0.0，
  并记一条 `adopted_no_stop` 风险事件留痕（「禁止静默消失」的精神不变）。
  守卫侧 P0/P1/棘轮由 `position_guard.decide` 的 `_no_stop` 分流关闭，
  止盈侧（P2/P3/MFE 回撤/5m 振幅）照常。

  本文件里三条接管测试已按新政策改写，**看到 stop == 0 不是回归，是裁决**。
  仍然有效的旧不变量：接管本身必须成功（不许因为「没止损」就放弃接管），
  以及「既无开仓价也无行情价时放弃接管，绝不留下假的 pos」。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from ai_trader.config import AppCfg
from ai_trader.exchange.base import FillResult
from ai_trader.trade_db import TradeDB
from ai_trader.trading.engine import DecisionEngine
from ai_trader.trading.trend import TrendStrategy

PX = 78000.0
QTY = 0.00127        # 0.00127 * 78000 = 99U，高于现货最小下单 5U，不会被零头闸拦
STOP_PCT = 25.0


class _Hub:
    def publish(self, m):
        pass


class _Bar:
    def __init__(self, px, iv=3000):
        self.interval_ms = iv
        self.open_time = 0
        self.o = self.open = px
        self.h = self.high = px
        self.l = self.low = px
        self.c = self.close = px
        self.v = self.volume = 1.0


class _Feed:
    src = "WS"

    def __init__(self, px):
        self.last_price = px
        self.cfg = AppCfg()
        self.bar_hooks = []
        self.hub = _Hub()
        self._b = _Bar(px) if px else None
        self.agg = type("A", (), {"current": staticmethod(lambda iv: self._b)})()


class _Spot:
    """现货执行器桩：position() 的 entry 可控（0 = 查不到开仓价）。"""
    name = "spot"

    def __init__(self, qty, entry):
        self.pos_qty = qty
        self.entry = entry
        self.orders = []

    async def position(self):
        return {"qty": self.pos_qty, "entry": self.entry, "side": "long"}

    async def equity(self):
        return {"balance": 100.0, "equity": 100.0 + self.pos_qty * PX,
                "position_qty": self.pos_qty}

    async def market_order(self, side, qty, reason="", reduce_only=False,
                           client_id=""):
        self.orders.append((side, qty))
        return FillResult(ok=True, price=PX, qty=qty, fee=0.0,
                          order_id="1", status="filled", reason="")


def _mk(qty=QTY, entry=0.0, last_px=PX, cost_basis=0.0):
    cfg = AppCfg()
    cfg.trading.strategy = "trend"
    cfg.trading.exec_market = "spot"
    cfg.trading.symbol = "BTCUSDT"
    cfg.trading.sma_lookback = 5
    cfg.trading.trend_stop_pct = STOP_PCT
    tmp = tempfile.mkdtemp()
    tdb = TradeDB(os.path.join(tmp, "t.db"))
    tdb.start()
    ex = _Spot(qty, entry)
    feed = _Feed(last_px)
    eng = DecisionEngine(cfg, feed, ex, tdb, guard=None)
    eng.trend = TrendStrategy(cfg.trading, symbol="BTCUSDT")

    async def _cb(_q):
        return cost_basis
    eng._cost_basis_from_trades = _cb
    return eng, ex, tdb, feed


def _spy_risk(tdb):
    """包一层 `db.log_risk`，记录「接管时到底记了哪些风险事件」。

    ★ 为什么用 spy 而不是事后查 risk_events 表：`log_risk` 是异步入队，
      直接抢读会读到空表（这个坑见下面 test_last_price_is_the_fallback 的注释，
      以及 tests/test_order_failure_backoff.py:153）。spy 只回答
      「有没有被调用」，和落盘时序无关，断言更稳。
    """
    calls = []
    real = tdb.log_risk

    def _rec(kind, detail=""):
        calls.append((kind, detail))
        return real(kind, detail)

    tdb.log_risk = _rec
    return calls


def _assert_no_stop_evidence(calls, tag):
    """接管仓「没有止损价」这件事必须留痕：记 adopted_no_stop，且文本说得清。

    这是旧政策「禁止静默消失」精神的延续：不派生止损可以，但**不能悄悄不派生**，
    否则事后复盘只能看到「stop=0」，分不清是裁决、是漏写、还是派生失败。
    """
    hits = [d for (k, d) in calls if k == "adopted_no_stop"]
    assert hits, (
        u"%s 时接管出的仓 stop=0，却没有记 adopted_no_stop —— 保护静默消失了。"
        u"实际记录：%r" % (tag, [k for k, _ in calls]))
    assert (u"不派生" in hits[0]) and (u"用户" in hits[0]), (
        u"adopted_no_stop 的事件文本没说清「不派生止损 / 止损由用户管理」：%r"
        % (hits[0],))


def test_cost_basis_is_used_when_available() :
    """cost_basis 能算出正数时，接管必须【用真实成本】，不能退回现价。"""
    import asyncio
    eng, ex, tdb, feed = _mk(entry=0.0, cost_basis=50000.0)
    try:
        asyncio.get_event_loop().run_until_complete(eng.reconcile_live())
        assert eng.adopted_pos is not None, "交易所持仓却没能接管，引擎会认为自己空仓"
        assert eng.adopted_pos["entry"] == pytest.approx(50000.0), (
            u"接管成本用了 %r，而真实成交记录给出的是 50000.0" % (eng.adopted_pos["entry"],))
    finally:
        tdb.stop()


def test_last_price_is_the_fallback_and_it_is_recorded():
    """算不出真实成本时退回现价，但必须记 adopt_estimated_entry —— 这笔盈亏不可信。

    ★ 这条最初写错了两处，都值得记：
      1) 我写了个 tdb.risk_events(limit=20)，而 TradeDB 根本没有这个方法 ——
         hasattr 返回 False，rows 恒为 []，于是测试红。红的理由是假的：
         代码其实记了风险事件，是我读错了地方。
      2) 就算读出对了，也还得先 tdb.stop() 排空写队列。log_risk 是异步入队，
         直接抢读会读到空表，然后误判成「没记风险」。
         这个坑 tests/test_order_failure_backoff.py:153 已经记过一次了。
    """
    import asyncio
    import sqlite3
    eng, ex, tdb, feed = _mk(entry=0.0, cost_basis=0.0)
    asyncio.get_event_loop().run_until_complete(eng.reconcile_live())
    assert eng.adopted_pos is not None
    assert eng.adopted_pos["entry"] == pytest.approx(PX), (
        u"没有真实成本时应退回现价 %r，实际 %r" % (PX, eng.adopted_pos["entry"]))
    tdb.stop()          # 必须排空写队列再读，否则读到空表
    db = sqlite3.connect(tdb._path, timeout=5)
    try:
        kinds = [r[0] for r in db.execute("SELECT kind FROM risk_events")]
    finally:
        db.close()
    assert "adopt_estimated_entry" in kinds, (
        u"按估算成本接管却没留 adopt_estimated_entry 风险事件。"
        u"这笔盈亏不可信，必须能被追溯出来。实际记录：%r" % (kinds,))


def test_no_entry_and_no_price_abandons_the_takeover():
    """连行情价都没有时：放弃接管，绝不能留下一个假的 pos。"""
    import asyncio
    eng, ex, tdb, feed = _mk(entry=0.0, cost_basis=0.0, last_px=0.0)
    try:
        asyncio.get_event_loop().run_until_complete(eng.reconcile_live())
        assert eng.adopted_pos is None, (
            u"既无开仓价也无行情价，却造出了一个仓位：%r\n"
            u"这个仓位没有可信成本，止损价会算成 0 或乱数。" % (eng.adopted_pos,))
    finally:
        tdb.stop()


def test_adopted_position_has_no_derived_stop():
    """不变量（2026-11-30 起）：接管仓**不派生**止损，stop 精确 == 0.0，且必须留痕。

    ── 这条原来守的是 11-24 的旧不变量 ──
    旧名字 `test_adopted_position_never_has_a_zero_stop`，断言「不管成本从哪来，
    接管都必须派生一个止损价，且止损距离 = 爆仓距离 / 安全倍数」。
    立它的理由是旧数学里 stop=0 意味着 `price <= 0` 恒为假 =「永不触发止损」。

    ── 为什么被 2026-11-30 的用户裁决推翻 ──
    用户原话：「我希望系统对我的手工单，止损不要动我的，我自己管理，
    止盈你来接管。」而且那张派生出来的止损本身也是假的：派生公式按**配置**杠杆
    （≈22×）算 1.6182%，账户实际 69×、真实爆仓距离 ≈1.03%，于是推出来的止损
    落在爆仓价**外面**，一次都不会成交——看板显示「保护已设好」，
    实际是一句永远不兑现的话，比没有止损更糟（本仓库硬规矩：禁止静默伪造状态）。

    ── 现在守什么 ──
      · `stop` **精确 == 0.0**（不是「随便什么都行」）；
      · 必须记 `adopted_no_stop`，事件文本能看出「不派生 / 止损由用户管理」
        —— 旧政策「禁止静默消失」的精神延续；
      · 接管本身照常成功（不能因为「没止损价」就放弃接管）。

    ★ 看到 stop == 0 请**不要**「顺手修回去」：这是用户裁决，不是回归。
    """
    import asyncio
    for cb in (0.0, 50000.0, 120000.0):
        eng, ex, tdb, feed = _mk(entry=0.0, cost_basis=cb)
        calls = _spy_risk(tdb)
        try:
            asyncio.get_event_loop().run_until_complete(eng.reconcile_live())
            assert eng.adopted_pos is not None, (
                u"cost_basis=%r 时交易所持仓没能接管，引擎会认为自己空仓" % (cb,))
            assert eng.adopted_pos["stop"] == 0.0, (
                u"cost_basis=%r 时接管出 stop=%r —— 按 11-30 裁决不得派生止损，"
                u"必须精确为 0.0" % (cb, eng.adopted_pos["stop"]))
            _assert_no_stop_evidence(calls, u"cost_basis=%r" % (cb,))
        finally:
            tdb.stop()


def test_short_takeover_also_has_no_derived_stop():
    """空头接管同多头：stop 精确 == 0.0，不再断言「止损落在开仓价上方」。

    ── 这条原来守的是 11-24 的旧不变量 ──
    旧名字 `test_short_takeover_stop_is_above_entry`，断言空头必须派生一个
    落在开仓价**上方**、且在爆仓价内侧的止损（多空对称的另一半）。

    ── 为什么被 2026-11-30 的用户裁决推翻 ──
    同多头那条：用户要「止损不要动我的，我自己管理，止盈你来接管」。
    派生止损只在配置杠杆下自洽（公式用 22× 假设，实盘 69×），
    挂上去落在爆仓价外面、永远不兑现，属于「伪造保护状」。

    ── 现在守什么 ──
    空头接管也必须成功、`stop` 精确 == 0.0、且留 `adopted_no_stop` 证据。
    （不必再验方向：没有止损价就没有「在哪一侧」这回事。）

    ★ 不要改回 `stop > entry`。
    """
    import asyncio
    eng, ex, tdb, feed = _mk(qty=-QTY, entry=0.0, cost_basis=60000.0)
    calls = _spy_risk(tdb)
    try:
        asyncio.get_event_loop().run_until_complete(eng.reconcile_live())
        assert eng.adopted_pos is not None, "交易所空头持仓没能接管"
        assert eng.adopted_pos["side"] == "short"
        assert eng.adopted_pos["stop"] == 0.0, (
            u"空头接管出 stop=%r —— 按 11-30 裁决不得派生止损，必须精确为 0.0"
            % (eng.adopted_pos["stop"],))
        _assert_no_stop_evidence(calls, u"空头接管")
    finally:
        tdb.stop()

def test_broken_risk_log_does_not_block_the_takeover():
    """风险记录写失败时，接管仍必须完成，且 stop 精确 == 0.0。

    ── 旧政策下的含义（11-24）──
    这条当时还额外断言「接管出的止损价不能是 0」，即「派生止损」也是接管的一部分。

    ── 2026-11-30 用户裁决后的含义 ──
    「接管不该派生止损」+「日志坏了不许阻断接管」两件事现在同时成立。
    留痕（`adopted_no_stop`）是**尽力而为**：它写不进去时只能靠
    `logger.warning` 留下声音，但**绝不能**因此退出接管——
    交易所真的有币、数据库以为空仓，若拒绝接管，引擎会永远认为自己空仓，
    风控与止盈全都不作用在这笔真实敞口上。

    守的不变量：`log_risk` 抛异常 → 接管照常成功 → `stop == 0.0`（精确）。
    注意这里**不能**要求 `adopted_no_stop` 存在（写日志的通道本身坏了），
    但可以要求它「没有把 stop 改成别的值」（不许退回派生一个止损来「补保护」）。
    """
    import asyncio
    eng, ex, tdb, feed = _mk(entry=0.0, cost_basis=0.0)

    def _boom(k, m):
        raise RuntimeError("模拟：风险表写入失败")
    tdb.log_risk = _boom
    try:
        asyncio.get_event_loop().run_until_complete(eng.reconcile_live())
        assert eng.adopted_pos is not None, (
            u"风险记录写失败就把接管也放弃了 —— 引擎会认为自己空仓，"
            u"而交易所真的有币，止损/止盈都作用不到这笔真实敞口上。")
        assert eng.adopted_pos["stop"] == 0.0, (
            u"接管出的 stop=%r —— 按 11-30 裁决不派生止损，日志坏了也不许"
            u"退回派生一个止损来「补保护」" % (eng.adopted_pos["stop"],))
        # 记账（log_trade）走的不是 log_risk，接管必须照样落了成交记录
        assert eng.adopted_pos["qty"] == pytest.approx(QTY)
    finally:
        tdb.stop()
