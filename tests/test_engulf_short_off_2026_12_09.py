# -*- coding: utf-8 -*-
"""反包K 做空关闭（2026-12-09 用户裁定「都要做」里的第 3 项）。

钉住的是**行为**而不是那个布尔值本身：开关为 False 时，计划源给
`engulf.detect` 传的 direction 必须是 "UP"（只做多），不能是 None。
只断言布尔的话，将来有人改回 True、或把 plan_source 里那行改了，
两边各自都对、合起来就错 —— 这个仓库栽过这种「一个事实两个来源」。
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import pending_plan as P      # noqa: E402
from ai_trader.trading import plan_source as PS     # noqa: E402
from ai_trader.trading import engulf as E           # noqa: E402


def test_反包做空开关已关闭():
    assert P.ENGULF_SHORT_ENABLED is False, (
        "用户 2026-12-09 裁定关闭反包做空（只做空 n=111 均R-0.165、"
        "训练/留出两段同为负）。要打开请先重跑 tools/bt_engulf_ab.py 与"
        " tools/bt_engulf_bodyratio.py，别凭记忆改。")


def _make_ctx():
    book = P.T.LineBook()
    return P.PlanContext(bars15=[], book=book, bars_1h=[],
                         bars_5m=[], windows=[])


def test_开关为False时计划源只传UP(monkeypatch, tmp_path):
    seen = {}

    def fake_detect(ctx, params=None, direction=None, **kw):
        seen["direction"] = direction
        return [], {}

    monkeypatch.setattr(E, "detect", fake_detect)
    d = str(tmp_path)
    src = PS.PlanSource(kbar_db=os.path.join(d, "k.db"),
                        range_db=os.path.join(d, "r.db"),
                        shadow_db="")
    src.plans(params=P.PendingParams(), ctx=_make_ctx())
    assert seen.get("direction") == "UP", (
        "开关关掉后计划源仍传了 %r —— 做空还在跑" % (seen.get("direction"),))


def test_开关若打开则两向都跑(monkeypatch, tmp_path):
    """反证：把开关翻回 True，同一路径必须传 None（双向）。
    没有这条，上面那条在"计划源根本没调 detect"时也会假通过。"""
    seen = {}

    def fake_detect(ctx, params=None, direction=None, **kw):
        seen["direction"] = direction
        return [], {}

    monkeypatch.setattr(E, "detect", fake_detect)
    monkeypatch.setattr(P, "ENGULF_SHORT_ENABLED", True)
    d = str(tmp_path)
    src = PS.PlanSource(kbar_db=os.path.join(d, "k.db"),
                        range_db=os.path.join(d, "r.db"),
                        shadow_db="")
    src.plans(params=P.PendingParams(), ctx=_make_ctx())
    assert seen.get("direction") is None, (
        "开关打开时应传 None（双向），实际 %r" % (seen.get("direction"),))