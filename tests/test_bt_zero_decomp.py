# -*- coding: utf-8 -*-
"""`tools/bt_zero_decomp.py` 的门禁。

重点不是"能不能跑"，而是**ZERO-1 量出的那个 bug 不会再出现**：

`calibrate_wicks_gate.py` 用 `idx15.get(int(pl.effective_claim_ts), 0)` 定位
状态机起点 —— 5m 形态的时间戳不是 15m 序号表的键，`.get` 返回 0，
于是 69% 的计划从数据第一根开始结算。三引线因此从 −0.048 变成 −0.487。

所以这里的头两条测试针对的是**「查不到时会发生什么」**：
必须跨周期取到下一根、必须越界抛错，绝不允许静默退回 0。
"""
from __future__ import annotations

import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B              # noqa: E402
import bt_zero_decomp as Z          # noqa: E402

M15 = 900_000
M5 = 300_000
T0 = 1_714_521_600_000              # 某个 15m 边界


def _plan(claim_ts=0, bar_ts=T0, bar_space="5m"):
    return types.SimpleNamespace(claim_ts=claim_ts, bar_ts=bar_ts,
                                 bar_space=bar_space)


def _grid(n=6):
    return [T0 + i * M15 for i in range(n)]


# ---------------------------------------------------------------- 起点定位

def test_5m的claim在15m网格上取下一根而不是归零():
    """★ 这条是 ZERO-1 那个 bug 的回归门禁。

    claim_ts 落在两根 15m 之间时，必须 bisect 到**后面那根**，
    而不是 `.get(..., 0)` 那样退回第 0 根。
    """
    ts15 = _grid(6)
    # 第 2 根 15m（下标 1）之后再走 2 根 5m → cut 落在下标 1 与 2 之间
    claim = ts15[1] + 2 * M5
    i = Z.resolve_start(ts15, _plan(claim_ts=claim), "15m")
    assert i == 2, "应取 cut 之后的第一根（下标 2），实际 %d" % i
    assert i != 0, "退回 0 就是 calibrate_wicks_gate 的 bug 复现"
    # cut 必须不晚于定位到的根（时间戳语义，不是下标语义）
    assert ts15[i] >= claim + M5


def test_claim正好落在15m边界时取它之后那根():
    ts15 = _grid(6)
    claim = ts15[2]                       # 恰好在边界上
    i = Z.resolve_start(ts15, _plan(claim_ts=claim), "15m")
    # cut = claim + 5m，所以是下一根（下标 3），不是自己
    assert i == 3


def test_没有claim时按bar_ts加本序列周期():
    ts15 = _grid(6)
    i5 = Z.resolve_start(ts15, _plan(bar_ts=ts15[1], bar_space="5m"), "15m")
    i15 = Z.resolve_start(ts15, _plan(bar_ts=ts15[1], bar_space="15m"), "15m")
    # 5m 形态：cut = bar_ts + 5m → 落在下标 2
    assert i5 == 2
    # 15m 形态：cut = bar_ts + 15m → 正好是下标 2 那根的 ts
    assert i15 == 2


def test_起点越界必须抛错而不是跳过():
    """**不许静默返回 0 或 None** —— 越界是一个必须可见的事件。"""
    ts15 = _grid(3)
    late = ts15[-1] + 10 * M15
    with pytest.raises(ValueError):
        Z.resolve_start(ts15, _plan(claim_ts=late), "15m")


def test_空序列必须抛错():
    with pytest.raises(ValueError):
        Z.resolve_start([], _plan(claim_ts=T0), "15m")


# ---------------------------------------------------------------- 费与三分

def test_费种必须跟单型走_STOP比LIMIT贵():
    """C2：倒V/EMA拒绝 是 STOP 入场，费率 0.0010；限价入场 0.0007。

    写死一个数会系统性低估成本 —— 这是 CONVENTION 记的第三次事故。
    """
    limit = _B.fee_r(100.0, 1.0, "LIMIT", "MARKET")
    stop = _B.fee_r(100.0, 1.0, "STOP", "MARKET")
    assert stop > limit, "STOP 入场应更贵"
    assert limit == pytest.approx(100.0 * _B.fee_rate("LIMIT", "MARKET"))
    assert stop == pytest.approx(100.0 * _B.fee_rate("STOP", "MARKET"))


def test_佣金按R折算随止损距离变化():
    """risk 越小，同一笔手续费折成 R 越大 —— 夹紧止损会放大费率。"""
    wide = _B.fee_r(100.0, 2.0, "LIMIT", "MARKET")     # risk 2%
    tight = _B.fee_r(100.0, 0.5, "LIMIT", "MARKET")    # risk 0.5%
    assert tight == pytest.approx(wide * 4)


def test_毛费净三分自洽():
    rs = [dict(gross_r=2.0, fee_r=0.1, net_r=1.9),
          dict(gross_r=-1.0, fee_r=0.1, net_r=-1.1)]
    st = Z.core_stats(rs)
    assert st["gross"] == pytest.approx(1.0)
    assert st["fee"] == pytest.approx(0.2)
    assert st["net"] == pytest.approx(st["gross"] - st["fee"])


# ---------------------------------------------------------------- 统计纪律

def test_CI跨0时不许声称方向():
    """CI 跨 0 的形态只能写「无法判定」，不许写「负期望」。"""
    rs = [dict(gross_r=v, fee_r=0.1, net_r=v - 0.1)
          for v in (50.0, -50.0, 30.0, -30.0, 10.0, -10.0)]
    st = Z.core_stats(rs)
    assert st["lo"] < 0 < st["hi"]
    assert Z.have_cross_ci(st) is True


def test_样本同号才允许声明方向():
    rs = [dict(gross_r=v, fee_r=0.05, net_r=v - 0.05)
          for v in (3.0, 2.5, 4.0, 3.5, 2.0, 5.0)]
    st = Z.core_stats(rs)
    assert st["lo"] > 0
    assert Z.have_cross_ci(st) is False


def test_MDE随样本量下降():
    sd = 1.5
    assert Z.need_n_for(0.1, sd) > Z.need_n_for(0.3, sd)
    assert Z.need_n_for(0.0, sd) == float("inf")


def test_尾部集中度_少数巨亏单():
    """5 笔里 1 笔亏 100R，其余 +1R：最亏 5% 的单占总亏损 100%。"""
    rs = [dict(gross_r=-100.0, fee_r=0.0, net_r=-100.0)]
    rs += [dict(gross_r=1.0, fee_r=0.0, net_r=1.0) for _ in range(4)]
    tl = Z.tail_stats(rs)
    assert tl["max_loss"] == pytest.approx(-100.0)
    assert tl["top5_loss_share"] == pytest.approx(1.0)
    # 盈亏比：赢家均值 1，输家均值 100
    assert tl["payoff"] == pytest.approx(1.0 / 100.0)


def test_尾部集中度_亏损均匀时接近笔数占比():
    rs = [dict(gross_r=-1.0, fee_r=0.0, net_r=-1.0) for _ in range(100)]
    tl = Z.tail_stats(rs)
    # 100 笔全亏，最亏的 5 笔占 5%
    assert tl["top5_loss_share"] == pytest.approx(0.05, abs=1e-9)


def test_分位数():
    assert Z.quantile([], 0.5) is None
    assert Z.quantile([7.0], 0.9) == 7.0
    assert Z.quantile([1.0, 2.0, 3.0], 0.5) == pytest.approx(2.0)
    assert Z.quantile([0.0, 10.0], 0.25) == pytest.approx(2.5)


# ---------------------------------------------------------------- 方向归属

def test_镜像版必须归回基准形态():
    """★ 这条防的是「镜像方向被整批丢掉」。

    `detect_all(include_mirror=True)` 的镜像计划带的是**另一个 kind 名**
    （由 `_variant_name` 生成）。按 `pl.kind` 分组、只报基准名字，
    就会把镜像方向静默丢光 —— ZERO-2 第一版正是如此（三引线 n=448
    其实只有做多）。映射必须走 `_variant_name`（唯一来源）。
    """
    from ai_trader.trading import pending_plan as P
    vmap = Z.variant_map([P.KIND_WICKS])
    assert len(vmap) == 2, "一个形态应有基准版+镜像版两个名字"
    labels = list(vmap.values())
    assert {d for _b, d in labels} == {P.UP, P.DOWN}
    assert {b for b, _d in labels} == {P.KIND_WICKS}


def test_基准方向按PATTERN_SPEC而不是字面方向():
    """三引线/倒V 的基准方向是 UP，EMA拒绝是 DOWN —— 名字里的「下跌」不代表方向。"""
    from ai_trader.trading import pending_plan as P
    vmap = Z.variant_map(list(P.KINDS))
    assert vmap[P._variant_name(P.KIND_WICKS, P.UP)][1] == P.UP
    assert vmap[P._variant_name(P.KIND_EMA_REJECT, P.UP)][1] == P.UP
    # EMA拒绝 的基准版是 DOWN（下跌里做空）
    assert P.PATTERN_SPEC[P.KIND_EMA_REJECT]["direction"] == P.DOWN
    assert P.PATTERN_SPEC[P.KIND_WICKS]["direction"] == P.UP
