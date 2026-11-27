# -*- coding: utf-8 -*-
"""权益类停机降级（2026-11-28 用户裁决）的契约测试。

用户原话：「100U 就是让你亏完的，允许你亏完，但是不能只有 20U、
20U 就不操作了，我们主要是测试开仓进场出场、预期与现实的盈亏过程
管理的系统行为。」

所以契约是：
  · `equity_halts_block=False` 时，**回撤/日亏损只告警，不拦单**
  · 但**故障类**（数据源 DOWN / 引擎卡死 / 权益读不到 / 仓位不符）照旧拦单
  · 库的默认值是 True（旧契约），策略差异只体现在部署点
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.guard import Guard          # noqa: E402


class _Cfg:
    """Guard 只用到几个配置项，给个最小替身。"""

    def __init__(self):
        self.symbol = "BTCUSDT"


def _guard(**kw):
    g = Guard(_Cfg(), tdb=None, journal=None, notify=None)
    for k, v in kw.items():
        setattr(g, k, v)
    return g


def _equity(g, eq, now_ms):
    g.update(eq, "OK", now_ms)


# ---------------------------------------------------------------- 默认值
def test_库默认保持旧契约():
    """库的默认必须是 True。

    既有 19 条安全测试钉的就是"回撤要停、日亏损要停"。
    把默认改成 False 会让它们全绿——那是用改测试掩盖改契约。
    """
    assert _guard().equity_halts_block is True


# ---------------------------------------------------------------- 降级
def test_回撤降级后不拦单():
    """权益从 100 跌到 30（-70% > 60%）→ 告警但照常能开仓。"""
    g = _guard(equity_halts_block=False)
    g.max_drawdown_pct = 60.0
    _equity(g, 100.0, 1_000_000)
    _equity(g, 30.0, 1_010_000)
    ok, why = g.can_open(1_010_000)
    assert ok, "降级后不该拦单，却拦了：%r" % (why,)
    assert not g.st.halted_hard


def test_回撤未降级时仍然拦单():
    """对照组：开关为 True（旧契约）时，回撤必须硬停。"""
    g = _guard(equity_halts_block=True)
    g.max_drawdown_pct = 60.0
    _equity(g, 100.0, 1_000_000)
    _equity(g, 30.0, 1_010_000)
    ok, _why = g.can_open(1_010_000)
    assert not ok, "旧契约下回撤必须拦单"
    assert g.st.halted_hard


def test_日亏损降级后不拦单():
    g = _guard(equity_halts_block=False)
    g.daily_loss_halt_pct = 50.0
    _equity(g, 100.0, 1_000_000)
    _equity(g, 40.0, 1_010_000)          # 当日 -60%
    ok, why = g.can_open(1_010_000)
    assert ok, "降级后日亏损不该拦单，却拦了：%r" % (why,)


def test_降级仍会留下告警记录():
    """降级 ≠ 关掉观测：事后复盘要能看出"这笔是在回撤 70% 时开的"。"""
    g = _guard(equity_halts_block=False)
    g.max_drawdown_pct = 60.0
    _equity(g, 100.0, 1_000_000)
    _equity(g, 30.0, 1_010_000)
    # _alert_only 会盖一个节流时间戳，说明通道被走过
    assert getattr(g, "_alert_ts_drawdown_alert", 0) > 0


# ---------------------------------------------------------------- 故障类不降级
def test_亏到0也不拦单():
    """权益跌到 0（= 全亏完）属于用户**明确允许**的情形，不该拦。

    注意边界：`equity=0` 本身不等于"读不到"。stale 由专门的闸
    （stale_equity_guard）负责，契约在 tests/test_stale_equity_guard.py 里
    单独覆盖 —— 本次降级只碰「亏钱类」，不碰「读不到数据类」。
    """
    g = _guard(equity_halts_block=False)
    _equity(g, 100.0, 1_000_000)
    _equity(g, 0.0, 1_010_000)
    ok, _why = g.can_open(1_010_000)
    assert ok, "亏到 0 属于用户允许的范围，不该拦单"


def test_数据源DOWN仍然拦单():
    g = _guard(equity_halts_block=False)
    now = 1_000_000
    g.feed_down_grace_ms = 1
    g.update(100.0, "DOWN", now)
    g.update(100.0, "DOWN", now + 10_000)
    ok, why = g.can_open(now + 10_000)
    assert not ok, "数据源 DOWN 必须继续拦单：%r" % (why,)

# ---------------------------------------------------------------- 重启不复发
def test_降级模式下_重启后既有的回撤硬停会被自动解除():
    """★ 这条钉的是一个真实踩到的坑（2026-11-28 上线当场发现）。

    `equity_halts_block=False` 只拦住"新触发"，管不住"库里已经停着的"：
    `_restore_halt()` 每次启动都会把 halted_hard 读回来，而自动解除要等
    30 天冷却。不补解除逻辑，新策略就是一次性的 —— 手工复位后一重启，
    日志里立刻又是「已从库恢复硬停（kind=drawdown）」。
    """
    g = _guard(equity_halts_block=False)
    g.max_drawdown_pct = 60.0
    # 模拟"库里已经停着一次回撤硬停"
    g.st.halted_hard = True
    g.st.halt_reason = "从峰值 114.25U 回撤 60.3%（>60%），停止开新仓"
    g.st.halt_kind = "drawdown"
    _equity(g, 100.0, 1_000_000)          # 第一拍 update 就该解除
    ok, why = g.can_open(1_000_000)
    assert ok, "降级模式下重启后仍被停住：%r" % (why,)
    assert not g.st.halted_hard


def test_非权益类硬停不会被降级策略顺手解除():
    """仓位不符之类属于"系统坏了"，不能因为降级就被一起放掉。"""
    g = _guard(equity_halts_block=False)
    g.st.halted_hard = True
    g.st.halt_reason = "仓位与交易所不符"
    g.st.halt_kind = "position_mismatch"
    _equity(g, 100.0, 1_000_000)
    assert g.st.halted_hard, "非权益类硬停被误解除"
    ok, _why = g.can_open(1_000_000)
    assert not ok, "仓位不符必须继续拦单"
