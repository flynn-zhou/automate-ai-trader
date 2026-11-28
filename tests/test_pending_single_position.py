# -*- coding: utf-8 -*-
"""反包K「单仓」相关的两道机制（SPEC §2.7 方案A）：

  1. `_gate_pending_single_position` —— 已有持仓时**不许**再开反包K
  2. `_pending_cancel_on_conflict`  —— 已有持仓时**撤掉**还挂着的反包K 限价单

为什么两个都要
--------------

  只管 ①，已经挂在交易所上的那张限价单之后照样会成交 —— 同一时刻两笔仓。
  只管 ②，新信号在"无仓"瞬间进来、随后三引线成交，仍然会叠成两笔。

  ①管"新单"，②管"老单"，缺一不可。

为什么要限定是反包K
------------------

  原有三条形态是**多张预期并存**的设计（三引线/倒V/EMA 拒绝各自独立触发），
  把单仓规则套到它们头上是改策略而不是修 bug。测试必须钉住这一点 ——
  否则将来有人"顺手"把门对所有形态打开，三条形态会安静地少开很多单。
"""
from __future__ import annotations

import asyncio
import types

import pytest

from ai_trader.trading import engulf as E
from ai_trader.trading import engine as ENG
from ai_trader.trading import thesis as T
from ai_trader.trading.events import EntryIntent, GATE_SINGLE_POSITION


class _Db:
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, str(detail)))


def _engine(pos=None, adopted=None, cancel_ok=True):
    """最小假引擎：只给闸门/撤单用得到的那几个槽位。

    ★ 2026-11-28：必须带 `ex`。冲突撤单以前只往库里写一条
      `kind="cancel"` 的动作（**没人执行**，却记「已撤 N 张」）；
      现在改成真的调交易所撤单，所以桩里必须有 `cancel_order`，
      并且要能断言「交易所真的被调了」——那才是这条修复的意义。
    """
    st = types.SimpleNamespace(
        pos=pos, adopted_pos=adopted, db=_Db(),
        cancelled=[], _cancel_ok=cancel_ok,
        _push=lambda *a, **kw: None)

    async def _cancel(client_id="", order_id=""):
        st.cancelled.append(client_id)
        return st._cancel_ok
    st.ex = types.SimpleNamespace(cancel_order=_cancel)
    return st


def _intent(kind, tid="t1"):
    return EntryIntent(strategy="pending", side="long", entry=60000.0,
                       stop=59400.0, target=62000.0, order_type="LIMIT",
                       client_id="AI-pend-" + tid, reason="thesis_armed",
                       thesis_id=tid, bar_ts=1795000000000,
                       meta={"kind": kind})


# ------------------------------------------------------------ ① 单仓闸
class TestSinglePositionGate:
    def _run(self, st, intent):
        return asyncio.get_event_loop_policy().new_event_loop(
        ).run_until_complete(
            ENG.DecisionEngine._gate_pending_single_position(st, intent, {}))

    def test_空仓放行(self):
        st = _engine()
        assert self._run(st, _intent(E.KIND_ENGULF)) is None

    def test_有系统仓则拒绝反包(self):
        st = _engine(pos={"qty": 0.01, "entry_price": 60000.0})
        res = self._run(st, _intent(E.KIND_ENGULF))
        assert res is not None and res.ok is False
        assert res.gate == GATE_SINGLE_POSITION
        assert "已有持仓" in res.detail
        assert any(k == "pending_blocked_single_position"
                   for k, _ in st.db.risks)

    def test_有接管仓也拒绝反包(self):
        """★ 接管的人工仓同样占用保证金和风险预算，不能当它不存在。"""
        st = _engine(adopted={"qty": 0.02, "entry_price": 59000.0})
        res = self._run(st, _intent(E.KIND_ENGULF))
        assert res is not None and res.ok is False

    def test_持仓量为零等于空仓(self):
        st = _engine(pos={"qty": 0.0})
        assert self._run(st, _intent(E.KIND_ENGULF)) is None

    def test_三引线有仓也必须放行(self):
        """★★ 单仓门**只**管反包K。

        原有三条形态允许多单并存，若这道门把它们也拦了，等于悄悄改了策略
        —— 而且是往"少下单"的方向改，看板上只是"最近信号少"。
        """
        st = _engine(pos={"qty": 0.01, "entry_price": 60000.0})
        for kind in ("上涨三引线假突破限价单", "下跌倒V形态突破限价单",
                     "下跌中继EMA二次拒绝做多突破限价单"):
            assert self._run(st, _intent(kind)) is None, kind

    def test_缺kind时放行(self):
        """缺字段不能变成"因为门崩了所以拦/放"，按最保守的旧行为放行
        （旧行为本来就没有这道门）。"""
        st = _engine(pos={"qty": 0.01})
        assert self._run(st, _intent("")) is None

    def test_拒单要推送(self):
        """拒单必须推到手机上（带节流），否则用户只看到"没下单"。"""
        pushes = []
        st = _engine(pos={"qty": 0.01})
        st._push = lambda *a, **kw: pushes.append((a, kw))
        self._run(st, _intent(E.KIND_ENGULF))
        assert pushes, "单仓门拒单没有推送"
        assert pushes[0][1].get("key") == "pending_blocked_single_position"


# ------------------------------------------------------- ② 冲突撤单
class _Pending:
    def __init__(self, rows):
        self.rows = rows
        self.actions = []

    def live(self, limit=200):
        return list(self.rows)

    def put_action(self, **kw):
        self.actions.append(kw)
        return True

    def get(self, tid):
        for r in self.rows:
            if r.get("thesis_id") == tid:
                return r
        return None

    def upsert_thesis(self, row):
        for i, r in enumerate(self.rows):
            if r.get("thesis_id") == row.get("thesis_id"):
                self.rows[i] = row
                return
        self.rows.append(row)


def _row(tid, kind, state):
    th = types.SimpleNamespace(thesis_id=tid, kind=kind)
    return {"thesis_id": tid, "state": state, "_thesis": th}


@pytest.fixture()
def pts(monkeypatch):
    """让 `_PTS.thesis_of` 直接吐 row 里预置的对象（不碰真库）。"""
    from ai_trader.trading import pending_thesis_store as _PTS
    monkeypatch.setattr(_PTS, "thesis_of", lambda row: row["_thesis"])


class TestCancelOnConflict:
    def _run(self, st):
        return asyncio.get_event_loop_policy().new_event_loop(
        ).run_until_complete(
            ENG.DecisionEngine._pending_cancel_on_conflict(st))

    def test_空仓不撤任何单(self, pts):
        st = _engine()
        st.pending = _Pending([_row("t1", E.KIND_ENGULF, T.ARMED)])
        assert self._run(st) == 0
        assert st.pending.actions == []

    def test_有仓则撤已挂出的反包单(self, pts):
        """★ 核心断言改了（2026-11-28）：必须**真的撤单**。

        原来只断言「往库里写了一条 cancel 动作」—— 那条动作没有任何
        执行者（`pending_actions()` 零生产调用），所以那张单从来没被撤过，
        而日志和 risk_events 都写着「已撤」。测试绿着，保护是假的。
        现在钉三条：交易所真被调、client_id 口径对、状态真的落成 CANCELLED。
        """
        st = _engine(pos={"qty": 0.01})
        st.pending = _Pending([_row("t1", E.KIND_ENGULF, T.ARMED)])
        assert self._run(st) == 1
        assert st.cancelled == [ENG.pending_client_id("t1")], (
            "必须在交易所撤掉这张单，实际调用 %r" % (st.cancelled,))
        row = st.pending.get("t1")
        assert row["state"] == T.CANCELLED, "撤单成功必须落状态，否则每轮重复撤"
        assert row["note"] == "conflict_with_position"

    def test_撤单失败不谎报成功(self, pts):
        """撤不掉时**不许**计成功、不许改状态、要留失败痕迹。

        撤单返回 False 可能意味着「已经成交」—— 这时把它标成 CANCELLED
        会让那笔真实持仓失去状态机跟踪。
        """
        st = _engine(pos={"qty": 0.01}, cancel_ok=False)
        st.pending = _Pending([_row("t1", E.KIND_ENGULF, T.ARMED)])
        assert self._run(st) == 0
        assert st.pending.get("t1")["state"] == T.ARMED, "撤不掉不能改状态"
        assert any(k == "pending_cancel_on_conflict_failed"
                   for k, _ in st.db.risks), "撤单失败必须留痕"
        assert not any(k == "pending_cancel_on_conflict"
                       for k, _ in st.db.risks), "不许写「已撤」"
        assert st.pending.actions == [], "不该再写一条没人执行的动作"

    def test_不撤别的形态(self, pts):
        """★ 撤三引线的单等于改它们的策略语义（它们允许多单并存）。"""
        st = _engine(pos={"qty": 0.01})
        st.pending = _Pending([
            _row("t1", "上涨三引线假突破限价单", T.ARMED),
            _row("t2", "下跌倒V形态突破限价单", T.ARMED)])
        assert self._run(st) == 0
        assert st.pending.actions == []

    def test_不撤还没挂出的预期(self, pts):
        """EXPECTED 还没挂到交易所 —— 造 cancel 会撤一张不存在的单。"""
        st = _engine(pos={"qty": 0.01})
        st.pending = _Pending([_row("t1", E.KIND_ENGULF, T.EXPECTED)])
        assert self._run(st) == 0
        assert st.pending.actions == []

    def test_不重复撤同一个(self, pts):
        """已经 CANCELLED 的不再撤（否则每轮刷一条动作）。"""
        st = _engine(pos={"qty": 0.01})
        st.pending = _Pending([_row("t1", E.KIND_ENGULF, T.CANCELLED)])
        assert self._run(st) == 0

    def test_接管仓也算有仓(self, pts):
        st = _engine(adopted={"qty": 0.02})
        st.pending = _Pending([_row("t1", E.KIND_ENGULF, T.ARMED)])
        assert self._run(st) == 1

    def test_撤单要记风控事件(self, pts):
        st = _engine(pos={"qty": 0.01})
        st.pending = _Pending([_row("t1", E.KIND_ENGULF, T.ARMED)])
        self._run(st)
        assert any(k == "pending_cancel_on_conflict" for k, _ in st.db.risks)

    def test_读不到列表不炸(self, pts):
        """失败只记日志不抛：撤不掉最多留着，单仓门仍会拦住后续加仓。"""
        st = _engine(pos={"qty": 0.01})

        class _Boom:
            def live(self, limit=200):
                raise RuntimeError("db down")

        st.pending = _Boom()
        assert self._run(st) == 0
