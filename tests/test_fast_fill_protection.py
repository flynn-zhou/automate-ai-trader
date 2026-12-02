# -*- coding: utf-8 -*-
"""3 秒链路必须做成交确认（2026-12-03 裸仓窗口）。

问题（已查实的生产敞口）：
    成交原本只在 5m 收盘状态机里被识别，而挂地板单在 `_step`（3 秒）。
    一笔限价单在两根 5m 之间成交后，仓位最坏有**约 5 分钟**没有交易所侧
    保护。31.3 倍杠杆下走 3.2% 就归零。

这条测试钉的是**调用位置**，因为这是「放对了逻辑、放错了位置」那类缺陷 ——
源码看着很合理，只有断言位置才能拦住。
"""
from __future__ import annotations

import inspect

import pytest

from ai_trader.trading import engine as ENG


def _step_src() -> str:
    return inspect.getsource(ENG.DecisionEngine._step)


def test_step_调用了成交确认():
    src = _step_src()
    assert "_attribute_own_fills()" in src, (
        "`_step` 没有调用 `_attribute_own_fills()` —— 成交只能等 5m 状态机"
        "识别，地板单窗口重新变成约 5 分钟")


def test_成交确认在地板单之前():
    src = _step_src()
    i_fill = src.find("_attribute_own_fills()")
    i_floor = src.find("_maintain_system_protection(")
    assert i_fill != -1 and i_floor != -1
    assert i_fill < i_floor, (
        "成交确认必须排在挂地板单**之前**：同一 tick 里刚落账就能挂保护")


def test_成交确认有节流():
    src = _step_src()
    assert "_fast_fill_ts" in src, "没有节流，3 秒一次会把查单请求抬到 20 次/分钟"
    assert "12.0" in src, "节流阈值变了就要重新评估请求量与窗口的取舍"


def test_平仓时不重复落账():
    """空态可能是 `{}` 也可能是 None —— 写 `is None` 会静默不触发。"""
    src = _step_src()
    assert "not self.pos" in src, (
        "判「没有仓」必须用 `not self.pos`：`self.pos` 的空态是 `{}`，"
        "写 `is None` 会在空字典时静默跳过，等于这条链路没接上")


def test_attribute_own_fills_幂等():
    """重复调用不能重复记账：已有仓位时必须跳过。"""
    src = inspect.getsource(ENG.DecisionEngine._attribute_own_fills)
    assert "_thesis_in_pos" in src, (
        "`_attribute_own_fills` 现在有 3 秒链路这个新调用方，"
        "必须靠 `_thesis_in_pos` 保持幂等")
