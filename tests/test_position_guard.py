# -*- coding: utf-8 -*-
"""守卫状态机（《下单与守卫_运行规则.md》§7 / §8 / §10）。"""
from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

from ai_trader.trading.position_guard import (
    ADD, EXIT_STOP, EXIT_STRUCTURE, HOLD, MOVE_STOP, PARTIAL_TP, REDUCE,
    ST_CLOSING, ST_FLAT, TRAIL_ACTIVATE_PCT, TRAIL_GIVEBACK,
    GuardConfig, GuardPosition, apply_decision, check_invariants, decide,
    SURGE_AMPLITUDE_PTS, amplitude_tp, should_skip_reduce, surge_tp,
    trail_tp,
)

CFG = GuardConfig()          # R=5U, max_adds=1, safety=2.5, target_1_R=2


class FakeKline:
    """KlineRead 的最小替身：守卫只用这几个字段。"""

    def __init__(self, intent="none", panic_flush=False, volume_regime="常态",
                 low=None, atr=0.0, evidence=()):
        self.intent = intent
        self.panic_flush = panic_flush
        self.volume_regime = volume_regime
        self.low = low
        self.atr = atr
        self.evidence = tuple(evidence)


def long_pos(stop=98.8, liq=95.955, avg=100.0, qty=None):
    """做多基准仓：止损 1.2%，爆仓 4.045%，风险恰好 5U。"""
    qty = qty if qty is not None else 5.0 / abs(avg - stop)
    return GuardPosition(symbol="BTCUSDT", direction="long", avg_entry=avg,
                         qty=qty, stop_price=stop, liq_price=liq,
                         initial_risk=5.0)


# ------------------------------------------------------------ 基础几何
def test_structural_buffer_matches_document():
    p = long_pos()
    assert abs(p.structural_buffer() - 3.3708) < 1e-3
    assert abs(p.liq_buffer(100.0) - 3.3708) < 1e-3
    assert abs(p.risk_at_stop() - 5.0) < 1e-9


def test_liq_buffer_degrades_as_price_approaches_stop():
    """口径自证：价越靠近爆仓，缓冲必须**单调变小**（旧口径会虚高）。"""
    p = long_pos()
    vals = [p.liq_buffer(px) for px in (100.0, 99.5, 99.0, 98.8, 97.0)]
    assert all(vals[i] > vals[i + 1] for i in range(len(vals) - 1)), vals


def test_profit_R_is_in_units_of_trade_risk():
    p = long_pos()
    # 涨 1.2 元 = 1R（因为止损距离就是 1.2）
    assert abs(p.profit_R(101.2) - 1.0) < 1e-9
    assert abs(p.profit_R(102.4) - 2.0) < 1e-9


# ------------------------------------------------------------ P0 保命
def test_p0_reduces_when_structural_buffer_squeezed():
    """止损 1.2% 但爆仓只有 2.0% -> 结构性缓冲 1.67 倍 < 2.5，必须减仓 33.3%。"""
    p = long_pos(stop=98.8, liq=98.0)
    d = decide(p, 100.0, CFG)
    assert d.action == REDUCE, d
    assert abs(d.close_qty / p.qty - 0.3333) < 1e-3


def test_p0_reduce_actually_restores_buffer():
    p = long_pos(stop=98.8, liq=98.0)
    d = decide(p, 100.0, CFG)
    after = apply_decision(p, d)
    assert after.structural_buffer() >= 2.5 - 1e-9
    assert after.qty < p.qty


def test_p0_emergency_exit_when_liquidation_is_imminent():
    """距爆仓不到半个止损宽度 -> 减仓也来不及，直接离场。"""
    p = long_pos()
    d = decide(p, 96.0, CFG)      # (96-95.955)/1.2 = 0.04 个止损宽度
    assert d.action == EXIT_STOP
    assert "P0 紧急" in d.reason


def test_p0_cannot_be_vetoed_by_kline():
    """恐慌插针只对 P1 生效；P0 面前 K 线没有发言权。"""
    p = long_pos(stop=98.8, liq=98.0)
    k = FakeKline(panic_flush=True, low=97.0, atr=1.0)
    d = decide(p, 100.0, CFG, kline=k)
    assert d.action == REDUCE


# ------------------------------------------------------------ P1 止损
def test_p1_exits_when_price_crosses_stop():
    p = long_pos()
    d = decide(p, 98.5, CFG)
    assert d.action == EXIT_STOP
    assert "越过止损" in d.reason
    # 价格已滑过止损 0.3，审计必须写实际亏损 -1.25R 而不是计划 -1R
    assert "实际实现 -1.25R" in d.reason


def test_p1_reason_reports_actual_not_planned_loss():
    """恰好在止损处 -> 实际亏损就是 -1R。"""
    p = long_pos()
    d = decide(p, 98.8, CFG)
    assert d.action == EXIT_STOP
    assert "实际实现 -1.00R" in d.reason


def test_p1_delays_once_on_panic_flush():
    """长下影+带量+收回上半部，且距爆仓够远 -> 允许放宽止损一次。"""
    p = long_pos(stop=99.0, liq=95.955, qty=5.0)   # d_stop=1.0
    k = FakeKline(panic_flush=True, low=98.5, atr=1.0,
                  evidence=("lower_wick_ratio=0.62", "vol_z=2.1"))
    d = decide(p, 98.99, CFG, kline=k)
    assert d.action == MOVE_STOP
    assert "恐慌插针" in d.reason
    # K 线低点给的是 98.3，但会被不变量钳制到 100 - 4.045/2.5 = 98.382
    assert abs(d.new_stop - 98.382) < 1e-6
    assert d.new_stop < p.stop_price          # 确实放宽了（对做多=更低）
    assert d.evidence == ("lower_wick_ratio=0.62", "vol_z=2.1")
    # 放宽后结构性缓冲不得跌破 2.5 倍——这是它不被下一轮 P0 反咬的原因
    assert replace(p, stop_price=d.new_stop).structural_buffer() >= 2.5 - 1e-9


def test_p1_delay_only_once_in_its_lifetime():
    p = long_pos(stop=99.0, liq=95.955, qty=5.0)
    k = FakeKline(panic_flush=True, low=98.5, atr=1.0)
    d1 = decide(p, 98.99, CFG, kline=k)
    assert d1.action == MOVE_STOP
    p2 = apply_decision(p, d1)
    assert p2.stop_delay_used is True
    # 放宽后止损被钳到 98.382，价格 98.99 仍在止损之上 -> 仓位依然有效
    assert decide(p2, 98.99, CFG, kline=k).action == HOLD
    # 价格继续跌破新止损 -> 必须离场，且不得再修正
    d2 = decide(p2, 98.3, CFG, kline=k)
    assert d2.action == EXIT_STOP, "第二次触发止损不得再修正"


def test_p1_no_delay_when_liquidation_too_close():
    """恐慌插针也不行：距爆仓不足 3 个止损宽度时必须老老实实止损。"""
    p = long_pos(stop=99.0, liq=95.955, qty=5.0)
    k = FakeKline(panic_flush=True, low=98.5, atr=1.0)
    d = decide(p, 98.5, CFG, kline=k)      # buffer = 2.545 < 3
    assert d.action == EXIT_STOP


def test_p1_no_delay_without_panic_flush():
    p = long_pos(stop=99.0, liq=95.955, qty=5.0)
    k = FakeKline(panic_flush=False, low=98.5, atr=1.0)
    assert decide(p, 98.99, CFG, kline=k).action == EXIT_STOP


# ------------------------------------------------------------ P2 结构离场
def test_p2_exhaustion_exits_immediately():
    p = long_pos()
    k = FakeKline(intent="exhaustion")
    d = decide(p, 100.5, CFG, kline=k)
    assert d.action == EXIT_STRUCTURE


def test_p2_breakout_holds_instead_of_taking_target():
    """带量突破时不因到目标而平仓——这是「别死盯 R」的落点。"""
    p = long_pos()
    k = FakeKline(intent="breakout", volume_regime="放量")
    d = decide(p, 101.5, CFG, kline=k)     # 浮盈 1.25R
    assert d.action == HOLD
    assert "突破" in d.reason


def test_p2_distribution_takes_half_at_1R():
    p = long_pos()
    k = FakeKline(intent="distribution")
    d = decide(p, 101.5, CFG, kline=k)
    assert d.action == PARTIAL_TP
    assert abs(d.close_qty - p.qty / 2) < 1e-9
    assert abs(d.new_stop - 100.05) < 1e-6      # 抬到成本+手续费


# ------------------------------------------------------------ P3 分批止盈
def test_p3_partial_tp_at_target_1():
    p = long_pos()
    d = decide(p, 102.4, CFG)                  # 恰好 2R
    assert d.action == PARTIAL_TP
    assert abs(d.close_qty - p.qty / 2) < 1e-9
    # 减半后 qty=2.0833，+1R 的价格距离 = 5/2.0833 = 2.4（不是 1.2）
    assert abs(d.new_stop - 102.4) < 1e-6
    assert abs(d.new_target - 107.2) < 1e-6


def test_p3_levels_actually_carry_the_labelled_R():
    """缺陷 A 的回归测试：标注几 R，该价位就必须真值几 R。"""
    p = long_pos()
    d = decide(p, 102.4, CFG)
    after = apply_decision(p, d)
    assert abs(after.profit_R(d.new_stop) - 1.0) < 1e-9, "止损位应为 +1R"
    assert abs(after.profit_R(d.new_target) - 3.0) < 1e-9, "目标位应为 +3R"
    # 反面对照：旧的错误算法给出 0.5R / 1.5R
    assert abs(after.profit_R(101.2) - 0.5) < 1e-9


def test_partial_tp_records_realized_pnl_at_real_price():
    """缺陷 B 的回归测试：已实现盈亏必须用真实成交价，且只算平掉的那部分。"""
    p = long_pos()
    d = decide(p, 102.4, CFG)
    after = apply_decision(p, d)
    expected = (102.4 - 100.0) * (p.qty / 2)
    assert abs(after.realized_pnl - expected) < 1e-9
    assert after.realized_pnl > 0, "分批止盈的盈利不得为 0"


def test_partial_tp_scales_liquidation_price_with_remaining_qty():
    """缺陷 C 的回归测试：减半后爆仓价应按 1/qty 外移。"""
    p = long_pos()
    d = decide(p, 102.4, CFG)
    after = apply_decision(p, d)
    assert after.liq_price < p.liq_price          # 做多：爆仓价更远（更低）
    assert abs(after.d_liq() - p.d_liq() * 2.0) < 1e-6
    # 止损已抬到盈利侧，亏损风险归零 -> 结构性缓冲为 inf（协议约定的"无穷"）
    assert after.structural_buffer() == float("inf")


def test_profit_locked_position_is_not_flagged_as_invalid():
    """缺陷 D 的回归测试：止损抬到盈利侧是正常锁仓，不能被判成"错误一侧"。"""
    p = long_pos()
    after = apply_decision(p, decide(p, 102.4, CFG))
    assert after.stop_price > after.avg_entry      # 做多止损在成本之上
    assert check_invariants(after, CFG) == []


def test_p3_respects_max_partials():
    """分批次数受 max_partials 约束，不得对同一仓位连续密集切半。"""
    p = replace(long_pos(), partials_done=CFG.max_partials)
    d = decide(p, 102.4, CFG)
    assert d.action != PARTIAL_TP


def test_p2_distribution_respects_max_partials():
    p = replace(long_pos(), partials_done=CFG.max_partials)
    k = FakeKline(intent="distribution")
    assert decide(p, 101.5, CFG, kline=k).action != PARTIAL_TP


def test_repeated_partials_are_capped_by_config():
    """连跑多轮：模拟价格一路上涨，分批次数不得超过上限。"""
    p = long_pos()
    p = replace(p, target_price=None)
    for _ in range(6):
        d = decide(p, 120.0, CFG)
        if d.action != PARTIAL_TP:
            break
        p = apply_decision(p, d)
        p = replace(p, target_price=None)      # 强制每轮都看 profit_R
    assert p.partials_done <= CFG.max_partials


def test_p3_does_not_fire_below_target():
    p = long_pos()
    assert decide(p, 101.0, CFG).action != PARTIAL_TP


# ------------------------------------------------------------ 棘轮
def test_ratchet_moves_stop_to_breakeven_at_1R():
    p = long_pos()
    d = decide(p, 101.2, CFG)
    assert d.action == MOVE_STOP
    assert abs(d.new_stop - 100.05) < 1e-6     # 含双边手续费
    assert d.new_stop > p.stop_price


def test_ratchet_never_loosens_stop():
    """止损已在更高位时，棘轮不得把它拉回来。"""
    p = replace(long_pos(), stop_price=101.0)
    d = decide(p, 101.2, CFG)
    if d.action == MOVE_STOP:
        assert d.new_stop >= p.stop_price


# ------------------------------------------------------------ P4 加仓
def test_p4_adds_on_profit_with_volume_continuation():
    p = long_pos()
    k = FakeKline(intent="continuation", volume_regime="放量")
    d = decide(p, 100.7, CFG, kline=k)         # 浮盈 0.583R（低于 1R 棘轮线）
    assert d.action == ADD, d
    assert d.add_qty > 0
    assert d.new_stop > p.stop_price
    # 加仓后总风险必须仍 <= R
    assert check_invariants(p, CFG, decision=d, price=100.7) == []


def test_p4_blocked_when_max_adds_is_zero():
    cfg = replace(CFG, max_adds=0)
    k = FakeKline(intent="continuation", volume_regime="放量")
    assert decide(long_pos(), 100.7, cfg, kline=k).action == HOLD


def test_p4_blocked_on_low_volume():
    k = FakeKline(intent="continuation", volume_regime="缩量")
    assert decide(long_pos(), 100.7, CFG, kline=k).action == HOLD


def test_p4_blocked_when_adds_exhausted():
    p = replace(long_pos(), adds_done=1)
    k = FakeKline(intent="continuation", volume_regime="放量")
    assert decide(p, 100.7, CFG, kline=k).action == HOLD


def test_p4_blocked_outside_trade_window():
    cfg = replace(CFG, allow_new_risk=False)
    k = FakeKline(intent="continuation", volume_regime="放量")
    assert decide(long_pos(), 100.7, cfg, kline=k).action == HOLD


def test_p4_never_adds_to_losing_position():
    """已被套（浮亏）时绝不能加仓——这是与用户对齐的核心红线。"""
    k = FakeKline(intent="continuation", volume_regime="放量")
    for px in (99.9, 99.5, 99.0):
        assert decide(long_pos(), px, CFG, kline=k).action != ADD


# ------------------------------------------------------------ 做空镜像
def test_short_mirrors_long():
    p = GuardPosition(symbol="BTCUSDT", direction="short", avg_entry=100.0,
                      qty=5.0 / 1.2, stop_price=101.2, liq_price=104.045,
                      initial_risk=5.0)
    assert abs(p.structural_buffer() - 3.3708) < 1e-3
    assert abs(p.profit_R(98.8) - 1.0) < 1e-9
    # 止损在 101.2 之上，涨破即离场
    assert decide(p, 101.3, CFG).action == EXIT_STOP
    # 1R 棘轮把止损压到成本下方
    d = decide(p, 98.8, CFG)
    assert d.action == MOVE_STOP
    assert d.new_stop < 100.0


# ------------------------------------------------------------ 状态与不变量
def test_exit_zeroes_position_so_pnl_is_not_double_counted():
    """缺陷 E 的回归测试：离场后 qty 必须归零，否则已实现与浮动会被重复汇总。"""
    p = long_pos()
    d = decide(p, 102.0, CFG)                  # 2R 不到 -> 走棘轮
    assert d.action == MOVE_STOP
    p2 = apply_decision(p, d)
    d2 = decide(p2, 97.0, CFG)                 # 跌破止损（止损已被抬高）
    assert d2.action == EXIT_STOP
    p3 = apply_decision(p2, d2)
    assert p3.qty == 0.0, "离场后持仓必须归零"
    assert p3.state == ST_CLOSING
    # 归零后浮动盈亏为 0，总盈亏 = 已实现，不再重复计算
    assert p3.profit_u(97.0) == 0.0
    assert p3.realized_pnl + p3.profit_u(97.0) == p3.realized_pnl


def test_flat_and_closing_states_are_inert():
    for st in (ST_FLAT, ST_CLOSING):
        p = replace(long_pos(), state=st)
        assert decide(p, 90.0, CFG).action == HOLD


def test_invalid_price_is_ignored():
    assert decide(long_pos(), 0, CFG).action == HOLD


def test_invariants_flag_thin_liquidation_buffer():
    p = long_pos(stop=98.8, liq=98.0)          # 缓冲 1.67 倍 < 2.5
    bad = check_invariants(p, CFG)
    assert any("爆仓距离" in b for b in bad)


def test_invariants_flag_stop_beyond_liquidation():
    """做多止损 95.0 落在爆仓价 95.955 之下 -> 爆仓会比止损先到，必须报错。"""
    p = replace(long_pos(), stop_price=95.0)
    assert any("安全一侧" in b for b in check_invariants(p, CFG))


def test_invariants_accept_stop_above_entry_for_long():
    """做多止损高于入场价 = 已锁定利润，合法，不得报错。"""
    p = replace(long_pos(), stop_price=101.0)
    assert check_invariants(p, CFG) == []


def test_invariants_flag_risk_above_R():
    p = replace(long_pos(), qty=10.0)          # 止损处风险 12U > 5U
    assert any("超过 R" in b for b in check_invariants(p, CFG))


def test_config_validation():
    with pytest.raises(ValueError):
        GuardConfig(risk_per_trade=0)
    with pytest.raises(ValueError):
        GuardConfig(max_adds=-1)
    with pytest.raises(ValueError):
        GuardConfig(target_1_R=0)


# ------------------------------------------------ 接管仓 MFE 回撤止盈（11-30）
def test_回撤止盈未到启用阈值不动作():
    """峰值浮盈没到 activate_pct 时不许动作 —— 入场后的正常抖动不是止盈。"""
    p = long_pos()                                   # 入 100
    hit, why = trail_tp(p, 100.3, 100.35)            # 峰值 +0.35% < 0.4%
    assert hit is False and why == ""


def test_回撤止盈启用门槛改用点数后不再抢跑600点():
    """★ 2026-11-30 用户裁决：轨迹止盈必须与「5m 单根 600 点尖峰」同一把尺子。

    事故形状（实盘 20:53 那笔）：轨迹用固定 0.4%（≈238 点）启用，
    峰值只到 305 点、回吐 34% 就平掉了仓 —— 而用户定的 600 点规则
    需要峰值到 600 点，**根本没机会生效**。用户的口径被一个内部常数覆盖。

    钉住三件事：
      · 峰值 305 点、回吐 40% → **不动作**（以前会平）；
      · 峰值 650 点、回吐 40% → 平（过了门槛就该保护利润）；
      · 峰值 650 点、回吐 10% → 不动作（回吐不够）。
    """
    p = long_pos()                                   # 入场 100
    # 峰值 +305 点（按 100 入场即 +3.05 点 → 这里用点数换算成价格）
    peak = 100.0 + 305.0 / 60000.0 * 100        # 以「点」为 600 的同一标尺
    # 直接用一个贴近实盘的场景：入场 59587、峰值 +305 点、回吐 40%
    q = GuardPosition(symbol="BTCUSDT", direction="long", avg_entry=59587.0,
                      qty=0.001, stop_price=0.0, liq_price=54000.0,
                      initial_risk=1.0)
    hit_low, _ = trail_tp(q, 59587.0 + 305 * 0.6, 59587.0 + 305,
                          activate_pts=600.0)
    assert hit_low is False, (
        "峰值只有 305 点就被轨迹止盈平掉了 —— 抢在了用户定的 600 点前面")
    hit_hi, why = trail_tp(q, 59587.0 + 650 * 0.6, 59587.0 + 650,
                           activate_pts=600.0)
    assert hit_hi is True and "回撤止盈" in why
    hit_hold, _ = trail_tp(q, 59587.0 + 650 * 0.9, 59587.0 + 650,
                           activate_pts=600.0)
    assert hit_hold is False, "回吐只有 10%，不该平"
    # 点口径优先于百分比口径（避免两个口径同时生效导致漂移）
    hit_pct_ignored, _ = trail_tp(q, 59587.0 + 305 * 0.6, 59587.0 + 305,
                                  activate_pct=0.4, activate_pts=600.0)
    assert hit_pct_ignored is False, "传了 activate_pts 就不许再按百分比启用"


def test_回撤止盈回吐够多就平():
    p = long_pos()
    # 峰值 +2%，现价 +1.3% → 回吐 (2−1.3)/2 = 35% ≥ 34%
    hit, why = trail_tp(p, 101.3, 102.0, activate_pct=0.4, giveback=0.34)
    assert hit is True
    assert "回撤止盈" in why


def test_回撤止盈回吐不够不动():
    p = long_pos()
    # 峰值 +2%，现价 +1.8% → 只回吐 10%
    hit, why = trail_tp(p, 101.8, 102.0, activate_pct=0.4, giveback=0.34)
    assert hit is False and why == ""


def test_回撤止盈不接管亏损那一侧():
    """浮盈全部吐光甚至转亏时也只会返回 True，但判据的分母仍是**峰值浮盈**；
    关键是不能因为「亏了」就触发 —— 亏损侧归止损 / P1。"""
    p = long_pos()
    # 峰值 +2% 之后一路跌回入场价以下：回吐比例 >100% → 触发（这是对的，
    # 因为它曾经赚到 2% 却没锁住），但要确认它在「从没赚过」时不触发。
    hit_never, _ = trail_tp(p, 98.0, 99.0)          # 峰值从未浮盈
    assert hit_never is False
    hit_back, _ = trail_tp(p, 98.0, 102.0)
    assert hit_back is True


def test_回撤止盈做空对称():
    short = GuardPosition(symbol="BTCUSDT", direction="short", avg_entry=100.0,
                          qty=5.0, stop_price=101.2, liq_price=104.0,
                          initial_risk=6.0)
    # 做空：峰值是最低价 96（浮盈 4），现价 97.5（浮盈 2.5）→ 回吐 37.5%
    hit, why = trail_tp(short, 97.5, 96.0)
    assert hit is True and "回撤止盈" in why
    # 现价 96.5 → 回吐 12.5%，不动
    hit2, _ = trail_tp(short, 96.5, 96.0)
    assert hit2 is False


def test_回撤止盈参数非法时不许误触发():
    p = long_pos()
    assert trail_tp(p, 101.3, 102.0, giveback=0.0)[0] is False
    assert trail_tp(None, 101.3, 102.0)[0] is False
    assert trail_tp(p, 0.0, 102.0)[0] is False
    assert trail_tp(p, 101.3, 0.0)[0] is False


def test_轨迹止盈当前只有纯函数形态_生产里没有调用点():
    """★ 2026-12-15 用户裁决 C：这条参数**当前没有任何生产消费者**。

    原断言是 `TRAIL_ACTIVATE_PCT == 0.4`（"默认值是策略参数，被悄悄改掉
    等于改了策略"）。问题在于那个前提不成立：

      · `engine.py:7611`：「2026-12-07: trail_tp 的 import 已删 ——
        人工仓不再用 MFE 回撤止盈」；
      · 生产里真正在跑的移动止损是 `tcfg.trail_after_r = 1.5`
        （单位是 **R 倍数**，不是入场价百分比，见 engine.py:16524）。

    所以那个 0.4 / 1.2 之争从来不影响实盘 —— 钉住一个数字，等于让死参数
    继续冒充"策略参数"。改成钉它真正该负责的两件事：

      1) 纯函数契约（研究脚本仍可能用）：门槛为正、回吐比例在合理区间；
      2) `ai_trader/` 生产代码里**没有调用点** —— 一旦有人把它接回生产，
         这条会红，**那时**才需要重新讨论该取 0.4 还是 1.2。
    """
    # 1) 纯函数契约
    assert TRAIL_ACTIVATE_PCT > 0
    assert 0.0 < TRAIL_GIVEBACK < 0.5

    # 2) 生产无调用点。★ 必须走 AST，不能扫文本：policy.py 的模块文档字符串
    #    里就写着 `trail_tp(activate_pts=...)`（讲用法），扫文本会把它当调用点。
    root = Path(__file__).resolve().parents[1] / "ai_trader"
    offenders = []
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
            if name == "trail_tp":
                offenders.append("%s:%d" % (path.relative_to(root), node.lineno))
    assert not offenders, (
        "生产代码里重新出现了 trail_tp 调用点：%s\n"
        "说明有人把它接回生产了 —— 这时必须重新裁决 TRAIL_ACTIVATE_PCT 的取值"
        "（当前是 1.2，2026-12-13 用户改的；原值 0.4 会抢在 600 点尖峰之前触发）。"
        % offenders)


# ------------------------------------------------ 同一仓位只许减仓一次（11-30）
def test_减仓只允许一次():
    """11-30：0.060 BTC 在 19 秒内被减仓 4 次（0.044/0.011/0.003/0.001）。"""
    assert should_skip_reduce(REDUCE, True) is True
    assert should_skip_reduce(REDUCE, False) is False
    # 别把其他动作也拦掉
    assert should_skip_reduce(HOLD, True) is False
    assert should_skip_reduce(EXIT_STOP, True) is False
    assert should_skip_reduce(MOVE_STOP, True) is False


def test_减仓政策的字面值():
    """REDUCE 的字符串就是引擎里那个 `plan.action == "REDUCE"`，不许悄悄改。"""
    assert REDUCE == "REDUCE"


# -------------------------------- 减仓预算用完后必须让路（11-30 事故第二层）
def _squeezed(stop=98.8, liq=99.0, avg=100.0):
    """结构性缓冲 0.833 < 2.5（P0-b 会想减仓），但 liq_buffer 0.833 ≥ 0.5
    （不会先撞上 P0-a 紧急离场）。"""
    return GuardPosition(symbol="BTCUSDT", direction="long", avg_entry=avg,
                         qty=5.0 / abs(avg - stop), stop_price=stop,
                         liq_price=liq, initial_risk=5.0)


def test_没有减仓额度时P0仍然减仓():
    """修复不许改变原有的放行：第一次仍要给 REDUCE。"""
    assert decide(_squeezed(), 100.0, CFG).action == REDUCE


def test_额度用完后不许再给REDUCE而且要往下判():
    d = decide(_squeezed(), 100.0, CFG, reduce_used=True)
    assert d.action != REDUCE
    assert d.action == HOLD, "没有别的条件成立时应落到 P5 继续持有"


def test_额度用完后P2抢购高潮终于能被判到():
    """★ 用户问的就是这个：我早有抢购高潮策略，为啥没生效。

    P2 在 `decide()` 里排在 P0 之后，而 P0-b 在 69× 下每轮都 return ——
    所以 P2 一次都没被执行过。额度用完后必须继续往下判。
    """
    d = decide(_squeezed(), 100.0, CFG,
               kline=FakeKline(intent="exhaustion"), reduce_used=True)
    assert d.action == EXIT_STRUCTURE
    assert "衰竭" in d.reason


def test_额度用完后保本棘轮终于能被判到():
    """浮盈 1R 时棘轮要把止损抬到保本 —— 以前被 P0 短路，一次都没执行。"""
    p = _squeezed()
    px = 100.0 + 1.0 * (p.initial_risk / p.qty)      # 恰好 1R
    assert decide(p, px, CFG).action == REDUCE        # 没额度：P0 抢先
    d = decide(p, px, CFG, reduce_used=True)
    assert d.action == MOVE_STOP
    assert d.new_stop > p.avg_entry                   # 抬到保本（含手续费）


def test_额度用完后分批止盈终于能被判到():
    p = _squeezed()
    px = 100.0 + 2.0 * (p.initial_risk / p.qty)      # 2R，达 target_1_R
    d = decide(p, px, CFG, reduce_used=True)
    assert d.action == PARTIAL_TP
    assert d.close_qty == pytest.approx(p.qty / 2.0)


# ------------------------------ 5m 单根顺向振幅止盈（用户 2026-11-30 口径）
def test_振幅止盈多头达标():
    """形成中的那根 5m 顺向振幅 ≥600 就平，不等收盘。

    这根 close 还在 60000（远没涨完），但 high 已经到 60650 —— 按收盘判
    就会还回去，用户要的正是这一段。
    """
    assert amplitude_tp("long", 60000, 60650, 59900, 60010) == pytest.approx(640.0)


def test_振幅止盈差一点不触发():
    assert amplitude_tp("long", 60000, 60609, 59900, 60010) is None   # 599 点


def test_振幅止盈做空对称():
    assert amplitude_tp("short", 60000, 60100, 59350, 59990) == pytest.approx(640.0)
    assert amplitude_tp("short", 60000, 60100, 59391, 59990) is None  # 599 点


def test_振幅止盈不算入场前已经走掉的那段():
    """用户自己给的反例：挂 STOP buy @100500，那根 5m 早就涨完了，
    我们是在顶上成交的 —— 真正只赚 1.9 点，不能算成 600 点就平仓。
    """
    assert amplitude_tp("long", 60000, 60600, 59900, 60600) is None
    # 但入场之后又走了 600，就该平
    assert amplitude_tp("long", 60000, 61200, 59900, 60600) == pytest.approx(600.0)


def test_振幅止盈阈值非法不误触发():
    assert amplitude_tp("long", 60000, 70000, 59000, 60000, 0) is None
    assert amplitude_tp("long", 60000, 70000, 59000, 60000, -1) is None


def test_振幅止盈方向不认识时不动手():
    assert amplitude_tp("sideways", 60000, 70000, 50000, 60000) is None


def test_振幅止盈默认阈值是用户定的600():
    assert SURGE_AMPLITUDE_PTS == 600.0
    from ai_trader.config import DEFAULT_SURGE_AMPLITUDE_PTS
    assert DEFAULT_SURGE_AMPLITUDE_PTS == 600.0, "配置默认值必须和常量一致"


def _feed_5m(o, h, l, c):
    import types
    bar = types.SimpleNamespace(open=o, high=h, low=l, close=c)
    return types.SimpleNamespace(
        agg=types.SimpleNamespace(current=lambda iv: bar))


def test_振幅止盈取的是形成中的那根5m():
    """close 还在 60020（几乎没动），但 high 已经 60700 —— 盘中就该平。"""
    f = _feed_5m(60000, 60700, 59990, 60020)
    assert surge_tp(f, "long", 60010) == pytest.approx(690.0)


def test_振幅止盈拿不到行情时安静返回None():
    """取不到行情不能抛 —— 判不了止盈不能连带把止损也打断。"""
    import types
    assert surge_tp(None, "long", 60010) is None
    assert surge_tp(types.SimpleNamespace(), "long", 60010) is None
    assert surge_tp(types.SimpleNamespace(
        agg=types.SimpleNamespace(current=lambda iv: None)),
        "long", 60010) is None


def test_振幅止盈阈值跟配置走():
    import types
    f = _feed_5m(60000, 60500, 59990, 60020)          # 490 点
    assert surge_tp(f, "long", 60010) is None
    cfg = types.SimpleNamespace(surge_amplitude_pts=400.0)
    assert surge_tp(f, "long", 60010, cfg) == pytest.approx(490.0)


# ------------------------ 用户裁决 C：手工单止损不归系统，只接管止盈
def _no_stop_pos(liq=99.0, avg=100.0):
    """没有止损价的手工仓（用户自己在交易所侧管止损）。"""
    return GuardPosition(symbol="BTCUSDT", direction="long", avg_entry=avg,
                         qty=1.0, stop_price=0.0, liq_price=liq,
                         initial_risk=1.0)


def test_没有止损价时不许当场强平():
    """★ 事故形状：stop=0 时 `d_stop()` 算成入场价，"没有止损"被读成
    "已经越过止损"，P1 会当场全场强平（实测返回 EXIT_STOP）。"""
    p = _no_stop_pos()
    assert decide(p, 100.0, CFG).action == HOLD
    assert decide(p, 100.0, CFG, reduce_used=True).action == HOLD


def test_没有止损价时也不许减仓():
    """structural_buffer 用垃圾几何算出 0.01 倍，会判减仓 99%+。"""
    p = _no_stop_pos()
    d = decide(p, 100.0, CFG)
    assert d.action not in (REDUCE, EXIT_STOP), d.reason


def test_没有止损价时止盈侧照常工作():
    """用户要的正是这个：止损我自己管，**止盈你接管**。"""
    p = _no_stop_pos()
    px = 100.0 + 2.0 * (p.initial_risk / p.qty)      # 2R
    d = decide(p, px, CFG, kline=FakeKline(intent="exhaustion"))
    assert d.action == EXIT_STRUCTURE
    assert decide(p, px, CFG).action == PARTIAL_TP


def test_没有止损价时不做棘轮():
    """棘轮会 MOVE_STOP 把 stop 设回正数 = 系统又把止损管回去了。"""
    p = _no_stop_pos()
    px = 100.0 + 1.0 * (p.initial_risk / p.qty)      # 1R
    assert decide(p, px, CFG).action != MOVE_STOP
