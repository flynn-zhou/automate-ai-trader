# -*- coding: utf-8 -*-
"""成交锚点「一对前视」的钉子（2026-12-15）。

## 被钉住的那一对

    A. multipin_plan._fill_scan 的扫描起点：range(ci, ...) -> range(ci + 1, ...)
    B. plan_source._chan_pb_plans 里那条「fill_i != ci 就丢弃」（fill_not_confirm）

两处是**同一对**前视的两半：

  · 挂单在确认根**收盘之后**才存在，所以拿确认根自己的 h/l 判成交是前视（A）；
  · 而 A 一旦修好，fill_i > ci 就是常态，B 会把每一条新信号都丢掉（B）。
  · 只改 B 不改 A：B 那条判据在旧口径下**永不命中**（截断到确认根时扫描窗只剩
    ci 一根，于是 fresh 信号必然 fill_i == ci），等于什么都没改。

## 这些用例各自钉什么

    test_scan_skips_confirm_bar          只在确认根碰到挂单价的样本 -> None（不是 ci）
    test_scan_hits_on_later_bar          确认根后第 2 根碰到 -> 返回那根，价 = 挂单价
    test_scan_window_empty_at_data_end   数据止于确认根时 -> None（前视的充分条件）
    test_plan_emitted_when_fill_after    fill_i == ci+1 的 fresh 信号 -> 必须产出计划
    test_plan_emitted_for_any_offset     fill_i == ci+5 也一样（偏移不再是异常）
    test_fill_scan_ast_starts_after_ci   AST：_fill_scan 的 range 起点是 ci + 1
    test_only_weak_blocked_uses_bare_ci  AST：全仓唯一的裸 range(ci 在 weak_blocked
    test_plan_source_has_no_fill_not_confirm  源码里不再出现 fill_not_confirm

★ 变异验证（不是自动化，记录在 reports/fill_anchor_pair_1215.md）：
  把 range(ci + 1 改回 range(ci -> A 组用例红；
  把 B 那段 if 加回去 -> test_plan_emitted_when_fill_after 红。
"""
from __future__ import annotations

import ast
import os

import pytest

from ai_trader.trading import chan_pb_long as CH
from ai_trader.trading import multipin_plan as MP
from ai_trader.trading import pending_plan as P
from ai_trader.trading import plan_source as PS
from ai_trader.trading import thesis as T
from ai_trader.trading.multipin import Bar

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MP_PATH = os.path.join(ROOT, "ai_trader", "trading", "multipin_plan.py")
PS_PATH = os.path.join(ROOT, "ai_trader", "trading", "plan_source.py")

BAR_MS = 900_000
#: band60 的固定通道：e144=100 / e169=90 -> 挂单价恰为 96.0
E144, E169 = 100.0, 90.0
LINE = E169 + (E144 - E169) * 0.60


def _src(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


class _StubSeries:
    """只带 _fill_scan / entry_line_at 用得到的两个序列（band60 不需要别的）。"""

    def __init__(self, n, e144=E144, e169=E169):
        self.n = n
        self.e144 = [e144] * n
        self.e169 = [e169] * n
        self.bars = None


def _bars(n=14, lows=None):
    """平坦 15m K 线；lows 指定某几根的最低价（默认 98 = 碰不到 96 的挂单价）。"""
    lows = dict(lows or {})
    out = []
    for i in range(n):
        lo = float(lows.get(i, 98.0))
        out.append(Bar(i * BAR_MS, 105.0, 110.0, lo, 105.0, 1.0))
    return out


def _prm():
    """生产参数（ttl=6 / band60 / fill_at_limit_price=True）。"""
    return CH.production_params()


# =================================== A. 扫描起点

def test_scan_skips_confirm_bar():
    """只在确认根那根碰到挂单价 -> 不许成交（旧口径会返回 ci）。"""
    ci = 5
    bars = _bars(14, {ci: 95.0})          # 只有 ci 那根的下影线穿过 96.0
    series = _StubSeries(len(bars))
    prm = _prm()
    # 样本自检：确认根确实碰到了挂单价，否则这条用例没有区分力
    assert bars[ci].l <= LINE
    assert all(bars[j].l > LINE for j in range(ci + 1, ci + prm.ttl))

    assert MP._fill_scan(bars, series, ci, MP.SIDE_UP, prm) is None

    # 对照组：修复前的判据（range(ci, ...)）在这份样本上会返回 ci ——
    # 证明上面那条 None 是「去掉前视」的结果，而不是样本造错了。
    assert _fill_scan_before_fix(bars, series, ci, prm) == ci


def test_scan_hits_on_later_bar():
    """确认根后第 2 根碰到 -> 成交在那根，成交价恒等挂单价（守约口径）。"""
    ci = 5
    hit = ci + 2
    bars = _bars(14, {ci: 95.0, hit: 94.0})
    series = _StubSeries(len(bars))
    prm = _prm()
    got = MP._fill_scan(bars, series, ci, MP.SIDE_UP, prm)
    assert got is not None
    fill_i, entry, line = got
    assert fill_i == hit
    assert fill_i > ci, "成交根必须严格晚于确认根"
    assert line == pytest.approx(LINE)
    assert entry == pytest.approx(LINE), "fill_at_limit_price=True 时成交价恒等挂单价"


def test_scan_never_asks_about_confirm_bar(monkeypatch):
    """扫描起点必须真的跳过确认根：fill_allowed **一次都不许**被问到那一根。

    ★ 为什么不靠上面那条行为断言区分：确认根即使被问到，
      thesis.fill_anchor_ok（bar_ts > armed_ts，严格大于）也会判它不成交。
      两道闸互为冗余是**好事**，但冗余会让「扫描起点」这一处的变异
      在行为上看不出来 —— 所以这里直接盯调用参数，把起点单独钉住。
    """
    ci = 5
    bars = _bars(14, {ci: 95.0, ci + 2: 94.0})
    series = _StubSeries(len(bars))
    asked = []
    real = T.fill_allowed

    def spy(side, order_type, order_price, armed_ts, bar_ts,
            bar_o, bar_h, bar_l):
        asked.append(int(bar_ts))
        return real(side, order_type, order_price, armed_ts, bar_ts,
                    bar_o, bar_h, bar_l)

    monkeypatch.setattr(T, "fill_allowed", spy)
    got = MP._fill_scan(bars, series, ci, MP.SIDE_UP, _prm())
    assert got is not None and got[0] == ci + 2
    assert int(bars[ci].ts) not in asked,         "扫描起点回到了确认根：fill_allowed 被问到 bar_ts=%d（应只问 ci+1 之后）"         % int(bars[ci].ts)
    assert asked == [int(bars[ci + 1].ts), int(bars[ci + 2].ts)],         "被问到的根不对：%r" % (asked,)


def test_scan_window_empty_at_data_end():
    """数据止于确认根（生产当轮的真实现状）-> None，绝不许当根成交。

    ★ 这是「前视」的充分条件：一旦允许 ci 当根成交，生产就会在
      「还不知道会成交」的时候报出「已成交」。
    """
    ci = 5
    bars = _bars(ci + 1, {ci: 95.0})       # 只有 0..ci，没有后续 K 线
    series = _StubSeries(len(bars))
    assert MP._fill_scan(bars, series, ci, MP.SIDE_UP, _prm()) is None


def _fill_scan_before_fix(bars, series, ci, params):
    """修复前的实现（对照用，逐字复刻 range(ci, ...)）。

    ★ 只在这个测试文件里当**对照组**：它唯一的用途是证明样本有区分力。
      生产/研究路径都不许有它 —— 由 test_fill_scan_ast_starts_after_ci 钉住。
    """
    n = len(bars)
    for j in range(ci, min(ci + params.ttl, n)):
        line = MP.entry_line_at(series, j, MP.SIDE_UP, params, bars)
        if line is None:
            continue
        b = bars[j]
        if b.l <= line:
            return j
    return None


# =================================== B. plan_source 不再丢单

def _fake_sig(bars, ci, offset, entry=LINE, stop=95.0):
    """造一条「确认根 = ci、成交根 = ci + offset」的 fresh 信号。

    ★ 成交那一根**故意不在 bars 里**：生产当轮的真实现状就是这样 ——
      确认根收盘时，成交根还没发生。fill_ts 用时间戳推算，不索引 bars
      （这正是「新鲜信号不可能自带已实现成交根」的证明：
      若要求 fill_i < len(bars) 且 confirm_i == len(bars)-1，则只能 offset == 0）。
    """
    return MP.MpinSignal(
        kind=CH.KIND, side=MP.SIDE_UP, wick_i=ci - 1, confirm_i=ci,
        fill_i=ci + offset,
        fill_ts=int(bars[ci].ts) + offset * BAR_MS,
        entry=float(entry), stop=float(stop), entry_line=float(entry),
        e144=E144, e169=E169, stop_src="atr", risk_pct=1.0, gap_pct=0.0,
        # ★ 2026-12-15：plan_source 的 claim_ts 只从时间戳取（见 MpinSignal
        #   字段注释）。桩必须给出 bucket_ts，否则会被 `时间戳与下标不一致`
        #   拒单计数挡住 —— 那是刻意的，不是这里要放宽的东西。
        bucket_ts=int(bars[ci].ts), confirm_bar_ts=int(bars[ci].ts),
        confirm_ts=int(bars[ci].ts), wick_ts=int(bars[ci - 1].ts))


def _plans_with(monkeypatch, sig, bars):
    """把 detect_long 换成「恒返回这一条」，走真实的 plan_source.plans()。"""
    # ★ 2026-12-15：plan_source 现在会传 drop=（确认降级计数）—— 桩必须收下，
    #   否则它被 except Exception 吞成 detect_failed，测试反而看不见真因。
    monkeypatch.setattr(CH, "detect_long",
                        lambda bars15, fine5=None, params=None, drop=None: [sig])
    ctx = P.PlanContext(bars15=bars, book=T.LineBook(), bars_5m=[], windows=[])
    src = PS.PlanSource(trade_db="", shadow_db="")
    return src.plans(ctx=ctx)


def test_plan_emitted_when_fill_after(monkeypatch):
    """fill_i == ci + 1 的 fresh 信号**必须**产出计划（旧代码在这里丢弃）。"""
    bars = _bars(21)
    ci = len(bars) - 1
    sig = _fake_sig(bars, ci, 1)
    plans, stats = _plans_with(monkeypatch, sig, bars)
    chan = [p for p in plans if p.kind == CH.KIND]
    assert len(chan) == 1, "fill_i == ci+1 的 fresh 信号被丢了：%r" % (stats,)
    assert stats["%s:产出" % CH.KIND] == 1
    assert chan[0].order_price == pytest.approx(LINE)
    assert chan[0].stop_price == pytest.approx(95.0)
    assert int(chan[0].bar_index) == ci, "计划仍应挂在确认根上（下单时刻不变）"
    assert not [k for k in stats if "fill_not_confirm" in k]


def test_plan_emitted_for_any_offset(monkeypatch):
    """偏移越大越不是异常：ci+2..ci+5 都必须产出（旧代码同样丢弃）。"""
    for off in (2, 3, 4, 5):
        bars = _bars(21)
        ci = len(bars) - 1
        sig = _fake_sig(bars, ci, off)
        plans, stats = _plans_with(monkeypatch, sig, bars)
        assert [p for p in plans if p.kind == CH.KIND], \
            "fill_i = ci+%d 的 fresh 信号被丢了：%r" % (off, stats)


# =================================== AST 不变量

def _func(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == name:
            return node
    raise AssertionError("找不到函数 %r" % name)


def _range_starts(node):
    """函数里每个 range(...) 的第一个参数 AST。"""
    out = []
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "range":
            if n.args:
                out.append(n.args[0])
    return out


def test_fill_scan_ast_starts_after_ci():
    """_fill_scan 的扫描起点必须是 ci + 1，且全函数只有一个 range。"""
    tree = ast.parse(_src(MP_PATH))
    fn = _func(tree, "_fill_scan")
    starts = _range_starts(fn)
    assert len(starts) == 1, "成交扫描只该有一个 range，实际 %d 个" % len(starts)
    first = starts[0]
    assert isinstance(first, ast.BinOp) and isinstance(first.op, ast.Add), \
        "扫描起点不是加法表达式：%s" % ast.dump(first)
    assert getattr(first.left, "id", None) == "ci"
    assert getattr(first.right, "value", None) == 1, "起点必须是 ci + 1"
    assert not [s for s in starts if getattr(s, "id", None) == "ci"]


def test_only_weak_blocked_uses_bare_ci():
    """全仓「裸 range(ci, ...)」只允许出现在 weak_blocked（弱化过滤器）。

    ★ 这条是**白名单**而不是「全仓禁止」：weak_blocked 的 [ci, upto] 是
      消费窗口的一部分（弱化判据只看确认根之后的这一段），与成交锚点无关。
      写死白名单的好处：将来谁在别处又加一个裸 range(ci，这条会红。
    """
    tree = ast.parse(_src(MP_PATH))
    owners = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for s in _range_starts(node):
            if getattr(s, "id", None) == "ci":
                owners.append(node.name)
    assert sorted(set(owners)) == ["weak_blocked"], \
        "裸 range(ci, ...) 出现在 %r（白名单只有 weak_blocked）" % (owners,)


def test_plan_source_has_no_fill_not_confirm():
    """plan_source 不再有 fill_not_confirm 这条丢弃判据（两处必须同时改）。"""
    src = _src(PS_PATH)
    assert "fill_not_confirm" not in src
    tree = ast.parse(src)
    fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_chan_pb_plans":
            fn = node
    assert fn is not None
    seg = ast.get_source_segment(src, fn) or ""
    assert "fill_not_confirm" not in seg
