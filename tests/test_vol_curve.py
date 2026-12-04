# -*- coding: utf-8 -*-
"""VOL-CURVE 纯函数用例。核心是三条：**无未来函数、去极值、口径分离**。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                + "/tools")
import vol_curve as V                                # noqa: E402


class B:
    """最小 Bar 替身（只需要 o/h/l/c/ts）。"""
    def __init__(self, ts, c, h=None, l=None):
        self.ts = ts
        self.c = c
        self.h = c if h is None else h
        self.l = c if l is None else l


def bars(seq, gap=300_000):
    return [B(i * gap, c, h, l) for i, (c, h, l) in enumerate(seq)]


# ---------------------------------------------------------------- 口径

def test_hl_is_high_low_over_close():
    assert V.bar_vol_hl(B(0, 100.0, 101.0, 99.0)) == pytest.approx(0.02)


def test_hl_rejects_nonpositive_close():
    assert V.bar_vol_hl(B(0, 0.0, 1.0, 0.5)) is None


def test_cc_is_absolute_close_change():
    assert V.bar_vol_cc(B(1, 101.0), B(0, 100.0)) == pytest.approx(0.01)
    assert V.bar_vol_cc(B(1, 99.0), B(0, 100.0)) == pytest.approx(0.01)


def test_cc_needs_prev():
    assert V.bar_vol_cc(B(0, 100.0), None) is None


def test_hl_sees_wick_but_cc_does_not():
    """★ 这两条口径必须真的不同：一根插针 hl 高、cc 低。

    这正是选 hl 当主口径的理由 —— 止损是被**插针**扫的，不是被收盘扫的。
    """
    b0 = B(0, 100.0, 100.0, 100.0)
    b1 = B(1, 100.0, 103.0, 99.0)        # 插针到 3%，收盘原地
    assert V.bar_vol_hl(b1) > 0.03
    assert V.bar_vol_cc(b1, b0) == pytest.approx(0.0)


# ------------------------------------------------- 用户算法（12→去2→10个→最高8折）

def test_avg_damped_keeps_ten_samples_out_of_twelve():
    """★ 核心：12 根去最小 2 个 = **10 个样本**，最高那根**没被删掉**。"""
    vals = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 20]
    # 去最小 2 个(1,2) -> 剩 10 个 3..20；最高 20 打 8 折 -> 16
    got = V.avg_damped(vals, win=12, drop_low=2, damp=0.8)
    expect = (3 + 4 + 5 + 6 + 7 + 8 + 9 + 10 + 11 + 16) / 10.0
    assert got == pytest.approx(expect)


def test_avg_damped_returns_none_when_short():
    """★ 样本不足返回 None，不许拿更短窗口顶上（会在曲线头造出假读数）。"""
    assert V.avg_damped([0.1] * 11, win=12, drop_low=2, damp=0.8) is None


def test_avg_damped_uses_trailing_window_only():
    """窗口是**最后 win 个**，早期高波动不许渗进来。

    ★ 注意这里断言的是 0.098 而不是 0.10：**即使 10 根完全相同，
      仍然会挑其中一根当「最高」打 8 折**，于是读数 = (9x + 0.8x)/10 = 0.98x，
      系统性地低 2%。这是 damp 的固有代价，不是 bug，但必须钉住 ——
      否则以后有人看到「完全平的窗口读数比实际低 2%」会去改对的代码。
    """
    vals = [99.0] * 5 + [0.10] * 12
    got = V.avg_damped(vals, win=12, drop_low=2, damp=0.8)
    assert got == pytest.approx(0.098)


def test_avg_damped_damp_only_touches_the_max():
    """★ 打折只作用于最高的那一根，不许顺带改别的。"""
    vals = [1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 10]
    no_damp = V.avg_damped(vals, win=12, drop_low=2, damp=1.0)
    damped = V.avg_damped(vals, win=12, drop_low=2, damp=0.8)
    # 10 个 1 里有 9 个 1 + 一个 10 → no_damp=(9*1+10)/10=1.9；damped=(9+8)/10=1.7
    assert no_damp == pytest.approx(1.9)
    assert damped == pytest.approx(1.7)


def test_avg_damped_damp_effect_is_small():
    """★ 如实钉住一个反直觉的事实：damp=0.8 对读数的影响很小。

    它只作用在 10 个样本里的 1 个，所以相对影响约 = (1-damp)/10 / 平均值。
    这里用实测那根的形状复现：去掉最小 2 个会把读数**抬高**，
    打 8 折只**压回一点点**，净效果是抬高。
    """
    raw = [0.481, 0.619, 0.422, 0.251, 0.587, 0.594,
           0.433, 0.344, 0.523, 0.560, 0.785, 0.341]
    full = sum(raw) / 12.0
    dropped = V.avg_damped(raw, win=12, drop_low=2, damp=1.0)
    damped = V.avg_damped(raw, win=12, drop_low=2, damp=0.8)
    assert full == pytest.approx(0.495, abs=1e-6)
    assert dropped == pytest.approx(0.5348, abs=1e-4)
    assert damped == pytest.approx(0.5192, abs=1e-4)
    # 去最小 2 个抬高约 8%，打 8 折只压回约 3% → 净抬高
    assert dropped > full
    assert damped > full
    assert (dropped - damped) / dropped < 0.035


def test_avg_damped_ordering_does_not_matter():
    """算法对输入顺序无关（内部排序），但只取尾部窗口。"""
    a = [5, 1, 9, 3, 7, 2, 8, 4, 6, 10, 11, 12]
    b = list(a)
    assert V.avg_damped(a, 12, 2, 0.8) == pytest.approx(V.avg_damped(b, 12, 2, 0.8))


def test_median_and_mean_are_reference_only():
    """中位数/均值只作对照，必须还在（报告要拿它们比）。"""
    vals = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 20]
    assert V.median_of(vals, 12) == pytest.approx(7.0)
    assert V.mean_of(vals, 12) == pytest.approx(sum(vals) / 12.0)
    assert V.median_of([1, 2], 12) is None


def test_default_params_match_user_spec():
    """★ 默认参数必须就是用户定的：12 根 / 去 2 / 打 8 折。"""
    assert V.DEFAULT_WIN == 12
    assert V.DEFAULT_DROP_LOW == 2
    assert V.DEFAULT_DAMP == 0.8


# ---------------------------------------------------------------- 无未来函数

def test_curve_point_i_does_not_depend_on_future_bars():
    """★ 核心：把后面的 K 线全删掉，第 i 个读数必须一模一样。"""
    seq = [(100.0, 100.5, 99.5)] * 40
    seq = seq + [(101.0, 105.0, 98.0)] * 10      # 后面这一段很剧烈
    full = V.curve(bars(seq), win=12, drop_low=2, damp=0.8)
    cut = V.curve(bars(seq[:40]), win=12, drop_low=2, damp=0.8)
    for i in range(len(cut)):
        assert full[i]["v_hl"] == pytest.approx(cut[i]["v_hl"]), \
            "第 %d 个读数用到了未来的 K 线（未来函数）" % i


def test_curve_scales_to_percent():
    seq = [(100.0, 101.0, 99.0)] * 20            # hl = 2%
    cv = V.curve(bars(seq), win=10, drop_low=0, damp=1.0)
    assert cv[-1]["v_hl"] == pytest.approx(2.0)


def test_curve_first_points_are_none_until_enough_bars():
    cv = V.curve(bars([(100.0, 100.5, 99.5)] * 20), win=10, drop_low=2, damp=0.8)
    assert all(p["v_hl"] is None for p in cv[:9])
    assert cv[9]["v_hl"] is not None


def test_curve_n_field_is_capped_by_window():
    cv = V.curve(bars([(100.0, 100.5, 99.5)] * 30), win=10, drop_low=1, damp=0.8)
    assert cv[5]["n"] == 6
    assert cv[-1]["n"] == 10


# ---------------------------------------------------------------- 时刻对齐

def test_at_ts_takes_last_closed_bar_not_next():
    """★ 取 <= ts 的最后一根，不许取最近 future 那根。"""
    cv = [dict(ts=300_000, n=1, v_hl=0.1, v_cc=0.1),
          dict(ts=600_000, n=2, v_hl=0.2, v_cc=0.2)]
    assert V.at_ts(cv, 600_000)["v_hl"] == 0.2
    assert V.at_ts(cv, 899_999)["v_hl"] == 0.2      # 下一根还没收盘
    assert V.at_ts(cv, 299_999) is None             # 一根都还没收盘


# ---------------------------------------------------------------- 统计与判读

def test_pct_interpolates():
    assert V.pct([1, 2, 3, 4, 5], 0.5) == pytest.approx(3.0)
    assert V.pct([], 0.5) is None
    assert V.pct([7], 0.99) == pytest.approx(7.0)


def test_share_above():
    assert V.share_above([1.0, 2.0, 3.0, 4.0], 2.0) == pytest.approx(75.0)
    assert V.share_above([], 1.0) is None


def test_ratio_verdict_three_bands():
    assert "扛不住" in V.ratio_verdict(0.8)
    assert "勉强" in V.ratio_verdict(1.5)
    assert "扛得住" in V.ratio_verdict(3.0)
    assert "无法判定" in V.ratio_verdict(None)


def test_ratio_verdict_boundary_is_strict_less_than_one():
    """ratio 正好 1.0 属于「勉强」，不是「扛不住」——边界必须一致。"""
    assert "勉强" in V.ratio_verdict(1.0)


# ---------------------------------------------------------------- 只读 / 尺度

def test_thresholds_are_percent_scale():
    """★ 阈值必须是百分数（与曲线同尺度）。

    第一版写成 0.005 / 0.01（小数），而曲线已 scale=100 成百分数，
    结果每个阈值都判成「100% 的时间在阈值之上」—— 一个听起来像
    「波动率一直很高」的荒谬结论，而且不报错。
    """
    assert all(t >= 0.1 for t in V.REF_THRESHOLDS), \
        "REF_THRESHOLDS 用的是小数尺度，与曲线的百分数尺度不一致"


def test_is_read_only():
    _t = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "tools")
    src = open(os.path.join(_t, "vol_curve.py"), encoding="utf-8").read()
    assert "import sqlite3" not in src
    assert "sqlite3.connect" not in src
