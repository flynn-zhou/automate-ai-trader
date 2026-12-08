# -*- coding: utf-8 -*-
"""窗口「仍在形成中」= open_ended（用户 2026-12-08 裁决 A）。

背景（生产实证，不是理论）：
  · 窗口末端 = 最后一个 forming 小时 + 1h，而 1h 桶要到小时收盘后才落库；
  · 15m 却一直在长，最新一根已收盘 15m 总比「末端那根」新 0~45 分钟；
  · engine 收计划的判据是 claim_ts == 当前 15m，于是只有「末端那根恰好
    等于当前 15m」时才可能被收；
  · 实测 17.5 天 / 51 个窗口，末端那根上的计划数 = 0，倒V 23+12 条、
    EMA 13+6 条计划全部落在窗口中间 → 两种形态生产 0 条 thesis。

用户原话是「下一个区间形成过程中出的开仓预期」—— 形成过程之中，
不是形成结束那一刻。所以仍在形成的窗口必须开口。
"""
from __future__ import annotations

import pytest

from ai_trader.trading import pending_plan as P

H1 = 3_600_000
M15 = 900_000


class _Bar:
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o=100.0, h=101.0, l=99.0, c=100.0, v=10.0):
        self.ts = int(ts)
        self.o = float(o)
        self.h = float(h)
        self.l = float(l)
        self.c = float(c)
        self.v = float(v)


def _build(tags, n=8, vols=None):
    """按 (tag, direction) 序列造 1h bars 并构建窗口。

    ★ 三个夹具陷阱（都是第一版真踩过的）：
      ① 量能闸：所有小时同量时 `peak / ref == 1.0` 不达标 → 一个窗口都不产出。
         所以让「突破」那根放量到 50，其余 10。
      ② 穿越判据：`crossed` 要求 `prev_close >= px > close`（向下）——
         价格必须真的**跌破**那条线。全 100 平的序列永远不穿越。
         所以突破根收 90（线 100）、其余收 100，两个突破就能各自穿越一次。
      ③ 不许漏掉 bars 的构造（第一版替换时把它删了，5 条全 NameError）。
    """
    t0 = 1_790_000_000_000 // H1 * H1

    def _vol(i):
        if vols is not None:
            return vols.get(i, 10.0)
        return 50.0 if 0 <= i < len(tags) and tags[i][0] == "突破" else 10.0

    def _close(i):
        if 0 <= i < len(tags) and tags[i][0] in ("突破", "反转"):
            return 110.0 if tags[i][1] == "UP" else 90.0
        return 100.0

    bars = []
    for i in range(n):
        c = _close(i)
        o = _close(i - 1) if i else 100.0
        bars.append(_Bar(t0 + i * H1, o=o, h=max(o, c) + 1.0,
                         l=min(o, c) - 1.0, c=c, v=_vol(i)))

    def tag_of(ts):
        i = (int(ts) - t0) // H1
        return tags[i] if 0 <= i < len(tags) else ("", "")

    def line_of(ts, key):
        return 100.0

    # ★ 量能门槛显式压到 1.0：默认 `WINDOW_VOL_MULT = 3.0`，而夹具里第二次
    #   突破的 ref 已经被第一次的放量抬高（50/18 = 2.78 < 3.0）→ 第二个窗口
    #   被量能闸拒掉。本文件测的是窗口**开口语义**，不是量能门槛，
    #   所以把门槛置 1.0（放量门槛本身另有测试守着）。
    return P.build_open_windows(bars, tag_of, line_of, vol_mult=1.0,
                                start_tags=("突破", "反转")), bars

# ---------------------------------------------------------------- 开口判据

def test_形成段持续到数据末端时窗口开口():
    """突破后一直 forming 到最后一根 → 窗口仍在形成中。"""
    tags = [("", "")] * 2 + [("突破", "DOWN")] + [("forming", "DOWN")] * 4
    ws, _ = _build(tags, n=7)
    assert len(ws) == 1
    assert ws[0].open_ended is True, "形成段没结束，窗口必须开口"


def test_形成段结束后的窗口不开口():
    """forming 之后出现新的突破 → 形成段结束，末端是确定的历史边界。"""
    tags = ([("", "")] * 2 + [("突破", "DOWN")] + [("forming", "DOWN")] * 2
            + [("突破", "DOWN")] + [("forming", "DOWN")] * 2)
    ws, _ = _build(tags, n=8)
    assert len(ws) >= 1
    assert ws[0].open_ended is False, "形成段已被下一段突破终止"


def test_只有最后那个窗口可能开口():
    """历史窗口的行为必须完全不变 —— 否则回测口径会被悄悄改掉。"""
    tags = ([("", "")] * 2 + [("突破", "DOWN")] + [("forming", "DOWN")] * 2
            + [("突破", "DOWN")] + [("forming", "DOWN")] * 3)
    ws, _ = _build(tags, n=9)
    assert len(ws) == 2
    assert ws[0].open_ended is False
    assert ws[-1].open_ended is True


# ------------------------------------------------------------ contains 语义

def test_开口窗口接受任意更新的15m():
    w = P.OpenWindow(1000, 5000, P.DOWN, open_ended=True)
    assert w.contains(1000) is True
    assert w.contains(5000) is True
    assert w.contains(10_000_000) is True, "开口窗口不该有上界"
    assert w.contains(999) is False, "起点之前仍然不算"


def test_闭合窗口仍然拒绝超过末端的():
    w = P.OpenWindow(1000, 5000, P.DOWN, open_ended=False)
    assert w.contains(5000) is True
    assert w.contains(5001) is False


def test_默认构造是闭合的():
    """不许因为新加参数就把所有窗口默认放开。"""
    w = P.OpenWindow(1000, 5000, P.DOWN)
    assert w.open_ended is False
    assert w.contains(5001) is False


def test_window_at_与_contains_永远一致():
    """两者必须走同一份真值（现在 window_at 直接调 contains）。"""
    ctx = P.PlanContext.__new__(P.PlanContext)
    ctx.windows = [P.OpenWindow(1000, 5000, P.DOWN, open_ended=False),
                   P.OpenWindow(9000, 12_000, P.UP, open_ended=True)]
    for ts in (999, 1000, 5000, 5001, 8000, 9000, 12_000, 10**13):
        hit = ctx.window_at(ts)
        expect = None
        for w in ctx.windows:
            if w.contains(ts):
                expect = w
                break
        assert hit is expect, "ts=%d 两处判定不一致" % ts


# ------------------------------------------------------ 真实场景：末端那根

def test_开口后窗口末端之后的15m也算在窗口内():
    """★ 这条就是生产死结的复现。

    窗口末端 = 最后一根 1h 收盘（= end_ms）。而 15m 序列在同一时刻之后还会
    继续长 —— 1h 落库延迟让最新 15m 比末端新 0~45 分钟。开口后它们都在窗口内。
    """
    tags = [("", "")] * 2 + [("突破", "DOWN")] + [("forming", "DOWN")] * 3
    ws, bars = _build(tags, n=6)
    w = ws[0]
    assert w.open_ended is True
    end_bar_open = w.end_ms - M15
    assert w.contains(end_bar_open + M15) is True
    assert w.contains(end_bar_open + M15 + 45 * 60 * 1000) is True


def test_开口窗口的起点仍然严格生效():
    """开口只放开末端，不许把突破之前的历史也吞进来。"""
    tags = [("", "")] * 4 + [("突破", "DOWN")] + [("forming", "DOWN")] * 2
    ws, _ = _build(tags, n=7)
    w = ws[0]
    assert w.contains(w.start_ms - M15) is False
    assert w.contains(w.start_ms) is True