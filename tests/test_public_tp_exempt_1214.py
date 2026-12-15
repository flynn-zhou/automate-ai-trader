# -*- coding: utf-8 -*-
"""「公共止盈按 kind 豁免」的**端到端**守门（T-2026-12-14）。

## 要证明的命题

「5m 单根顺向振幅 600 点止盈」**不会**把 kind = "15m回调通道多" 的持仓平掉。

## 为什么需要这个文件

在这之前，这条豁免只有**单元级**证据：
`tests/test_chan_pb_long_1214.py` 断言 `policy.is_public_tp_exempt(KIND) is True`。
那只证明「判定函数对某个字符串返回 True」，不证明**任何一个调用点真的会问它**。

本仓库已经因为「读端存在、写端不存在」吃过一次事故（见 test_kind_plumbing_1214.py
开头：`p.get("kind")` 恒为 None，豁免从写下第一天起就没生效过）。同类缺陷的第二种
形状是「写端、读端都在，但调用点忘了问判定函数」—— 单元测试对这两种形状都无感。

所以这里走**真正的调用点**：`DecisionEngine._manage()`（engine.py:16319）。
它是系统仓（`self.pos`）的唯一持仓管理入口（`_step` 在 engine.py:5454 调用它），
里面 engine.py:16362 那一行就是豁免的消费者：

    _amp = None if _tp_exempt(p.get("kind")) else _pg_surge_tp(...)
    if _amp is not None:
        return await self._close("5m 单根顺向振幅 %.0f 点 ..." % _amp, ...)

## 三条测试的角色

* T1 正向：chan_pb 持仓 **不** 被平（豁免生效）；
* T2 反证：**只把 kind 抹掉**（None / 键缺失），其余输入逐字段相同 → 立刻被平，
  且原因串含「振幅」。这条证明 T1 不是空转：豁免一旦失效就变红；
* T3 表驱动：MPIN 豁免、空串与反包K 不豁免 —— 把「按 kind 查」钉成一张表，
  而不是只钉一个特例（防止有人写成「只认 chan_pb」的硬编码）。

## 模拟边界（守住「不测自己」）

* **不** mock `policy.is_public_tp_exempt` —— 它正是被测的判定入口；
* **不** mock `position_guard.surge_tp` —— 给一个假 feed，
  让 `feed.agg.current(300000)` 返回一根顺向 650 点的 5m 形成中 K 线，
  真实走一遍「取门槛 → amplitude_tp → 返回点数」；
* 只 mock 两处**副作用**：`_close`（记录是否被调用）与 feed（行情来源）。

## 输入为什么是这组数（每一处都在避险）

持仓：entry 60000 / stop 58000 / target 66000 / bars 1 / best 60000。
5m 形成中 K：o 60100 / h 60750 / l 60050 → 顺向振幅 = 60750 - max(60100, 60000)
= **650 点 ≥ 600**，`surge_tp` 必然返回非 None。

同时保证 `_manage` 里排在后面的其它出场分支**全部不成立**，否则「没平仓」会
被别的原因解释掉：
  · 止损 58000 没被穿过（l 60050）；
  · 目标 66000 没到（h 60750）；
  · 移动止损不启动：r_dist = 2000，trail_after_r(1.0)/breakeven_r(0.5) 都要
    800/1000 点浮盈，本轮 best-entry 只有 750 点；
  · ERM 保护位不激活：MFE = 750/2000 = 0.375R < 1.5R → protect_level 返回 None；
  · 时间熔断没到：bars 2 < 192。
"""
import asyncio
import ast
import os
import sys
import types
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from ai_trader.trading.engine import DecisionEngine
from ai_trader.trading.engine import _adopted_kind_apply
from ai_trader.trading.engine import _kind_from_fill_client_ids
from ai_trader.trading.engine import _slot_kind
from ai_trader.trading.engine import pending_client_id
from ai_trader.trading import chan_pb_long as CH
from ai_trader.trading import expectation
from ai_trader.trading import pending_plan as PP
from ai_trader.trading import policy
from ai_trader.trading import position_guard as PG

# ------------------------------------------------------------------ 输入
#: 5m 形成中那根（也是 3s 那根）的 OHLC。h - max(o, entry) = 650 >= 600。
_BAR_O = 60100.0
_BAR_H = 60750.0
_BAR_L = 60050.0
_BAR_C = 60600.0

_ENTRY = 60000.0
_STOP = 58000.0
_TARGET = 66000.0

#: 这组输入下 `surge_tp` 应该报出的顺向振幅（点）。
_EXPECTED_AMP = _BAR_H - max(_BAR_O, _ENTRY)
assert _EXPECTED_AMP == 650.0

#: 「没有这个键」的哨兵 —— 用来区分 `kind=None` 与「dict 里根本没有 kind」。
_MISSING = object()


class _Bar(object):
    """同时给 open/high/low 与 o/h/l 两套别名（真实 feed.Bar 与 _Bar 各用一套）。"""

    def __init__(self, o, h, l, c):
        self.open = self.o = float(o)
        self.high = self.h = float(h)
        self.low = self.l = float(l)
        self.close = self.c = float(c)


class _Feed(object):
    """只提供 `surge_tp` 需要的东西：`agg.current(300000)` → 形成中的 5m。"""

    src = "TEST"
    last_price = _BAR_C

    def __init__(self, o=_BAR_O, h=_BAR_H, l=_BAR_L, c=_BAR_C):
        self._bar = _Bar(o, h, l, c)
        self.agg = types.SimpleNamespace(current=self._cur)
        self.requested = []

    def _cur(self, interval_ms):
        self.requested.append(interval_ms)
        return self._bar


class _Tcfg(object):
    """只提供 `_manage` / 门槛解析真正会读的字段。

    ★ surge_amplitude_pts=600 是刻意的：让「600 点口径」由**配置**给出，
      而不是靠 policy 常量的默认值兜底 —— 顺带证明解析器真的读到了 tcfg。
    """

    symbol = "BTCUSDT"
    trail_after_r = 1.0
    breakeven_r = 0.5
    max_hold_bars = 192
    surge_amplitude_pts = 600.0
    surge_amplitude_pts_manual = 1100.0


def _pos(kind=_MISSING, **over):
    """按 engine.py:10736 那处 pos 构造的字段集合建一个系统仓（缺一不可的最小集）。"""
    p = {
        "side": "long", "qty": 0.05, "entry": _ENTRY,
        "stop": _STOP, "target": _TARGET,
        "entry_ts": 1_700_000_000_000, "bars": 1,
        "best": _ENTRY, "worst": _ENTRY, "trade_id": None,
        "max_hold_bars": 192, "open_reason": "挂单成交", "paper": 0,
        "origin": "system", "thesis_id": "th-chan-pb-1", "fee": 0.0,
    }
    if kind is not _MISSING:
        p["kind"] = kind
    p.update(over)
    return p


def _engine(pos, feed=None):
    """一个**真实** DecisionEngine 实例，但只把它需要的协作者装上。

    ★ 为什么不用 `DecisionEngine(cfg, feed, ex, tdb)`：那个构造函数要起库、起线程、
      还要一堆与本次判定无关的子系统；而 `_manage` 只读 `pos/tcfg/feed/_close`。
      用 `__new__` 建出来，跑的是**磁盘上那一份真实的 `_manage` 字节**，
      没有任何一行生产逻辑被复制到测试里 —— 这才是「走那个调用点」而不是「重写一遍」。
    """
    eng = DecisionEngine.__new__(DecisionEngine)
    eng.pos = pos
    eng.adopted_pos = None
    eng.feed = feed if feed is not None else _Feed()
    eng.tcfg = _Tcfg()
    # 唯一的副作用替身：记录「有没有请求平仓」以及原因串。
    eng._close = AsyncMock(return_value=True)
    return eng


def _drive(eng, price=_BAR_C):
    """推进一根 3s K 线（`bars_by_iv[3000][-1]` 是 `_manage` 的驱动源）。"""
    bar = _Bar(_BAR_O, _BAR_H, _BAR_L, _BAR_C)
    return asyncio.run(eng._manage(price, {3000: [bar]}))


def _close_reasons(eng):
    return [str(c.args[0]) for c in eng._close.await_args_list]


# ════════════════════════════════════════════════════════════════════
# 前提：这组输入真的会触发 650 点 —— 否则下面三条全部无意义
# ════════════════════════════════════════════════════════════════════

def test_harness_really_breaches_the_600pt_threshold():
    """守卫测试自身的有效性：假 feed 上的真实 `surge_tp` 必须报 650 点。

    ★ 这条不测生产代码，它测的是**测试工地**：如果哪天有人把 _BAR_H 改小、
      或者 `surge_tp` 的口径变了，这里先红 —— 而不是让 T1 以一个空转的
      原因「绿得漂亮」。
    """
    amp = PG.surge_tp(_Feed(), "long", _ENTRY, _Tcfg())
    assert amp == _EXPECTED_AMP, (
        "桩行情没有达到 600 点门槛（surge_tp 返回 %r），下面三条测试将全部空转" % (amp,))
    assert amp >= policy.surge_amplitude_pts(_Tcfg()), (
        "顺向振幅 %.1f 点低于门槛 %.1f 点" % (amp, policy.surge_amplitude_pts(_Tcfg())))
    # 判定函数的输入侧：chan_pb 确实在豁免名单里（这是 T1 的前提，不是 T1 本身）
    assert CH.KIND == "15m回调通道多" == PP.KIND_CHAN_PB
    assert policy.is_public_tp_exempt(CH.KIND) is True


# ════════════════════════════════════════════════════════════════════
# T1 · 正向：chan_pb 持仓不被 600 点止盈平掉
# ════════════════════════════════════════════════════════════════════

def test_t1_chan_pb_position_is_not_closed_by_surge_tp():
    """kind = "15m回调通道多" 时，走到 `_manage` 的振幅止盈分支也不许平仓。

    ★ 断言的是「`_close` 一次都没被 await」——不是返回值的真假。
      返回值 False 可能来自「没仓」「没 bar」等无数种早退，
      而 `_close` 的调用次数只有一个含义。
    """
    eng = _engine(_pos(kind=CH.KIND))

    closed = _drive(eng)

    assert eng._close.await_count == 0, (
        "chan_pb 持仓被公共止盈平掉了！原因串：%s\n"
        "这条策略的右尾是它唯一的利润来源（研究：80%% 的单被止损结束，"
        "正收益集中在少数几笔），600 点尖峰止盈会把它砍掉 —— 见 policy.py:249 那段裁决"
        % _close_reasons(eng))
    assert closed is False
    # 证明 `_manage` 的**函数体真的跑到了振幅那一段之后**，而不是在开头就返回：
    # bars 自增发生在函数第 4 行，而振幅判定在它之后。
    assert eng.pos["bars"] == 2, "没有走到 _manage 的函数体（bars 未自增），测试是空转的"
    assert eng.pos["kind"] == CH.KIND
    # ★★ 最有说服力的一条：豁免是**短路**（`None if _tp_exempt(...) else surge_tp(...)`），
    #   所以此时连 5m 行情都没被问过。与 T2 的 "feed 被问过一次" 恰好互为镜像：
    #   同一组行情、同一个 bars 自增，唯一差别是 feed 有没有被读 —— 那就是豁免生效的形状。
    assert eng.feed.requested == [], (
        "豁免没生效：surge_tp 被调用了（feed 被问 %r），只是这次没达到门槛"
        % (eng.feed.requested,))


# ════════════════════════════════════════════════════════════════════
# T2 · 反证：kind 丢了就会出事（本文件最重要的一条）
# ════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("kind_value", [None, _MISSING],
                         ids=["kind=None", "kind-key-missing"])
def test_t2_losing_kind_makes_the_same_position_get_closed(kind_value):
    """除 kind 外逐字段相同 → 立刻被 650 点止盈平掉，原因串含「振幅」。

    ★ `kind=None` 是「有人把读端写成了 p.get("knd") / pos 重建时漏了字段」；
      `kind` 键缺失是「pos 的构造点少写一行」（本仓库真实发生过的那种）。
      两种都必须红 —— 豁免的失效方向是**多平一笔仓**，不会报错。
    """
    pos = _pos(kind=kind_value)
    if kind_value is _MISSING:
        assert "kind" not in pos
    eng = _engine(pos)

    _drive(eng)

    assert eng._close.await_count == 1, (
        "kind=%r 时应当被振幅止盈平掉（豁免不适用），实际 _close 调用 %d 次：%s"
        % (kind_value, eng._close.await_count, _close_reasons(eng)))
    reason = _close_reasons(eng)[0]
    assert "振幅" in reason, "平仓原因不是振幅止盈：%r" % (reason,)
    assert "650" in reason, (
        "原因串里的振幅不是这组输入算出的 650 点：%r" % (reason,))
    # 与 T1 互为镜像：不豁免时 5m 行情**被真的读过一次**（300000ms）——
    # 证明两边的差别只有「有没有问豁免」，不是「有没有走到那段代码」。
    assert eng.feed.requested == [300000]
    # 平的是市价（price），不是挂单价 —— 与调用点一致，证明走的就是 16366 那一段
    assert eng._close.await_args.args[1] == pytest.approx(_BAR_C)
    assert eng._close.await_args.args[2] == pytest.approx(_BAR_C)


# ════════════════════════════════════════════════════════════════════
# T3 · 表驱动：豁免按 kind 查，不是「只认 chan_pb」的硬编码
# ════════════════════════════════════════════════════════════════════

#: (kind, 期望是否豁免, 说明)
_EXEMPT_TABLE = [
    (CH.KIND,               True,  "15m回调通道多（本轮的接线目标）"),
    (PP.KIND_MPIN,          True,  "多针吞没通道回踩限价单（历史载体）"),
    ("",                    False, "空串：人工仓/接管仓的口径，一律不豁免"),
    ("15m反包K",            False, "其它形态：不豁免（严禁偷偷放宽成『全体豁免』）"),
]


@pytest.mark.parametrize("kind,exempt,why", _EXEMPT_TABLE,
                         ids=[k or "<empty>" for k, _, _ in _EXEMPT_TABLE])
def test_t3_exemption_is_a_table_lookup_over_kind(kind, exempt, why):
    """同一组行情输入，只换 kind：豁免的平不掉，不豁免的必须平。

    ★ 这条把「按 kind 查」钉成表。若有人为了修某个 bug 把豁免写成
      `if kind == KIND_CHAN_PB`，MPIN 那一行会立刻红；
      若有人写成「无条件豁免」，后两行会红。
    """
    eng = _engine(_pos(kind=kind))

    _drive(eng)

    if exempt:
        assert eng._close.await_count == 0, (
            "kind=%r（%s）应豁免公共止盈，实际被平：%s"
            % (kind, why, _close_reasons(eng)))
    else:
        assert eng._close.await_count == 1, (
            "kind=%r（%s）不应豁免，实际 _close 调用 %d 次：%s"
            % (kind, why, eng._close.await_count, _close_reasons(eng)))
        assert "振幅" in _close_reasons(eng)[0]


# ════════════════════════════════════════════════════════════════════
# T4 / T5 · 接管仓那条路径（engine.py:7505）同样必须按 kind 问豁免
# ════════════════════════════════════════════════════════════════════
#
# 为什么单独一截：T1-T3 走的是**系统仓**入口 `_manage`（engine.py:16319）。
# 接管仓（`_step_adopted_exit`）是**另一条**入场路径，它传的是 manual=True,
# 门槛来自 policy.SURGE_AMPLITUDE_PTS_MANUAL（1100 点），而且 2026-12-13 那次
# 复核还留了一句「接管仓按构造不可能出现策略仓」的错误注释 —— 于是它在
# 修复前**根本不查 kind**。
#
# 失效是真实可达的：engine.py:4561-4563「实测 18 笔 donchian 系统仓就是这么
# 被误标成人工的」、engine.py:4262「11-20 自检单成交没落账，就是这么被接管的」。

#: 接管仓的 5m 形成中 K：顺向 1250 点 —— 同时高于两把尺子
#: （系统 600 / 人工 1100）。用 650 点那根会让 T4 空转：
#: 650 < 1100，不豁免也不会平仓，测试会以错误的原因绿掉。
_AD_BAR_O = 60100.0
_AD_BAR_H = 61350.0
_AD_BAR_L = 60050.0
_AD_BAR_C = 61200.0
_AD_AMP = _AD_BAR_H - max(_AD_BAR_O, _ENTRY)
assert _AD_AMP == 1250.0

#: 接管锚点 / 15m K 的时间戳（必须 >= entry_ts，否则 `_adopted_bars` 过滤成空表）
_TS = 1_700_000_000_000
_TS_15M = _TS + 900_000

#: T6 用的计划 id（形状与生产一致：形态|方向|ts|价）
_TID = "15m回调通道多|up|1700000000000|60000.0000"


class _BarTS(_Bar):
    """带 `open_time` 的 K 线。真实 `feed.Bar` 用的就是这个名字（见 _bar_ts）。"""

    def __init__(self, o, h, l, c, open_time=0):
        _Bar.__init__(self, o, h, l, c)
        self.open_time = int(open_time)


def _adopted_pos(kind=_MISSING, **over):
    """接管仓槽（`self.adopted_pos` 的形状见 engine.py:4755 那段构造）。"""
    p = {
        "side": "long", "qty": 0.05, "entry": _ENTRY,
        "stop": _STOP, "target": 0.0, "entry_ts": _TS,
        "bars": 0, "best": _ENTRY, "worst": _ENTRY, "trade_id": None,
        "max_hold_bars": 10 ** 9, "open_reason": "实盘对账接管", "paper": 0,
        "origin": "system", "fee": 0.0,
        "lots": [{"qty": 0.05, "entry": _ENTRY, "ts": _TS, "fee": 0.0}],
    }
    if kind is not _MISSING:
        p["kind"] = kind
    p.update(over)
    return p


def _guard_hold():
    """守卫眼里的同一笔仓：缓冲 5.0 倍（>= 2.5），止损未破，目标未到 -> HOLD。"""
    return PG.GuardPosition(
        symbol="BTCUSDT", direction="long", avg_entry=_ENTRY, qty=0.05,
        stop_price=_STOP, liq_price=50000.0, target_price=_TARGET,
        initial_risk=100.0)


def _adopted_engine(kind, feed=None):
    """真实 DecisionEngine，但只装上 `_step_adopted_exit` 需要的协作者。

    ★ mock 的只有**与本次判定无关的协作者**：守卫视图（要交易所爆仓价）、
      保护单同步（要交易所）、ERM 保护位（另一条规则）、决策行落库。
      被测的两处 — `policy.is_public_tp_exempt` 与 `position_guard.surge_tp` —
      一律**不 mock**，走磁盘上那一份真实实现。
    """
    eng = DecisionEngine.__new__(DecisionEngine)
    eng.pos = None
    eng.adopted_pos = _adopted_pos(kind=kind)
    eng.feed = (feed if feed is not None
                else _Feed(_AD_BAR_O, _AD_BAR_H, _AD_BAR_L, _AD_BAR_C))
    eng.tcfg = _Tcfg()
    eng.tcfg.qty_step = 0.001
    eng._adopted_close = AsyncMock(return_value=True)
    eng._guard_position_for_adopted = AsyncMock(return_value=_guard_hold())
    eng._sync_adopted_stop_order = AsyncMock()
    eng._erm_protect_should_exit = AsyncMock(return_value=False)
    eng._log_decision = MagicMock()
    eng.db = types.SimpleNamespace(log_risk=lambda *a, **k: None)
    return eng


def _drive_adopted(eng, price=_AD_BAR_C):
    """推进一拍接管仓出场管理（entry 是 b15，喂的是「接管之后」的 15m）。"""
    b15 = [_BarTS(60000.0, 60600.0, 59900.0, 60500.0, open_time=_TS_15M)]
    bar3 = _Bar(_AD_BAR_O, _AD_BAR_H, _AD_BAR_L, _AD_BAR_C)
    return asyncio.run(eng._step_adopted_exit({3000: [bar3]}, b15, price, _TS_15M))


def test_harness_adopted_amplitude_breaches_the_manual_1100pt_threshold():
    """工地自检：假 feed 上真实 `surge_tp(manual=True)` 报 1250 点 ≥ 1100。

    ★ 没有这一条，T5 可能以「本来就没达到门槛」为由绿掉 ——
      而它要证明的恰恰是「不豁免时会被 1100 点尺子平掉」。
    """
    amp = PG.surge_tp(_Feed(_AD_BAR_O, _AD_BAR_H, _AD_BAR_L, _AD_BAR_C),
                      "long", _ENTRY, _Tcfg(), manual=True)
    assert amp == _AD_AMP, (
        "接管仓尺子下顺向振幅算不出来（surge_tp 返回 %r），T4/T5 将空转" % (amp,))
    assert amp >= policy.surge_amplitude_pts_manual(_Tcfg())
    assert policy.surge_amplitude_pts_manual(_Tcfg()) > policy.surge_amplitude_pts(_Tcfg())


def test_t4_adopted_chan_pb_position_is_not_closed_by_manual_amplitude_tp():
    """T4 · 接管仓 kind=15m回调通道多 → 1250 点（≥1100）也不许把它平掉。

    ★ 断言「`_adopted_close` 一次都没被 await」：那是这条路径**唯一**的平仓动作。
    ★ 另外断言 5m（300000ms）**没被读过** —— 豁免是短路写法
      （None if _tp_exempt(kind) else surge_tp(...)），与 T1 的形状一致。
    """
    eng = _adopted_engine(kind=CH.KIND)

    _drive_adopted(eng)

    assert eng._adopted_close.await_count == 0, (
        "接管仓 kind=%r 被 1100 点公共止盈平掉了！仓位：%r"
        % (CH.KIND, eng.adopted_pos))
    assert 300000 not in eng.feed.requested, (
        "豁免没生效：surge_tp 被调用了（feed 被问 %r）"
        % (eng.feed.requested,))
    # 证明真的走过了振幅那一段之后（而不是在入口/守卫取视图处早退）：
    # `_sync_adopted_stop_order` 只在守卫判 HOLD 的 is_noop 分支里调用。
    assert eng._sync_adopted_stop_order.await_count == 1, (
        "没有走到守卫之后的持有分支，T4 可能是空转（守卫视图/早退）")
    assert eng.adopted_pos["kind"] == CH.KIND


def test_t5_adopted_manual_position_is_still_closed_by_manual_amplitude_tp():
    """T5 · 反证：kind 为空的**真人工单**照旧被 1100 点振幅止盈平掉。

    ★ 这条是 T4 的反向证据：同一组行情、同一个入口、同一份守卫视图，
      唯一差别是 kind 空 —— 如果 T4 也走到这里而没平，说明豁免真的在起作用；
      如果这一条平不掉，说明 7505 那段整个是死路，T4 的「没平」毫无意义。
    """
    eng = _adopted_engine(kind="")

    _drive_adopted(eng)

    assert eng._adopted_close.await_count == 1, (
        "kind 为空（人工单）时必须照旧按 1100 点尺子平仓，实际调用 %d 次"
        % (eng._adopted_close.await_count,))
    reason = str(eng._adopted_close.await_args.args[3])
    assert "振幅" in reason, "平仓原因不是振幅止盈：%r" % (reason,)
    assert "1250" in reason, "原因串里的振幅不是这组输入算出的 1250 点：%r" % (reason,)
    # 与 T4 互为镜像：不豁免时 5m 行情**被真的读过一次**。
    assert 300000 in eng.feed.requested


# ════════════════════════════════════════════════════════════════════
# T6 · 归因写入：能归因才写 kind，归不出来留空（不许默认值）
# ════════════════════════════════════════════════════════════════════

def test_t6_kind_is_written_only_when_the_delta_is_attributable():
    """T6 · 接管仓的 kind 只从**证据**来：成交 client_id → 计划 → kind。

    ★ 为什么这条必须独立存在：T4 假设 adopted_pos 里已经有 kind。
      而「kind 怎么进到 adopted_pos 里」是这次修复的另一半（对账归因），
      没有它，T4 只是把一个手工填进去的字段读出来而已。
    ★ 反例（归不出来）比正例更重要：补一个默认 kind = 把人工单伪装成策略单，
      后果是人工单不再被 1100 点止盈管（该平的不平），且连亏阈值也跟着变。
    """
    eng = DecisionEngine.__new__(DecisionEngine)
    eng.pending = types.SimpleNamespace(
        recent=lambda limit: [
            {"thesis_id": _TID, "kind": CH.KIND},
            {"thesis_id": "别的形态|up|1700000000000|1.0", "kind": "15m反包K"},
        ])

    # ---- 正例：成交的 client_id 精确反推到计划，拿到那条计划的 kind
    cid = pending_client_id(_TID)
    assert eng._kind_of_client_id(cid) == CH.KIND
    assert _kind_from_fill_client_ids(
        [{"client_id": cid, "qty": 0.05}], eng._kind_of_client_id) == CH.KIND

    # ---- 写进槽：能归因时 kind 被真的写进去（dict 形状，生产用的就是这个）
    slot = {}
    assert _adopted_kind_apply(slot, CH.KIND) == CH.KIND
    assert slot["kind"] == CH.KIND
    assert _slot_kind(slot) == CH.KIND

    # ---- 反例 ①：陌生 client_id（像我们的单，但反推不出任何计划）
    assert eng._kind_of_client_id("AI-pend-0123456789abcdef") == ""
    assert _kind_from_fill_client_ids(
        [{"client_id": "AI-pend-0123456789abcdef"}],
        eng._kind_of_client_id) == ""

    # ---- 反例 ②：没有成交 / 成交没有 client_id（人工单的常态）
    assert _kind_from_fill_client_ids([], eng._kind_of_client_id) == ""
    assert _kind_from_fill_client_ids(
        [{"client_id": None}, {"client_id": ""}], eng._kind_of_client_id) == ""

    # ---- 反例 ③：读不到计划库（没有 pending 存储）
    bare = DecisionEngine.__new__(DecisionEngine)
    assert bare._kind_of_client_id(cid) == ""

    # ---- 反例 ④：归不出来时**一个字段都不许写**（没有默认 kind 这回事）
    slot2 = {}
    assert _adopted_kind_apply(slot2, "") == ""
    assert _adopted_kind_apply(slot2, None) == ""
    assert "kind" not in slot2, (
        "归不出形态时给接管仓写了 kind —— 人工单被伪装成策略单：%r" % (slot2,))

    # ---- 两种槽形状都要能读（dict / 对象）
    obj = types.SimpleNamespace(kind=CH.KIND)
    assert _slot_kind(obj) == CH.KIND
    assert _slot_kind(types.SimpleNamespace()) == ""
    assert _slot_kind(None) == ""
    assert _slot_kind({"kind": None}) == ""
    _adopted_kind_apply(obj, "")
    assert obj.kind == CH.KIND, "空 kind 不许覆盖已有的归属（那是丢证据）"


# ════════════════════════════════════════════════════════════════════
# T7 / T8 · 接管仓的 **ERM 保护位** 同样必须按 kind 豁免（2026-12-15 方案 A）
# ════════════════════════════════════════════════════════════════════
#
# 为什么单独一截：T4/T5 只覆盖了 _step_adopted_exit 里的**第一处**公共出场
# （5m 单根顺向振幅止盈）。同一条函数里还有**第二处** —— _erm_protect_should_exit
# 的保护位判定，它在 plan.is_noop 那一支里，判到了就 _adopted_close 全平。
# 2026-12-15 之前那一处**完全没有问 kind**：只要有仓、只要保护位被触及就平，
# 无论是人工单还是策略仓 —— 那正是「公共盈利出场砍掉右尾」的第二个入口。
#
# 用户 2026-12-15 裁决：「新策略止盈时只能用它自己的专属出场」。
# ERM 严格说不是「止盈」而是「保护位」，但它会**替策略自己的专属出场做决定**，
# 所以按同一条口径处理：复用同一个 _tp_exempt，不新开第二个判定函数。
#
# ★ 这两条**不 mock** _erm_protect_should_exit —— 走磁盘上那份真实实现。
#   于是「豁免生效」有第二个独立证据：真实函数一旦跑过，就会在持仓对象上
#   留下 _erm_protect（棘轮位）与 _erm_mfe_r；判到了还会留 _erm_reason。
#   三者都不存在 = 它压根没被调用（短路发生在 ERM 计算之前）。

#: 持仓期间到达过的极端价：MFE = (64000-60000)/2000 = **2.0R** >= 激活线 1.5R。
_ERM_BEST = 64000.0
#: 于是保护位 = best - 0.5R = 64000 - 1000 = **63000**（见 expectation.protect_level）。
_ERM_LEVEL = _ERM_BEST - expectation.TRAIL_GIVEBACK_R * (_ENTRY - _STOP)
assert _ERM_LEVEL == 63000.0


def _adopted_engine_real_erm(kind, feed=None):
    """与 _adopted_engine 相同，但 **不 mock** _erm_protect_should_exit。

    ★ __new__ 出来的实例上没有同名属性 -> 直接落回类上那份真实方法，
      生产字节一行不改，测试里也没有第二份 ERM 实现。
    """
    eng = _adopted_engine(kind=kind, feed=feed)
    del eng._erm_protect_should_exit          # 撤掉 T4/T5 用的那个替身
    # 实例上不再有替身 -> 属性查找落到类上那份真实方法（不是 hasattr：类上当然有）。
    assert "_erm_protect_should_exit" not in eng.__dict__
    assert eng._erm_protect_should_exit.__func__ is \
        DecisionEngine._erm_protect_should_exit
    return eng


def test_harness_erm_protect_level_is_really_breached():
    """工地自检：这组输入的**真实** ERM 保护位会被现价触及，且别处不会平仓。

    ★ 没有这一条，T7 的「没平」可以来自「保护位本来就没到」，
      而 T8 的「平了」可以来自任何别的原因 —— 两条都会以错误的原因绿/红。
    """
    assert expectation.protect_level("long", _ENTRY, _STOP, _ERM_BEST) == _ERM_LEVEL
    assert (_ERM_BEST - _ENTRY) / (_ENTRY - _STOP) >= expectation.TRAIL_ACTIVATE_R
    assert expectation.protect_hit("long", _ERM_LEVEL, _AD_BAR_C) is True, (
        "现价 %.2f 没有跌破保护位 %.2f，T7/T8 会空转" % (_AD_BAR_C, _ERM_LEVEL))
    # 同一组行情下振幅止盈**不成立**（650 点 < 人工尺子 1100 点）：
    # 这样 T8 的平仓原因只可能是 ERM，绝不会是振幅（两处公共出场不互相解释）。
    _amp = PG.surge_tp(_Feed(_BAR_O, _BAR_H, _BAR_L, _BAR_C), "long", _ENTRY,
                       _Tcfg(), manual=True)
    assert _amp is None, (
        "这些测试要用 650 点那根（< 1100），实际 surge_tp 返回 %r —— 振幅止盈会抢先平仓"
        % (_amp,))


def test_t7_adopted_chan_pb_position_is_not_closed_by_erm_protect():
    """T7 · 接管仓 kind=15m回调通道多、价格已跌破 ERM 保护位 -> **不许平仓**。

    ★ 断言三件事，缺一不可：
      ① _adopted_close 一次都没被 await（这条路径唯一的平仓动作）；
      ② 真实 ERM 函数**没有留下任何痕迹**（_erm_protect / _erm_mfe_r / _erm_reason
         都不存在）—— 这是「短路发生在 ERM 计算之前」的直接证据，不是靠返回值猜的；
      ③ 真的走到了守卫之后的持有分支（_sync_adopted_stop_order 恰好一次），
         否则「没平」可能只是函数在入口就返回了。
    """
    eng = _adopted_engine_real_erm(
        kind=CH.KIND, feed=_Feed(_BAR_O, _BAR_H, _BAR_L, _BAR_C))
    eng.adopted_pos["best"] = _ERM_BEST

    _drive_adopted(eng)

    assert eng._adopted_close.await_count == 0, (
        "接管仓 kind=%r 被 ERM 保护位平掉了！原因串：%s\n"
        "用户 2026-12-15 裁决：新策略止盈只能用专属出场，"
        "ERM 保护位也是公共出场 —— 应按 kind 豁免（方案 A）"
        % (CH.KIND,
           [str(c.args[3]) for c in eng._adopted_close.await_args_list]))
    for _trace in ("_erm_protect", "_erm_mfe_r", "_erm_reason"):
        assert _trace not in eng.adopted_pos, (
            "豁免没有短路：真实 ERM 已经把 %s 写进持仓对象了（%r）"
            % (_trace, eng.adopted_pos.get(_trace)))
    assert eng._sync_adopted_stop_order.await_count == 1, (
        "没有走到守卫之后的持有分支，T7 可能是空转（守卫视图/早退）")
    assert eng.adopted_pos["kind"] == CH.KIND
    assert eng.adopted_pos["best"] == _ERM_BEST, (
        "持仓的 best 被改动了（%r），保护位就不是这组输入算出的 63000"
        % (eng.adopted_pos["best"],))


def test_t8_losing_kind_makes_erm_close_the_same_position():
    """T8 · 反证：同一组行情、kind 为空（真人工单）-> **必须被 ERM 平掉**。

    ★ 与 T7 互为镜像，唯一差别是 kind。理由是这条豁免的失效方向：
      kind 一旦丢了（读端写错 / 槽重建漏字段），策略仓会被当成人工单，
      于是保护位照平 —— 不报错、不告警，只是右尾被砍掉。
    ★ 理由串的特征来自生产代码：pos.get("_erm_reason") or expectation.PROTECT_REASON，
      而真实命中时 _erm_reason 一定是「protect_trail_XR（保护位 P，MFE 曾达 MR）」；
      所以断言这几个特征（PROTECT_REASON / 保护位 / 保护位价）就够了 ——
      不钉 MFE 的小数位，那是日志格式，不是本裁决的内容。
    """
    eng = _adopted_engine_real_erm(
        kind="", feed=_Feed(_BAR_O, _BAR_H, _BAR_L, _BAR_C))
    eng.adopted_pos["best"] = _ERM_BEST

    _drive_adopted(eng)

    assert eng._adopted_close.await_count == 1, (
        "kind 为空（人工单）时必须照旧被 ERM 保护位平仓，实际调用 %d 次：%s"
        % (eng._adopted_close.await_count,
           [str(c.args[3]) for c in eng._adopted_close.await_args_list]))
    reason = str(eng._adopted_close.await_args.args[3])
    assert expectation.PROTECT_REASON in reason, (
        "平仓原因不是 ERM 保护位（少了 %r）：%r"
        % (expectation.PROTECT_REASON, reason))
    assert "保护位" in reason, "平仓原因不是 ERM 保护位：%r" % (reason,)
    assert "63000" in reason, (
        "原因串里的保护位不是这组输入算出的 %.2f：%r" % (_ERM_LEVEL, reason))
    # 与 T7 互为镜像：不豁免时真实 ERM **真的算过**（棘轮位落在持仓对象上）。
    assert eng.adopted_pos.get("_erm_protect") == pytest.approx(_ERM_LEVEL)
    assert eng._sync_adopted_stop_order.await_count == 0, (
        "已经全平了还在同步保护单 —— 调用点顺序变了？")


# ════════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════════
# T10 / T11 · **系统仓**那条路径（engine.py:16621）同样必须按 kind 问豁免
# ════════════════════════════════════════════════════════════════════
#
# 为什么单独一截：T7/T8 覆盖的是**接管仓**入口 `_step_adopted_exit`。系统仓走的是
# `_manage`（engine.py:16538），它同一位置也有一处 ERM 保护位判定（engine.py:16621）。
# 2026-12-15 第二轮之前那一处**完全是裸的** —— 于是「新策略只用专属出场」在系统仓
# 这半边一直是空话（注释放着，代码没查 kind）。T9 的白名单当时把它登记在案，
# 本轮补上守卫后那条白名单条目必须删掉（否则 T9 会报「白名单过期」）。
#
# ★ 与 T7/T8 的**唯一**差别是持仓形状：系统仓传的是 dict `p`，所以生产代码用
#   `p.get("kind")`；接管仓传的是槽 `pos`，用 `_slot_kind(pos)`。
#   这两条走真实 `_manage` 字节，也**不 mock** `is_public_tp_exempt` 与
#   `_erm_protect_should_exit` —— 同样靠「真实 ERM 有没有留下痕迹」做交叉证据。

#: 系统仓这条路径的 5m 形成中 K：顺向振幅 = 60450 - max(60100, 60000) = **350 点**。
#: ★ 为什么不能沿用 T1 那根 650 点的：系统仓的门槛是 600（T1 要跨的正是它），
#:   650 点会**先**命中「5m 单根顺向振幅止盈」并 return，T11 的平仓原因就变成
#:   「振幅」而不是「保护位」，T10/T11 会以错误的原因绿/红。接管仓那截之所以
#:   能用 650 点，是因为它的门槛是 1100 —— 同一根 K 在两把尺子下含义不同。
_SYS_BAR_O = 60100.0
_SYS_BAR_H = 60450.0
_SYS_BAR_L = 60050.0
_SYS_BAR_C = 60400.0
_SYS_AMP = _SYS_BAR_H - max(_SYS_BAR_O, _ENTRY)
assert _SYS_AMP == 350.0


def _erm_system_engine(kind, feed=None):
    """系统仓路径 + **真实** `_erm_protect_should_exit`（T1-T3 用的也是真实方法）。

    ★ `_engine()` 本来就只装协作者、不装 ERM 替身（与 `_adopted_engine` 相反），
      这里再断言一次，防止哪天有人图省事往 `_engine` 里塞一个替身 ——
      那样 T10 的「没平」与 T11 的「平了」都会变成自证。
    ★ 另外钉住 ERM 激活所需的两个状态字段（说明见 T11 的 docstring）：
      best = 64000（MFE 2.0R ≥ 激活线 1.5R）、stop0 = 58000（R 的原始锚点）。
    """
    eng = _engine(
        _pos(kind=kind, best=_ERM_BEST, stop0=_STOP),
        feed=(feed if feed is not None
              else _Feed(_SYS_BAR_O, _SYS_BAR_H, _SYS_BAR_L, _SYS_BAR_C)))
    assert "_erm_protect_should_exit" not in eng.__dict__
    assert eng._erm_protect_should_exit.__func__ is \
        DecisionEngine._erm_protect_should_exit
    return eng


def test_harness_system_path_erm_is_breached_but_amplitude_tp_is_not():
    """工地自检：这组输入下 ①保护位真的被现价触及；②振幅止盈**不会**抢先平仓。

    ★ ② 是系统仓特有的陷阱（接管仓的尺子是 1100，系统仓是 600）：没有这一条，
      T11 可能以「振幅止盈抢先把仓平了」绿掉 —— 那时它证明的不是 ERM 的豁免。
    """
    assert expectation.protect_level("long", _ENTRY, _STOP, _ERM_BEST) == _ERM_LEVEL
    assert expectation.protect_level("long", _ENTRY, _STOP, _ERM_BEST) == 63000.0
    assert expectation.protect_hit("long", _ERM_LEVEL, _BAR_C) is True, (
        "驱动价 %.2f 没有跌破保护位 %.2f，T10/T11 会空转" % (_BAR_C, _ERM_LEVEL))
    _amp = PG.surge_tp(_Feed(_SYS_BAR_O, _SYS_BAR_H, _SYS_BAR_L, _SYS_BAR_C),
                       "long", _ENTRY, _Tcfg())
    assert _amp is None, (
        "系统仓尺子（600 点）下这根 K 报出了 %r —— 振幅止盈会抢在 ERM 之前平仓，"
        "T10/T11 必须以 350 点那根为准" % (_amp,))
    assert _SYS_AMP < policy.surge_amplitude_pts(_Tcfg()), (
        "这组 K 线没落在系统门槛之下（%.1f vs %.1f）"
        % (_SYS_AMP, policy.surge_amplitude_pts(_Tcfg())))


def test_t10_system_chan_pb_position_is_not_closed_by_erm_protect():
    """T10 · 系统仓 kind=15m回调通道多、MFE 2.0R、现价跌破保护位 -> **不许平仓**。

    ★ 断言四件事，缺一不可：
      ① `_close` 一次都没被 await（系统仓路径唯一的平仓动作）；
      ② 真实 ERM **没有留下任何痕迹**（_erm_protect / _erm_mfe_r / _erm_reason
         都不存在）—— 这是「短路发生在 ERM 计算之前」的直接证据，不是靠返回值猜的；
      ③ 真的走到了振幅止盈那一段**之后**（bars 自增到 2、移动止损把 stop 抬到
         63000），否则「没平」可能只是函数在更早的分支就 return 了；
      ④ 5m 行情**没被读过** —— 豁免是短路写法，与 T2 的「被读过一次」互为镜像。
    """
    eng = _erm_system_engine(kind=CH.KIND)

    closed = _drive(eng)

    assert eng._close.await_count == 0, (
        "系统仓 kind=%r 被 ERM 保护位平掉了！原因串：%s\n"
        "用户 2026-12-15 裁决：新策略止盈只能用专属出场 —— 系统仓这半边也必须豁免"
        % (CH.KIND, _close_reasons(eng)))
    for _trace in ("_erm_protect", "_erm_mfe_r", "_erm_reason"):
        assert _trace not in eng.pos, (
            "豁免没有短路：真实 ERM 已经把 %s 写进持仓对象了（%r）"
            % (_trace, eng.pos.get(_trace)))
    assert closed is False
    assert eng.pos["bars"] == 2, "没有走到 _manage 的函数体（bars 未自增），测试是空转的"
    # ★ 这个 63000 是 _manage 的**移动止损**（engine.py:16561，best - 0.5R），
    #   与保护位 63000 数值相同纯属同源（都从同一个极值退 0.5R）—— 它证明的是
    #   「函数体跑过了止损/振幅/止盈/超时四段」，不是「ERM 写过东西」
    #   （上面已断言 _erm_protect 不存在）。
    assert eng.pos["stop"] == pytest.approx(_ERM_LEVEL)
    assert eng.feed.requested == [], (
        "豁免没生效：surge_tp 被调用了（feed 被问 %r），只是这次没达到门槛"
        % (eng.feed.requested,))
    assert eng.pos["kind"] == CH.KIND


@pytest.mark.parametrize("kind_value", ["", None, _MISSING],
                         ids=["kind-empty", "kind=None", "kind-key-missing"])
def test_t11_losing_kind_makes_erm_close_the_system_position(kind_value):
    """T11 · 反证：同行情、kind 为空（真·人工单/未归因）-> **必须被 ERM 平掉**。

    ★ 与 T10 互为镜像：同一组 K、同一个入口、同一份真实 ERM，唯一差别是 kind。
      T11 一旦变红，就说明「T10 没平」并不是豁免造成的（而是保护位本来就没激活、
      或者函数在更早的分支就返回了）—— 那是这道守门最典型的假绿形状。
    ★ 三种「kind 丢了」的写法都要覆盖（与 T2 一致）：空串是人工仓的口径；
      None 是「读端写错/pos 重建时把字段置空」；键缺失是「构造点少写一行」。
    ★ 理由串的特征来自生产代码：`p.get("_erm_reason") or expectation.PROTECT_REASON`，
      真实命中时 _erm_reason 一定含 PROTECT_REASON 与「保护位 63000.00」。
    ★ 为什么 pos 里要预先钉 `stop0`（R 的原始锚点）：`_manage` 在跑到 ERM 之前
      会先执行保本/移动止损（profit 4000 ≥ trail_after_r 1.0 × 2000），把
      `p["stop"]` 抬到 63000。ERM 的 R 锚点优先用 stop0，没有 stop0 才退回 stop
      （engine.py:16645）—— 少了它，r_dist 变 3000、MFE 掉到 1.33R < 1.5R
      激活线，T11 就会以「保护位没激活」为由假绿。生产里 stop0 由 ERM 第一次
      判定时 setdefault 钉住（engine.py:16648），所以这里补上它是**还原真实状态**，
      不是给测试开后门（T11 的落点仍然是「保护位真的被触及并平仓」）。
    """
    eng = _erm_system_engine(kind=kind_value)
    if kind_value is _MISSING:
        assert "kind" not in eng.pos, "哨兵值没有真的做到「键缺失」"

    closed = _drive(eng)

    assert eng._close.await_count == 1, (
        "kind=%r 时必须照旧被 ERM 保护位平仓（豁免不适用），实际 _close 调用 %d 次：%s"
        % (kind_value, eng._close.await_count, _close_reasons(eng)))
    assert closed is True
    reason = _close_reasons(eng)[0]
    assert expectation.PROTECT_REASON in reason, (
        "平仓原因不是 ERM 保护位（少了 %r）：%r" % (expectation.PROTECT_REASON, reason))
    assert "保护位" in reason, "平仓原因不是 ERM 保护位：%r" % (reason,)
    assert "63000" in reason, (
        "原因串里的保护位不是这组输入算出的 %.2f：%r" % (_ERM_LEVEL, reason))
    # 与 T10 互为镜像：不豁免时真实 ERM **真的算过**（棘轮位落在持仓对象上）。
    assert eng.pos.get("_erm_protect") == pytest.approx(_ERM_LEVEL)
    assert eng.pos.get("_erm_mfe_r") == pytest.approx(2.0)
    # 市价平（price），不是挂单价 —— 与 engine.py:16623 那个调用点一致。
    assert eng._close.await_args.args[1] == pytest.approx(_BAR_C)
    assert eng._close.await_args.args[2] == pytest.approx(_BAR_C)
    assert eng.feed.requested == [300000], (
        "不豁免时 5m 行情应当被真的读过一次，实际 %r" % (eng.feed.requested,))


# T9 · AST 级不变量：「新策略只用专属出场」的唯一可执行证据
# ════════════════════════════════════════════════════════════════════
#
# 用户 2026-12-15 裁决：「新策略止盈时只能用它自己的专属出场」。
#
# 这句话如果只写在注释里，它就是**不可执行的**：下一个人在同一条路径上再加
# 一处公共出场（trail_tp 就是这么被加过、又被删过的），谁也不会想起来去问
# _tp_exempt。所以这里把「每一个公共出场调用点都必须被 kind 豁免守卫包住」
# 变成一个 AST 级断言 —— 扫的是**磁盘上的 engine.py 源码**，不是 mock。
#
# 认两种守卫形状（就是生产里实际存在的两种，别的形状一律判为「裸」）：
#   ① None if _tp_exempt(KIND) else <公共出场>(...)      # 振幅止盈（两条路径）
#   ② not _tp_exempt(KIND) and await <公共出场>(...)     # ERM 保护位（两条路径）
#
# ★★ 白名单现在是**空的**，这就是收口状态（2026-12-15 第二轮）。
#   在此之前它登记着系统仓路径 `_manage` 的 ERM 保护位（当时经用户裁决「先不动」），
#   T10/T11 补上那处守卫之后，条目必须删掉 —— 见下面 ③ 的「白名单不得过期」检查：
#   留着一条「已经不再裸着」的条目会让 T9 变红，因为白名单是**空头支票登记处**，
#   不是「不用管」清单。机制保留：将来若真有裁决级豁免，仍在这里登记并点名。
#     · 出现白名单**之外**的裸调用 -> 测试红，打印 engine.py:行号；
#     · 白名单里那一处**被补上守卫** -> 测试红，要求把条目删掉。

_ENGINE_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "ai_trader", "trading", "engine.py")

#: 必须被守卫的公共出场（AST 里的**真名**：import 别名会先解析回真名）。
_GUARDED_CALLEES = ("surge_tp", "_erm_protect_should_exit")

#: 守卫判定函数本身的真名。
_GUARD_CALLEE = "is_public_tp_exempt"

#: (所在函数, 被调用者) -> 为什么允许它裸着。**当前为空 = 全部收口**。
#:
#: 2026-12-15 第二轮删掉的最后一条：("_manage", "_erm_protect_should_exit")
#:   —— 系统仓路径的 ERM 保护位。它在 2026-12-15 上午还是「用户明确先不动」的
#:   裁决级豁免；下午用户改口「系统仓也要按 kind 豁免」，守卫补上（engine.py:16621），
#:   于是它不再裸着，条目必须删（否则下面 ③ 会红）。
_KNOWN_BARE = {}


def _parse_engine():
    with open(_ENGINE_PY, "rb") as f:
        src = f.read().decode("utf-8")
    return ast.parse(src, filename=_ENGINE_PY)


def _import_aliases(tree):
    """别名 -> 真名（surge_tp 在 engine 里被 import 成 _pg_surge_tp）。"""
    amap = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                amap[a.asname or a.name] = a.name
        elif isinstance(node, ast.Import):
            for a in node.names:
                amap[a.asname or a.name] = a.name.split(".")[-1]
    return amap


def _resolved_name(call, aliases):
    f = call.func
    if isinstance(f, ast.Name):
        raw = f.id
    elif isinstance(f, ast.Attribute):
        raw = f.attr
    else:
        return None
    return aliases.get(raw, raw)


def _walk_calls(node, func_name, parents, sites, aliases):
    """收集调用点与父节点表。func_name = 它所在的函数名。"""
    for child in ast.iter_child_nodes(node):
        parents[child] = node
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inner = child.name
        else:
            inner = func_name
        if isinstance(child, ast.Call) and _resolved_name(child, aliases) in _GUARDED_CALLEES:
            sites.append({"line": child.lineno, "func": func_name,
                          "callee": _resolved_name(child, aliases), "node": child})
        _walk_calls(child, inner, parents, sites, aliases)


def _is_exempt_call(node, aliases):
    return isinstance(node, ast.Call) and _resolved_name(node, aliases) == _GUARD_CALLEE


def _is_guarded(site, parents, aliases):
    """这个调用点是否被 _tp_exempt(...) 的守卫包住（只认两种生产形状）。"""
    cur, p = site["node"], parents.get(site["node"])
    if isinstance(p, ast.Await):                 # 形状 ②：把 await 当表达式本体
        cur, p = p, parents.get(p)
    # 形状 ①：None if _tp_exempt(K) else CALL   （CALL 是 IfExp.orelse）
    if isinstance(p, ast.IfExp) and p.orelse is cur:
        return _is_exempt_call(p.test, aliases)
    # 形状 ②：not _tp_exempt(K) and await CALL  （CALL 在 values[1]）
    if isinstance(p, ast.BoolOp) and isinstance(p.op, ast.And) and len(p.values) == 2:
        if p.values[1] is cur:
            v0 = p.values[0]
            if isinstance(v0, ast.UnaryOp) and isinstance(v0.op, ast.Not):
                return _is_exempt_call(v0.operand, aliases)
    return False


def _scan_engine_public_exit_sites():
    """扫 engine.py：返回每个公共出场调用点的 (行号, 所在函数, 真名, 是否被守卫)。"""
    tree = _parse_engine()
    aliases = _import_aliases(tree)
    parents, sites = {}, []
    _walk_calls(tree, "<module>", parents, sites, aliases)
    for s in sites:
        s["guarded"] = _is_guarded(s, parents, aliases)
    return [(s["line"], s["func"], s["callee"], s["guarded"]) for s in sites]


def test_t9_every_public_exit_call_site_asks_the_kind_exemption():
    """T9 · engine.py 里每一个 surge_tp / _erm_protect_should_exit 都必须被守卫。

    ★ 这条不测行为、测**结构**：它拦的正是「行为测试全绿，但新加了一处
      不带豁免的公共出场」这种缺陷 —— 那时没有任何一笔仓会被现有测试覆盖到。
    ★ 白名单当前**为空**：4 个调用点全部被守卫（system ERM 那一处由 T10/T11 收口）。
    """
    sites = _scan_engine_public_exit_sites()
    guarded = [s for s in sites if s[3]]
    bare = [s for s in sites if not s[3]]

    # ---- ① 扫描器自身有效性：一个点都没扫到 = T9 假绿
    assert sites, ("engine.py 一个公共出场调用点都没扫到（%s）—— 扫描器失效，T9 会假绿"
                   % (_ENGINE_PY,))
    observed = {(s[1], s[2]) for s in sites}
    for pair in (("_step_adopted_exit", "surge_tp"),
                 ("_step_adopted_exit", "_erm_protect_should_exit"),
                 ("_manage", "surge_tp"),
                 ("_manage", "_erm_protect_should_exit")):
        assert pair in observed, (
            "扫描器没看到 %s 里的 %s —— T9 会假绿（import 别名解析坏了？）" % pair)

    # ---- ② 裸调用：只允许白名单登记的（当前**空表** → 任何裸调用都算违规），报 文件:行
    unexpected = [s for s in bare if (s[1], s[2]) not in _KNOWN_BARE]
    if unexpected:
        detail = "\n".join(
            "  engine.py:%d 这个公共出场没有按 kind 豁免（函数 %s，调用 %s）"
            % (s[0], s[1], s[2]) for s in unexpected)
        raise AssertionError(
            "「新策略止盈时只能用专属出场」被破坏了：\n%s\n"
            "修法：把这一处包进 _tp_exempt 守卫 —— "
            "『None if _tp_exempt(kind) else <公共出场>(...)』 或 "
            "『not _tp_exempt(kind) and await <公共出场>(...)』。"
            "★ 不要为了让测试变绿往 _KNOWN_BARE 里加条目：那是用户裁决级别的决定。"
            % detail)

    # ---- ③ 陈旧白名单：白名单里那处**已经被守卫**了 -> 必须删条目（不留空头支票）
    #
    # ★ 表空时这条**天然通过**（循环零次）—— 那正是收口后的期望状态，
    #   不要为它加 `if not _KNOWN_BARE: ...` 之类的特判：语义要的始终是
    #   「白名单里每一条都确实是裸的」，空表无条件满足；加了特判反而会在
    #   将来有人往表里添条目时多绕一个分支。
    bare_keys = {(s[1], s[2]) for s in bare}
    for key, why in sorted(_KNOWN_BARE.items()):
        assert key in bare_keys, (
            "白名单过期：%s/%s 已经不再裸着了（现在被守卫了？）—— "
            "请把 _KNOWN_BARE 里那条删掉。原白名单理由：%s" % (key[0], key[1], why))

    # ---- ④ 把扫描结果打出来（-s 或失败时可见；报告引用的是同一份数据）
    print("\n[T9] engine.py 公共出场调用点：共 %d 个 —— 被守卫 %d，裸 %d（白名单 %d）"
          % (len(sites), len(guarded), len(bare), len(_KNOWN_BARE)))
    for line, fn, callee, ok in sites:
        print("  engine.py:%-6d %-22s %-26s %s"
              % (line, fn, callee, "守卫" if ok else "裸（白名单）"))


