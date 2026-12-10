# -*- coding: utf-8 -*-
"""T212 的数据库侧：推流状态回写 `working_orders`（只改已有行）。"""
from __future__ import annotations

import os
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trade_db import TradeDB                            # noqa: E402


@pytest.fixture()
def db():
    d = tempfile.mkdtemp()
    t = TradeDB(os.path.join(d, "t.db"))
    t.start()          # schema 与写线程都在 start() 里建，不调就没有 working_orders 表
    yield t
    try:
        t.close()
    except Exception:
        pass


def _wait_row(t, cid, status, timeout=3.0):
    """轮询直到该行状态变成 status（写后置是异步的）。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        row = t.find_working_order_by_cid(cid)
        if row is not None:
            last = row
            if str(row.get("status") or "").upper() == status.upper():
                return row
        time.sleep(0.05)
    raise AssertionError("等了 %.1fs 状态仍是 %r（期望 %s）"
                         % (timeout, (last or {}).get("status"), status))


def _flush(t):
    """等写后置队列落库（writer 线程每 0.4 秒或攒够 50 条就刷）。

    没有 flush 这种公开接口，也不该为此新增一个 —— 轮询到可见即返回。
    """
    time.sleep(0.6)
    return True


def _seed(t, cid="AI-pend-abc", status="NEW", executed=0.0, avg=0.0):
    t.upsert_working_orders([{
        "client_order_id": cid, "symbol": "BTCUSDT", "side": "BUY",
        "otype": "LIMIT", "qty": 0.01, "executed_qty": executed,
        "price": 44622.88, "stop_price": 0.0, "avg_price": avg,
        "reduce_only": 0, "status": status, "purpose": "entry",
        "strategy": "pending", "round_key": "", "synced_ts": 123,
        "note": "原始备注",
    }])
    _flush(t)


def test_status_event_updates_an_existing_row(db):
    """★ 核心：推流说撤了 → 表里立刻就是 CANCELED。"""
    _seed(db)
    hit = db.apply_order_status_event("AI-pend-abc", "CANCELED",
                                      note="推流回写：交易所报 CANCELED")
    assert hit is True
    _flush(db)
    row = db.find_working_order_by_cid("AI-pend-abc")
    assert row is not None
    assert str(row["status"]).upper() == "CANCELED", (
        "推流已经说撤单，表里还是 %r —— 这就是「最长 5 分钟不收敛」"
        % (row["status"],))
    assert "推流回写" in (row["note"] or ""), "没写清是怎么知道的"


def test_partial_fill_columns_are_not_zeroed(db):
    """★ 只改状态时**不许**把成交量/均价清零（读-合并-写的意义）。

    直接 upsert 一个只带 status 的字典会把 executed_qty 覆盖成 0 ——
    那比不更新更糟：账面上会变成「这笔单从没成交过」。
    """
    _seed(db, status="PARTIALLY_FILLED", executed=0.004, avg=44620.0)
    db.apply_order_status_event("AI-pend-abc", "CANCELED")
    _flush(db)
    row = db.find_working_order_by_cid("AI-pend-abc")
    assert row["executed_qty"] == pytest.approx(0.004), (
        "回写把已成交量清零了：%r" % (row["executed_qty"],))
    assert row["avg_price"] == pytest.approx(44620.0)
    assert row["qty"] == pytest.approx(0.01)
    assert row["price"] == pytest.approx(44622.88)


def test_foreign_order_is_not_inserted(db):
    """★ 外来单（用户手单）不入账，也不报错。

    归属是「我记不记得自己发过这张单」，不是「我见过它」。
    """
    hit = db.apply_order_status_event("aos_coin_user123", "NEW")
    assert hit is False, "给用户的单凭空插了一行"
    _flush(db)
    assert db.find_working_order_by_cid("aos_coin_user123") is None


def test_synced_ts_is_not_touched(db):
    """synced_ts 是「和交易所对过账」的证据；推流不是对账，不许混用。"""
    _seed(db)
    db.apply_order_status_event("AI-pend-abc", "CANCELED")
    _flush(db)
    row = db.find_working_order_by_cid("AI-pend-abc")
    assert int(row["synced_ts"]) == 123, (
        "推流回写把 synced_ts 改了（会让「有没有对过账」失去答案）：%r"
        % (row["synced_ts"],))


def test_empty_cid_or_status_is_a_noop(db):
    _seed(db)
    assert db.apply_order_status_event("", "CANCELED") is False
    assert db.apply_order_status_event("AI-pend-abc", "") is False