# -*- coding: utf-8 -*-
"""杠杆的**地基**：没有安全天花板，只有单笔最大风险；杠杆逐笔算出（2026-12-14）。

## 这个文件的前身与它为什么被改写两次

第一版叫「ENG-LEV55 的定案：不改杠杆（选项 D）」，论证的是**22× 天花板**
为什么不该动，并把 `derive().max_stop_distance_pct` 那个「止损距离上限」
固化成两条不变量。

第二版（同一天早些时候）按用户裁决改成「没有天花板，只有单笔最大风险」，
但仍然带着一个 **0.8% 的最小止损**：于是每笔止损恒等于 0.8%、杠杆恒等于
20% / 0.8% = 25×。用户当场推翻：

    「DEFAULT_MIN_STOP_PCT 从全系统删除！！！！」
    「20%÷0.8% 是什么鬼？25x 一看就是错的，风险定杠杆去哪儿了？」
    「我就是要风险定仓的」「杠杆是算出来的结果」
    「没有安全天花板一说，永远只有单笔最大风险一说」

所以这个文件现在钉的是**第三版**口径（真源见 tests/test_sizing_single_source_1214.py）：

    止损距离 = 结构说的那个距离（波动多大就多宽），**没有下限兜底**
    名义仓位 = 单笔风险 ÷ 止损距离
    杠杆     = 名义仓位 ÷ 本金 = 单笔风险% ÷ 止损%      ← 逐笔算出，不是常数

## 旧断言的去向（一条都没丢，只换成新口径下的等价表述）

    旧 test_生产杠杆不夹紧任何形态的自然止损
      -> 三个形态的自然止损**原样通过**（没有任何下限/上限去改写它）
    旧 test_生产杠杆已经在不夹紧的边界附近_没有提升空间
      -> 100 倍上限在任何合法止损上都不成为约束（上限不下场，故不存在「边界」）
    旧 test_提高杠杆不带来任何保证金效率
      -> 提高上限不多放出一格仓位（22 / 40 / 100 / 125 逐位相同）
    旧 test_选B_不安全_因为止损上限永远大于爆仓距的一半
      -> 止损永远先于爆仓_安全倍数仍然生效（在实际采用的杠杆上验证）

## 第三版新增的两条（本次裁决的核心）

  · test_风险定杠杆_两笔不同的止损给出不同的杠杆：
    0.21% 止损 -> 95.2×，0.79% 止损 -> 25.3×，**不相等**，且都等于 风险%÷止损%。
    这是「杠杆是算出来的结果」的可执行表述。
  · test_代码里没有把杠杆写死的常量路径：AST 扫 ai_trader/，
    任何名字像 leverage 的赋值都不许是数字字面量（唯一例外是口径真源里的
    上限 100 与交易所档位上限 125）。

## 这个决定没有关闭的问题

`derive().max_stop_distance_pct` 仍是「配置页展示值」：直接拿上限 100× 当 L
代进 plan_position() 会得到 0.200% 的止损上限。挂单链路传的是**逐笔推导的
实际杠杆**（resolve_leverage()），所以不受影响 —— 第 4 条测试钉的正是这个自洽性。
"""
from __future__ import annotations

import ast
import io
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.config import TradingCfg                    # noqa: E402
from ai_trader.trading import constants as C               # noqa: E402
from ai_trader.trading.multipin_plan import SIDE_UP, resolve_stop  # noqa: E402
from ai_trader.trading.sizing import (                     # noqa: E402
    Derived, SizingConfig, derive, max_leverage_for_stop, plan_position,
    required_leverage, resolve_leverage)

# ---------------------------------------------------------------- 裁决值
#: 用户 2026-12-14 裁定的三个数（测试里必须写死期望值，否则断言没有基准；
#: 「值只有一个来源」由 tests/test_sizing_single_source_1214.py 扫 AST 守）。
CAPITAL = 100.0        # 本金 U
RISK_PCT = 20.0        # 单笔风险占本金 %（**不是 U**）
#: 杠杆上限。★ 它是一个**独立裁决**（2026-12-14 定稿 90X，全系统共用），
#: 与「止损多宽」无关 —— 所以这里从真源取，不在测试里另写一个数。
#: 它的值本身由 `tests/test_sizing_single_source_1214.py` 钉。
MAX_LEVERAGE = C.DEFAULT_MAX_LEVERAGE

#: 单笔风险金额（U）= 100U x 20% = 20U。
RISK_USD = CAPITAL * RISK_PCT / 100.0

#: ★ 核心例子（用户点名的那两个止损）：杠杆必须**逐笔不同**。
TIGHT_STOP_PCT = 0.21     # 结构止损能窄到的量级（实测 0.21%~0.79%）
WIDE_STOP_PCT = 0.79
LEV_AT_TIGHT = RISK_PCT / TIGHT_STOP_PCT    # 95.2381x
LEV_AT_WIDE = RISK_PCT / WIDE_STOP_PCT      # 25.3165x

#: 三个挂单形态的**自然**止损距离中位（%），来自 tools/bt_lev_ab.py --days 60。
#: 形态自己算出来的，不受杠杆与任何下限影响 —— 它们只跟结构有关。
NATURAL_STOP_PCT = {"三引线": 1.547, "倒V": 1.516, "EMA拒绝": 1.516}

#: 止损距离扫描（%）。**没有下限**，所以下界可以低到 0.34%（再窄的话
#: 100U 权益下 20U 风险装不下 —— 那是保证金约束，不是止损下限；见
#: test_窄止损装不下20U时是保证金在说话而不是止损下限）。
STOP_SWEEP = (0.34, 0.4, 0.5, 0.79, 1.0, 1.2, 1.516, 1.547, 2.0, 3.0, 5.0, 8.0)


def _derive_default() -> Derived:
    return derive(SizingConfig())


# ------------------------------------------------- 1. 仓位由风险与止损决定
def test_仓位只由单笔风险除以止损距离决定() -> None:
    """★ 新口径的第一性原理：名义 = 单笔风险 ÷ 止损%，别的都不参与。

    断言的是**定义本身**（每个止损上 名义 x 止损% == 风险），
    而不是某个口令数字 —— 改口径时这条会跟着走，只有在定仓逻辑被改坏时才红。
    ★ 扫描里特意放进了 0.21%（比旧的 0.8% 下限窄）：没有下限之后它也是一个
      合法的止损距离，名义仓位照样按定义算出来。
    """
    d = _derive_default()
    assert d.risk_per_trade == pytest.approx(RISK_USD), (
        "单笔风险 R 不再是 本金 x 风险%%（%.1fU x %.0f%%）：实际 %r"
        % (CAPITAL, RISK_PCT, d.risk_per_trade))

    for stop in (TIGHT_STOP_PCT,) + STOP_SWEEP:
        pp = plan_position(SizingConfig(leverage=MAX_LEVERAGE), stop)
        assert pp.notional == pytest.approx(RISK_USD / (stop / 100.0)), (
            "止损 %.3f%% 的名义仓位 %r 不等于 风险/止损%% = %r"
            % (stop, pp.notional, RISK_USD / (stop / 100.0)))
        # 反过来验：名义仓位乘回止损距离必须**还是**那 20U（风险不随止损漂移）
        assert pp.notional * (stop / 100.0) == pytest.approx(RISK_USD), (
            "止损 %.3f%% 上实际承担的风险是 %.4fU，不是固定的 %.1fU"
            % (stop, pp.notional * (stop / 100.0), RISK_USD))


def test_杠杆不是定仓输入_改上限不改仓位() -> None:
    """同一个结构止损，上限取 22 / 40 / 100 必须得到**同一个**名义仓位。

    这是「杠杆是算出来的结果」的可执行表述：杠杆只决定保证金占用，
    不参与定仓。上限会通过 max_stop_distance_pct 夹紧止损那条老路已经作废。
    """
    stop = NATURAL_STOP_PCT["三引线"]  # 1.547%，典型的形态自然止损
    notionals = {}
    for lev in (22.0, 40.0, 100.0):
        pp = plan_position(SizingConfig(leverage=lev), stop)
        notionals[lev] = pp.notional
    uniq = set(round(v, 6) for v in notionals.values())
    assert len(uniq) == 1, (
        "上限变了仓位就跟着变 —— 说明杠杆又变成定仓输入了：%r" % (notionals,))
    assert uniq == {round(RISK_USD / (stop / 100.0), 6)}


# ------------------------------- 2. 杠杆逐笔算出：0.21% -> 95.2x，0.79% -> 25.3x
def test_风险定杠杆_两笔不同的止损给出不同的杠杆() -> None:
    """★★ 本次裁决（2026-12-14）的**核心公式测试**。

    用户原话：「20%÷0.8% 是什么鬼？25x 一看就是错的，风险定杠杆去哪儿了？」

    断言：

      1. 0.21% 止损 -> **95.2x**；0.79% 止损 -> **25.3x**；两者**不相等**；
      2. 每一笔都严格等于「单笔风险% ÷ 止损%」（不是任何一个配置值）；
      3. 杠杆随止损单调变化（止损越窄杠杆越高），且都落在上限之内
         —— 上限只是报单上限，不是「按 100 倍开仓」的基准。
    """
    lev_tight = required_leverage(RISK_USD, TIGHT_STOP_PCT, CAPITAL)
    lev_wide = required_leverage(RISK_USD, WIDE_STOP_PCT, CAPITAL)

    assert lev_tight == pytest.approx(95.2381, rel=1e-4), (
        "0.21%% 止损上算出来的杠杆不是 95.2x：%r" % (lev_tight,))
    assert lev_wide == pytest.approx(25.3165, rel=1e-4), (
        "0.79%% 止损上算出来的杠杆不是 25.3x：%r" % (lev_wide,))

    # 2) 定义本身：杠杆 = 风险% ÷ 止损%
    for stop, lev in ((TIGHT_STOP_PCT, lev_tight), (WIDE_STOP_PCT, lev_wide)):
        assert lev == pytest.approx(RISK_PCT / stop), (
            "止损 %.2f%% 上 %.4fx 不等于 风险%%/止损%% = %.4fx"
            % (stop, lev, RISK_PCT / stop))

    # 1) 两笔**不相等** —— 只要有人把杠杆写死成常数，这条立刻红
    assert abs(lev_tight - lev_wide) > 1.0, (
        "两笔不同止损给出了同一个杠杆（%.4f vs %.4f）—— "
        "杠杆又退化成常数了：风险定仓失效" % (lev_tight, lev_wide))

    # 3) 逐笔单调：止损越窄，杠杆越高
    levs = [required_leverage(RISK_USD, s, CAPITAL) for s in STOP_SWEEP]
    assert levs == sorted(levs, reverse=True), (
        "止损放宽后杠杆没有单调变小：%r" % (list(zip(STOP_SWEEP, levs)),))
    assert len(set(round(v, 6) for v in levs)) == len(levs), (
        "有不同止损算出同一个杠杆 —— 又是常数路径")

    # 上限只是上限：0.21% 要 95.2x，而它是报单上限，不是「按上限开仓」的基准
    assert MAX_LEVERAGE >= LEV_AT_WIDE, (
        "上限 %.0fx 连 0.79%% 止损上算出来的 %.1fx 都盖不住 —— 那它就成了天花板"
        % (MAX_LEVERAGE, LEV_AT_WIDE))
    assert lev_wide < MAX_LEVERAGE, (
        "0.79%% 的 %.1fx 已经贴到上限 %.0fx —— 上限开始约束正常止损了"
        % (lev_wide, MAX_LEVERAGE))


def test_窄止损装不下20U时是保证金在说话而不是止损下限() -> None:
    """★ 0.21% 止损在 100U 权益上**装不下** 20U 风险 —— 拒单是对的。

    拒的理由是「保证金 + 最大亏损 <= 权益」（resolve_leverage 的 risk_fit），
    **不是**「止损太窄、有个下限兜底」。旧的 0.8% 下限会把这一笔悄悄改成
    0.8% 止损再放行 —— 那正是被删掉的那件事。
    """
    pl = resolve_leverage(RISK_USD, TIGHT_STOP_PCT, CAPITAL, MAX_LEVERAGE)
    assert not pl.ok, (
        "0.21%% 止损、20U 风险、100U 权益被判可行了（采用 %.4fx）—— "
        "保证金约束被绕过" % (pl.leverage,))
    assert "保证金" in pl.reason, pl.reason
    # 装得下的最大风险 = 本金 x x/(1+x)，x = 采用的杠杆 x 止损%
    usable = min(MAX_LEVERAGE, pl.safe_max)
    x = usable * TIGHT_STOP_PCT / 100.0
    risk_fit = CAPITAL * x / (1.0 + x)
    assert risk_fit < RISK_USD, (risk_fit, RISK_USD)
    assert 14.0 < risk_fit < 18.0, risk_fit
    # 一旦允许压风险，同一笔就能开出去（风险被压到上限，而不是止损被改宽）
    shrunk = resolve_leverage(RISK_USD, TIGHT_STOP_PCT, CAPITAL, MAX_LEVERAGE,
                              allow_shrink=True)
    assert shrunk.ok and shrunk.risk_capped
    assert shrunk.risk_usd == pytest.approx(risk_fit)
    assert shrunk.risk_usd < RISK_USD
    assert shrunk.leverage == pytest.approx(min(MAX_LEVERAGE, pl.safe_max))


# ----------------------------------- 3. 杠杆上限永远不成为约束（无天花板）
def test_杠杆上限在任何合法止损上都不成为约束() -> None:
    """★ 「没有安全天花板」的可执行表述。

    实际采用的杠杆 = min(上限, 爆仓安全上限)。在 0.34%~8% 这一段，
    爆仓安全上限最大也只有 74x（0.34% 那一档），止损越宽它越小，
    **始终小于上限** —— 所以上限永远是空的一格：改它不会让任何一笔
    仓位变大、风险变小。

    一旦这条失败，说明有人的改动让上限真的开始约束仓位了 ——
    那时的表现是「同一段结构，仓位被砍」，而不是报错。
    """
    for stop in STOP_SWEEP:
        pl = resolve_leverage(RISK_USD, stop, CAPITAL, MAX_LEVERAGE)
        assert pl.ok, "止损 %.3f%% 被判不可行：%s" % (stop, pl.reason)
        assert pl.leverage < MAX_LEVERAGE, (
            "止损 %.3f%% 上采用的杠杆 %r 撞到了上限 %r —— 上限开始约束仓位了"
            % (stop, pl.leverage, MAX_LEVERAGE))
        assert pl.leverage == pytest.approx(min(MAX_LEVERAGE,
                                               max_leverage_for_stop(stop)))
        # 风险没有被压小：20U 在这一段止损上都装得下
        assert pl.risk_usd == pytest.approx(RISK_USD), (
            "止损 %.3f%% 上风险被压成 %.4fU（应保持 %.1fU）"
            % (stop, pl.risk_usd, RISK_USD))
        assert not pl.risk_capped
        # 真的能落到下单口径：由推导杠杆构造的配置必须过 plan_position
        pp = plan_position(SizingConfig(leverage=pl.leverage), stop)
        assert pp.ok, "止损 %.3f%% 推导出 %.3fx 后仍被仓位闸拒绝：%r" % (
            stop, pl.leverage, pp.reasons)

    # 上限相对「最窄那一档算出来的杠杆」有多少余量 —— 这正是「天花板不存在」的度量。
    narrowest = required_leverage(RISK_USD, STOP_SWEEP[0], CAPITAL)
    assert MAX_LEVERAGE / narrowest > 1.15, (
        "上限 %.0fx / 最窄止损推出来的 %.1fx = %.3fx 余量 —— 上限开始贴边了"
        % (MAX_LEVERAGE, narrowest, MAX_LEVERAGE / narrowest))


def test_提高上限不多放出一格仓位() -> None:
    """把上限从 100 抬到交易所档位（125）后，每一笔的杠杆、名义仓位、保证金
    都必须**一模一样**。

    旧文件的「提杠杆换不来保证金效率」在旧口径下要算 22x vs 55x 的保证金；
    新口径下这句话变成了更强的形式：上限根本不参与计算，抬了也白抬。
    """
    for stop in STOP_SWEEP:
        a = resolve_leverage(RISK_USD, stop, CAPITAL, MAX_LEVERAGE)
        b = resolve_leverage(RISK_USD, stop, CAPITAL, 125.0)
        assert a.leverage == pytest.approx(b.leverage), (
            "止损 %.3f%%：上限 %gx 给 %.4fx、125x 给 %.4fx —— 上限参与定仓了"
            % (stop, MAX_LEVERAGE, a.leverage, b.leverage)
            % (stop, a.leverage, b.leverage))
        pa = plan_position(SizingConfig(leverage=a.leverage), stop)
        pb = plan_position(SizingConfig(leverage=b.leverage), stop)
        assert pa.notional == pytest.approx(pb.notional)
        assert pa.margin == pytest.approx(pb.margin)


# -------------------------- 4. 止损只由结构决定：没有下限，窄止损原样通过
def test_止损只由结构决定_窄止损不再被拉宽() -> None:
    """★★ 本次裁决的第二面：resolve_stop() 的候选里**没有下限项**。

    multipin_plan.resolve_stop() 的候选只有
    「近N根最大单根振幅 / 上一次买点附近极值 / 通道位」。
    0.21%~0.79% 的结构止损必须**原样**成为止损距离（于是杠杆跟着变高），
    而不是像 2026-12-14 早些时候那样被 0.8% 顶平。
    """
    entry = 100.0
    for tight in (0.05, 0.1, 0.21, 0.5, 0.79):
        stop, src = resolve_stop(entry, SIDE_UP, tight)
        dist_pct = (entry - stop) / entry * 100.0
        assert dist_pct == pytest.approx(tight), (
            "结构止损 %.3f%% 被改写了（实际 %.6f%%）—— 下限又回来了？"
            % (tight, dist_pct))
        assert src == "atr", "候选来源不是结构振幅：src=%r" % (src,)

    # 更宽的结构止损同样原样通过（候选里没有任何「上下限」）
    stop, src = resolve_stop(entry, SIDE_UP, 2.0)
    assert src == "atr" and (entry - stop) / entry * 100.0 == pytest.approx(2.0)

    # 三个候选都拿不到正距离 -> 明确报错，**不许**退回某个下限
    with pytest.raises(ValueError):
        resolve_stop(entry, SIDE_UP, 0.0)


def test_三个形态的自然止损原样通过() -> None:
    """形态自然止损（1.5% 一带）在 resolve_stop() 里必须逐位不变。

    这是旧文件「22x 不夹紧形态自然止损」那条意图在新口径下的延续：
    那时担心的是**上限**把止损夹窄（22x -> 1.6182%，55x -> 0.5273%）；
    现在上限不进入止损/定仓计算，下限也已删除 —— 结构说多宽就是多宽。
    """
    entry = 100.0
    for name, pct in NATURAL_STOP_PCT.items():
        stop, src = resolve_stop(entry, SIDE_UP, pct)
        assert src == "atr", "%s 的自然止损 %.3f%% 被改写了（src=%r）" % (
            name, pct, src)
        assert (entry - stop) / entry * 100.0 == pytest.approx(pct)


# ------------------------------------------ 5. 旧 22.9x 这个数的真实身份
def test_形态自然止损反解出的22点9倍是爆仓约束不是配置天花板() -> None:
    """旧文件通篇的 22.90x / 23.31x 是「爆仓距离 = 安全倍数 x 止损」反解出来的，
    不是任何一个配置值。它在新口径下的身份是**逐笔推导的实际杠杆**。

    留这条是因为那个数极易被误读成「当年的天花板」—— 它从来不是配置，
    当年被写进配置的是 22，而 22.90 是算出来的。现在连配置也只剩 100。
    """
    for stop in (1.547, 1.516):
        safe = max_leverage_for_stop(stop)
        pl = resolve_leverage(RISK_USD, stop, CAPITAL, MAX_LEVERAGE)
        assert pl.leverage == pytest.approx(safe), (
            "止损 %.3f%% 上采用的杠杆 %.4fx 不等于爆仓约束反解的 %.4fx"
            % (stop, pl.leverage, safe))
    assert max_leverage_for_stop(1.547) == pytest.approx(22.896, abs=5e-3)
    assert max_leverage_for_stop(1.516) == pytest.approx(23.310, abs=5e-3)

    # 配置里不许再有 22 —— 旧天花板必须真的从口径里消失
    for label, lev in (("constants.DEFAULT_MAX_LEVERAGE", C.DEFAULT_MAX_LEVERAGE),
                       ("TradingCfg.max_leverage", TradingCfg().max_leverage),
                       ("SizingConfig.leverage", SizingConfig().leverage)):
        assert lev == pytest.approx(MAX_LEVERAGE), (
            "%s = %r，不是裁决的 %.0fx（22x 的旧天花板回来了？）"
            % (label, lev, MAX_LEVERAGE))

    # 上限只要不小于「0.79% 上算出来的 25.3x」就永远够用 —— 新口径的最小充分条件。
    assert MAX_LEVERAGE >= LEV_AT_WIDE, (
        "上限 %.0fx 小于 0.79%% 止损上算出来的 %.1fx —— 这时它才第一次成为天花板"
        % (MAX_LEVERAGE, LEV_AT_WIDE))


# --------------------------------------- 6. 保证金只跟风险与止损有关
def test_保证金恒在上限之内且不随上限变化() -> None:
    """每笔保证金 = 名义 / 推导杠杆，在 0.34%~8% 的止损区间里稳定在 51~80U，
    恒低于配置页的 90% 上限（90U）。

    旧文件担心的「提高杠杆换保证金效率」在这台账户上不存在：
    保证金由风险预算决定（风险 / (杠杆 x 止损%)），把上限抬高不会让它变小。
    """
    cap_amount = _derive_default().margin_cap_amount
    assert cap_amount == pytest.approx(CAPITAL * 0.9)
    margins = []
    for stop in STOP_SWEEP:
        pl = resolve_leverage(RISK_USD, stop, CAPITAL, MAX_LEVERAGE)
        pp = plan_position(SizingConfig(leverage=pl.leverage), stop)
        assert pp.margin <= cap_amount + 1e-9, (
            "止损 %.3f%% 的保证金 %.2fU 超过上限 %.2fU" % (stop, pp.margin, cap_amount))
        margins.append(pp.margin)
    assert max(margins) < CAPITAL, (
        "有止损上的保证金吃掉了全部本金（%.2fU）" % max(margins))
    assert 50.0 < min(margins) and max(margins) < 80.0, (
        "保证金区间 %.2f~%.2fU 偏离预期 50~80U —— 定仓或安全倍数被动过"
        % (min(margins), max(margins)))
    # 止损越宽，保证金越小（不是越大）：因为名义仓位随止损缩小得更快
    assert margins[-1] < margins[0], (
        "止损放宽后保证金反而变大（%.2f -> %.2f）" % (margins[0], margins[-1]))


# -------------------------- 7. 安全倍数这道闸还在（旧文件第 4 条的继承人）
def test_止损永远先于爆仓_安全倍数仍然生效() -> None:
    """物理不变式：爆仓距离 >= 安全倍数 x 止损距离，所以止损单永远等得到。

    旧文件用「配置上限算出来的止损上限」验证这件事；新口径下配置上限不再
    决定止损，于是改成在**实际采用的杠杆**上验证 —— 这才是真正会成交的那一笔。
    安全倍数（policy.SAFETY_MULTIPLE = 2.5）一旦被调小或删掉，这条立刻红。
    """
    mmr = SizingConfig().maintenance_margin_rate
    m = SizingConfig().safety_multiple
    assert m == pytest.approx(2.5), "安全倍数被动过：%r" % (m,)
    for stop in STOP_SWEEP:
        pl = resolve_leverage(RISK_USD, stop, CAPITAL, MAX_LEVERAGE)
        liq_pct = (1.0 / pl.leverage - mmr) * 100.0
        assert liq_pct >= m * stop * (1.0 - 1e-9), (
            "止损 %.3f%% 上采用 %.4fx，爆仓距离只有 %.4f%%，"
            "不到安全倍数要求的 %.4f%% —— 会先爆后止"
            % (stop, pl.leverage, liq_pct, m * stop))


# --------------------------- 8. 代码里不许再有「把杠杆写死」的路径
#: 允许出现 leverage 数字字面量的地方（逐个说清为什么不算「把杠杆写死」）：
#:   · constants.DEFAULT_MAX_LEVERAGE —— 报单**上限**（唯一真源）
#:   · policy.EXCHANGE_MAX_LEVERAGE  —— 交易所**档位上限**
#:   · config.trend_leverage         —— 趋势策略的**现货 1x**：它不走风险定仓
#:     （EMA/SMA 交叉，固定 1x 有六年实测依据：1x 卡玛 0.61 > 1.5x 0.43 >
#:     2x 0.40，资金费按名义线性收）。它与「单笔风险 ÷ 止损距离」是两条路。
_ALLOWED_LEVERAGE_LITERALS = {
    "trading/constants.py": {"DEFAULT_MAX_LEVERAGE"},
    "trading/policy.py": {"EXCHANGE_MAX_LEVERAGE"},
    "config.py": {"trend_leverage"},
}

#: 0.0 = 「未计算/未设置」哨兵（例如 `risk.Plan.leverage = 0.0`），不是口径值。
_SENTINEL = 0.0


def _leverage_literal_assignments(ai_root):
    """扫 ai_trader/ 下「名字像杠杆、值却是数字字面量」的赋值。"""
    pat = re.compile(r"(?i)lever")
    hits = []
    for dirpath, dirnames, filenames in os.walk(ai_root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in sorted(filenames):
            if not fn.endswith(".py"):
                continue
            path = os.path.join(dirpath, fn)
            tree = ast.parse(io.open(path, encoding="utf-8").read(), filename=path)
            for node in ast.walk(tree):
                if isinstance(node, ast.AnnAssign) and node.value is not None:
                    name = getattr(node.target, "id", "")
                    value = node.value
                elif isinstance(node, ast.Assign) and len(node.targets) == 1:
                    name = getattr(node.targets[0], "id", "")
                    value = node.value
                else:
                    continue
                if not name or not pat.search(name):
                    continue
                if (isinstance(value, ast.Constant)
                        and isinstance(value.value, (int, float))
                        and not isinstance(value.value, bool)
                        and float(value.value) != _SENTINEL):
                    hits.append((os.path.relpath(path, ai_root).replace(os.sep, "/"),
                                 node.lineno, name, value.value))
    return hits


def test_代码里没有把杠杆写死的常量路径() -> None:
    """★ 「杠杆是算出来的结果」的反证：全 ai_trader/ 里没有第二处杠杆数字。

    只要哪个模块写 leverage = 25 / MAX_LEV = 55 这种字面量，
    它就会变成一条绕过「风险 ÷ 止损」的旁路 —— 这正是 22x 时代的事故形状。
    唯一允许的是两处**上限**（口径真源、交易所档位）和趋势策略的现货 1x，
    见 `_ALLOWED_LEVERAGE_LITERALS` 里逐条的说明。
    """
    ai_root = os.path.join(ROOT, "ai_trader")
    bad = []
    for rel, lineno, name, value in _leverage_literal_assignments(ai_root):
        if name in _ALLOWED_LEVERAGE_LITERALS.get(rel, set()):
            continue
        bad.append("ai_trader/%s:%d  %s = %r" % (rel, lineno, name, value))
    assert not bad, (
        "出现了一条把杠杆写死的常量路径（实际杠杆必须逐笔 = 风险% ÷ 止损%）：\n  "
        + "\n  ".join(bad))

    # 反证：扫描器不是空转 —— 上面那两个「上限」必须真的被它扫到
    found = {(rel, name) for rel, _ln, name, _v in
             _leverage_literal_assignments(ai_root)}
    assert ("trading/constants.py", "DEFAULT_MAX_LEVERAGE") in found
    assert ("trading/policy.py", "EXCHANGE_MAX_LEVERAGE") in found
