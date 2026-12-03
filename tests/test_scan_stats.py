# -*- coding: utf-8 -*-
"""扫描统计落库 + 策略塔的「已下线/卡在哪道闸」。

## 为什么要有这张表

在它之前，「为什么空转」只存在于**日志字符串**里，而日志只打 TOP 8。
计数恒为 1 的通道永远进不去 —— 「区间反包延续」就是这样静默了两天：
日志每轮都写「已启用」，代码里那个开关却是 `False`。

三种情况在观测面上完全同形，但处置完全不同：

    没形态（no_engulf）    → 等
    被窗口闸拦（outside_window）→ 等（闸按设计在工作）
    开关没开（未启用）      → 改配置（真 bug）

所以这一轮的做法是：**统计落库 → 前端直接画，前端不重算**。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trade_db import TradeDB                    # noqa: E402
from ai_trader.trading import pending_plan as P           # noqa: E402


def _db(tmp_path):
    """★ 建表在 `start()` 里（`executescript(TRADE_SCHEMA)`）。
    只构造 `TradeDB(path)` 不建表 —— 第一版就是漏了这一步。"""
    tdb = TradeDB(os.path.join(tmp_path, "t.db"))
    tdb.start()
    return tdb


def test_扫描统计能存能取(tmp_path):
    tdb = _db(tmp_path)
    try:
        tdb.log_scan_stats(
            bar_ts=1_700_000_000_000, n_plans=0,
            stats={"下跌三引线假突破限价单:not_inside_bar": 40121,
                   "15m反包K:no_engulf": 18199,
                   "反包tag:no_tag": 1})
        rounds = tdb.recent_scan_stats(limit=1)
        assert len(rounds) == 1
        r = rounds[0]
        assert r["bar_ts"] == 1_700_000_000_000
        assert r["n_plans"] == 0
        # 中文键必须原样存回（ensure_ascii=False），否则前端匹配不上
        assert r["stats"]["下跌三引线假突破限价单:not_inside_bar"] == 40121
        assert r["stats"]["反包tag:no_tag"] == 1
    finally:
        tdb.stop()


def test_新的在前(tmp_path):
    tdb = _db(tmp_path)
    try:
        for i in range(3):
            tdb.log_scan_stats(bar_ts=i, n_plans=i, stats={"a:b": i + 1})
        rounds = tdb.recent_scan_stats(limit=3)
        assert [r["bar_ts"] for r in rounds] == [2, 1, 0], "必须新→旧"
    finally:
        tdb.stop()


def test_空统计不写行(tmp_path):
    """没有统计就不要写一行空数据 —— 那会让塔显示「本轮无原因」。"""
    tdb = _db(tmp_path)
    try:
        tdb.log_scan_stats(bar_ts=1, n_plans=0, stats={})
        tdb.log_scan_stats(bar_ts=2, n_plans=0, stats=None)
        assert tdb.recent_scan_stats(limit=5) == []
    finally:
        tdb.stop()


def test_已下线形态必须留一条统计():
    """★ 下线 ≠ 消失。

    倒V/EMA 被从 `ENABLED_KINDS` 摘掉后，`detect_all` 根本不会提到它们，
    于是「已下线」和「坏了」在观测面上又是同形的。
    `plan_source.plans()` 必须补一条 `<kind>:已下线`。
    """
    assert P.RETIRED_KINDS, "这个测试的前提是确实有形态被下线"
    for kind in P.RETIRED_KINDS:
        assert kind not in P.ENABLED_KINDS, "已下线的不该还在启用集合里"
        assert kind in P.DETECTORS, "停用 ≠ 删除：探测器必须还在"
        assert P.RETIRED_REASON.get(kind), "必须给出下线原因，UI 要显示"


def test_plan_source_给已下线补统计():
    import inspect

    from ai_trader.trading import plan_source as PS
    src = inspect.getsource(PS.PlanSource.plans)
    assert "RETIRED_KINDS" in src and "已下线" in src, (
        "`plans()` 不再给已下线形态补统计 → 界面上「已下线」与「空转」同形")
