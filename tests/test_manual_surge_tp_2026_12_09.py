# -*- coding: utf-8 -*-
"""人工仓（接管仓）的 5m 单根振幅止盈门槛独立为 900 点（2026-12-09 用户裁决）。

用户原话：「人工单的止盈有一个是5m涨幅超过500还是600立即止盈，我想改一下，
如果是人工单，这个值改成900立即止盈！系统单的值不变！」

要钉住的就两件事：
  1. 人工仓 900，系统仓仍是 600；
  2. 700 点这个区间：**系统仓必须平、人工仓必须不平** —— 这是这条需求
     唯一有区分度的地方，测 950 点两边都平是测不出东西的。
"""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import policy as P
from ai_trader.trading.position_guard import surge_tp


class Bar:
    def __init__(self, o, h, l):
        self.open, self.high, self.low = o, h, l


class Agg:
    def __init__(self, bar):
        self.bar = bar

    def current(self, ms):
        return self.bar


class Feed:
    def __init__(self, bar):
        self.agg = Agg(bar)


def _feed(move):
    """做空：开盘 48000，最低 48000-move（顺向 = 下跌）。"""
    return Feed(Bar(48000.0, 48010.0, 48000.0 - move))


def test_默认常量_系统600_人工900():
    assert P.SURGE_AMPLITUDE_PTS == 600.0
    assert P.SURGE_AMPLITUDE_PTS_MANUAL == 1100.0
    assert P.surge_amplitude_pts() == 600.0
    assert P.surge_amplitude_pts_manual() == 1100.0


def test_人工仓七百点不平_系统仓七百点平():
    f = _feed(700.0)
    sys_hit = surge_tp(f, "short", 48000.0, None, manual=False)
    man_hit = surge_tp(f, "short", 48000.0, None, manual=True)
    assert sys_hit == pytest.approx(700.0), "系统仓 700 点必须止盈"
    assert man_hit is None, "人工仓 700 点不该止盈（门槛 1100）—— 顺手改了系统单？"


def test_人工仓一千一百点要平():
    assert surge_tp(_feed(1100.0), "short", 48000.0, None, manual=True) == pytest.approx(1100.0)


def test_漏传manual时按系统仓600_不许悄悄放宽():
    # 默认 False = 系统仓口径。宁可按严的来，也不要漏一个参数就放宽到 900。
    assert surge_tp(_feed(650.0), "short", 48000.0, None) == pytest.approx(650.0)


def test_配置可覆盖人工仓门槛():
    cfg = types.SimpleNamespace(surge_amplitude_pts_manual=1400.0)
    assert P.surge_amplitude_pts_manual(cfg) == 1400.0
    assert surge_tp(_feed(1200.0), "short", 48000.0, cfg, manual=True) is None
    assert surge_tp(_feed(1450.0), "short", 48000.0, cfg, manual=True) == pytest.approx(1450.0)


def test_人工仓门槛不接受零值_否则等于永不触发():
    cfg = types.SimpleNamespace(surge_amplitude_pts_manual=0.0)
    assert P.surge_amplitude_pts_manual(cfg) == 1100.0
    bad = types.SimpleNamespace(surge_amplitude_pts_manual="x")
    assert P.surge_amplitude_pts_manual(bad) == 1100.0


def test_两把尺子互不影响():
    cfg = types.SimpleNamespace(surge_amplitude_pts=500.0,
                                surge_amplitude_pts_manual=1100.0)
    assert P.surge_amplitude_pts(cfg) == 500.0
    assert P.surge_amplitude_pts_manual(cfg) == 1100.0