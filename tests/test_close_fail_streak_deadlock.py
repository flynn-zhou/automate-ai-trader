# -*- coding: utf-8 -*-
"""「没有仓位时，平仓连续失败计数必须清零」（2026-12-07 死锁修复）。

生产事故形状：
  guard_state.close_fail_streak = 5 == close_fail_limit
  → Guard 每轮写「止损通道失效…禁止开新仓」
  → 但计数只可能由「平仓成功」归零
  → 没有仓就永远不会平仓 → 永远锁死

  实测 17:00 / 17:15 两次计划被 pending_blocked_by_guard 挡掉。
"""
from __future__ import annotations

import asyncio

from ai_trader.trading import engine as E


class _Guard:
    """只记下被同步过来的 streak，真的 Guard 由另外的测试覆盖。"""

    def __init__(self):
        self.streaks = []

    def close_fail_streak_changed(self, n):
        self.streaks.append(int(n))


def _engine(streak=5, pos=None, adopted=None):
    eng = E.DecisionEngine.__new__(E.DecisionEngine)
    eng._close_fail_count = streak
    eng.pos = pos
    eng.adopted_pos = adopted
    eng.guard = _Guard()
    eng.db = None
    return eng


def test_没有仓位时清零并同步给Guard():
    eng = _engine(streak=5)
    eng._clear_stale_close_fail_streak("测试")
    assert eng._close_fail_count == 0
    assert eng.guard.streaks == [0]


def test_有系统仓时绝不清零():
    """还有仓 → 这条闸该拦就拦，不许替它开脱。"""
    eng = _engine(streak=5, pos={"qty": 0.01})
    eng._clear_stale_close_fail_streak("测试")
    assert eng._close_fail_count == 5
    assert eng.guard.streaks == []


def test_有接管人工仓时也不清零():
    eng = _engine(streak=5, adopted={"qty": 0.02})
    eng._clear_stale_close_fail_streak("测试")
    assert eng._close_fail_count == 5
    assert eng.guard.streaks == []


def test_计数本来就是0时什么也不做():
    """不许在没有问题时刷新 Guard（否则每轮都写一次事件）。"""
    eng = _engine(streak=0)
    eng._clear_stale_close_fail_streak("测试")
    assert eng.guard.streaks == []


def test_落库失败不影响解锁():
    """风险留痕是辅助，不能因为写库失败又把闸锁回去。"""

    class _Boom:
        def log_risk(self, *a, **k):
            raise RuntimeError("db down")

    eng = _engine(streak=5)
    eng.db = _Boom()
    eng._clear_stale_close_fail_streak("测试")
    assert eng._close_fail_count == 0
    assert eng.guard.streaks == [0]


def test_step里必须调用清零_否则死锁会在下一个tick重新锁上():
    """源码级加固：_step 的早退分支很多，清零必须在它们之前。"""
    import inspect
    src = inspect.getsource(E.DecisionEngine._step)
    assert "_clear_stale_close_fail_streak" in src
    # 必须排在第一次「取权益」之前的选择性早退之后仍然可达：
    # 这里只要求它出现在 _watch_account_loop 之后紧邻的一段
    i_watch = src.index("_watch_account_loop()")
    i_clear = src.index("_clear_stale_close_fail_streak")
    assert i_clear > i_watch

def _close_engine(err):
    """造一个能跑 _close 的最小引擎壳。"""
    eng = _engine(streak=5)
    eng.pos = {"side": "long", "qty": 0.01, "entry": 48000.0, "dust": 0.0,
               "fee": 0.0, "lots": [], "stop": 47900.0}
    eng._close_retry_ts = 0
    eng.adopted_pos = None

    class _Ex:
        async def position(self):
            return {"qty": 0.0}

        async def market_order(self, *a, **k):
            raise err

    eng.ex = _Ex()

    async def _reconcile(what, e):
        return True

    eng._reconcile_after_reduce_only = _reconcile
    eng.db = None
    return eng


def test_2022在平仓路径上不计入失败():
    """-2022 = 仓位已经不存在，不是「止损通道失效」。

    生产实况：15:41-15:42 连续 5 次 -2022 把计数推到 5，而 5 就是闸限，
    于是系统被永久锁在「禁止开新仓」上（两小时内 17:00/17:15 两单被挡）。
    这条测试钉住：这条路径**不许**再计数。
    """
    msg = " ".join(["HTTP 400 /fapi/v1/order:",
                    chr(123) + chr(34) + "code" + chr(34) + ":-2022,",
                    chr(34) + "msg" + chr(34) + ":" + chr(34) + "ReduceOnly",
                    "Order is rejected." + chr(34) + chr(125)])

    async def go():
        eng = _close_engine(RuntimeError(msg))
        ok = await eng._close("止损", 47900.0, 47900.0, {})
        return ok, eng

    ok, eng = asyncio.get_event_loop().run_until_complete(go())
    assert ok is True, "仓位已不存在 → 应视为平仓完成"
    assert eng._close_fail_count == 0, "不许计数"
    assert eng._close_retry_ts == 0
    assert eng.guard.streaks == [0]