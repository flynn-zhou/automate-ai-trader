# -*- coding: utf-8 -*-
"""出场归因审计的判定口径。

这里钉的不是「审计工具能跑」，而是**它不会把 bug 判成没问题**。
第一版就是错的：跨越成交时刻的 5m 根被当成了证据，
于是生产 id=92 那笔被判成 CONFIRMED（实际是 CONTRADICTED）。
"""
from __future__ import annotations

import pytest

from tools.diag_exit_attribution import (
    CONFIRMED, CONTRADICTED, NO_ANCHOR, NO_BARS,
    audit, label_gap_u, label_of, summarize, touched,
)

M5 = 300000
M1 = 60000


def _bar(open_time, high, low, iv=M1):
    return (open_time, 0.0, high, low, 0.0, iv)


def _trade(**kw):
    base = {"id": 1, "side": "short", "qty": 0.021,
            "entry_ts": 1000_000, "exit_ts": 1000_000 + 174_000,
            "entry_price": 44622.88, "exit_price": 44800.0,
            "target_price": 44109.46, "stop_price": 45288.0,
            "close_reason": "挂单策略出场（target）", "pnl_net": -4.38}
    base.update(kw)
    return base


def test_bar_straddling_the_fill_is_not_evidence():
    """跨越成交时刻的 K 线**不能**当证据 —— 这是本工具的命门。

    生产 id=92 的真实形状：成交在 02:12:12，而 02:10~02:15 那根 5m 的
    low=43788.8 已经低于目标价 44109.46。若把这根算进去，就会得出
    「目标价到过」—— 但那个低点在成交之前，这笔仓从没经历过。
    """
    entry_ts = 1000_000
    bars = [
        _bar(entry_ts - 120_000, 44400.0, 43788.8),   # 成交前开始，跨过成交时刻
    ]
    hit, n = touched(bars, entry_ts, entry_ts + 174_000, 44109.46,
                     "short", "target")
    assert n == 0, "跨越成交时刻的 K 被当成了证据"
    assert hit is False


def test_confirmed_when_a_post_fill_bar_reaches_the_target():
    """成交**之后**才有 K 线摸到目标价 -> 标签成立。"""
    entry_ts = 1000_000
    bars = [
        _bar(entry_ts - 60_000, 44400.0, 43788.8),    # 跨越根，不算
        _bar(entry_ts + 60_000, 44500.0, 44100.0),    # 成交后，low<=target
    ]
    hit, n = touched(bars, entry_ts, entry_ts + 174_000, 44109.46,
                     "short", "target")
    assert n == 1
    assert hit is True


def test_contradicted_when_the_position_never_saw_the_target():
    """持仓期间的 1m 最低价一直在目标价上方 -> 标签与路径矛盾。"""
    entry_ts = 1_796_436_732_336
    exit_ts = 1_796_436_906_571
    bars = [
        _bar(entry_ts + 60_000, 44892.8, 44496.3),
        _bar(entry_ts + 120_000, 44829.9, 44544.6),
        _bar(entry_ts + 180_000, 44800.7, 44631.6),
    ]
    rows = audit([_trade(entry_ts=entry_ts, exit_ts=exit_ts)], bars)
    assert rows[0]["verdict"] == CONTRADICTED
    # 第三根 (entry+180s) 起点 >= exit_ts，不属于持仓期间 —— 只算 2 根
    assert rows[0]["n_bars"] == 2
    assert rows[0]["gap_u"] == pytest.approx((44800.0 - 44109.46) * 0.021)


def test_long_side_mirror_uses_high():
    """多头看 high >= target；空头看 low <= target。方向反了会整批误判。"""
    entry_ts = 1000_000
    bars = [_bar(entry_ts + 60_000, 100.0, 99.0)]
    hit, _n = touched(bars, entry_ts, entry_ts + 120_000, 100.5, "long", "target")
    assert hit is False
    hit, _n = touched(bars, entry_ts, entry_ts + 120_000, 99.5, "long", "target")
    assert hit is True


def test_stop_label_is_the_mirror_image():
    """止损：空头要求持仓期间 high >= stop。"""
    entry_ts = 1000_000
    bars = [_bar(entry_ts + 60_000, 45300.0, 44500.0)]
    hit, n = touched(bars, entry_ts, entry_ts + 120_000, 45288.0, "short", "stop")
    assert n == 1 and hit is True
    bars = [_bar(entry_ts + 60_000, 45000.0, 44500.0)]
    hit, n = touched(bars, entry_ts, entry_ts + 120_000, 45288.0, "short", "stop")
    assert hit is False


def test_missing_bars_is_not_a_pass():
    """没有 K 线 = 判不了，**不许**当成「没问题」。

    把量不了伪装成一个结论，是这个项目反复出事的形状
    （T150 里 features() 静默取 0 就是这么把时间切分退化的）。
    """
    rows = audit([_trade()], [])
    assert rows[0]["verdict"] == NO_BARS


def test_reconciled_trades_have_no_anchor_and_are_skipped():
    """对账接管/补记的仓没有锚价 -> NO_ANCHOR，不参与判定也不许静默算通过。"""
    for reason in ("实盘对账：交易所已无此仓（交易所成交流水 1 笔）",
                   "实盘补记：账本漏记，按交易所成交流水补"):
        rows = audit([_trade(close_reason=reason, target_price=0.0)], [])
        assert rows[0]["verdict"] == NO_ANCHOR
        assert rows[0]["label"] is None


def test_label_parser_only_knows_the_two_anchored_rules():
    assert label_of("挂单策略出场（target）") == ("target", "target")
    assert label_of("挂单策略出场（stop）") == ("stop", "stop")
    assert label_of("挂单策略出场（closed_below_entry）") == (None, None)
    assert label_of("") == (None, None)


def test_label_gap_sign_points_the_right_way():
    """差额为正 = 标签比现实乐观。符号写反会让审计结论整个反过来。"""
    short = _trade(side="short", exit_price=44800.0, qty=0.021)
    assert label_gap_u(short, 44109.46) == pytest.approx(14.50, abs=0.01)
    good = _trade(side="short", exit_price=44000.0, qty=1.0)
    assert label_gap_u(good, 44109.46) == pytest.approx(-109.46)
    long_t = _trade(side="long", exit_price=100.0, qty=2.0)
    assert label_gap_u(long_t, 110.0) == pytest.approx(20.0)


def test_summary_separates_contradictions_from_confirmations():
    rows = [
        {"label": "target", "verdict": CONFIRMED, "gap_u": 0.0, "pnl_net": 10.0},
        {"label": "target", "verdict": CONTRADICTED, "gap_u": 14.5, "pnl_net": -4.38},
        {"label": None, "verdict": NO_ANCHOR, "gap_u": 0.0, "pnl_net": 3.0},
    ]
    agg = summarize(rows)
    assert agg["target"]["total"] == 2
    assert agg["target"][CONTRADICTED] == 1
    assert agg["target"]["gap_u"] == pytest.approx(14.5)
    assert agg["other"]["total"] == 1
