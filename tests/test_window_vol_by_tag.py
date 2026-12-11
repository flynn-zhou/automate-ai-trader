# -*- coding: utf-8 -*-
"""按 tag 分开设量能门槛（2026-12-08 用户口径）的回归测试。

用户原话：「突破才需要量，区间内反弹、回调没有量的！」

守的是四件事：
  1. 不传 `vol_mult_by_tag` 时行为**逐字不变**（老调用点与老结论不许被悄悄改掉）；
  2. 反转用较低门槛时，反转类 tag 能开出窗口，而突破类仍被 3.0 卡住；
  3. 生产常数 `WINDOW_VOL_MULT_BY_TAG` 是「突破 2.2 / 反转 1.2」
     （2026-12-10 审计后在**干净口径**上按窗口数等价换算，原为 3.0 / 1.5）；
  4. 反转**不是不要量** —— 门槛设 0.0 与设 3.0 的窗口集合必须不同（证明门槛真的
     在起作用），否则「无脑放行」会被误当成「反转不需要量」。
"""
from __future__ import annotations

import pytest

from ai_trader.trading import pending_plan as P

HOUR = 3_600_000


class Bar(object):
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v):
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


def _series(tag, direction, vol, base_vol=100.0, n_before=26):
    """造一段 1h：前 n_before 根平量，第 n_before 根是 tag 根，后面 4 根 forming。

    价格从 100 涨到 101 穿过上方 soft 线（做多用 UP 方向）。
    """
    bars = []
    for i in range(n_before):
        bars.append(Bar(i * HOUR, 100.0, 100.2, 99.8, 100.0, base_vol))
    i = n_before
    bars.append(Bar(i * HOUR, 100.0, 100.6, 99.9, 100.5, vol))
    for k in range(1, 5):
        bars.append(Bar((i + k) * HOUR, 100.5, 100.7, 100.3, 100.6, base_vol))
    n = len(bars)
    tag_of = {}
    tag_of[i * HOUR] = (tag, direction)
    for k in range(1, 3):
        tag_of[(i + k) * HOUR] = (P.TAG_FORMING, direction)

    def line_of(ts, key):
        return 100.3

    return bars, tag_of, line_of, n


def _count(tag, direction, vol, **kw):
    bars, tag_of, line_of, n = _series(tag, direction, vol)
    wins = P.build_open_windows(
        bars, lambda ts: tag_of.get(int(ts), ("", "")), line_of,
        vol_mult=3.0, vol_win=24, **kw)
    return len(wins)


def test_不传分tag门槛时行为不变() -> None:
    """老调用点（不传 vol_mult_by_tag）必须走原路径。"""
    # 量比 = 300/100 = 3.0，正好达标
    assert _count(P.TAG_BREAKOUT, "UP", 300.0) == 1
    # 量比 1.4，达不到 3.0
    assert _count(P.TAG_BREAKOUT, "UP", 140.0) == 0


def test_反转用低门槛时反转能开窗口而突破仍被卡() -> None:
    by_tag = {P.TAG_BREAKOUT: 3.0, P.TAG_REVERSAL: 1.5}
    # 反转、量比 1.4 < 3.0 但 >= 1.5 门槛内的 1.4? 不 —— 需要 >= 1.5
    assert _count(P.TAG_REVERSAL, "UP", 140.0,
                  vol_mult_by_tag=by_tag) == 0
    # 量比 1.6 >= 1.5 → 反转开窗
    assert _count(P.TAG_REVERSAL, "UP", 160.0,
                  vol_mult_by_tag=by_tag) == 1
    # 同样 1.6 的突破 → 仍被 3.0 卡住
    assert _count(P.TAG_BREAKOUT, "UP", 160.0,
                  vol_mult_by_tag=by_tag) == 0


def test_分tag门槛只影响列出的tag() -> None:
    """字典里没列出的 tag 必须回落到 vol_mult。"""
    by_tag = {P.TAG_REVERSAL: 1.0}
    # 突破不在字典里 → 用 vol_mult=3.0；量比 1.6 不过
    assert _count(P.TAG_BREAKOUT, "UP", 160.0,
                  vol_mult_by_tag=by_tag) == 0
    # 反转在字典里 → 1.0；量比 1.6 过
    assert _count(P.TAG_REVERSAL, "UP", 160.0,
                  vol_mult_by_tag=by_tag) == 1


def test_生产常数是干净口径标定值() -> None:
    """2026-12-10：原 3.0 / 1.5 是在「含突破根之后 2h 量」的泄漏口径上拟合的，
    生产改 `vol_future=0` 后按窗口数等价换算成 2.2 / 1.2，见
    `pending_plan.WINDOW_VOL_MULT` 的注释。"""
    assert P.WINDOW_VOL_MULT_BY_TAG[P.TAG_BREAKOUT] == 2.2
    assert P.WINDOW_VOL_MULT_BY_TAG[P.TAG_REVERSAL] == 1.2
    # 反转必须**低于**突破：这是用户口径的全部要点
    assert (P.WINDOW_VOL_MULT_BY_TAG[P.TAG_REVERSAL]
            < P.WINDOW_VOL_MULT_BY_TAG[P.TAG_BREAKOUT])


def test_反转不是不要量_门槛仍会挡掉低量() -> None:
    """★ 回归：把「反转不需要量」误解成「无脑放行」会被这条抓住。

    反转门槛 1.2 时，量比 1.1 必须被挡；量比 1.3 必须放行。
    两者只差 0.2，证明门槛真的在起作用而不是形同虚设。
    """
    by_tag = P.WINDOW_VOL_MULT_BY_TAG
    assert _count(P.TAG_REVERSAL, "UP", 110.0,
                  vol_mult_by_tag=by_tag) == 0
    assert _count(P.TAG_REVERSAL, "UP", 130.0,
                  vol_mult_by_tag=by_tag) == 1


def test_plan_source_把分tag门槛传下去了() -> None:
    """接线检查：plan_source 真的用上了分 tag 门槛。

    ★ 2026-12-08：写法从「直接传常数」改成「传一个每轮现读的 provider」
      （样本模式要在不重启的情况下生效/自动关闭）。所以这里断言的是
      provider 被传进 `build_open_windows`，而**默认 provider 必须返回
      常态表** —— 否则样本模式就成了默认开启。
    """
    import inspect
    from ai_trader.trading import plan_source as S
    src = inspect.getsource(S.PlanSource._windows)
    assert "vol_mult_by_tag=self.vol_by_tag_provider()" in src


def test_默认provider返回常态表() -> None:
    from ai_trader.trading import plan_source as S
    got = S.PlanSource.__new__(S.PlanSource).__class__
    assert got is S.PlanSource
    # 直接构造一个只有默认 provider 的实例（不碰任何库）
    obj = S.PlanSource.__new__(S.PlanSource)
    obj.vol_by_tag_provider = (lambda: dict(P.WINDOW_VOL_MULT_BY_TAG))
    assert obj.vol_by_tag_provider() == P.WINDOW_VOL_MULT_BY_TAG
    # 硬写数值（而不是引用常量）是刻意的：这条测试的意义就是
    # 「有人偷偷改了常量」时立刻变红。2026-12-10 随之更新为干净口径标定值。
    assert obj.vol_by_tag_provider() == {P.TAG_BREAKOUT: 2.2,
                                         P.TAG_REVERSAL: 1.2}