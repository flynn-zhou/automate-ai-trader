# -*- coding: utf-8 -*-
"""S1 下线守门（2026-12-17 用户裁决）：「S1：暂停，下线重新研究！」

STOP 追突破族三条（倒V / 中继EMA多次拒绝 / 区间反包延续）暂停实盘、下线重新研究；
三引线（LIMIT 反转族）按 12-08 裁决继续跑。

钉住五件事：
1. 生产启用集合只剩三引线；两条 STOP 形态在 RETIRED_KINDS 且原因写明裁决；
2. 探测器/状态机保留（下线 ≠ 删除）；
3. `plan_source.plans()` 给两条下线形态补 `<kind>:已下线` 统计；
4. 区间反包延续 OFFLINE=True：即使 ENABLED=True + env=1 也不启用，plans 留
   `反包tag:已下线`，main.py 日志打「已下线」并补同一统计；
5. 账户流场塔位 5 格标退休（倒V×2 / EMA×2 / 反包延续）。
"""
from __future__ import annotations

import os
import re
from typing import Any

from ai_trader.trading import fbk_continue as F
from ai_trader.trading import pending_plan as P
from ai_trader.trading.plan_source import PlanSource

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _FakeSrc(PlanSource):
    def __init__(self):
        super().__init__(book_provider=None, kbar_db="x", range_db="y",
                         symbol="BTCUSDT")

    def context(self) -> Any:
        return P.PlanContext(bars15=[], book=None, bars_1h=[], bars_5m=[],
                             windows=[])


def test_S1_STOP族摘出启用集合并写明原因():
    assert set(P.ENABLED_KINDS) == {P.KIND_WICKS}, (
        "S1 之后生产启用集合只剩三引线（LIMIT 反转族）")
    assert P.KIND_WICKS in P.ENABLED_KINDS
    assert set(P.RETIRED_KINDS) == {P.KIND_INVERSE_V, P.KIND_EMA_REJECT}
    for k in P.RETIRED_KINDS:
        assert k not in P.ENABLED_KINDS, "同一形态不许既启用又下线"
        why = P.RETIRED_REASON.get(k, "")
        assert "S1" in why and "2026-12-17" in why, (k, why)


def test_下线不等于删除_探测器与形态表都还在():
    for k in P.RETIRED_KINDS:
        assert k in P.DETECTORS, "%s 的探测器被删了（下线 ≠ 删除）" % k
        assert k in P.PATTERN_SPEC, "%s 的基准方向/订单类型丢了" % k
    assert P.PATTERN_SPEC[P.KIND_INVERSE_V]["order_type"] == "STOP"
    assert P.PATTERN_SPEC[P.KIND_EMA_REJECT]["order_type"] == "STOP"


def test_plan_source_plans_给下线形态补已下线统计():
    _plans, stats = _FakeSrc().plans(None)
    for k in P.RETIRED_KINDS:
        assert stats.get("%s:已下线" % k) == 1, (
            "%s 下线后既不出计划又无统计 → 界面上和「空转」同形" % k)
    # 统计里不许再出现两条下线形态的「扫描总数/候选」（它们不该被探测）
    for k in P.RETIRED_KINDS:
        assert not any(str(sk).startswith(k + ":扫描总数") for sk in stats), stats


def test_反包延续OFFLINE是总闸(tmp_path, monkeypatch):
    assert F.OFFLINE is True, "2026-12-17 S1 之后 OFFLINE 默认必须是 True"
    assert "S1" in F.OFFLINE_REASON and "2026-12-17" in F.OFFLINE_REASON
    monkeypatch.setattr(F, "ENABLED", True)
    monkeypatch.setenv("AI_FBK_CONTINUE", "1")
    assert F.is_enabled() is False, "ENABLED/env 都不许绕过下线总闸"
    assert F.enabled_from({"AI_FBK_CONTINUE": "1"}) is False
    src = F.FbkSource(kbar_db=str(tmp_path / "none_k.db"),
                      range_db=str(tmp_path / "none_r.db"), symbol="BTCUSDT")
    plans, stats = src.plans(cur15=1796068800000 + 3600000)
    assert plans == []
    assert stats.get("反包tag:已下线") == 1, (
        "下线时 plans 必须留「已下线」统计（与「未启用」分开）")


def test_main日志与统计写明已下线():
    path = os.path.join(ROOT, "ai_trader", "main.py")
    with open(path, encoding="utf-8") as f:
        src = f.read()
    assert "_FBK.OFFLINE" in src
    assert "区间反包延续**已下线**" in src
    assert 'stats["反包tag:已下线"]' in src


def test_账户流场五格退休_其余通道不误伤():
    path = os.path.join(ROOT, "ai_trader", "web", "static", "account_flow.js")
    with open(path, encoding="utf-8") as f:
        src = f.read()
    head = src[src.index("var CHANNELS"):src.index("];", src.index("var CHANNELS"))]
    items = re.findall(r'key:\s*"([^"]+)"', head)
    retired = re.findall(
        r'key:\s*"([^"]+)"[^}]*?retired:\s*true', head, re.S)
    assert set(retired) == {"v_dn", "v_up", "ema_dn", "ema_up", "fbk"}, (
        "S1 退休格应正好是 倒V×2 / EMA×2 / 区间反包延续；实际 %r" % sorted(retired))
    for k in ("tri_dn", "tri_up", "engulf", "bs_dn", "bs_up", "mpin",
              "chan_pb", "bear_1h_short"):
        assert k in items and k not in retired, (k, k in items, k in retired)
