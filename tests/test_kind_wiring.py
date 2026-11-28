# -*- coding: utf-8 -*-
"""KIND-1 接线：`PlanSource.plans()` 必须真的只用 `ENABLED_KINDS`。

★ 为什么单独钉这一条：
  常量写对了不代表生产用上了 —— `plans()` 里少传一个 `kinds=`，
  就会静默回退到 `detect_all` 的默认值 `KINDS`（三条全开），
  于是已停用的三引线又被放回生产。
  本项目反复吃亏的正是这一类「同一件事两个来源」，
  所以测试必须**从生产入口**验，而不是只验常量。
"""
from __future__ import annotations

from typing import Any, List

from ai_trader.trading import pending_plan as P
from ai_trader.trading.plan_source import PlanSource


class _FakeSrc(PlanSource):
    """只替换 `context()`，其它走真实实现。"""

    def __init__(self):
        super().__init__(book_provider=None, kbar_db="x", range_db="y",
                         symbol="BTCUSDT")

    def context(self) -> Any:      # pragma: no cover - 由用例覆盖
        return self._ctx


def _detect_calls(monkeypatch) -> List[dict]:
    calls: List[dict] = []
    real = P.detect_all

    def spy(ctx, params=None, **kw):
        calls.append(dict(kw))
        return real(ctx, params, **kw)

    monkeypatch.setattr(P, "detect_all", spy)
    return calls


def test_plans_passes_enabled_kinds(monkeypatch):
    """生产入口必须显式传 `kinds=ENABLED_KINDS`。"""
    src = _FakeSrc()
    src._ctx = P.PlanContext(bars15=[], book=None, bars_1h=[], bars_5m=[],
                             windows=[])
    calls = _detect_calls(monkeypatch)
    src.plans(None)
    assert calls, "plans() 没有调用 detect_all"
    kw = calls[0]
    assert "kinds" in kw, "plans() 没传 kinds → 会静默回退到三条全开"
    assert tuple(kw["kinds"]) == tuple(P.ENABLED_KINDS)
    # ★ 契约变更（2026-11-28）：用户明确要求打开三引线 ——
    #   「三引线开多和开空，反包做空都打开…标记一下打开原因是我要求，
    #     但回测数据很差！」
    # 原断言是 `KIND_WICKS not in kinds`，那条钉住的是"三引线必须停用"这个
    # 当时的决定，不是一条更根本的性质。真正要防的回归是
    # **启用集合只有一个来源**（不许某处硬编码另一个集合 / 静默回退到全开），
    # 以及"停用 ≠ 删除"（探测器必须还在）。所以改钉这两条。
    assert set(kw["kinds"]) <= set(P.KINDS), "启用集合必须是全集的子集"
    assert kw["require_window"] is True, "生产必须要求开仓窗口"
    assert kw["include_mirror"] is True, "上涨镜像必须打开"


def test_enabled_kinds_is_a_subset_of_kinds():
    """启用集合必须是全集的子集（停用 ≠ 删除）。

    ★ 2026-11-28：用户要求打开三引线，三条全开。原断言 `len == 2`
      钉的是"三引线已停用"的当时状态；现在改钉更根本的性质 ——
      停用不等于删除，探测器必须一直存在，启用集合永远是全集的子集。
    """
    assert set(P.ENABLED_KINDS) <= set(P.KINDS)
    assert P.KIND_WICKS in P.KINDS, "三引线的探测器不许删（停用 ≠ 删除）"
    assert P.KIND_WICKS in P.ENABLED_KINDS, (
        "2026-11-28 用户要求打开三引线双向；若已关回，同步改这条断言并"
        "在 docs/DISCUSSIONS.md 记录原因")
