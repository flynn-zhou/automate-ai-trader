# -*- coding: utf-8 -*-
"""P3 验收：开仓窗口的量能口径不许向突破根**之后**看量（LA1 收口）。

2026-12-10 策略审计的核心发现：
    `build_open_windows` 的 `peak` 取 `[i-vol_near, i+vol_near]` 的最大量，
    把突破根**之后** 2 小时的成交量算进了「这个窗口成不成立」。
    生产 `plan_source._windows` 一直传 `vol_future=2`，于是：
      · 一个 5 小时前的突破，它之后的量早已落库，窗口被**追溯性**创建；
      · 实测 70 个突破小时里 10 个（20%）纯粹因为之后才发生的量才成立。

本组测试钉三件事：
  1. 生产真的传 `vol_future=0`（不是只改了注释）
  2. 干净口径下「追加未来 K 线」不改变已成立的窗口（截断不变性）
  3. 泄漏口径下同一份数据**会**被改变 —— 证明第 2 条真的测到了东西
  4. 门槛已按干净口径重新标定（突破 2.2 / 反转 1.2）
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import pending_plan as P            # noqa: E402
from ai_trader.trading import plan_source as PS            # noqa: E402

H = 3_600_000
T0 = 1_700_000_100_000 - (1_700_000_100_000 % H)
N = 32                 # 1h 根数
BRK = 26               # 突破根下标（后面还留了 5 根「未来」）
PX = 100.0             # 观察线价位


class _B(object):
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v):
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


def _series(n=N):
    """造 n 根 1h。第 BRK 根是「向下穿过观察线」的突破根。

    量能刻意做成：突破根自己与前 24 根全为 1.0，**突破根之后一根爆量 100**。
    于是「窗不窗口」完全取决于有没有偷看未来那一根 —— 这正是生产缺陷的形状。
    """
    out = []
    for k in range(n):
        ts = T0 + k * H
        # 前一根收盘 105（在线上），突破根收盘 95（在线下）→ 向下穿越
        close = 105.0 if k < BRK else 95.0
        o = close + 1.0
        h = max(o, close) + 0.5
        l = min(o, close) - 0.5
        v = 100.0 if k == BRK + 1 else 1.0
        out.append(_B(ts, o, h, l, close, v))
    return out


def _tag_of(ts):
    k = (int(ts) - T0) // H
    if k == BRK:
        return (P.TAG_BREAKOUT, "DOWN")
    if BRK < k <= BRK + 3:
        return (P.TAG_FORMING, "DOWN")
    return ("", "")


def _line_of(ts, key):
    return PX


def _build(hours, vol_future):
    return P.build_open_windows(
        hours, _tag_of, _line_of,
        vol_mult=P.WINDOW_VOL_MULT, vol_win=P.WINDOW_VOL_WIN,
        vol_near=P.WINDOW_VOL_NEAR,
        vol_mult_by_tag=P.WINDOW_VOL_MULT_BY_TAG,
        extra_bars=P.WINDOW_EXTRA_BARS,
        vol_future=vol_future)


# --------------------------------------------------- 泄漏口径：窗口靠未来成立

def test_leaked_caliber_makes_window_depend_on_future_volume():
    """★ 复现生产缺陷：含之后 2h 时窗口成立，只看当时则不成立。

    突破根自己量比 = 1.0，远低于门槛；它之后一根 100.0 倍。
    所以「窗口存不存在」在这里 100% 由未来数据决定。
    """
    hours = _series()
    leaked = _build(hours, vol_future=P.WINDOW_VOL_NEAR)
    assert len(leaked) == 1, (
        "泄漏口径下本该靠未来成交量长出 1 个窗口，实际 %d 个" % len(leaked))


def test_clean_caliber_ignores_future_volume():
    """干净口径下同一份数据**不许**长出窗口 —— 未来量不算数。"""
    hours = _series()
    clean = _build(hours, vol_future=0)
    assert clean == [], (
        "干净口径下仍然靠未来成交量长出了窗口：%r"
        % [(w.start_ms, w.end_ms) for w in clean])


# --------------------------------------------------- 截断不变性（真正的判据）

def _sig(ws):
    return [(int(w.start_ms), int(w.end_ms), w.direction, bool(w.open_ended))
            for w in ws]


def test_clean_caliber_is_truncation_invariant():
    """★ 核心：把数据截到突破根那根为止，与给全长，窗口必须一样。

    这就是「当时能不能知道」的定义。干净口径下两者必然相同；
    若不同，说明判定用到了截断点之后的数据 —— 即前视。
    """
    full = _series()
    cut = _series()[:BRK + 1]          # 只看得到突破根那根收盘
    assert _sig(_build(cut, vol_future=0)) == _sig(_build(full, vol_future=0)), (
        "干净口径下截断前后窗口不一致 —— 有前视")


def test_leaked_caliber_breaks_truncation_invariance():
    """★ 反向证明：泄漏口径下截断前后**会**不一样。

    这条不是重复，是防「测试其实没测到东西」：
    如果一个口径在两种数据长度下都给出相同结果，说明这段数据对
    这个口径不敏感，那上一条的绿就是假绿。
    """
    full = _series()
    cut = _series()[:BRK + 1]
    a = _sig(_build(cut, vol_future=P.WINDOW_VOL_NEAR))
    b = _sig(_build(full, vol_future=P.WINDOW_VOL_NEAR))
    assert a != b, "泄漏口径下截断前后居然一致 —— 这组测试的数据构造失效了"
    assert a == [] and len(b) == 1, (a, b)


# --------------------------------------------------- 生产真的传了 0

def test_production_windows_pass_vol_future_zero(monkeypatch):
    """★ 只改注释不算改：钉住 `plan_source._windows` 真实传下去的 kwargs。

    注释与代码分叉是本仓库最贵的一类事故（LA1 那条旧注释就是反例），
    所以这里直接抓调用参数。
    """
    seen = {}

    def _fake(*a, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(P, "build_open_windows", _fake)

    src = object.__new__(PS.PlanSource)
    src.vol_by_tag_provider = lambda: dict(P.WINDOW_VOL_MULT_BY_TAG)
    src._tags = lambda: {}                      # noqa: SLF001 —— 本测试只关心 kwargs
    src._h1_volumes = lambda: {}                # noqa: SLF001

    src._windows([_B(T0, 1, 2, 0.5, 1.5, 10.0)], book=None)

    assert "vol_future" in seen, "没把 vol_future 传下去：%r" % (seen,)
    assert seen["vol_future"] == 0, (
        "生产仍在向突破根之后看 %r 根的量 —— LA1 没修" % (seen["vol_future"],))


def test_production_windows_use_calibrated_thresholds(monkeypatch):
    """门槛必须走常量（唯一来源），不许在 plan_source 里另写一套数。"""
    seen = {}
    monkeypatch.setattr(P, "build_open_windows",
                        lambda *a, **kw: seen.update(kw) or [])
    src = object.__new__(PS.PlanSource)
    src.vol_by_tag_provider = lambda: dict(P.WINDOW_VOL_MULT_BY_TAG)
    src._tags = lambda: {}
    src._h1_volumes = lambda: {}
    src._windows([_B(T0, 1, 2, 0.5, 1.5, 10.0)], book=None)
    assert seen["vol_mult"] == P.WINDOW_VOL_MULT
    assert seen["vol_mult_by_tag"] == P.WINDOW_VOL_MULT_BY_TAG


# --------------------------------------------------- 标定值本身

def test_calibrated_thresholds_are_the_clean_caliber_values():
    """门槛是 2026-12-10 在**干净口径**上按窗口数等价换算出来的。

    生产数据（3075 根 1h）：
        突破  leaked(3.0) 23 窗口 ← clean(2.2) 23 窗口，重合 20/23
        反转  leaked(1.5) 29 窗口 ← clean(1.2) 31 窗口，重合 28/31
    改这两个数之前请重跑标定，别凭手感。
    """
    assert P.WINDOW_VOL_MULT == 2.2, P.WINDOW_VOL_MULT
    assert P.WINDOW_VOL_MULT_BY_TAG[P.TAG_BREAKOUT] == 2.2
    assert P.WINDOW_VOL_MULT_BY_TAG[P.TAG_REVERSAL] == 1.2
    # 「附近」半径不动：vol_future=0 之后它的含义是 [i-2, i]
    assert P.WINDOW_VOL_NEAR == 2


def test_reversal_threshold_stays_below_breakout():
    """用户口径：突破要量、反转不要那么多量。比例关系不许被改反。"""
    assert (P.WINDOW_VOL_MULT_BY_TAG[P.TAG_REVERSAL]
            < P.WINDOW_VOL_MULT_BY_TAG[P.TAG_BREAKOUT])
