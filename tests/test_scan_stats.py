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


def test_已下线机制必须成立():
    """★ 下线 ≠ 消失。

    形态被从 `ENABLED_KINDS` 摘掉后，`detect_all` 根本不会提到它们，
    于是「已下线」和「坏了」在观测面上又是同形的。
    `plan_source.plans()` 必须补一条 `<kind>:已下线`。

    ★★ 2026-12-03：本测试原来直接断言 `P.RETIRED_KINDS` 非空 ——
       那是**把测试绑在当时的配置上**。用户当天要求三条形态全部上线，
       `RETIRED_KINDS` 变空，测试就红了，而机制其实完好。
       现在改成**注入**：不管生产当前有没有下线形态，机制都必须成立。
    """
    kind = P.KIND_INVERSE_V
    assert kind in P.DETECTORS, "停用 ≠ 删除：探测器必须还在"
    assert kind in P.PATTERN_SPEC, "探测器不在形态表里 → 基准方向查不到"
    assert set(P.ENABLED_KINDS) <= set(P.DETECTORS), (
        "启用集合里出现了没有探测器的形态")
    assert not (set(P.RETIRED_KINDS) & set(P.ENABLED_KINDS)), (
        "同一形态不许既启用又下线")
    assert set(P.RETIRED_KINDS) <= set(P.RETIRED_REASON), (
        "每个下线形态都必须有原因，UI 要显示")


def test_plan_source_给已下线补统计():
    import inspect

    from ai_trader.trading import plan_source as PS
    src = inspect.getsource(PS.PlanSource.plans)
    assert "RETIRED_KINDS" in src and "已下线" in src, (
        "`plans()` 不再给已下线形态补统计 → 界面上「已下线」与「空转」同形")


def test_STOP族已下线_三引线仍在生产():
    """★ 钉住 2026-12-17 用户裁决 S1：「S1：暂停，下线重新研究！」

    2026-12-03 的「三条形态全部上生产」裁决被 S1 部分推翻：
      · 倒V / 中继EMA拒绝（STOP 追突破族）→ 进 `RETIRED_KINDS`，不再产出计划；
      · 三引线（LIMIT 反转族）→ 仍在 `ENABLED_KINDS`（12-08 裁决「三引线不关」）。
    依据 reports/strategy_game_theory_analysis_2026-12-17.md：STOP 族回放 19 笔
    毛 −3.04R / 净 −5.46R，趋势家族净 −5.02R；LIMIT 族 29 笔净 +0.16R。

    要重新上线/下线就必须同时改这里并写清理由 —— 让「悄悄改策略集合」变红。
    """
    assert set(P.ENABLED_KINDS) == {P.KIND_WICKS}, (
        "S1 之后启用集合只剩三引线；新增/恢复形态请连带更新注释与本测试")
    assert set(P.RETIRED_KINDS) == {
        P.KIND_INVERSE_V, P.KIND_EMA_REJECT}, (
        "S1 下线名单应正好是倒V / EMA拒绝（区间反包延续另有 fbk_continue.OFFLINE）")
    for kind in P.RETIRED_KINDS:
        assert "S1" in P.RETIRED_REASON.get(kind, "") and "2026-12-17" in P.RETIRED_REASON[kind], (
            "%s 的下线原因没写清裁决" % kind)
