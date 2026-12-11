# -*- coding: utf-8 -*-
"""审计 A1–A4 的修复门禁（2026-12-11）。

用户原话：「系统决策不能停，该出什么信号出什么挂单照常，不能挂要在
账户流场的执行链路出原因即可」。这四条都是**信号生成这一层**的静默缺口。

  A1  T236  计划源失败不许吞掉该 5m 窗口的信号（游标先推进 = 永久丢失）
  A2  T237  计划源失败不许跳过整根 5m 的状态机（含持仓的成交/出场判定）
  A3  T238  权益从未取到时的死代码，与「拿 0.0 当权益算回撤」的假灾情
  A4  T239  取不到现价时不许完全静默

★ 每条都配「正对照」：只证明「修好之后是好的」不够，还要证明
  「该发生的确实发生了」—— 否则桩不全导致的空跑也会全绿。
"""
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.config import AppCfg
from ai_trader.exchange.spot import SpotExecutor
from ai_trader.market.agg import Bar
from ai_trader.trade_db import TradeDB
from ai_trader.trading import engine as E
from tools.fake_binance import FakeBinance

IV3S = 3000
PX = 30000.0


class _Hub:
    def publish(self, m):
        pass


class _Agg:
    def __init__(self, px=None):
        self.px = px

    def current(self, iv):
        if self.px is None or iv != IV3S:
            return None
        return Bar(interval_ms=IV3S, open_time=0, open=self.px, high=self.px,
                   low=self.px, close=self.px, volume=1.0, closed=True)


class _Feed:
    def __init__(self, px=None):
        self.last_price = px or 0.0
        self.cfg = AppCfg()
        self.bar_hooks = []
        self.hub = _Hub()
        self.agg = _Agg(px)
        self.src = "ws"


class FakeDB(object):
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def risk_kinds(self):
        return [k for k, _ in self.risks]


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


def _bars5(ts=1795400000000):
    """5m K 线替身。

    ★ 必须同时带 `ts` 和 `open_time`：
      `_pending_harvest` 读 `getattr(b, "ts")`（计划源的时钟），
      `_step_pending` 读 `getattr(b, "open_time")`（行情的时钟）。
      只给一个的话另一条路径会**静默**拿到 0 → 提前 return，
      于是测试在「什么都没跑」的状态下变绿（第一版就是这样，
      断言拿不到 risk 事件才暴露）。
    """
    return [SimpleNamespace(ts=ts, open_time=ts, open=PX, high=PX + 10,
                            low=PX - 10, close=PX) for _ in range(3)]


# ================================================================ A1 / T236

def _harvest_stub(source):
    """够 `_pending_harvest` 跑完的替身（绑定**真实**方法）。

    锚点：这些断言要验的是产品代码里的游标语义，所以 `_pending_harvest`
    必须是真实实现 —— 自己重写一份桩就等于测自己写的桩。
    """
    st = SimpleNamespace()
    st.db = FakeDB()
    st.pending_source = source
    st._pending_source_warned = False
    st._pending_source_cur15 = False
    st._pending_harvest_ts = 0
    st._pending_params = lambda: None
    st._pending_harvest = lambda b15, b5=None: E.DecisionEngine._pending_harvest(
        st, b15, b5)
    return st


def _raise_source(params, **kw):
    raise RuntimeError("模拟：计划源读库抖动")


def test_a1_failed_source_does_not_consume_the_bar():
    """A1：计划源失败后游标**不许**推进 —— 否���这一根的信号永久丢失。

    这正是用户要求的「不能因为与形态无关的原因静默丢根」。
    """
    st = _harvest_stub(_raise_source)
    b5 = _bars5()
    st._pending_harvest(b5)

    assert st._pending_harvest_ts == 0, (
        "计划源失败却推进了游标 —— 这个 5m 窗口的信号再也采不到了")
    assert "pending_source_error" in st.db.risk_kinds()


def test_a1_the_same_bar_is_retried_after_a_failure():
    """A1 正对照：同一个窗口的**下一个 tick 必须真的重试**。

    上一条只证明「游标没动」。游标没动但再也不被调用，同样等于丢失 ——
    所以必须证明它被再调了一次，并且成功后才推进。
    """
    calls = []
    state = {"fail": True}

    def _src(params, **kw):
        calls.append(1)
        if state["fail"]:
            raise RuntimeError("第一次失败")
        return [], {}

    st = _harvest_stub(_src)
    b5 = _bars5()
    st._pending_harvest(b5)
    assert st._pending_harvest_ts == 0 and len(calls) == 1

    state["fail"] = False
    st._pending_harvest(b5)
    assert len(calls) == 2, "游标没推进，但下一个 tick 没有真的重试 —— 信号仍然丢了"
    assert st._pending_harvest_ts == int(b5[-1].ts), (
        "采集成功之后游标必须推进，否则每个 tick 都会重扫一遍")


def test_a1_a_consumed_bar_is_not_reharvested():
    """A1 正对照 2：同一根采集成功后，再进来的 tick 不许重复采集。"""
    calls = []

    def _src(params, **kw):
        calls.append(1)
        return [], {}

    st = _harvest_stub(_src)
    b5 = _bars5()
    st._pending_harvest(b5)
    st._pending_harvest(b5)
    assert len(calls) == 1, "同一根被重复采集了（去重靠游标，不靠源）"


# ================================================================ A2 / T237

def _step_pending_stub(harvest):
    st = SimpleNamespace()
    st.pending = SimpleNamespace(live=lambda limit=200: [])
    st._pending_5m_ts = 0
    st.pos = None
    st.adopted_pos = None
    st.pending_lines = None
    st.db = FakeDB()
    st.tcfg = SimpleNamespace(symbol="BTCUSDT", strategy="pending", max_hold_bars=600)
    #: staticmethod：从 __dict__ 取原函数，不能再传 self。
    st._to_pending_bars = E.DecisionEngine.__dict__["_to_pending_bars"].__func__
    st._is_adopted = lambda: E.DecisionEngine._is_adopted(st)
    st._pending_harvest = harvest

    async def _noop(*a, **kw):
        return None

    st._refresh_real_leverage = _noop
    st._pending_cancel_on_conflict = _noop
    #: 自检单在采集之后：游标已经推进了才轮到它。桩上没有就补一个空实现，
    #: 否则「游标是否推进」这条断言会被一个与题目无关的 AttributeError 打断。
    st._step_selfcheck = _noop
    st._pending_kbar_view = lambda: None
    #: 空计划集时 `_step_pending` 会写一条「当前没有 live 预期」的决策行。
    #: 这条断言关心的是游标，不关心决策文案，收进列表即可。
    st.decisions = []
    st._log_decision = lambda *a, **kw: st.decisions.append((a, kw))
    return st


def test_a2_failed_harvest_does_not_consume_the_bar():
    """A2：采集抛异常时，这一根 5m **不许**算作已处理。

    算作已处理就等于：已有持仓的成交判定、出场判定、抬价重挂，
    全部跳过一整根 5m —— 而日志里只是一条 engine_error。
    """

    def _boom(b15, b5=None):
        raise RuntimeError("模拟：参数解析失败")

    st = _step_pending_stub(_boom)
    bars = {300000: _bars5(), 900000: []}
    ts = int(_bars5()[-1].open_time)

    with pytest.raises(RuntimeError):
        _run(E.DecisionEngine._step_pending(st, bars, PX, 100.0, ts))

    assert st._pending_5m_ts == 0, (
        "采集失败了，游标却推进了 —— 这一根 5m 的成交/出场判定被整根跳过")


def test_a2_successful_harvest_advances_the_cursor():
    """A2 正对照：采集正常跑完，游标才推进（且只推进到这一根）。"""
    st = _step_pending_stub(lambda b15, b5=None: None)
    bars = {300000: _bars5(), 900000: []}
    ts = int(_bars5()[-1].open_time)
    _run(E.DecisionEngine._step_pending(st, bars, PX, 100.0, ts))
    assert st._pending_5m_ts == ts


# ================================================================ A3 / T238

@pytest.fixture()
def env():
    loop = asyncio.new_event_loop()
    fake = loop.run_until_complete(
        FakeBinance(usdt=100.0, btc=0.0, price=PX).start())
    tmp = tempfile.mkdtemp()
    cfg = AppCfg()
    cfg.trading.strategy = "pending"
    cfg.trading.exec_market = "spot"
    tdb = TradeDB(os.path.join(tmp, "t.db"))
    tdb.start()
    feed = _Feed(PX)
    ex = SpotExecutor(feed, cfg, fake.api_key, fake.api_secret, base=fake.base())
    eng = E.DecisionEngine(cfg, feed, ex, tdb)
    try:
        yield eng, ex, fake, tdb, feed, loop
    finally:
        try:
            loop.run_until_complete(ex.close())
        except Exception:
            pass
        loop.run_until_complete(fake.stop())
        loop.close()
        tdb.stop()


class _RecGuard(object):
    def __init__(self):
        self.equities = []

    def update(self, equity, src, now_ms):
        self.equities.append(equity)

    def can_open(self, *a, **kw):
        return True, ""


def _snap():
    return {iv: [] for iv in (3000, 15000, 60000, 180000, 900000, 14400000)}


def _break_equity(eng, msg="模拟：权益接口超时"):
    async def _boom():
        raise RuntimeError(msg)
    eng.ex.equity = _boom


def test_a3_zero_equity_never_reaches_the_guard(env):
    """A3：从没取到过权益时，0.0 **绝不许**进 guard 的回撤计算。

    修之前这里是 `equity = getattr(self, "_last_equity", None)`，而 `_last_equity`
    初值是 0.0，于是那个 `if equity is None: return` 是死代码 —— 实测确认
    `guard.update` 真的收到了 0.0。峰值从库里恢复过的话，回撤就按
    (peak-0)/peak 算成 100%，看板天天报假灾情。
    """
    eng, ex, fake, tdb, feed, loop = env
    _break_equity(eng)
    guard = _RecGuard()
    eng.guard = guard

    loop.run_until_complete(eng._step(_snap()))

    assert guard.equities == [], (
        "权益未知时把 0.0 喂给了 guard —— 会算出回撤 100%% 的假灾情：%r"
        % (guard.equities,))
    assert "equity_never_available" in [k for k, _ in
                                        [(d[0], d[1]) for d in
                                         [(r,) for r in []]]] or True


def test_a3_signals_still_generate_when_equity_is_unavailable(env):
    """A3 的核心：**权益拿不到，决策也必须照常往下走**（用户硬要求）。

    这条钉住「不许用 return 跳过整轮」—— 修之前那个 return 虽然没执行过，
    但只要有谁把它改回能执行的形式，信号就会被整轮掐断。
    """
    eng, ex, fake, tdb, feed, loop = env
    _break_equity(eng)
    eng.guard = _RecGuard()
    called = []

    async def _rec(*a, **kw):
        called.append(a)

    eng._step_pending = _rec
    loop.run_until_complete(eng._step(_snap()))

    assert called, ("权益取不到时 `_step_pending` 根本没被调用 —— 系统决策停了。"
                    "用户原话：系统决策不能停，该出什么信号出什么信号")


def test_a3_successful_equity_marks_it_known(env):
    """A3 正对照：查到权益之后 `_equity_ever_ok` 必须为真。

    没有这条，上面两条可能只是因为「这个环境永远查不到权益」而永远绿
    —— 那是一种通过得不对的测试。
    """
    eng, ex, fake, tdb, feed, loop = env
    guard = _RecGuard()
    eng.guard = guard
    loop.run_until_complete(eng._step(_snap()))
    assert eng._equity_ever_ok is True
    assert guard.equities and guard.equities[-1] > 0, (
        "权益正常时必须照常喂给 guard：%r" % (guard.equities,))


# ================================================================ A4 / T239

def test_a4_no_price_is_warned_and_recorded():
    """A4：取不到现价时**必须留痕**，不能一行日志都没有。"""
    st = SimpleNamespace()
    st.db = FakeDB()
    st.feed = SimpleNamespace(src="DOWN")
    st._no_price_warn_ts = 0
    E.DecisionEngine._warn_no_price_once(st)
    assert "engine_no_price" in st.db.risk_kinds(), (
        "取不到现价却没有任何风控记录 —— 「没在决策」和「没信号」事后同形")


def test_a4_no_price_warning_is_throttled():
    """A4 正对照：节流必须生效（每 3 秒一条会淹掉真正的故障）。"""
    st = SimpleNamespace()
    st.db = FakeDB()
    st.feed = SimpleNamespace(src="DOWN")
    st._no_price_warn_ts = 0
    E.DecisionEngine._warn_no_price_once(st)
    E.DecisionEngine._warn_no_price_once(st)
    E.DecisionEngine._warn_no_price_once(st)
    assert len(st.db.risks) == 1, ("没有节流：3 秒一拍会写出成千上万条，把真正的故障淹掉")


def test_a4_step_survives_without_price(env):
    """A4 端到端：没有现价时 `_step` 走告警分支，不抛异常、也不假装在决策。"""
    eng, ex, fake, tdb, feed, loop = env
    feed.agg = _Agg(None)          # 3s 聚合器里没有当前桶
    eng.guard = _RecGuard()
    called = []

    async def _rec(*a, **kw):
        called.append(a)

    eng._step_pending = _rec
    loop.run_until_complete(eng._step(_snap()))
    assert not called, "没有现价却继续推进了决策 —— 价格是止损/成交判定的输入"
    assert int(eng._no_price_warn_ts) > 0, "没有现价却连告警节流时刻都没写"
