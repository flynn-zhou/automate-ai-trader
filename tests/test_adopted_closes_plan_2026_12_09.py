# -*- coding: utf-8 -*-
"""人工仓持有中 → 计划必须**结束**，不是挂着倒计时等 horizon 到期。

用户原话（2026-12-09，第二次修正，第一次我只改了看板文案）：
  「执行链路的计划发现有人工仓持有中，干嘛还要倒计时、重试而不关闭、
    结束计划！」

★ 这条纠正了一个语义错误：原来的实现是「先压住不下单，等人工仓平掉后
  条件仍成立会自动重挂」。用户否掉了它 —— 人工仓在，这条计划就该作废。

★★ T210（2026-12-09 收尾）：第一版修得**浅了一层**。b209982 把「结束计划」
  写进了动作循环的 act.kind == "place_order" 分支里，于是只有「本轮状态机
  刚好吐出挂单动作」时才会走到 —— 计划停在 EXPECTED 的那一轮根本走不到，
  计划就一直挂着。生产实证：

      「突破左侧阻力回撤挂单|up|1796802300000|48077.3000」至今 EXPECTED，
      pending_closed_by_adopted 计数 **0**。

  现在判定搬到 _step_pending 里「每条计划迭代的最前面」，无条件执行。
  本文件因此按新位置重写：除了「存储层作废」与「结构守卫」，还锁住
  三个**不能**作废的边界（有成交事实 / ARMED 撤不掉 / 没有人工仓）。
"""
import asyncio
import io
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import engine as E
from ai_trader.trading import pending_thesis_store as PTS
from ai_trader.trading import thesis as T

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TID = "突破左侧阻力回撤挂单|up|1796802300000|48077.3000"


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


class _FakeDB(object):
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def risk_kinds(self):
        return [k for k, _ in self.risks]


def _row(state):
    return {"thesis_id": TID, "kind": "突破左侧阻力回撤挂单",
            "direction": "up", "state": state, "next_index": 0,
            "order_price": 48077.30, "stop_price": 47577.80,
            "target_price": 49076.30, "order_type": "LIMIT",
            "bar_ts": 1796802300000, "horizon_min": 90}


def _live_ids(store):
    return {str(r.get("thesis_id") or "") for r in (store.live() or [])}


def _store(tmp_path, state, **extra):
    st = PTS.PendingThesisStore(str(tmp_path / "p.db"))
    row = _row(state)
    row.update(extra)
    st.upsert_thesis(row)
    return st


def _engine_double(store, adopted=True, ex=None):
    """够 _step_pending 走完「迭代入口就作废」这条最短路径的替身。"""
    st = SimpleNamespace()
    st.db = _FakeDB()
    st.pending = store
    st.pos = None
    st.adopted_pos = ({"side": "long", "qty": 0.032, "entry": 60880.0,
                       "stop": 60100.0, "entry_ts": 1795390000000,
                       "open_reason": "对账接管的人工仓"} if adopted else None)
    st.pending_lines = None
    st._pending_5m_ts = 0
    st.ex = ex if ex is not None else SimpleNamespace()
    st.tcfg = SimpleNamespace(symbol="BTCUSDT", strategy="pending",
                              max_hold_bars=600, trend_stop_pct=25.0)
    st.decisions_log = []
    st._log_decision = lambda *a, **kw: st.decisions_log.append((a, kw))
    st._pending_harvest = lambda b15, b5: None
    st._pending_kbar_view = lambda: None
    st._pending_is_dry = lambda: True
    st._size_memo = None

    async def _noop(*a, **kw):
        return None

    st._refresh_real_leverage = _noop
    st._pending_cancel_on_conflict = _noop
    st._step_selfcheck = _noop
    # ★ 绑**真实**方法：本文件要验的是产品逻辑，不是自己写的桩。
    st._is_adopted = lambda: E.DecisionEngine._is_adopted(st)
    st._close_pending_by_adopted = \
        lambda row: E.DecisionEngine._close_pending_by_adopted(st, row)
    st._to_pending_bars = lambda bars: list(bars or ())
    return st


def _bars15():
    return [SimpleNamespace(open_time=1795395000000 + i * 900000,
                            open=61000.0, high=61100.0, low=60900.0,
                            close=61050.0) for i in range(4)]


# --------------------------------------------------------------- 1. 主行为

def test_作废之后计划不再出现在live里(tmp_path):
    """这是「不再倒计时/重试」的机制保证：live() 是引擎每轮迭代的输入。"""
    store = PTS.PendingThesisStore(str(tmp_path / "p.db"))
    try:
        store.upsert_thesis(_row("EXPECTED"))
        assert TID in _live_ids(store), "前置条件：EXPECTED 的计划应在 live 里"
        r = dict(store.get(TID))
        r["state"] = "CANCELLED"
        r["note"] = "存在接管的人工仓（用户持有）→ 本计划作废"
        store.upsert_thesis(r)
        assert TID not in _live_ids(store), \
            "作废的计划仍出现在 live() —— 引擎下一轮还会再判它一次"
        assert str(store.get(TID)["state"]) == "CANCELLED"
    finally:
        store.close()


def test_生产那条EXPECTED计划在迭代入口就被作废(tmp_path):
    """★★ T210 的核心回归：**不需要**本轮吐出 place_order 也要作废。

    生产实证就是这条：计划停在 EXPECTED，状态机那一轮什么都没吐，
    旧实现（写在动作循环的 place_order 分支里）根本走不到，
    于是计划挂着 horizon 倒计时和重试。
    """
    store = _store(tmp_path, "EXPECTED")
    try:
        stepped = []
        real_step = T.step

        def _step(*a, **kw):
            stepped.append(1)
            return real_step(*a, **kw)

        T.step = _step
        try:
            st = _engine_double(store)
            bars = {300000: [SimpleNamespace(open_time=1796802300000,
                                            open=48077.3, high=48100.0,
                                            low=48000.0, close=48077.3)],
                    900000: _bars15()}
            _run(E.DecisionEngine._step_pending(
                st, bars, 48077.3, 100.0, 1796802300000))
        finally:
            T.step = real_step

        assert stepped == [], (
            "已经在迭代入口作废的计划不该再推进状态机（推进了 %d 次）"
            % len(stepped))
        row = store.get(TID)
        assert str(row["state"]) == T.CANCELLED, (
            "EXPECTED 的计划必须被作废，实际 state=%r" % (row["state"],))
        assert str(row["state"]) in T.TERMINAL_STATES
        note = str(row.get("note") or "")
        assert "人工仓" in note, "note 要写清为什么作废，实际：%r" % note
        # ★ A2 那条纪律：留痕要写清「本应挂什么」，不是只写一句「作废」。
        assert "应挂" in note and "止损" in note, (
            "note 里要留下本应挂出的价位与止损，实际：%r" % note)
        assert "pending_closed_by_adopted" in st.db.risk_kinds(), (
            "必须落 pending_closed_by_adopted，实际：%s" % (st.db.risk_kinds(),))
        blob = repr(st.decisions_log)
        assert "作废" in blob, "作废这件事必须写成决策，实际：%s" % blob
    finally:
        store.close()


# --------------------------------------------------- 2. 不能作废的三条边界

def test_已有成交事实的计划不作废(tmp_path):
    """有 filled_ts = 这笔成交还欠着「出场」，作废它等于丢弃一笔真实持仓。"""
    store = _store(tmp_path, "FILLED", filled_ts=1796802399000)
    try:
        st = _engine_double(store)
        note = _run(E.DecisionEngine._close_pending_by_adopted(st, store.get(TID)))
        assert not note, "有成交事实的计划不该被作废，却返回了 %r" % (note,)
        assert str(store.get(TID)["state"]) == "FILLED", "状态被改坏了"
        assert "pending_kept_by_adopted_has_pos" in st.db.risk_kinds(), (
            "保留这件事必须留痕，实际：%s" % (st.db.risk_kinds(),))
    finally:
        store.close()


def test_ARMED先撤掉自己的AI_pend单再作废(tmp_path):
    """ARMED = 交易所上可能真有我们那张 AI-pend-* 单。

    直接标 CANCELLED 会把它留成孤儿单 —— 先撤，撤成功才作废。
    """
    store = _store(tmp_path, "ARMED", armed_at_bar=1)
    calls = []

    class _Ex(object):
        async def cancel_order(self, client_id="", order_id="", symbol=None):
            calls.append(client_id)
            return True

    try:
        st = _engine_double(store, ex=_Ex())
        note = _run(E.DecisionEngine._close_pending_by_adopted(st, store.get(TID)))
        assert note, "ARMED 且撤单成功时应当作废"
        assert calls == [E.pending_client_id(TID)], (
            "撤单必须用与挂单逐字相同的 client_id，实际：%r" % (calls,))
        assert str(store.get(TID)["state"]) == T.CANCELLED
    finally:
        store.close()


def test_ARMED撤单失败就不许标终态(tmp_path):
    """撤不掉 = 可能已经成交。标 CANCELLED 会把一笔成交埋成孤儿。"""
    store = _store(tmp_path, "ARMED", armed_at_bar=1)

    class _Ex(object):
        async def cancel_order(self, client_id="", order_id="", symbol=None):
            return False

    try:
        st = _engine_double(store, ex=_Ex())
        note = _run(E.DecisionEngine._close_pending_by_adopted(st, store.get(TID)))
        assert not note, "撤单没成功就不许作废"
        assert str(store.get(TID)["state"]) == "ARMED", (
            "撤单失败时状态不许被改坏，实际 %r" % (store.get(TID)["state"],))
        assert "pending_close_by_adopted_failed" in st.db.risk_kinds(), (
            "撤单失败必须留痕，实际：%s" % (st.db.risk_kinds(),))
    finally:
        store.close()


def test_没有人工仓时完全不动计划(tmp_path):
    """判据是 _adopted：没有人工仓时这条路径必须彻底沉默。"""
    store = _store(tmp_path, "EXPECTED")
    try:
        st = _engine_double(store, adopted=False)
        note = _run(E.DecisionEngine._close_pending_by_adopted(st, store.get(TID)))
        assert not note
        assert str(store.get(TID)["state"]) == "EXPECTED"
        assert st.db.risk_kinds() == [], "没人工仓却落了风险事件：%s" % (
            st.db.risk_kinds(),)
    finally:
        store.close()


# ------------------------------------------------------------- 3. 结构守卫

def test_判定必须写在迭代入口而不是place_order分支里():
    """结构性守卫：这条判定必须与「本轮有没有挂单动作」无关。

    ★ 为什么钉源码：这段逻辑内联在挂单主循环里，跑起来需要整套 DB +
      交易所快照桩。而「判定放错层」这件事的表现是**静默的**：计划一直
      EXPECTED、什么日志都不打（生产实证 pending_closed_by_adopted 计数 0）。
      钉住「调用点在 thesis_of 之前」这一处，足够拦住回退。
    """
    src = io.open(os.path.join(ROOT, "ai_trader", "trading", "engine.py"),
                  encoding="utf-8").read()
    # ★ 定位口径：**包住调用点的那一个** `for row in rows:`，不是全文第一个。
    #
    #   2026-12-10 这里红过一次，而代码一个字都没动：同文件新增了另一个
    #   `for row in rows:`（按 client_id 反查计划的辅助方法），它排在前面，
    #   于是老的「全文第一个 + 3000 字符窗口」直接把真正的调用点挤出窗口。
    #   报错文案还言之凿凿地说「判定没写在最前面」—— 定位方式脆弱，
    #   守卫就会在无关改动上误报，久了没人信它，等于没有守卫。
    j = src.find("await self._close_pending_by_adopted(row)")
    assert j > 0, "找不到作废判定的调用点"
    i = src.rfind("for row in rows:", 0, j)
    assert i > 0, "作废判定不在任何挂单主循环里"
    # 「写在迭代入口」= 调用点必须紧贴着循环头。
    # 下面只允许 tid 取值、注释、和一个 if —— 用行数把这件事钉住：
    # 掉进下面的动作循环（place_order 分支）会离开几十行，直接红。
    assert src[i:j].count("\n") <= 40, (
        "判定离循环开头太远 —— 多半又掉进了 place_order 分支："
        "那样「本轮没有挂单动作」的轮次根本走不到它，计划会一直挂着倒计时")
    k = src.find("_PTS.thesis_of(row)", i)
    assert 0 < j < k, (
        "作废判定必须在推进状态机（thesis_of）之前，实际顺序位置 %d vs %d"
        % (j, k))
    # 助手函数本体必须真的写终态。
    h = src.find("async def _close_pending_by_adopted")
    assert h > 0, "找不到 _close_pending_by_adopted"
    assert "_T.CANCELLED" in src[h:h + 8000], (
        "助手函数里没有把计划置为 CANCELLED —— 它又会挂着倒计时等人平仓")
