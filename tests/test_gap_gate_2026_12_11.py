# -*- coding: utf-8 -*-
"""1h ema20/ema50 间距双闸（2026-12-11）的回归测试。

口径（用户原话）：「1h 的 ema20 位于 ema50 下方就开空方向，反之开多方向，
且 ema20 与 ema50 的价格差至少要到 1% 才生效」。

标定见 `tools/bt_ema_trend_filter.py`：EMA 做空同向 1.1%~1.9% 是逐位相同的
30 笔（均 +0.897R, t=3.47）；三引线峰在 1.0（n=10 +1.055），≥1.7 转负。
两条统一取 1.2 —— 落在共同高原上。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import pending_plan as P        # noqa: E402

H1 = 3_600_000
M15 = 900_000


class _B(object):
    __slots__ = ("ts", "o", "h", "l", "c")

    def __init__(self, ts, c, spread=1.0):
        self.ts = int(ts)
        self.o = float(c)
        self.h = float(c) + spread
        self.l = float(c) - spread
        self.c = float(c)


def _h1_bars(n=240, step=-1.0, start=1000.0):
    """1h 序列；step<0 → 下跌（ema20 < ema50），step>0 → 上涨。"""
    base = -200 * H1
    return [_B(base + k * H1, start + k * step) for k in range(n)]


def _m15_bars(n=20):
    return [_B(k * M15, 500.0) for k in range(n)]


def _ctx(h1):
    return P.PlanContext(bars15=_m15_bars(), book=P.T.LineBook(),
                         bars_1h=h1, bars_5m=_m15_bars(), windows=None)


# ---------------------------------------------------------------- 开关

def test_shipped_bands_are_separate_per_kind():
    """★ 两条形状不同（2026-12-11 用户第二次裁决）。

    EMA **只有下界 (1.0, None)**：它的信号是断层双峰（1.10~1.95% 之间一笔
      没有），所以「区间」对它等于 n=0；>1% 筛出 35 笔。
    三引线**有上界 (1.0, 1.6)**：≥1.60% 那 4 笔均R 只有 +0.415（极端间距
      是趋势末端），区间 [1.00,1.60) 是 n=6 均 +1.482。
    """
    assert P.gap_gate_threshold(P.KIND_EMA_REJECT) == (1.0, None)
    assert P.gap_gate_threshold(P.KIND_WICKS) == (1.0, 1.6)
    assert (P.gap_gate_threshold(P.KIND_EMA_REJECT)
            != P.gap_gate_threshold(P.KIND_WICKS))


def test_mirror_name_resolves_to_base():
    """★ ZERO-8 同款：镜像版全名必须归一化到基准 kind，否则静默取 None。"""
    mirror = "上涨三引线假突破限价单"
    assert mirror != P.KIND_WICKS
    assert P.gap_gate_threshold(mirror) == (1.0, 1.6)


def test_unknown_kind_has_no_gap_gate():
    """未登记形态不设闸（证据只有 31 天，不该默默拦新形态）。"""
    assert P.gap_gate_threshold("还没出生的形态") is None


def test_ema_is_no_longer_window_gated():
    """★ EMA 从窗口闸退出，改由间距闸接管 —— 否则它仍然一条单都不出。"""
    assert P.window_gate_enabled(P.KIND_EMA_REJECT) is False


# ---------------------------------------------------------------- 无前视

def test_h1_ema_gap_only_uses_closed_bars():
    """★★ 拿**未收盘**的 1h 线判方向就是前视 —— 这条钉住 `_h1_index` 的语义。

    1h bar[k] 在 ts=k*H1 开盘、在 +H1 收盘。所以 close_ms = 2*H1 时
    只能看到 k=1 那根（它刚收），绝不能看到 k=2（还在走）。
    """
    h1 = _h1_bars()                                  # 收盘价递减
    ctx = _ctx(h1)
    i_mid = 200                                      # ts = 0 的那根（base=-200h）
    g_at_close = ctx.h1_ema_gap(int(h1[i_mid].ts) + H1)
    assert g_at_close is not None
    # 1h 的收盘价从 start 每根 -1，第 i_mid 根 = 1000 - 200 = 800
    assert abs(g_at_close[2] - 800.0) < 1e-9, g_at_close


def test_h1_ema_gap_none_when_no_closed_bar():
    """决策时刻之前一根 1h 都没收 → 返回 None（不是拿未来那根凑）。"""
    h1 = [_B(0, 1000.0), _B(H1, 1001.0)]
    ctx = _ctx(h1)
    assert ctx.h1_ema_gap(int(h1[0].ts) + 1) is None


def test_ema20_below_ema50_in_downtrend():
    """下跌序列 → ema20 < ema50（做空方向要求的符号）。"""
    ctx = _ctx(_h1_bars(step=-1.0))
    g = ctx.h1_ema_gap(10 * H1)
    assert g is not None and g[0] < g[1], g


def test_ema20_above_ema50_in_uptrend():
    ctx = _ctx(_h1_bars(step=+1.0))
    g = ctx.h1_ema_gap(10 * H1)
    assert g is not None and g[0] > g[1], g


# ---------------------------------------------------------------- 运行时

def _run(monkeypatch, band, h1, direction_default=None):
    monkeypatch.setitem(P.GAP_GATE_PCT, P.KIND_EMA_REJECT, band)
    monkeypatch.setitem(
        P.DETECTORS, P.KIND_EMA_REJECT,
        lambda i, ctx, params, d: (None, "fake_no_shape"))
    ctx = _ctx(h1)
    _plans, stats = P.detect_all(ctx, kinds=(P.KIND_EMA_REJECT,),
                                 include_mirror=False)
    return stats


def test_gate_blocks_against_trend(monkeypatch):
    """1h 在下跌（ema20<ema50），但形态是做空 → 同向，应放行；
    反过来（上涨序列 + 做空）必须被 not_trend_aligned 挡掉。"""
    stats = _run(monkeypatch, (0.0, None), _h1_bars(step=+1.0))   # 上涨 + 做空
    blocked = [k for k in stats if k.endswith(":not_trend_aligned")]
    assert blocked, stats
    assert sum(stats[k] for k in blocked) > 0


def test_gate_allows_aligned_trend(monkeypatch):
    """下跌序列 + 做空形态 = 同向，门槛设 0 → 不许出现 not_trend_aligned。"""
    stats = _run(monkeypatch, (0.0, None), _h1_bars(step=-1.0))
    assert not [k for k in stats if k.endswith(":not_trend_aligned")], stats


def test_gate_blocks_when_gap_too_small(monkeypatch):
    """同向但门槛设得极高（99%）→ 必须报 h1_gap_too_small。"""
    stats = _run(monkeypatch, (99.0, None), _h1_bars(step=-1.0))
    blocked = [k for k in stats if k.endswith(":h1_gap_too_small")]
    assert blocked, stats
    assert sum(stats[k] for k in blocked) > 0


def test_shipped_1_2_really_binds(monkeypatch):
    """★ 用**真实**的 1.2 门槛：温和下跌（每根 -0.03）的间距应不足 1.2% 被挡。"""
    monkeypatch.setitem(
        P.DETECTORS, P.KIND_EMA_REJECT,
        lambda i, ctx, params, d: (None, "fake_no_shape"))
    h1 = _h1_bars(step=-0.03)                     # 间距约 0.045%
    ctx = _ctx(h1)
    g = ctx.h1_ema_gap(10 * H1)
    ap = abs(g[0] - g[1]) / g[2] * 100.0
    assert ap < 1.2, ap
    _p, stats = P.detect_all(ctx, kinds=(P.KIND_EMA_REJECT,),
                             include_mirror=False)
    assert [k for k in stats if k.endswith(":h1_gap_too_small")], stats


def test_upper_bound_excludes_wide_gaps(monkeypatch):
    """★ 上界必须真的生效：step=-1 的间距约 1.9%，上界设 1.0 → 必须 too_wide。

    这条钉的是「三引线区间 [1.00,1.60)」这个需求 —— 只写下界就变成
    「越大越好」，而那 4 笔 ≥1.60% 的均R 只有 +0.415。
    """
    ctx = _ctx(_h1_bars(step=-1.0))
    g = ctx.h1_ema_gap(10 * H1)
    ap = abs(g[0] - g[1]) / g[2] * 100.0
    assert ap > 1.0, ap
    stats = _run(monkeypatch, (0.0, 1.0), _h1_bars(step=-1.0))
    assert [k for k in stats if k.endswith(":h1_gap_too_wide")], stats


def test_no_upper_bound_keeps_wide_gaps(monkeypatch):
    """上界为 None 时，再宽的间距也不许被 too_wide 拒（EMA 就是这一档）。"""
    stats = _run(monkeypatch, (0.0, None), _h1_bars(step=-1.0))
    assert not [k for k in stats if k.endswith(":h1_gap_too_wide")], stats


def test_no_h1_data_is_reported_not_silent(monkeypatch):
    """没有 1h 数据时必须单独记 no_h1_gap（禁止静默过滤）。"""
    monkeypatch.setitem(
        P.DETECTORS, P.KIND_EMA_REJECT,
        lambda i, ctx, params, d: (None, "fake_no_shape"))
    ctx = P.PlanContext(bars15=_m15_bars(), book=P.T.LineBook(),
                        bars_1h=[], bars_5m=_m15_bars(), windows=None)
    _p, stats = P.detect_all(ctx, kinds=(P.KIND_EMA_REJECT,),
                             include_mirror=False)
    assert [k for k in stats if k.endswith(":no_h1_gap")], stats
