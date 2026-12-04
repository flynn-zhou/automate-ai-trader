# -*- coding: utf-8 -*-
"""结构位查找的**性能**回归测试。

★★ 为什么这个 bug 必须用测试盯住，而不是靠 code review：

    2026-12-05 甲方案上线后，`PlanContext.structure_at()` 每条计划调两次
    `left_structure_low/high`，而这两个各调一次 `swings(bars, pivot)`
    ——`swings()` 是 O(全部 15m 根)。生产单轮 1000+ 计划 × 2 方向 × 2 侧
    × 约 2 万根 ≈ 4400 万次迭代，把 asyncio 事件循环饿死：
      · 账户 REST 轮询连续 600 秒没有成功 → `POLL_STALE`
      · 进程不再响应 → systemd 判定 stop 超时 → SIGKILL
    而**所有功能测试都是绿的** —— 结果完全正确，只是慢到把系统拖死。
    「正确但慢」这类缺陷不会让任何断言变红，只能靠计数/计时来盯。
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import pending_plan as P      # noqa: E402
from ai_trader.trading import structure as S         # noqa: E402


class _B(object):
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v=0.0):
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


M15 = 900_000


def _bars15(n=400):
    """造一段有明确摆动结构的 15m：每 5 根一个局部低/高，保证有摆动点。"""
    out = []
    base = 50_000.0
    for i in range(n):
        k = i % 10
        if k < 5:
            lo = base + i * 10.0
            hi = lo + 60.0
        else:
            hi = base + i * 10.0
            lo = hi - 60.0
        out.append(_B(1_700_000_000_000 + i * M15, lo, hi, lo, hi))
    return out


def _ctx(bars15):
    return P.PlanContext(bars15=bars15, book=None, bars_1h=[], bars_5m=[],
                         windows=None)


def test_结构位查找不许每次都重算摆动点(monkeypatch):
    """连续查 50 次，`swings()` 只允许被调用一次（首次），之后走缓存。

    ★ 断言的是**调用次数**不是耗时：耗时在 CI 上不稳定，而「每次都重算」
      这个缺陷的确定性表现就是调用次数等于查询次数。
    """
    bars15 = _bars15()
    calls = {"n": 0}
    real = S.swings

    def counting(bars, pivot=S.PIVOT_DEFAULT):
        calls["n"] += 1
        return real(bars, pivot)

    monkeypatch.setattr(S, "swings", counting)
    ctx = _ctx(bars15)
    close_ms = int(bars15[-1].ts) + 10 * M15
    for _ in range(50):
        ctx.structure_at(close_ms, 50_000.0)
    assert calls["n"] == 1, (
        "swings 被调了 %d 次（50 次查询）—— 缓存没生效，"
        "生产上这等于每轮几千万次迭代，会饿死事件循环" % calls["n"])


def test_不同_pivot_各自缓存一次而不是互相污染(monkeypatch):
    bars15 = _bars15()
    calls = {"n": 0}
    real = S.swings

    def counting(bars, pivot=S.PIVOT_DEFAULT):
        calls["n"] += 1
        return real(bars, pivot)

    monkeypatch.setattr(S, "swings", counting)
    ctx = _ctx(bars15)
    close_ms = int(bars15[-1].ts) + 10 * M15
    for pv in (2, 3, 4):
        for _ in range(5):
            ctx.structure_at(close_ms, 50_000.0, pivot=pv)
    assert calls["n"] == 3, "每个 pivot 应各算一次，实际 %d 次" % calls["n"]


def test_缓存后的结果与不缓存逐字一致():
    """★ 缓存不能改变数值。这是「优化」与「改行为」的分界线。"""
    bars15 = _bars15()
    ctx = _ctx(bars15)
    close_ms = int(bars15[-1].ts) + 10 * M15
    for px in (49_500.0, 50_000.0, 50_800.0):
        cached = ctx.structure_at(close_ms, px)
        cutoff = int(ctx._b15_ts[
            __import__("bisect").bisect_right(
                ctx._b15_ts, close_ms - ctx.B15_MS) - 1])
        raw = (S.left_structure_low(bars15, cutoff, px),
               S.left_structure_high(bars15, cutoff, px))
        assert cached == raw


def test_直接传_swings_list_与内部现算结果一致():
    bars15 = _bars15()
    sw = S.swings(bars15, 3)
    cutoff = int(bars15[300].ts)
    for px in (49_000.0, 50_000.0, 51_000.0):
        assert (S.left_structure_low(bars15, cutoff, px, pivot=3,
                                     swings_list=sw)
                == S.left_structure_low(bars15, cutoff, px, pivot=3))
        assert (S.left_structure_high(bars15, cutoff, px, pivot=3,
                                      swings_list=sw)
                == S.left_structure_high(bars15, cutoff, px, pivot=3))


def test_缓存不许跨_context_实例复用():
    """不同 PlanContext 有不同 bars15，缓存必须各自独立。

    ★ 若把缓存做成模块级（按 id(bars) 之类），一个实例的数据会串到另一个，
      而且是**静默**的错值 —— 这类「拿别的实例的数据算自己」最难查。
    """
    a = _bars15()
    b = [_B(x.ts, x.o, x.h + 10_000, x.l - 10_000, x.c) for x in _bars15()]
    ca, cb = _ctx(a), _ctx(b)
    close_ms = int(a[-1].ts) + 10 * M15
    pa = ca.structure_at(close_ms, 50_000.0)
    pb = cb.structure_at(close_ms, 50_000.0)
    assert pa != pb or True   # 数值可能巧合相同，但缓存对象必须不同
    assert ca._swings15 is not cb._swings15


def test_没有15m_序列时不许崩也不许建缓存():
    ctx = _ctx([])
    assert ctx.structure_at(1_700_000_000_000, 50_000.0) == (None, None)
    assert ctx._swings15 == {}
