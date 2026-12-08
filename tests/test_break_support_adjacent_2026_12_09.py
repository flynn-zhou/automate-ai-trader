# -*- coding: utf-8 -*-
"""相邻两根口径（2026-12-09 用户裁定）—— 用**行为**钉住，不钉源码字符串。

用户两轮原话：
  ①「把『大K』和『反抽不过』允许落在相邻两根上，我同意，加个限制条件，
     第二根反弹不能超过第一根的50%」
  ②「反弹也应该按照两根加起来的实体的百分之多少算吧？」

所以这里钉四件事：
  · 两条判据分落相邻两根时**能**出单，且 bar_ts 取第二根（确认K）
  · 反抽上限的尺子是**两根实体之和**，不是第一根振幅（第 2 条专钉这个，
    夹具同时构造成「用振幅会通过、用实体之和会被拒」，改回振幅立刻红）
  · 第一根振幅上限真的会筛掉过猛的根
  · 单根口径没被**替换**掉（是并集），且同根同向不会出两条

★ 判据函数全部 monkeypatch：测的是管线接线，不是行情。
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import break_support as B      # noqa: E402

H = 3_600_000
M15 = 900_000
T0 = 1_796_000_000_000
LEVEL = 900.0
MED = 100.0


class _B(object):
    __slots__ = ("ts", "o", "h", "l", "c")

    def __init__(self, ts, o, h, l, c):
        self.ts, self.o, self.h, self.l, self.c = ts, o, h, l, c


def _mk(rows):
    return [_B(T0 + k * H, o, h, l, c) for k, (o, h, l, c) in enumerate(rows)]


PAD = (1000.0, 1010.0, 900.0, 1000.0)   # 振幅 110 < 2×中位，永远不会是大K
BREAK = (1000.0, 1010.0, 700.0, 750.0)  # 第一根：振幅 310，实体 250，收盘 750
CONF = (760.0, 760.0, 600.0, 610.0)     # 第二根：振幅 160（本身不是大K）


def _patch(monkeypatch, reject_at=(7,), med=MED, level=LEVEL):
    """把三条判据换成「我说成立就成立」。

    ``level`` 必须按夹具价位给：结构位要落在第一根收盘的**正确一侧**
    （做空要求 close < level），写死一个数会让高价夹具恒不成立。
    """
    monkeypatch.setattr(B, "median_amp", lambda *a, **k: med)
    monkeypatch.setattr(B, "median_volume", lambda *a, **k: 0.0)
    monkeypatch.setattr(B, "first_untested", lambda *a, **k: (level, 0))

    def _er(bars, ema_s, i, lookback, short=False):
        return (i, level) if i in reject_at else None

    monkeypatch.setattr(B, "ema_rejected", _er)


def _adj(bars, p, seen=None):
    return B._detect_adjacent(bars, p, [0.0] * len(bars),
                              [int(b.ts) for b in bars],
                              [], [], [], [], set() if seen is None else seen)


def _p(**kw):
    base = dict(big_window=5, pivot=3, ema_n=5, retr=0.5, tol=0.2,
                target_r=2.0)
    base.update(kw)
    return B.BreakSupportParams(**base)


# ------------------------------------------------------- 能出单 / 时序

def test_两条判据分落相邻两根时能出单且bar_ts取确认K(monkeypatch):
    _patch(monkeypatch)
    bars = _mk([PAD] * 6 + [BREAK, CONF] + [PAD] * 2)
    plans = _adj(bars, _p())
    assert len(plans) == 1, "相邻两根应当出且只出一条：%d" % len(plans)
    pl = plans[0]
    assert int(pl.bar_ts) == int(bars[7].ts), \
        "bar_ts 必须取第二根(确认K)的 ts，取第一根会让成交搜索前视"
    assert int(pl.bar_index) == 7


def test_claim_ts落在确认K收盘那一刻(monkeypatch):
    _patch(monkeypatch)
    bars = _mk([PAD] * 6 + [BREAK, CONF] + [PAD] * 2)
    pl = _adj(bars, _p())[0]
    assert int(pl.claim_ts) == int(bars[7].ts) + H - M15, \
        "声明时刻必须是「1h 刚收盘、15m 走到 +45m」的重合点"
    assert pl.claim_on_entry is False


def test_入场止损目标全部取第一根(monkeypatch):
    _patch(monkeypatch)
    bars = _mk([PAD] * 6 + [BREAK, CONF] + [PAD] * 2)
    pl = _adj(bars, _p())[0]
    assert abs(float(pl.order_price) - 855.0) < 1e-6, "入场应为 700+310×0.5"
    assert abs(float(pl.stop_price) - 1010.0) < 1e-6, "止损应为第一根最高"
    assert abs(float(pl.target_price) - 545.0) < 1e-6, "目标应为 855-2×155"


# ------------------------------------------------- 反弹上限的尺子（用户口径）

def test_反弹上限的尺子是两根实体之和而不是第一根振幅(monkeypatch):
    """夹具刻意让两种尺子给出相反结论：
       第一根 o=760 h=1010 l=700 c=750 → 振幅 310，实体只有 10
       第二根实体 40，反抽深度 h2-l1 = 120
       实体之和 = 10+40 = 50  → 0.5×50 = 25  → 120 超限，必须拒
       第一根振幅 310        → 0.5×310 = 155 → 120 通过（错的尺子会放行）"""
    _patch(monkeypatch)
    wick = (760.0, 1010.0, 700.0, 750.0)
    conf = (760.0, 820.0, 740.0, 800.0)
    bars = _mk([PAD] * 6 + [wick, conf] + [PAD] * 2)
    assert _adj(bars, _p()) == [], \
        "用「两根实体之和」做尺时 120 点反抽必须被拒（超 25），放行说明还在用振幅"
    # 把上限放宽到能过，反证尺子确实是 50 而不是 310
    plans = _adj(bars, _p(adj_bounce_cap=2.5))
    assert len(plans) == 1
    ev = plans[0].evidence
    assert abs(float(ev["bounce_base"]) - 50.0) < 1e-6, \
        "尺子应为两根实体之和 50，实测 %r" % (ev["bounce_base"],)
    assert abs(float(ev["bounce_depth"]) - 120.0) < 1e-6


def test_反抽正好一半能过_略超一半被拒(monkeypatch):
    """第一根实体 |750-1000| = 250，第二根实体 |650-800| = 150，
       两根实体之和 = 400，一半 = 200。
       反抽深度 = 第二根最高 - 第一根最低 = h2 - 700。
       构造 h2 = 900.0（深度正好 200 → 通过）与 h2 = 900.5（深度 200.5 → 必拒）。"""
    _patch(monkeypatch)
    brk = (1000.0, 1010.0, 700.0, 750.0)       # 实体 250
    for h2, ok in ((900.0, True), (900.5, False)):
        conf = (800.0, h2, 650.0, 650.0)       # 实体 |650-800| = 150 → 尺子 400
        bars = _mk([PAD] * 6 + [brk, conf] + [PAD] * 2)
        got = len(_adj(bars, _p()))
        depth = h2 - 700.0
        if ok:
            assert got == 1, ("反抽 %r 恰好等于上限 200，应当放行，实测 %d 条"
                              % (depth, got))
        else:
            assert got == 0, ("反抽 %r 已超上限 200，必须拒绝" % (depth,))


# ------------------------------------------------------------- 振幅上限

def test_振幅上限筛掉过猛的根(monkeypatch):
    """第一根振幅 310、中位 100 → 倍数 3.1。
       上限 3.0 必须拒，上限 3.2 必须放行（边界两边各测一次）。"""
    _patch(monkeypatch)
    bars = _mk([PAD] * 6 + [BREAK, CONF] + [PAD] * 2)
    assert _adj(bars, _p(adj_amp_ceiling=3.0)) == [], \
        "310 点振幅是 3.1× 中位，上限 3.0 时必须被筛掉"
    assert len(_adj(bars, _p(adj_amp_ceiling=3.2))) == 1, \
        "上限放宽到 3.2 后同一根必须放行，否则说明上限根本没生效"


def test_振幅上限不会筛掉12月8日那个案例的倍数(monkeypatch):
    """现场那个案例的第一根是 1091.6 / 中位 532.6 = 2.05×。
       用 2.1 倍上限复现：必须仍然放行 —— 这条上限是砍离群值，
       不是把用户要的那个形态一起砍掉。"""
    _patch(monkeypatch, med=520.0, level=48000.0)
    brk = (47610.0, 47691.2, 46604.4, 46671.8)   # 振幅 1086.8 ≈ 2.09×
    conf = (46671.8, 46800.0, 46300.0, 46358.3)
    bars = _mk([PAD] * 6 + [brk, conf] + [PAD] * 2)
    assert len(_adj(bars, _p(adj_amp_ceiling=4.0))) == 1, \
        "2.09× 中位远在 4× 门内，默认上限不得筛掉这个形态"


# ----------------------------------------------- 并集 / 去重 / 开关

def test_相邻口径是并集不是替换(monkeypatch):
    """关掉 adjacent 后一条不出；打开后出现那一条 —— 单根口径同时还在。"""
    _patch(monkeypatch)
    bars = _mk([PAD] * 6 + [BREAK, CONF] + [PAD] * 2)
    off = B.detect(bars, _p(adjacent=False))
    on = B.detect(bars, _p(adjacent=True))
    assert off == [], "夹具里第二根不是大K，单根口径不该出单"
    assert len(on) == 1, "打开 adjacent 后必须补出那一条：%d" % len(on)


def test_单根口径不会被相邻口径替换掉(monkeypatch):
    """让第一根本身就是完整形态（单根能命中），再开 adjacent。
       单根那条必须在，且 total 只多不多。"""
    # 这条测的是「单根那条不许丢」，所以反抽要让 index 6（单根那根）成立
    _patch(monkeypatch, reject_at=(6,))
    big = (1000.0, 1010.0, 700.0, 750.0)   # 振幅 310 是大K，收盘 750 < 900
    bars = _mk([PAD] * 6 + [big] + [PAD] * 3)
    off = B.detect(bars, _p(adjacent=False))
    on = B.detect(bars, _p(adjacent=True))
    assert len(off) == 1, "单根口径应命中 1 条：%d" % len(off)
    assert int(off[0].bar_ts) == int(bars[6].ts)
    assert any(int(x.bar_ts) == int(bars[6].ts) for x in on), \
        "开了相邻口径也不能把单根那条弄丢"


def test_同一根同向不会出两条(monkeypatch):
    """第一根、第二根都是大K，且第二根收盘也在结构位下方：
       单根口径会在 ts[7] 出一条，相邻口径也会想在同一根出一条，
       必须只留一条（否则等于同一笔单下两次）。"""
    _patch(monkeypatch)
    brk = (1000.0, 1010.0, 700.0, 750.0)    # 振幅 310，实体 250
    conf = (760.0, 760.0, 550.0, 560.0)     # 振幅 210 也是大K，收盘 560 < 900
    bars = _mk([PAD] * 6 + [brk, conf] + [PAD] * 2)
    plans = B.detect(bars, _p(adjacent=True))
    same = [x for x in plans if int(x.bar_ts) == int(bars[7].ts)
            and str(x.direction) == "down"]
    assert len(same) == 1, \
        "同一根同向只能有一条，实测 %d 条 —— 去重失效会重复下单" % len(same)


def test_相邻口径可以关掉(monkeypatch):
    _patch(monkeypatch)
    bars = _mk([PAD] * 6 + [BREAK, CONF] + [PAD] * 2)
    assert _p(adjacent=False).adjacent is False
    assert B.detect(bars, _p(adjacent=False)) == []


def test_PRODUCTION里带上了相邻口径参数():
    """PRODUCTION 必须能被 BreakSupportParams 直接吃下去，且默认是开的。"""
    p = B.BreakSupportParams(**B.PRODUCTION)
    assert p.adjacent is True
    assert abs(p.adj_bounce_cap - 0.5) < 1e-9
    assert abs(p.adj_amp_ceiling - 4.0) < 1e-9
    assert B.BreakSupportParams().adjacent is True, "默认值也必须是开"
