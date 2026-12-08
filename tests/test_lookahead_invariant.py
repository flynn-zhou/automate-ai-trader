# -*- coding: utf-8 -*-
"""前视不变式：把数据截断，历史部分的窗口不许变（2026-12-08 审计 LA1/LA2）。

这是本次审计最该有的一条测试：任何「偷未来」的实现都会在它上面露馅，
而且不需要预先知道泄露点在哪 —— 只要窗口判定用到了第 k 根之后的数据，
build_open_windows(hours[:k]) 与全量在同一段时间上的 contains() 就会分叉。

两处前视与本文件的关系
----------------------
· LA1 量能闸 peak 曾取 [i-vol_near, i+vol_near]（含突破根之后 2 小时）。
  生产实测 70 个突破里 10 个（20% 的窗口）纯靠之后才发生的量才成立。
  用户裁决 D1=甲：只改回测/标定侧，它们必须传 vol_future=0，本文件用该口径断言。
· LA2 窗口起点曾回填到突破根，而窗口要等下一根 tag 才可知，
  45/45 个窗口在突破当根算不出来。用户裁决 D2=甲：起点改成第一根 forming。

为什么不用 start_at="breakout" 跑这条：那是已知会红的旧口径，
留着它做对照（见最后一条测试），比留一条红测试有用。
"""
from __future__ import annotations

from ai_trader.trading import pending_plan as P

HOUR = 3600000
T0 = 1699999200000


def _h(off):
    return T0 + off * HOUR


class _Bar:
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, hi, lo, c, v):
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, hi, lo, c, v


# 一条向下的突破线：第 3 根从 1000 上方穿到下方
_LINE = {3: 950.0}


def _build(tags, closes, vols, upto=None):
    """按给定 tag / 收盘 / 量造 1h 序列，可选截断到 upto 根。"""
    n = len(closes) if upto is None else int(upto)
    bars = []
    for i in range(n):
        c = float(closes[i])
        bars.append(_Bar(_h(i), c, c + 1.0, c - 1.0, c, float(vols[i])))

    # 真实库 range_evolution.direction 是**大写**（'DOWN'/'UP'），而本模块常量是小写。
    # 夹具必须模拟库：这里故意做一次小写→大写转换。
    # ★ 踩过的坑：不做这个转换，窗口会静默变成 0 个、且没有任何报错。
    _UP = {P.DOWN: "DOWN", P.UP: "UP"}

    def tag_of(ts):
        tag, d = tags.get(round((ts - T0) / HOUR), ("", P.DOWN))
        return tag, _UP[d]

    def liner_map(ts, key):
        return _LINE.get(round((ts - T0) / HOUR))

    return bars, tag_of, liner_map


def _scenario(vol_at_4=1000.0):
    """第 3 根 break/down，第 4-5 根 forming；第 4 根的成交量可调。"""
    closes = [1000.0, 1000.0, 1000.0, 900.0, 880.0, 870.0, 870.0, 870.0]
    vols = [1000.0, 1000.0, 1000.0, 9000.0, vol_at_4, 1000.0, 1000.0, 1000.0]
    tags = {3: ("突破", P.DOWN), 4: ("forming", P.DOWN), 5: ("forming", P.DOWN)}
    return tags, closes, vols


def _wins(bars, tag_of, liner, **kw):
    kw.setdefault("vol_future", 0)      # 回测口径：只看此刻已知的量
    return P.build_open_windows(bars, tag_of, liner, **kw)


def test_截断后历史窗口必须完全一致():
    """本文件的核心断言：逐根截断，已过去的窗口归属一个都不许变。"""
    tags, closes, vols = _scenario()
    full_bars, tag_of, liner = _build(tags, closes, vols)
    full = _wins(full_bars, tag_of, liner)
    assert full, "夹具本身要能开出一个窗口，否则这条测试什么都没测"

    for k in range(len(closes)):
        cut_bars, t2, l2 = _build(tags, closes, vols, upto=k + 1)
        cut = _wins(cut_bars, t2, l2)
        horizon = _h(k) + HOUR          # 第 k 根收盘时刻
        for w in full:
            if w.start_ms >= horizon:
                continue
            hit = [x for x in cut if x.start_ms == w.start_ms]
            assert hit, "截断到第 %d 根后，原本存在的窗口 %r 消失了" % (k, w)
            for probe in range(w.start_ms, min(w.end_ms, horizon), HOUR):
                assert hit[0].contains(probe) == w.contains(probe), (
                    "截断到第 %d 根后，窗口在 %d 的归属变了（前视）" % (k, probe))


def test_量能只看突破根及之前_含未来量不算数():
    """LA1 的最小反证：只有后一根放量时，回测口径不许开窗。"""
    # 突破根本身放量（9000/1000 = 9.0），窗口成立的原因是它自己
    tags, closes, vols = _scenario(vol_at_4=10000.0)
    bars, tag_of, liner = _build(tags, closes, vols)
    assert len(_wins(bars, tag_of, liner)) == 1

    # 突破根自己不放量、只有后一根放量，回测口径必须零窗口
    vols2 = [1000.0, 1000.0, 1000.0, 1000.0, 10000.0, 1000.0, 1000.0, 1000.0]
    tags2 = {3: ("突破", P.DOWN), 4: ("forming", P.DOWN), 5: ("forming", P.DOWN)}
    b2, t2, l2 = _build(tags2, closes, vols2)
    assert _wins(b2, t2, l2) == [], "后一根的放量不许让窗口成立（LA1 回归）"
    # 同一份数据用旧口径（含未来 2 根）会开窗，这正是当初的泄漏。
    assert len(P.build_open_windows(b2, t2, l2, vol_future=2)) == 1


def test_窗口起点不是突破根():
    """LA2：突破当根不属于窗口（那一刻窗口还不可知）。"""
    tags, closes, vols = _scenario()
    bars, tag_of, liner = _build(tags, closes, vols)
    wins = _wins(bars, tag_of, liner)
    assert len(wins) == 1
    w = wins[0]
    assert w.start_ms == _h(4), "窗口应从第一根 forming 开始"
    assert not w.contains(_h(3)), "突破当根不许算在窗口内"


def test_旧口径只用于对照且确实带前视():
    """两种旧口径一起打开必须违反不变式，证明这条测试真的有效。"""
    tags, closes, vols = _scenario(vol_at_4=10000.0)
    full_bars, tag_of, liner = _build(tags, closes, vols)
    legacy = P.build_open_windows(full_bars, tag_of, liner,
                                  vol_future=2, start_at="breakout")
    assert legacy and legacy[0].contains(_h(3))

    cut_bars, t2, l2 = _build(tags, closes, vols, upto=4)   # 只到突破根收盘
    cut = P.build_open_windows(cut_bars, t2, l2,
                               vol_future=2, start_at="breakout")
    assert cut == [], "旧口径在突破根收盘那刻算不出窗口，这就是它的前视"
