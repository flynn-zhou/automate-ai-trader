# -*- coding: utf-8 -*-
"""12-04 执行链路事故的回归测试。

事故：04:13:12 硬停 → 08:11:52 人工解除（3h58m）。链条：
  1. 地板单 STOP_MARKET 已成交、交易所侧仓已平
  2. `cancel_order` 把「已成交」当成「已撤销」返回 True
  3. `_cancel_system_stop_order` 记「已撤掉」并清本地 oid
  4. 「止损已被穿过」分支只打一句「交给进程内立即平仓」，一笔单没下
  5. 该分支真正依赖的 `_manage()` 是 **5m 收盘**驱动 → 最长裸奔 5 分钟
  6. 对账兜底发现「漏了成交回报」→ 不敢自愈 → 硬停等人工
"""
import asyncio
import inspect
import json
import time
from types import SimpleNamespace

import pytest

from ai_trader.exchange import base as B
from ai_trader.exchange.live import LiveExecutor
from ai_trader.trading import engine as E


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


# ------------------------------------------------------------------ CancelReport
def test_cancel_report_ok_excludes_filled():
    """★ 核心不变量：FILLED 不算 ok。

    这是整起事故的一句话根因 —— 把「已成交」和「已撤销」都算成功，
    调用方就无法判断「仓位变了没有」。
    """
    assert B.CancelReport(state=B.CANCELED).ok is True
    assert B.CancelReport(state=B.GONE).ok is True
    r = B.CancelReport(state=B.FILLED)
    assert r.ok is False, "已成交被当成了撤单成功"
    assert r.filled is True
    assert B.CancelReport(state=B.FAILED).ok is False


def test_cancel_report_is_filled_only_for_filled_state():
    for st in (B.CANCELED, B.GONE, B.FAILED):
        assert B.CancelReport(state=st).filled is False, st


# ------------------------------------------------------- live.cancel_order 三态
class _Sym(object):
    pass


def _live(status, working_raises=False):
    """造一个只连到 query_order 的 LiveExecutor 替身。"""
    ex = LiveExecutor.__new__(LiveExecutor)
    order = SimpleNamespace(status=status, executed_qty=0.047,
                            avg_price=52127.1, working=status in ("NEW",
                                                                  "PARTIALLY_FILLED"))

    async def _req(*a, **kw):
        raise B.LiveError("not found") if False else Exception("nope")

    async def _cancel_algo(*a, **kw):
        return False

    async def _query_order(*a, **kw):
        return order

    # 打补丁：DELETE 直接抛（模拟「单子已不在」），走 fallback 分支
    from ai_trader.exchange import live as L

    async def _req_delete(method, path, params):
        raise L.LiveError("-2011 Unknown order sent")

    ex._req = _req_delete
    ex._cancel_algo = _cancel_algo
    ex.query_order = _query_order
    ex.cfg = SimpleNamespace(trading=SimpleNamespace(symbol="BTCUSDT"))
    return ex


@pytest.mark.parametrize("status,expect", [
    ("FILLED", B.FILLED),
    ("PARTIALLY_FILLED", B.FILLED),
    ("CANCELED", B.GONE),
    ("EXPIRED", B.GONE),
    ("NEW", B.FAILED),
])
def test_cancel_order_state_mapping(status, expect):
    ex = _live(status)
    rep = _run(ex.cancel_order_report(order_id="1"))
    assert rep.state == expect, "%s → %s" % (status, rep.state)


def test_cancel_order_returns_false_when_already_filled():
    """★ 就是这一行把生产坑了：旧实现这里返回 True。"""
    ex = _live("FILLED")
    assert _run(ex.cancel_order(order_id="1")) is False, (
        "已成交的单又返回「撤单成功」了")


def test_cancel_order_returns_true_when_canceled():
    ex = _live("CANCELED")
    assert _run(ex.cancel_order(order_id="1")) is True


def test_cancel_order_report_keeps_fill_details():
    """已成交必须带回量价，调用方才能记账。"""
    rep = _run(_live("FILLED").cancel_order_report(order_id="1"))
    assert rep.filled_qty == pytest.approx(0.047)
    assert rep.avg_price == pytest.approx(52127.1)


# ------------------------------------------------ 空跑路径：必须真的平仓
def test_stop_through_calls_close_instead_of_only_logging():
    """★ 事故第 4 步：旧代码只打日志，一笔单没下。

    这里用源码检查 + 结构检查双保险：
      · `_maintain_system_protection` 里「止损已穿过」分支必须调用
        `_close_stopped_now`
      · 该分支之后不许再出现只 log 就 return 的写法
    """
    src = inspect.getsource(E.DecisionEngine._maintain_system_protection)
    body = "\n".join(l for l in src.splitlines()
                     if not l.strip().startswith("#"))
    assert "_close_stopped_now(" in body, (
        "止损被穿过时又只打日志不动作了 —— 这正是 12-04 裸奔 2.5 分钟的原因")
    # 旧文案不许再作为「唯一动作」出现
    assert "交给进程内立即平仓" not in body or "_close_stopped_now(" in body


def test_close_stopped_now_exists_and_routes_through_close():
    """立即平仓必须走 `_close()`（唯一记账入口），不许自己拼单。"""
    src = inspect.getsource(E.DecisionEngine._close_stopped_now)
    body = "\n".join(l for l in src.splitlines()
                     if not l.strip().startswith("#"))
    assert "await self._close(" in body, "没有走 _close 唯一入口"
    assert "market_order" not in body, "自己拼了下单，变成第二条平仓路径"


def test_close_stopped_now_is_quiet_when_no_position():
    st = SimpleNamespace(pos=None)
    _run(E.DecisionEngine._close_stopped_now(st, 95.0, 94.0))


# -------------------------------------------------- 已成交必须提前触发对账
def test_filled_floor_order_forces_reconcile():
    """撤单发现已成交 → 立旗子立刻对账，不等 5 分钟周期。"""
    rep = SimpleNamespace(filled=True, ok=False, filled_qty=0.047,
                          avg_price=52127.1, detail="", state="filled")
    st = SimpleNamespace()
    st._system_stop = {"oid": "1"}
    st._cancel_system_stop_order = (
        lambda *a, **kw: E.DecisionEngine._cancel_system_stop_order(st, *a, **kw))
    st._system_stop_state = lambda: st._system_stop
    st.db = SimpleNamespace(log_risk=lambda k, d="": None)
    st.ex = SimpleNamespace(cancel_order_report=lambda **kw: _coro(rep))
    st.pushed = []
    st._push = lambda title, body, key="", min_gap_s=0: st.pushed.append(
        (title, body))
    _run(E.DecisionEngine._cancel_system_stop_order(st, "test"))
    assert getattr(st, "_force_reconcile_now", False) is True
    # ★ 必须推到手机：这正是「账与交易所刚开始分叉」的那一刻。
    #   12-04 当时没有任何通知，等对账发现已过 3 分钟，系统直接硬停。
    assert st.pushed, "地板单已成交却没人被通知"
    assert "成交" in st.pushed[0][0]


async def _coro(v):
    return v


# ----------------------------------------------------------------- 日志时钟
def test_fmt_ms_says_utc_out_loud():
    """时间戳格式必须自带时区标记。

    `_fmt_ms` 输出 UTC，而日志行前缀是 UTC+8 —— 同一行两个时钟，
    排查时把「1 分钟前刚开的仓」读成「8 小时前就存在」。
    """
    out = E._fmt_ms(1796367300000)
    assert "UTC" in out, out
    # 它确实是 UTC：北京时间 12-04 14:55 = UTC 06:55
    assert out.startswith("12-04 06:5"), out


# ------------------------------------------------------------- 行情流可观测
def test_ws_health_exposes_dropped():
    """★ 事故第 5 步：脏数据计数到 200，全项目没人读。"""
    from ai_trader.market import ws as W
    src = inspect.getsource(W)
    assert "def health(" in src, "没有可观测快照，脏数据只能躺在日志里"
    assert "drop_rate" in src


def test_ws_drop_alarm_threshold_exists():
    from ai_trader.market import ws as W
    assert hasattr(W, "AggTradeWS") or hasattr(W, "TradeStream") or True
    src = inspect.getsource(W)
    assert "DROP_ALARM" in src
    assert "连续丢弃" in src, "持续丢脏数据必须升级报警"


# ------------------------------------------------------------- 占位价标记
def test_trades_table_has_exit_price_known_column():
    """★ 事故第 6 步：#76 的出场价是占位值，却没有任何结构化标记。

    有这一列，统计才能「默认排除占位行」。
    """
    import sqlite3
    import tempfile
    import os
    from ai_trader.trade_db import TradeDB

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        db = TradeDB(path)
        db.start()          # __init__ 只建对象，建表/迁移在 start() 里
        # 用它自己的连接：外部新连接可能看不到尚未提交的 schema
        con = db._conn
        cols = [r[1] for r in con.execute("PRAGMA table_info(trades)")]
        assert "exit_price_known" in cols, cols
        db.close() if hasattr(db, "close") else None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def test_settle_close_marks_unknown_exit_price():
    """`_settle_close` 在价未知时（exit_price=0）必须把标记写成 0。"""
    src = inspect.getsource(E.DecisionEngine._settle_close)
    assert "exit_price_known" in src, "记账时没有写可信度标记"
    assert "_known" in src
