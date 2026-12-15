# -*- coding: utf-8 -*-
"""「15m回调通道多」的**执行语义**（T266，2026-12-14）。

策略定稿的四条（不能近似）：

    ① 有效跌破 = 15m 收盘跌破通道 + **3 根 5m 收盘仍在其外** → 平在确认那根 5m 的收盘价
    ② 破位不砸收盘（low_stop）：成交当根收盘越界 → 改挂「该根最低价」止损，触价才平
    ③ 时间熔断 48h = **192 根 15m**，从成交根起算，到点按当根收盘平
    ④ 每根 15m 收盘撤单重挂：按新通道重算挂单价；买点失效 → 撤单作废

★ 这份文件守的重点不是「能不能触发」，而是三件更容易坏的事：

  1. **该平的平、不该平的不平** —— 尤其是「破了一根又收回去」不许平
     （少一根确认就变成单根越界即平，那是把 ① 退回 0）；
  2. **规则只对 chan_pb 生效** —— 参数漏配/配错时，别的形态的行为必须逐位不变；
  3. **运行时状态必须能跨调用恢复** —— 止损价/破位锚点/确认起点都在
     RunResult → progress → 库 → Thesis 这条链上，少一环就静默失效。
"""
import types

import pytest

from ai_trader.trading import pending_plan as PP
from ai_trader.trading import thesis as T

#: 15m 网格的起点（必须**对齐到 15m 边界**：状态机用 floor(ts/900000) 归桶，
#: 起点没对齐会让子根归到上一桶，测试里表现为「确认永远差一根」）。
BASE = 1_699_999_200_000
assert BASE % 900_000 == 0

BAR_MS = 900_000
SUB_MS = 300_000


def _bar(ts, o, h, l, c):
    return types.SimpleNamespace(ts=int(ts), o=float(o), h=float(h),
                                 l=float(l), c=float(c))


def _b15(i, o, h, l, c):
    return _bar(BASE + i * BAR_MS, o, h, l, c)


def _subs(i, o, h, l, closes):
    """一根 15m 里的 3 根 5m。h/l 全桶共用（够用，且不引入额外触发）。"""
    out = []
    prev = float(o)
    for k, cc in enumerate(closes):
        out.append(_bar(BASE + i * BAR_MS + k * SUB_MS, prev, h, l, cc))
        prev = float(cc)
    return out


def _chan_thesis(**kw):
    """一条 chan_pb 的持仓前预期（默认：做多、挂 100、止损 95、通道下沿 99）。"""
    base = dict(thesis_id="chan-1", kind=T.CHAN_PB_KIND, direction=T.UP,
                order_price=100.0, stop_price=95.0, target_price=0.0,
                order_type=T.ORDER_LIMIT, family=T.FAMILY_TREND,
                invalid_close_price=99.0, horizon_min=90)
    base.update(kw)
    th = T.Thesis(**base)
    th.validate()
    return th


def _reasons(res):
    return [str(getattr(a, "reason", "")) for a in res.actions]


def _closes(res):
    return [a for a in res.actions if str(getattr(a, "kind", "")) == "close"]


# ════════════════════════════════════════════════════════════════════
# ① 有效跌破：3 根 5m 收盘连续在外才平
# ════════════════════════════════════════════════════════════════════

def _series_break_then_confirm(closes_of_bar3):
    """bar0 挂单 → bar1 成交（收盘未破位）→ bar2 收盘破位 → bar3 给 5m 收盘。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),      # low 99.9 ≤ 100 → 成交
        _b15(2, 100.6, 100.7, 98.7, 98.8),       # 收盘 98.8 < 99 → 待确认
        _b15(3, 98.8, 98.9, 97.9, closes_of_bar3[-1]),
    ]
    subs = [
        _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5]),
        _subs(1, 101.0, 101.2, 99.9, [100.1, 100.4, 100.6]),
        _subs(2, 100.6, 100.7, 98.7, [99.8, 99.2, 98.8]),
        _subs(3, 98.8, 98.9, 97.9, closes_of_bar3),
    ]
    return bars, [b for group in subs for b in group]


def test_three_5m_closes_outside_channel_close_on_the_third():
    bars, fine = _series_break_then_confirm([98.5, 98.3, 98.1])
    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine)

    assert res.state == T.CLOSED_THESIS
    closes = _closes(res)
    assert len(closes) == 1
    assert closes[0].reason == T.CHAN_BREAK_REASON
    # 平在**确认那根 5m 的收盘价**，不是 15m 收盘、也不是通道价
    assert closes[0].price == pytest.approx(98.1)
    # 破位锚点是被跌破那根 15m 的开盘时刻
    assert res.chan_break_ts == BASE + 2 * BAR_MS
    assert res.transitions[-1].bar_ts == BASE + 3 * BAR_MS + 2 * SUB_MS


def test_one_5m_close_back_inside_does_not_close():
    """「破了一根又收回去」→ 计数清零，**不许平**。"""
    bars, fine = _series_break_then_confirm([98.5, 99.5, 98.1])
    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine)

    assert T.CHAN_BREAK_REASON not in _reasons(res)
    assert res.state == T.FILLED, "还在持仓"
    assert res.chan_break_ts == BASE + 2 * BAR_MS, "锚点保留，等下一根 5m 重新数"
    # 收回那根把计数清零，紧接着的 98.1 又**重新**起了一个 1 根的计数
    assert res.chan_confirm_ts == BASE + 3 * BAR_MS + 2 * SUB_MS, \
        "收回后必须从下一根重新数，而不是接着累计"


def test_confirmation_restarts_after_the_recovery():
    """收回之后重新数 3 根 —— 确认窗口不是「累计 3 根」。"""
    bars, fine = _series_break_then_confirm([98.5, 99.5, 98.1])
    bars.append(_b15(4, 97.9, 98.0, 96.9, 97.0))
    fine = fine + _subs(4, 97.9, 98.0, 96.9, [97.6, 97.3, 97.0])

    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine)
    assert res.state == T.CLOSED_THESIS
    closes = _closes(res)
    assert closes[0].reason == T.CHAN_BREAK_REASON
    # 3 根连续在外的是 bar3 第 3 根 5m（98.1）+ bar4 前两根（97.6 / 97.3）——
    # 计数**跨 15m 边界**继续，这是真实时钟，不是「每根 15m 归零」
    assert closes[0].price == pytest.approx(97.3)
    assert res.chan_confirm_ts == BASE + 3 * BAR_MS + 2 * SUB_MS


def test_reclaim_on_15m_close_reopens_nothing():
    """15m 收盘整根收回通道内 → 认错窗口关闭，不再平。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),
        _b15(2, 100.6, 100.7, 98.7, 98.8),     # 破位 → 待确认
        _b15(3, 98.8, 99.9, 98.7, 99.8),       # 15m 收盘收回 99 上方
        _b15(4, 99.8, 99.9, 99.6, 99.7),
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.0, 101.2, 99.9, [100.1, 100.4, 100.6])
    fine += _subs(2, 100.6, 100.7, 98.7, [99.8, 99.2, 98.8])
    fine += _subs(3, 98.8, 99.9, 98.7, [98.8, 99.2, 99.8])
    fine += _subs(4, 99.8, 99.9, 99.6, [99.8, 99.7, 99.7])

    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine)
    assert T.CHAN_BREAK_REASON not in _reasons(res)
    assert res.chan_break_ts == 0, "收回之后锚点必须清掉"
    assert res.chan_confirm_ts == 0


def test_no_5m_data_means_no_confirmation():
    """没有 5m 序列时**不判**（不拿 3 根 15m 顶替）—— 宁可粗，不可瞎。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),
        _b15(2, 100.6, 100.7, 98.7, 98.8),
        _b15(3, 98.8, 98.9, 97.9, 98.0),
        _b15(4, 98.0, 98.1, 97.4, 97.5),
        _b15(5, 97.5, 97.6, 96.9, 97.0),
    ]
    res = T.run(_chan_thesis(), bars, T.LineBook(), None)
    assert T.CHAN_BREAK_REASON not in _reasons(res)
    assert res.state == T.FILLED
    assert res.chan_break_ts == BASE + 2 * BAR_MS, "标记照打，只是不确认"


# ════════════════════════════════════════════════════════════════════
# ② 破位不砸收盘：low_stop
# ════════════════════════════════════════════════════════════════════

def test_fill_bar_break_arms_low_stop_and_only_fires_on_touch():
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        # 成交当根：low 98.5 ≤ 100 → 成交；收盘 98.8 < 99 → 破位
        _b15(1, 101.0, 101.2, 98.5, 98.8),
        # 下一根：最低 98.6 > 98.5 → **不许平**
        _b15(2, 98.8, 99.0, 98.6, 98.9),
        # 再下一根：最低 98.4 ≤ 98.5 → 触价平在 98.5
        _b15(3, 98.9, 99.0, 98.4, 98.6),
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.0, 101.2, 98.5, [100.2, 99.5, 98.8])
    fine += _subs(2, 98.8, 99.0, 98.6, [98.9, 98.8, 98.9])
    fine += _subs(3, 98.9, 99.0, 98.4, [98.8, 98.6, 98.6])

    # 先只跑到第 2 根：止损挂上了，但**没有平**
    res = T.run(_chan_thesis(), bars[:3], T.LineBook(), None,
                entry_bars=[b for b in fine if b.ts < BASE + 3 * BAR_MS])
    assert res.state == T.FILLED
    assert res.chan_stop_price == pytest.approx(98.5), "止损 = 成交当根最低价"
    assert T.CHAN_BREAK_STOP_REASON not in _reasons(res)
    assert T.CHAN_BREAK_REASON not in _reasons(res), "low_stop 模式下不走 3 根确认"

    # 再跑到触价那根
    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine)
    assert res.state == T.CLOSED_THESIS
    closes = _closes(res)
    assert [a.reason for a in closes] == [T.CHAN_BREAK_STOP_REASON]
    assert closes[0].price == pytest.approx(98.5)


def test_low_stop_never_triggers_on_the_fill_bar_itself():
    """成交当根最低价就是止损价 —— 同一根不许触发（那是自欺）。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 98.5, 98.8),
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    # 成交在第一根 5m（low 99.0 ≤ 100），之后两根**再探到 98.5** —— 同根不触发
    fine += _subs(1, 101.0, 101.2, 98.5, [100.2, 98.5, 98.8])

    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine)
    assert res.state == T.FILLED
    assert res.chan_stop_price == pytest.approx(98.5)
    assert T.CHAN_BREAK_STOP_REASON not in _reasons(res)


def test_close_mode_still_available_explicitly():
    """chan_exit_mode="close" 是 A/B 里的对照口径，配了就得按它走。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 98.5, 98.8),
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.0, 101.2, 98.5, [100.2, 99.5, 98.8])

    res = T.run(_chan_thesis(chan_exit_mode=T.CHAN_EXIT_CLOSE), bars,
                T.LineBook(), None, entry_bars=fine)
    assert res.state == T.CLOSED_THESIS
    assert [a.reason for a in _closes(res)] == [T.CHAN_BREAK_REASON]
    assert _closes(res)[0].price == pytest.approx(98.8)


# ════════════════════════════════════════════════════════════════════
# ③ 48h 熔断 = 192 根 15m
# ════════════════════════════════════════════════════════════════════

def _flat_series(n):
    """成交之后一路横盘（既不打止损也不破位），用来数时间。"""
    bars = [_b15(0, 101.0, 102.0, 100.5, 101.5),
            _b15(1, 101.0, 101.2, 99.9, 100.6)]
    fine = [_subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5]),
            _subs(1, 101.0, 101.2, 99.9, [100.1, 100.4, 100.6])]
    for i in range(2, n + 1):
        bars.append(_b15(i, 100.6, 100.9, 99.6, 100.4))
        fine.append(_subs(i, 100.6, 100.9, 99.6, [100.5, 100.45, 100.4]))
    return bars, [b for group in fine for b in group]


def test_horizon_192_bars_fires_at_the_192nd_bar_after_fill():
    # 成交在 bar1；最后一根是 bar(1+191) = 192 根龄 → 还差一根
    bars, fine = _flat_series(1 + T.CHAN_HORIZON_BARS - 1)
    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine)
    assert T.CHAN_HORIZON_REASON not in _reasons(res), "191 根还不许平"
    assert res.state == T.FILLED

    bars, fine = _flat_series(1 + T.CHAN_HORIZON_BARS)
    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine)
    assert res.state == T.CLOSED_THESIS
    closes = _closes(res)
    assert [a.reason for a in closes] == [T.CHAN_HORIZON_REASON]
    # 平在**当根 15m 收盘**，且那一根正是成交根 + 192
    assert closes[0].price == pytest.approx(100.4)
    assert res.transitions[-1].bar_ts == BASE + (1 + T.CHAN_HORIZON_BARS) * BAR_MS


def test_horizon_counts_from_fill_bar_not_from_plan_bar():
    """时钟起点是**成交那根**：提前挂单不算持仓时间。"""
    bars, fine = _flat_series(T.CHAN_HORIZON_BARS)
    # 第 2 根才成交（bar1），所以到 bar(1+192) 才满 192 根
    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine)
    assert T.CHAN_HORIZON_REASON not in _reasons(res)


def test_horizon_bars_field_overrides_default():
    bars, fine = _flat_series(6)
    res = T.run(_chan_thesis(chan_horizon_bars=5), bars, T.LineBook(), None,
                entry_bars=fine)
    assert res.state == T.CLOSED_THESIS
    assert [a.reason for a in _closes(res)] == [T.CHAN_HORIZON_REASON]


# ════════════════════════════════════════════════════════════════════
# ④ 每根 15m 收盘撤单重挂 / 买点失效即作废
# ════════════════════════════════════════════════════════════════════

def _band_fn(table):
    def fn(bar_ts):
        return table.get(int(bar_ts))
    return fn


def test_reprice_each_15m_close_writes_want_price():
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.4, 101.6, 100.6, 101.2),   # low 100.6 > 100 → 不成交
        _b15(2, 101.2, 101.6, 100.9, 101.4),
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.4, 101.6, 100.6, [101.5, 101.3, 101.2])
    fine += _subs(2, 101.2, 101.6, 100.9, [101.3, 101.4, 101.4])
    table = {BASE + 1 * BAR_MS: (99.0, 100.5, 103.0)}

    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine,
                chan_band=_band_fn(table))
    assert res.state == T.ARMED
    assert res.want_price == pytest.approx(100.5), "按新通道的 60% 分位重挂"
    assert T.CHAN_BUY_POINT_GONE_REASON not in _reasons(res)


def test_buy_point_gone_voids_the_plan():
    """重算后通道回踩位跑到价格上方 → 买点失效，直接撤单作废。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.4, 101.6, 100.6, 101.2),
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.4, 101.6, 100.6, [101.5, 101.3, 101.2])
    # band60 = 101.5 > 当根收盘 101.2 → 已不是「价格下方的回踩位」
    table = {BASE + 1 * BAR_MS: (99.0, 101.5, 103.0)}

    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine,
                chan_band=_band_fn(table))
    assert res.state == T.CANCELLED
    assert [a.reason for a in res.actions
            if getattr(a, "kind", "") == "cancel"] == [T.CHAN_BUY_POINT_GONE_REASON]


def test_reprice_below_stop_voids_the_plan():
    """重算价跌到止损下方 = 几何不自洽（挂出去就是"在止损下方接刀"）。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.4, 101.6, 100.6, 101.2),
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.4, 101.6, 100.6, [101.5, 101.3, 101.2])
    table = {BASE + 1 * BAR_MS: (94.0, 94.9, 96.0)}   # band60 < stop 95

    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine,
                chan_band=_band_fn(table))
    assert res.state == T.CANCELLED
    assert T.CHAN_BUY_POINT_GONE_REASON in _reasons(res)


def test_fill_uses_the_repriced_channel_price():
    """成交判定必须用「这一根该挂的价」（上一根收盘算出的 band60），不是计划价。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.4, 101.6, 100.9, 101.2),   # 计划价 100 够不到
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.4, 101.6, 100.9, [101.3, 101.1, 101.2])
    # 挂单那根（bar0）收盘算出 band60 = 101.0 → 第 1 根该挂在 101.0
    table = {BASE: (99.5, 101.0, 102.0)}

    res = T.run(_chan_thesis(), bars, T.LineBook(), None, entry_bars=fine,
                chan_band=_band_fn(table))
    fill = [t for t in res.transitions if t.to_state == T.FILLED]
    assert len(fill) == 1
    # 计划价 100 在 bar1（最低 100.9）根本够不到；按重算价 101.0 才成交 ——
    # 这一条就是「成交判定必须用真正挂在簿上的价」的锚点。
    assert fill[0].bar_ts == BASE + BAR_MS
    assert float(fill[0].evidence["order_price"]) == pytest.approx(101.0)


# ════════════════════════════════════════════════════════════════════
# 关门：这些规则**只对 chan_pb 生效**
# ════════════════════════════════════════════════════════════════════

def test_single_close_break_still_applies_to_other_kinds():
    """别的形态照旧走「单根 15m 收盘越界即平」（不是 3 根确认）。

    ★ 这里**不给 5m 序列**：给了的话 EXIT-1 的「收盘跌破」会先一步平掉
      （那是更靠前的既有规则，见 `_close_position` 里 EXIT-1 那段），
      而本测试要钉的是通用 `invalid_close_price` 那条口径还在。
    """
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),
        _b15(2, 100.6, 100.7, 98.7, 98.8),
    ]
    th = _chan_thesis(kind="多针吞没通道回踩限价单")
    res = T.run(th, bars, T.LineBook(), None)
    assert res.state == T.CLOSED_THESIS
    assert T.VOID_CLOSE_REASON in _reasons(res), "通用口径必须原样保留"
    assert T.CHAN_BREAK_REASON not in _reasons(res)
    assert res.chan_stop_price == 0.0 and res.chan_break_ts == 0


def test_chan_params_are_inert_for_other_kinds():
    """把 chan 的两个字段配到别的形态上：一个字节的行为都不许变。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),
        _b15(2, 100.6, 100.7, 99.4, 99.6),     # low 99.4 > 99 → 不触 98.5
        _b15(3, 99.6, 99.7, 98.4, 98.6),
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.0, 101.2, 99.9, [100.1, 100.4, 100.6])
    fine += _subs(2, 100.6, 100.7, 99.4, [99.6, 99.5, 99.6])
    fine += _subs(3, 99.6, 99.7, 98.4, [99.0, 98.7, 98.6])

    th = _chan_thesis(kind="多针吞没通道回踩限价单",
                      chan_stop_price=98.5, chan_break_ts=BASE + 2 * BAR_MS,
                      chan_exit_mode=T.CHAN_EXIT_LOW_STOP)
    res = T.run(th, bars, T.LineBook(), None, entry_bars=fine)
    assert T.CHAN_BREAK_STOP_REASON not in _reasons(res)
    assert T.CHAN_BREAK_REASON not in _reasons(res)


def test_channel_rules_need_a_level_on_the_plan():
    """invalid_close_price == 0（计划没给通道线）→ 不判破位，也不许平。"""
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),
        _b15(2, 100.6, 100.7, 90.0, 91.0),
        _b15(3, 91.0, 91.5, 89.0, 89.5),
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.0, 101.2, 99.9, [100.1, 100.4, 100.6])
    fine += _subs(2, 100.6, 100.7, 99.6, [100.0, 99.8, 99.7])
    fine += _subs(3, 99.7, 99.8, 99.4, [99.6, 99.5, 99.5])

    res = T.run(_chan_thesis(invalid_close_price=0.0), bars, T.LineBook(),
                None, entry_bars=fine)
    assert T.CHAN_BREAK_REASON not in _reasons(res)
    assert T.CHAN_BREAK_STOP_REASON not in _reasons(res)
    assert res.chan_stop_price == 0.0


# ════════════════════════════════════════════════════════════════════
# 落库 / 跨调用恢复
# ════════════════════════════════════════════════════════════════════

def test_chan_level_is_the_channel_line_and_not_invalid_close_price():
    """★★ 2026-12-15（接线）：通道线只走 chan_level 这条通道。

    事故：计划侧把通道下沿写进 evidence['invalid_price']（刻意不写
    invalid_close_price，因为那个键执行的是「单根 15m 收盘越界即平」），
    而 `_chan_level` 只读 invalid_close_price → 恒 0 →「3 根 5m 确认」与
    「low_stop 破位止损」两条出场永不成立（29 条候选 0 次触发，只剩 48h
    熔断兜底）。这里用真 `run()` 钉住新字段确实驱动那条判据。
    """
    bars, fine = _series_break_then_confirm([98.5, 98.3, 98.1])
    th = _chan_thesis(chan_level=99.0, invalid_close_price=0.0)
    res = T.run(th, bars, T.LineBook(), None, entry_bars=fine)

    assert res.state == T.CLOSED_THESIS
    assert [a.reason for a in _closes(res)] == [T.CHAN_BREAK_REASON], (
        "chan_level 没驱动「3 根 5m 确认」那条出场：%s" % _reasons(res))
    assert _closes(res)[0].price == pytest.approx(98.1)
    assert res.chan_break_ts == BASE + 2 * BAR_MS


def test_chan_level_wins_over_the_legacy_invalid_close_price():
    """两个字段同时非 0 时，chan_level 是判据（旧键只作向后兼容回退）。

    旧键 90 意味着「单根收盘跌破 90 才平」，而通道线 99 才是本策略的判据；
    成交那根收盘 100.6 → 98.8 已经跌破 99。若读的是 90，这笔不会平。
    """
    bars, fine = _series_break_then_confirm([98.5, 98.3, 98.1])
    th = _chan_thesis(chan_level=99.0, invalid_close_price=90.0)
    res = T.run(th, bars, T.LineBook(), None, entry_bars=fine)
    assert [a.reason for a in _closes(res)] == [T.CHAN_BREAK_REASON], (
        "判据没读 chan_level（读到旧的 invalid_close_price=90 了）：%s"
        % _reasons(res))


# ---------------------------------------------------------------- 计划 → 预期

def _chan_plan(**kw):
    """一条最小的 chan_pb 计划（只够 to_thesis 用；价位都在合法几何上）。"""
    base = dict(kind=T.CHAN_PB_KIND, direction=T.UP, order_type=T.ORDER_LIMIT,
                bar_index=1, bar_ts=BASE, order_price=100.0, stop_price=95.0,
                target_price=0.0, bar_space="15m",
                evidence={"invalid_price": 99.0}, claim_ts=BASE,
                family=T.FAMILY_TREND)
    base.update(kw)
    return PP.Plan(**base)


def test_to_thesis_carries_the_channel_level():
    """evidence['invalid_price'] → Thesis.chan_level（不走 invalid_close_price）。"""
    th = PP.to_thesis(_chan_plan())
    assert float(th.chan_level) == pytest.approx(99.0)
    assert float(th.invalid_close_price) == 0.0, (
        "通道线又被塞进 invalid_close_price：那个键是「单根收盘越界即平」，"
        "与本策略的「3 根 5m 确认」不是一回事")


def test_to_thesis_refuses_a_chan_pb_plan_without_a_channel_line():
    """chan_pb 计划缺通道线 → 必须 raise，不许静默产出「破位出场是死的」预期。"""
    with pytest.raises(ValueError, match="invalid_price"):
        PP.to_thesis(_chan_plan(evidence={}))


def test_to_thesis_allows_a_zero_channel_level_for_other_kinds():
    """别的 kind 没有通道线，传 0 是正常的 —— 守卫不能把它们一起拦掉。"""
    th = PP.to_thesis(_chan_plan(kind="多针吞没通道回踩限价单", evidence={}))
    assert float(th.chan_level) == 0.0


def test_chan_fields_are_persisted():
    store = pytest.importorskip("ai_trader.trading.pending_thesis_store")
    for name in ("chan_level", "chan_exit_mode", "chan_horizon_bars",
                 "chan_stop_price", "chan_break_ts", "chan_confirm_ts"):
        assert name in store.FIELDS, "字段 %s 没进 FIELDS（不会落库）" % name

    th = _chan_thesis(chan_exit_mode=T.CHAN_EXIT_LOW_STOP,
                      chan_horizon_bars=192, chan_level=99.0)
    row = store.row_of(th, state=T.FILLED, next_index=3,
                       chan_stop_price=98.5,
                       chan_break_ts=BASE + 2 * BAR_MS,
                       chan_confirm_ts=BASE + 3 * BAR_MS)
    th2 = store.thesis_of(row)
    assert th2.chan_level == pytest.approx(99.0), "chan_level 没跨库往返"
    assert th2.chan_exit_mode == T.CHAN_EXIT_LOW_STOP
    assert th2.chan_horizon_bars == 192
    assert th2.chan_stop_price == pytest.approx(98.5)
    assert th2.chan_break_ts == BASE + 2 * BAR_MS
    assert th2.chan_confirm_ts == BASE + 3 * BAR_MS

    prog = store.progress_of(row)
    assert prog["chan_level"] == pytest.approx(99.0)
    assert prog["chan_stop_price"] == pytest.approx(98.5)
    assert prog["chan_break_ts"] == BASE + 2 * BAR_MS
    assert prog["chan_confirm_ts"] == BASE + 3 * BAR_MS


def test_chan_state_survives_a_step_roundtrip(tmp_path):
    """状态机 → RunResult → 库 → Thesis → 下一次 step：止损价不许丢。"""
    store = pytest.importorskip("ai_trader.trading.pending_thesis_store")
    st = store.PendingThesisStore(str(tmp_path / "t.db"))
    try:
        bars = [
            _b15(0, 101.0, 102.0, 100.5, 101.5),
            _b15(1, 101.0, 101.2, 98.5, 98.8),
            _b15(2, 98.8, 99.0, 98.6, 98.9),
            _b15(3, 98.9, 99.0, 98.4, 98.6),
        ]
        fine = []
        fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
        fine += _subs(1, 101.0, 101.2, 98.5, [100.2, 99.5, 98.8])
        fine += _subs(2, 98.8, 99.0, 98.6, [98.9, 98.8, 98.9])
        fine += _subs(3, 98.9, 99.0, 98.4, [98.8, 98.6, 98.6])

        th = _chan_thesis()
        # 第一段：只跑到成交那根（bar1）
        res1, prog = T.step(th, bars[:2], T.LineBook(), progress=None,
                            entry_bars=[b for b in fine if b.ts < BASE + 2 * BAR_MS])
        assert res1.state == T.FILLED
        assert prog["chan_stop_price"] == pytest.approx(98.5)

        # 落库 → 重建（模拟重启）
        st.upsert_thesis(store.row_of(
            th, state=res1.state, next_index=int(prog["next_index"]),
            chan_stop_price=prog["chan_stop_price"],
            chan_break_ts=prog["chan_break_ts"],
            chan_confirm_ts=prog["chan_confirm_ts"]))
        row = st.get(th.thesis_id)
        th2 = store.thesis_of(row)
        assert th2.chan_stop_price == pytest.approx(98.5)

        # 第二段：从库里重建的 Thesis + progress 接着跑 → 触价那根必须平
        res2, _prog2 = T.step(th2, bars, T.LineBook(),
                              progress=store.progress_of(row), entry_bars=fine)
        assert res2.state == T.CLOSED_THESIS
        assert [a.reason for a in _closes(res2)] == [T.CHAN_BREAK_STOP_REASON]
        assert _closes(res2)[0].price == pytest.approx(98.5)
    finally:
        st.close()
