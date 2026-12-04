# -*- coding: utf-8 -*-
"""P1-2：确认根数回测的纯函数（判据本身必须钉死）。

这些函数决定「改不改生产参数」，比回测数字本身更重要：
判据写错，再漂亮的数据也会给出反向结论。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "tools"))

import bt_break_holdout as B  # noqa: E402


# ---------------------------------------------------------------- 配对差
def test_pairing_requires_equal_length():
    with pytest.raises(ValueError):
        B.delta_ci([1.0, 2.0], [1.0])


def test_pairs_only_where_both_settled():
    """一方没结算出来的笔**整体丢掉**，不许当 0。

    把 None 当 0 会把「没结算出来」伪装成一笔打平 —— 于是均值被拉低，
    而人看不出这是数据缺失造成的。
    """
    a = [1.0, None, 3.0]
    b = [0.0, 5.0, 1.0]
    d = B.delta_ci(a, b)
    assert d.n == 2, "配对数应该只有两笔有效"
    assert d.mean == pytest.approx((1.0 - 0.0 + 3.0 - 1.0) / 2)
    assert d.lo < d.mean < d.hi


def test_delta_fields_are_not_swappable():
    """★ 回归：曾经把 (lo, hi, n) 当 (lo, hi, mean) 解包，
    于是报告里的 Δ 打印成了「配对笔数」。

    这里直接钉住字段语义：n 是笔数、mean 是均值，两者不相等。
    """
    a = [2.0, 4.0]
    b = [0.0, 0.0]
    d = B.delta_ci(a, b)
    assert d.n == 2
    assert d.mean == pytest.approx(3.0)
    assert d.mean != d.n, "mean 与 n 混了"


def test_identical_series_gives_zero_delta():
    a = [1.0, 2.0, 3.0, 4.0]
    d = B.delta_ci(a, a)
    assert d.n == 4
    assert d.mean == pytest.approx(0.0)
    assert d.lo == pytest.approx(0.0) and d.hi == pytest.approx(0.0)


def test_too_few_pairs_is_flagged_by_n():
    d = B.delta_ci([1.0], [0.0])
    assert d.n == 1


# ---------------------------------------------------------------- 统计
def test_core_stats_basic():
    st = B.core_stats([1.0, -1.0, 1.0, -1.0])
    assert st["n"] == 4
    assert st["net_per"] == pytest.approx(0.0)
    assert st["total"] == pytest.approx(0.0)
    assert st["sd"] > 0


def test_core_stats_ignores_none():
    st = B.core_stats([1.0, None, 3.0])
    assert st["n"] == 2 and st["net_per"] == pytest.approx(2.0)


def test_core_stats_empty():
    st = B.core_stats([])
    assert st["n"] == 0 and st["net_per"] == 0.0


# ---------------------------------------------------------------- 选参
def _res(nets):
    return {"nets": nets, "stats": B.core_stats(nets)}


def test_select_marks_baseline():
    by = {3: _res([0.0] * 40), 4: _res([0.1] * 40)}
    sel = B.select(by, 3)
    assert sel[3] == "基准"


def test_select_needs_significant_improvement():
    """一致的小改进（每笔都 +0.05）应当被选中：配对差方差为 0，CI 不跨 0。"""
    base = [0.0] * 40
    better = [0.05] * 40
    by = {3: _res(base), 4: _res(better)}
    sel = B.select(by, 3)
    assert sel[4].startswith("选中"), sel[4]


def test_select_rejects_noise():
    """上下乱跳、均值略正的改进**不该**被选中。"""
    import random
    random.seed(7)
    base = [random.uniform(-1, 1) for _ in range(40)]
    noisy = [x + random.uniform(-1, 1) for x in base]
    by = {3: _res(base), 4: _res(noisy)}
    sel = B.select(by, 3)
    assert not sel[4].startswith("选中"), "把噪音当成了信号：%s" % sel[4]


def test_select_reports_insufficient_sample():
    by = {3: _res([0.0] * 40), 4: _res([0.5] * 5)}
    sel = B.select(by, 3)
    assert "样本不足" in sel[4]


# ---------------------------------------------------------------- 留出验证
def test_verify_three_states():
    """三态：通过 / 未通过 / 样本不足。不许压成两态。"""
    base = [0.0] * 40
    by = {
        3: _res(base),
        4: _res([0.3] * 40),      # 明显更好 → 通过
        5: _res([-0.3] * 40),     # 明显更差 → 未通过
        6: _res([0.3] * 5),       # 样本不足
    }
    assert B.verify(4, "选中(x)", by, 3).startswith("通过")
    assert B.verify(5, "选中(x)", by, 3).startswith("未通过")
    assert B.verify(6, "选中(x)", by, 3).startswith("样本不足")


def test_verify_skips_when_not_selected():
    by = {3: _res([0.0] * 40), 4: _res([0.3] * 40)}
    assert B.verify(4, "未选中(x)", by, 3).startswith("不验证")


# ---------------------------------------------------------------- 纪律
def test_run_pass_restores_global():
    """★ 跑完必须把 CONFIRM_BARS 还原。

    生产状态机读的是模块级全局；不还原等于**回测顺手改了生产参数**，
    而且进程一退出看不出来。
    """
    from ai_trader.trading import break_rules as br
    old = br.CONFIRM_BARS
    try:
        B.run_pass([], [], [], None, None, [], 99)
        assert br.CONFIRM_BARS == old, "全局没还原"
    finally:
        br.CONFIRM_BARS = old


def test_baseline_must_be_in_scan():
    with pytest.raises(SystemExit):
        B.main(["--confirm", "4,5", "--baseline", "3"])
