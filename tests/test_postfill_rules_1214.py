# -*- coding: utf-8 -*-
"""平仓后两条通用规则：收盘越界即市价平（§5-5）、成交后时间止损（§5-6）。

★★ 2026-12-14 用户要求，把 MPIN v2 的两条出场做成**与形态无关**的能力：
  参数由计划透传，没传（=0）就完全不参与判定 —— 其它形态行为逐位不变。

  守的重点不是「能不能触发」，而是三件更容易坏的事：
    ① 只让**该触发**的那一边触发（做多/做空不许写反）；
    ② 未启用时**一根都不许平**（否则所有老形态的出场都会被动改）；
    ③ 参数必须能落库并重建（不落库 = 重启后退回 0 = 规则静默消失）。
"""
import types

import pytest

from ai_trader.trading import thesis as T


def _bar(o, h, l, c):
    return types.SimpleNamespace(o=o, h=h, l=l, c=c)


def _thesis(direction=T.UP, **kw):
    base = dict(thesis_id="t1", kind="多针吞没通道回踩限价单", direction=direction,
                order_price=100.0,
                stop_price=95.0 if direction == T.UP else 105.0,
                target_price=0.0,
                order_type=T.ORDER_LIMIT)
    base.update(kw)
    th = T.Thesis(**base)
    th.validate()
    return th


def _run(th, bar, ts, fill_bar_ts=0, bar_ms=900000):
    """直接调 _close_position，收集 emit 出来的动作。"""
    got = []

    def emit(state, verdict, why, ev, ts_, action=None):
        got.append({"state": state, "why": why, "ev": ev, "action": action})

    closed = T._close_position(th, bar, T.PENDING, {}, 0, emit, ts,
                               entry_ref=None, kbar=None, ratchet_stop=None,
                               best_favorable_px=None, book=None,
                               close_ms=ts + bar_ms, bars5=None,
                               fill_bar_ts=fill_bar_ts, bar_ms=bar_ms)
    return closed, got


def test_void_close_long_fires_when_close_breaks_line():
    th = _thesis(T.UP, invalid_close_price=99.0)
    closed, got = _run(th, _bar(100, 101, 98.5, 98.0), 1_700_000_000_000)
    assert closed is True
    reasons = [g["action"].reason for g in got if g["action"] is not None]
    assert T.VOID_CLOSE_REASON in reasons, reasons
    # 判定价必须是**收盘价**（不许用低点回推更优成交）
    act = [g["action"] for g in got if g["action"] is not None][0]
    assert act.price == pytest.approx(98.0)


def test_void_close_long_silent_when_close_stays_inside():
    th = _thesis(T.UP, invalid_close_price=99.0)
    closed, got = _run(th, _bar(100, 101, 98.5, 99.5), 1_700_000_000_000)
    reasons = [g["action"].reason for g in got if g["action"] is not None]
    assert T.VOID_CLOSE_REASON not in reasons


def test_void_close_short_is_mirror():
    th = _thesis(T.DOWN, invalid_close_price=101.0)
    closed, got = _run(th, _bar(100, 101.5, 99, 102.0), 1_700_000_000_000)
    reasons = [g["action"].reason for g in got if g["action"] is not None]
    assert T.VOID_CLOSE_REASON in reasons, "做空必须「收盘越到线上方」才平"


def test_rules_are_off_by_default():
    """两个参数都是 0 = 不参与判定。这是「不许影响其它形态」的硬约束。"""
    th = _thesis(T.UP)
    assert th.invalid_close_price == 0.0 and th.postfill_stall_bars == 0
    closed, got = _run(th, _bar(100, 101, 90.0, 50.0), 1_700_000_000_000)
    reasons = [g["action"].reason for g in got if g["action"] is not None]
    assert T.VOID_CLOSE_REASON not in reasons
    assert T.STALL_REASON not in reasons


def test_time_stall_counts_from_fill_bar_timestamp():
    bar_ms = 900000
    fill_ts = 1_700_000_000_000
    th = _thesis(T.UP, postfill_stall_bars=12)
    # 第 11 根：还不到
    closed, got = _run(th, _bar(100, 100.5, 99.5, 100.0),
                       fill_ts + 11 * bar_ms, fill_bar_ts=fill_ts)
    assert T.STALL_REASON not in [g["action"].reason for g in got
                                  if g["action"] is not None]
    # 第 12 根：到点
    closed, got = _run(th, _bar(100, 100.5, 99.5, 100.0),
                       fill_ts + 12 * bar_ms, fill_bar_ts=fill_ts)
    assert T.STALL_REASON in [g["action"].reason for g in got
                              if g["action"] is not None]


def test_stall_uses_timestamps_not_loop_count():
    """同一根 ts 无论前面漏了多少根 K，年龄判定必须一致 —— 这就是反推的意义。"""
    bar_ms = 900000
    fill_ts = 1_700_000_000_000
    th = _thesis(T.UP, postfill_stall_bars=12)
    far = fill_ts + 40 * bar_ms          # 中间丢了 28 根也照样到点
    _, got = _run(th, _bar(100, 100.5, 99.5, 100.0), far, fill_bar_ts=fill_ts)
    assert T.STALL_REASON in [g["action"].reason for g in got
                              if g["action"] is not None]


def test_target_zero_means_no_fixed_tp():
    """MPIN 没有固定止盈：target=0 必须合法，且永远不判「打到止盈」。"""
    th = _thesis(T.UP)
    assert th.target_price == 0.0
    assert T._target_hit(_bar(100, 200, 99, 150), th) is False


def test_new_fields_are_persisted():
    """两个参数必须能落库并重建 —— 否则重启后规则静默消失。"""
    store = pytest.importorskip("ai_trader.trading.pending_thesis_store")
    for name in ("invalid_close_price", "postfill_stall_bars"):
        assert name in store.FIELDS, "字段 %s 没进 FIELDS（不会落库）" % name
    row = {"thesis_id": "t1", "kind": T.KIND_MPIN if hasattr(T, "KIND_MPIN")
           else "多针吞没通道回踩限价单",
           "direction": T.UP, "order_price": 100.0, "stop_price": 99.0,
           "target_price": 0.0, "order_type": T.ORDER_LIMIT,
           "horizon_bars": 0, "stale_distance": 0.0, "family": "trend",
           "invalid_close_price": 98.5, "postfill_stall_bars": 12}
    th = store.thesis_of(row)
    assert th.invalid_close_price == pytest.approx(98.5)
    assert th.postfill_stall_bars == 12
