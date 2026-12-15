# -*- coding: utf-8 -*-
"""`bt_params` 的 d_max 口径门禁（2026-12-04）。

## 这条门禁防的是什么

挂单策略的所有历史回测里，止损上限 `max_stop_pct` 一直是 **1.618%**，
而实盘是 **0.2819%** —— 差 **5.7 倍**。

原因是 `prod_max_stop_pct()` 拿了一个**全新的 `AppCfg()`** 当壳，
`max_leverage` 取 config 默认值 **22**，而生产库里
`app_settings["sizing.leverage"] = 83`（2026-12-03 在页面存的）。

`SettingsStore` 只有在 `main.py` 启动时才会 `apply_to(tcfg)`，
回测工具没有那一步，于是**静默**用了一个和实盘不同的杠杆。

后果：回测的止损被放得比实盘宽 5.7 倍，仓位按同样的风险算出来更小，
盈亏比、胜率、净 R 全都不可与实盘比较 —— 而且回测自己不会报错。

这就是「同一件事两个来源」的典型：同一个 `max_stop_pct`，
生产的算法正确、工具的输入错了，两边都不觉得有问题。
"""
import math
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "tools") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "tools"))


def _bt():
    import bt_params
    return bt_params


# ------------------------------------------------ 公式本身
def test_83倍杠杆推出的_dmax_必须等于实盘那个点():
    """实盘 2026-12-04 17:40 那张计划：入场 50831.70、止损 50724.97。

    止损距离 106.73 点 = 入场价 0.2100%。
    而 0.2100% = d_max − 往返成本 = 0.2819% − 0.07196%。
    所以 d_max 必须是 0.2819%（83x），不是 1.618%（22x）。
    """
    bt = _bt()
    pct = bt.prod_max_stop_pct(leverage=83, verbose=False)
    assert pct == pytest.approx(0.28192771084337354, rel=1e-9)

    # 用这个 d_max 复算实盘那笔的止损，必须还原出 106.73 点
    px = 50831.70
    cost_pts = 36.58
    cost_pct = cost_pts / px * 100.0
    dist = px * (pct - cost_pct) / 100.0
    assert round(dist, 2) == 106.73


def test_22倍杠杆推出_1_618():
    """config 默认值那条线也要钉住 —— 它是「工具以前的输入」。"""
    bt = _bt()
    pct = bt.prod_max_stop_pct(leverage=22, verbose=False)
    assert pct == pytest.approx(1.6181818181818184, rel=1e-9)


def test_杠杆越高_止损上限越小():
    """单调性：杠杆升高 → 爆仓距离变近 → 允许的止损必须收紧。

    方向搞反的话，高杠杆会给出更宽的止损，仓位被放大到爆仓 ——
    这是下单前最后一道数学防线，不允许反。
    """
    bt = _bt()
    seq = [bt.prod_max_stop_pct(leverage=x, verbose=False)
           for x in (10, 22, 50, 83, 100)]
    for a, b in zip(seq, seq[1:]):
        assert b < a, "杠杆升高时止损上限必须下降：%r" % (seq,)


def test_杠杆上限_100倍时_dmax_应是正数():
    bt = _bt()
    assert bt.prod_max_stop_pct(leverage=100, verbose=False) > 0


# ------------------------------------------------ 静默降级
def test_读不到生产设置库时必须显式警告(capsys):
    """★ 这是本次修的核心：不许静默用 config 默认杠杆。

    把一个不存在的路径当作设置库，函数必须
      1) 仍然返回一个可用的数（回测不能因为缺库就跑不起来）；
      2) 但在 stdout 里**喊出来**，说明口径来源和后果。
    """
    bt = _bt()
    old = bt.prod_sizing_settings
    try:
        bt.prod_sizing_settings = lambda path=None: None
        capsys.readouterr()
        pct = bt.prod_max_stop_pct(verbose=True)
        out = capsys.readouterr().out
    finally:
        bt.prod_sizing_settings = old
    assert pct > 0
    assert "读不到生产设置库" in out
    assert "不可与实盘比较" in out, (
        "警告必须说清后果，否则读者会以为是无关紧要的提示")


def test_能读到设置库时用库里的杠杆(capsys):
    bt = _bt()
    old = bt.prod_sizing_settings
    try:
        bt.prod_sizing_settings = lambda path=None: {
            "sizing.capital": 100.0,
            "sizing.risk_pct": 15.0,
            "sizing.leverage": 83.0,
        }
        capsys.readouterr()
        pct = bt.prod_max_stop_pct(verbose=True)
        out = capsys.readouterr().out
    finally:
        bt.prod_sizing_settings = old
    assert pct == pytest.approx(0.28192771084337354, rel=1e-9)
    assert "83" in out


def test_显式_leverage_优先于读库(capsys):
    """回测要能强制指定杠杆，不被本机那个库左右。"""
    bt = _bt()
    old = bt.prod_sizing_settings
    try:
        bt.prod_sizing_settings = lambda path=None: {
            "sizing.leverage": 83.0}
        pct = bt.prod_max_stop_pct(leverage=22, verbose=False)
    finally:
        bt.prod_sizing_settings = old
    assert pct == pytest.approx(1.6181818181818184, rel=1e-9)


def test_pending_params_也会透传杠杆():
    bt = _bt()
    old = bt.prod_sizing_settings
    try:
        bt.prod_sizing_settings = lambda path=None: None
        p83 = bt.prod_pending_params(leverage=83)
        p22 = bt.prod_pending_params(leverage=22)
        bt.prod_pending_params()
    finally:
        bt.prod_sizing_settings = old
    assert p83.max_stop_pct == pytest.approx(0.28192771084337354, rel=1e-9)
    assert p22.max_stop_pct == pytest.approx(1.6181818181818184, rel=1e-9)
    assert p83.max_stop_pct < p22.max_stop_pct


# ------------------------------------------------ 与实盘配置的矛盾（已消失）
def test_最小止损删除后_下限与杠杆上限不再交叉():
    """★ 那个「两条界限交叉」的矛盾已经**消失**，这条测试改成钉住它消失的原因。

    历史（2026-12-14 早间）：配置里 `min_stop_pct = 0.40%`（止损不得窄于它），
    而 83x 推出来的 `max_stop_pct = 0.2819%`（不得宽于它）——
    **0.40% > 0.2819%，没有任何止损能同时满足**。当时没炸，只是因为
    挂单链路根本不检查下限，于是配置页那个数对挂单策略完全无效。

    用户同日裁决「DEFAULT_MIN_STOP_PCT 从全系统删除！！！！」之后：
    下限这个旋钮**不存在了**，交叉也就不存在了 —— 剩下的只有上界
    （止损不能宽到爆仓先于止损），而上界仍按杠杆逐档推导。所以这里改成：

      1. `TradingCfg` 上不许再有 `min_stop_pct`（下限被删除，不是改 0）；
      2. 上界仍随杠杆逐档变化，且**永远为正**（去掉下限后不需要再和谁比大小）；
      3. 那个「0.40% > 0.2819%」的算术关系不再成立 —— 因为 0.40% 这一侧没了。
    """
    bt = _bt()
    from ai_trader.config import AppCfg

    trading = AppCfg().trading
    assert not hasattr(trading, "min_stop_pct"), (
        "min_stop_pct 又回到 TradingCfg 上了 —— 2026-12-14 用户裁决已删除该概念")

    max_stop83 = bt.prod_max_stop_pct(leverage=83, verbose=False)
    max_stop22 = bt.prod_max_stop_pct(leverage=22, verbose=False)
    assert max_stop83 > 0 and max_stop22 > 0
    # 上界仍按杠杆推导：杠杆越大，允许的止损越窄（这条没变）
    assert max_stop83 < max_stop22, (max_stop83, max_stop22)
    assert max_stop83 == pytest.approx(0.28192771084337354, rel=1e-9)


# ============================================================ 甲方案（T4）

class _Bar(object):
    __slots__ = ("ts", "o", "h", "l", "c")

    def __init__(self, ts, o, h, l, c):
        self.ts, self.o, self.h, self.l, self.c = (
            int(ts), float(o), float(h), float(l), float(c))


def _bars5(n=14, amp=296.30, t0=1000000):
    return [_Bar(t0 + i * 300000, 100.0, 100.0 + amp, 100.0, 105.0)
            for i in range(n)]


def _bars15_from(lows, highs, step=900000, t0=1000000):
    return [_Bar(t0 + i * step, lo, hi, lo, hi)
            for i, (lo, hi) in enumerate(zip(lows, highs))]


def test_新口径不再依赖_max_stop_pct():
    """甲方案下 R 由结构位/波动率定，`max_stop_pct` 换多少都不影响结果。"""
    bt = _bt()
    from ai_trader.trading.pending_plan import PendingParams

    b5 = _bars5()
    b15 = _bars15_from([80.0] * 6 + [90.0] * 6, [120.0] * 12)
    entry, close_ms = 100.0, 1000000 + 13 * 300000
    a = bt.prod_r_caliber(b15, b5, entry, "up", close_ms,
                          params=PendingParams(max_stop_pct=0.2819))
    b = bt.prod_r_caliber(b15, b5, entry, "up", close_ms,
                          params=PendingParams(max_stop_pct=1.6182))
    assert a["stop_distance"] == pytest.approx(b["stop_distance"], abs=1e-9)
    assert a["target_distance"] == pytest.approx(b["target_distance"], abs=1e-9)


def test_prod_r_caliber_的止损就是两条候选的最大值():
    """不变式：stop_distance == max(结构位距离, k_stop × 振幅中位)。"""
    bt = _bt()
    b5 = _bars5()
    b15 = _bars15_from([80.0] * 6 + [90.0] * 6, [120.0] * 12)
    d = bt.prod_r_caliber(b15, b5, 100.0, "up", 1000000 + 13 * 300000)
    cand = [3.0 * d["vol5_median"]]
    if d["struct_stop_dist"]:
        cand.append(d["struct_stop_dist"])
    assert d["stop_distance"] == pytest.approx(max(cand), abs=0.02)


def test_prod_r_caliber_的止盈就是两条候选的最大值():
    bt = _bt()
    b5 = _bars5()
    b15 = _bars15_from([80.0] * 6 + [90.0] * 6, [120.0] * 12)
    d = bt.prod_r_caliber(b15, b5, 100.0, "up", 1000000 + 13 * 300000)
    cand = [6.0 * d["vol5_median"]]
    if d["struct_target_dist"]:
        cand.append(0.8 * d["struct_target_dist"])
    assert d["target_distance"] == pytest.approx(max(cand), abs=0.02)


def test_prod_r_caliber_杠杆随止损单调且只夹物理上限():
    bt = _bt()
    from ai_trader.trading import policy

    # 15m 高低点都单调下降 → 没有任何摆动点 → 结构位为 None，
    # R 完全由波动率给。这样杠杆的单调性只反映「止损变宽」这一件事。
    flat15 = _bars15_from([120.0 - i for i in range(12)],
                          [130.0 - i for i in range(12)])
    prev = None
    for amp in (0.3, 0.8, 1.5, 2.5):
        d = bt.prod_r_caliber(flat15, _bars5(amp=amp), 100.0, "up",
                              1000000 + 13 * 300000)
        assert d["struct_stop_dist"] is None, "构造失败：本来该没有结构位"
        assert 0.0 < d["leverage"] <= policy.EXCHANGE_MAX_LEVERAGE
        if prev is not None:
            assert d["leverage"] < prev, (
                "止损变宽时杠杆必须下降：%.3f → %.3f" % (prev, d["leverage"]))
        prev = d["leverage"]


def test_describe_struct_caliber_字段齐全():
    bt = _bt()
    d = bt.describe_struct_caliber(verbose=False)
    for k in ("k_stop", "k_target", "struct_tp_discount", "structure_pivot",
              "vol5_window", "safety_multiple", "exchange_max_leverage",
              "stop_rule", "target_rule", "leverage_rule"):
        assert k in d, "口径描述缺少 %r —— 回测报告就无法自证用的哪一版" % k
    assert d["exchange_max_leverage"] == pytest.approx(125.0)
