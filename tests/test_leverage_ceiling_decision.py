# -*- coding: utf-8 -*-
"""ENG-LEV55 的定案：**不改杠杆（选项 D）**，并把理由固化成不变量。

## 这是一个「不做事」的决定，为什么还要写测试

因为「不改」是最容易被无声推翻的决定。半年后有人看到 22× 觉得保守、
顺手改成 55×，代码不会报错、测试不会红，只会安静地在几周后表现为
「最近怎么老是止损被打掉」。

所以这里不测"杠杆等于 22"这种没信息量的东西，而是钉住**三条会让
改杠杆变成明显坏主意的事实**。任何一条被打破，测试都会直接说出代价。

## 三条事实（都是算出来的，不是拍的）

### ① 22× 下账户根本不受保证金限制

    R = 本金 × 5%          = 5 U
    止损上限 at 22×        = 1.6182%
    名义仓位（止损用满）    = R / 1.6182%  = 309 U
    需要保证金             = 309 / 22     = **14 U**
    账户可用               = 101 U

也就是说，22× 允许的名义上限是 101×22 = 2222U，我们只用 309U，
**有 7 倍余量**。"提高杠杆换保证金效率"这个前提在这台账户上不成立 ——
而且 55× 的保证金反而是 17.2U（更贵），因为止损被夹紧后名义仓位变大了。

### ② 22× 恰好是「不夹紧任何形态自然止损」的最大杠杆

生产 `_stop_distance` 在 `max_stop_pct > 0` 时返回
`px × (max_stop_pct − 成本占比)/100` —— 是**夹紧**，不是拒单。
反解「cap 恰好等于形态自然止损距」的杠杆：

    三引线   自然止损 1.547%  → 阈值 22.90×
    倒V      自然止损 1.516%  → 阈值 23.31×
    EMA拒绝  自然止损 1.516%  → 阈值 23.31×

    22× cap = 1.6182%  不夹
    55× cap = 0.5273%  夹紧 **3.4 倍**

22 就卡在这条线下方 1 倍 —— 也就是说现在的配置**已经在最优边界上**，
往上加任何一点都立刻开始夹紧。

### ③ 55× 的实测代价（60 天，只改杠杆一个变量）

    形态      22× 净R    55× 净R    均R 22×→55×      计划数
    三引线    −23.69     −108.25    −0.042→−0.192   564→564
    倒V       −15.39     −68.96     −0.091→−0.408   169→169
    EMA拒绝   −0.52      −16.69     −0.002→−0.071   234→234

三个形态方向一致全部变差，有样本量的两个差 4~4.6 倍。
计划数一张没少 —— 恶化不是「少做了几笔」，是同一批计划止损被夹太紧。

## 为什么不选 B（只提交易所杠杆、止损上限仍按 22× 算）

那样止损 1.618% > 爆仓距 1.318%，真的会「先爆后止」。
`safety_multiple = 2.5` 的整个意义就是不制造这种局面。

## 这个决定没有关闭的问题

22× 下三个形态本来就是平的或负的（−0.042 / −0.091 / −0.002 R）。
杠杆调高调低都改变不了这件事 —— 那才是真正值钱的问题。
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.config import load                          # noqa: E402
from ai_trader.trading.sizing import SizingConfig, derive  # noqa: E402

#: 三个挂单形态的**自然**止损距离中位（%），来自 tools/bt_lev_ab.py --days 60。
#: 这些是形态自己算出来的，不受杠杆影响；杠杆只通过上限去夹它们。
NATURAL_STOP_PCT = {"三引线": 1.547, "倒V": 1.516, "EMA拒绝": 1.516}

#: 生产本金量级。改账户规模时这条会失效并提醒重算，这是有意的。
CAPITAL = 101.0


def _prod_leverage():
    return float(load().trading.max_leverage)


def _cap_for(leverage, capital=CAPITAL):
    return derive(SizingConfig(capital=capital, risk_pct=5.0,
                               leverage=leverage)).max_stop_distance_pct


def test_生产杠杆不夹紧任何形态的自然止损():
    """★ 核心不变量：一旦有人把杠杆提上去，这条会立刻说出"开始夹紧"。

    把杠杆提到 55× 时这条必然失败 —— 那时应该先回读
    docs/REPORT-ENG-LEV55-杠杆上限-2026-11-29.md 的实测代价，
    而不是改这个测试来让它变绿。
    """
    L = _prod_leverage()
    cap = _cap_for(L)
    tight = {k: v for k, v in NATURAL_STOP_PCT.items() if v > cap}
    assert not tight, (
        "生产杠杆 %.1f× 的止损上限 %.4f%% 已经开始夹紧形态的自然止损 %r。\n"
        "这不是一个可以顺手改的配置：55× 的实测代价是三形态净 R 全部变差、\n"
        "有样本量的两个差 4~4.6 倍（见 docs/REPORT-ENG-LEV55-杠杆上限-2026-11-29.md）。"
        % (L, cap, tight))


def test_生产杠杆已经在不夹紧的边界附近_没有提升空间():
    """22× 距夹紧阈值只隔约 1 倍 —— 说明它本来就在最优边界上。

    如果这条失败（比如有人大幅**降低**杠杆），不代表出错，但说明
    配置动过了、上面的自然止损距和报告里的实测数字都该重新量。
    """
    L = _prod_leverage()
    cap = _cap_for(L)
    # 余量 = 上限 / 最窄的自然止损。1.0 表示刚好不夹，越大越宽松。
    slack = cap / min(NATURAL_STOP_PCT.values())
    assert 1.0 <= slack < 1.15, (
        "杠杆 %.1f× 的止损上限 %.4f%% 相对最窄的自然止损 %.3f%% 的余量是 %.3f×，"
        "不在预期区间 [1.0, 1.15)。配置被改过，需要重跑 tools/bt_lev_ab.py 复核。"
        % (L, cap, min(NATURAL_STOP_PCT.values()), slack))


def test_提高杠杆不带来任何保证金效率():
    """★ 推翻「提杠杆换保证金效率」这个前提。

    22× 下把止损用满只需要约 14U 保证金，账户有 ~101U —— **不受保证金约束**。
    所以提高杠杆释放不出任何可用资金；而 55× 因为止损被夹紧、名义仓位
    变大，需要的保证金反而**更多**。

    这条一旦失败，说明本金量级或 risk_pct 变了，那时"要不要提杠杆"
    才第一次成为一个真问题（现在不是）。
    """
    eq = CAPITAL
    d22 = derive(SizingConfig(capital=eq, risk_pct=5.0, leverage=22.0))
    margin22 = d22.notional_at_max_stop / 22.0

    assert margin22 < eq * 0.5, (
        "22× 下用满止损就要 %.1fU 保证金（账户 %.0fU）—— 此时账户**受**保证金约束，"
        "我当初「没有保证金压力」的判断不成立了，需要重新量。"
        % (margin22, eq))

    d55 = derive(SizingConfig(capital=eq, risk_pct=5.0, leverage=55.0))
    margin55 = d55.notional_at_max_stop / 55.0
    assert margin55 >= margin22, (
        "55× 的保证金 %.1fU 竟少于 22× 的 %.1fU —— 结论需要重算"
        % (margin55, margin22))


def test_选B_不安全_因为止损上限永远大于爆仓距的一半():
    """选项 B（只提交易所杠杆、止损上限仍按 22× 算）为什么不能选。

    `safety_multiple` 的全部意义就是让止损距**远小于**爆仓距。
    如果止损距 >= 爆仓距，行情会先打爆仓、再谈止损 —— 止损单永远等不到。
    """
    for L in (22.0, 30.0, 40.0, 55.0):
        d = derive(SizingConfig(capital=CAPITAL, risk_pct=5.0, leverage=L))
        liq_pct = (1.0 / L - 0.005) * 100.0
        assert d.max_stop_distance_pct < liq_pct, (
            "杠杆 %.0f×：止损上限 %.4f%% 不小于爆仓距 %.4f%%，会先爆后止"
            % (L, d.max_stop_distance_pct, liq_pct))
    # B 的失效场景：止损用 22× 口径、杠杆却是 55×
    stop_22 = _cap_for(22.0)
    liq_55 = (1.0 / 55.0 - 0.005) * 100.0
    assert stop_22 > liq_55, (
        "B 竟然安全？那需要重新评估 —— 实测止损 %.4f%% vs 55× 爆仓距 %.4f%%"
        % (stop_22, liq_55))
