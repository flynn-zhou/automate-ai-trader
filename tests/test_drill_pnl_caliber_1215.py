# -*- coding: utf-8 -*-
"""`tools/drill_chan_pb_1215.py --scan` 那张盈亏表的**口径**回归（2026-12-15）。

守的是用户当场指定的生产口径 —— 这张表要拿去判断「去掉最大一笔之后指标
是否改善」，口径一改，结论就换方向，而且没人看得出来：

    仓位：sizing.resolve_leverage(risk_usd, 止损%, margin=本金, cap=90,
                                  allow_shrink=True)，本金 100U / 风险 20% = 20U
    名义：notional = risk_usd / 止损宽度(小数)
    手数：qty = notional / 入场价（**不按步长取整**）
    费用：往返 0.07%（maker 0.02 + taker 0.05）—— **不是 0.09%**
    盈亏：(exit - entry) × qty - notional × 0.0007
    入场：**实际成交价**（不是计划价）

★ 这些用例不需要行情库（纯算式），所以没有 mp_klines.db 也照跑。
"""
import importlib.util
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_DRILL_PATH = os.path.join(ROOT, "tools", "drill_chan_pb_1215.py")


def _load_drill():
    spec = importlib.util.spec_from_file_location("drill_pnl_caliber",
                                                  _DRILL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


D = _load_drill()


def test_往返成本是007不是009():
    """研究口径的 cost_pct 必须与真实费率之和对上（0.07%）。"""
    cost = float(D.CH.production_params().cost_pct)
    assert cost == pytest.approx(0.07), (
        "cost_pct 变成了 %.4f%%：表里的净盈亏会整体好看/难看 %.0f%%"
        % (cost, abs(cost - 0.07) / 0.07 * 100.0))


def test_一笔的仓位与盈亏按公式():
    """入场 100000 / 止损 99000（1%）/ 出场 100500（+0.5%）。

      · 止损 1% → 安全杠杆 1/(2.5×1%+0.5%) = 33.333x（< 90x 上限）；
        装得下的风险 = 100×0.3333/1.3333 = 25U > 20U → 风险不被压小；
      · 名义 = 20 / 0.01 = 2000U；qty = 2000/100000 = 0.02
      · 毛盈亏 = 500 × 0.02 = 10U；往返费 = 2000 × 0.0007 = 1.4U
      · 净 = 8.6U；R = 500/1000 = 0.5
    """
    p = D.pnl_of(100000.0, 99000.0, 100500.0, 0.07)
    assert p["ok"] is True
    assert p["stop_frac"] == pytest.approx(0.01)
    assert p["risk_usd"] == pytest.approx(20.0)
    assert p["leverage"] == pytest.approx(1.0 / (2.5 * 0.01 + 0.005))
    assert p["notional"] == pytest.approx(2000.0)
    assert p["qty"] == pytest.approx(0.02)
    assert p["cost"] == pytest.approx(1.4)
    assert p["net"] == pytest.approx(8.6)
    assert p["r"] == pytest.approx(0.5)


def test_手续费只在名义上一次往返():
    """原价进原价出 → 净盈亏必须**恰好**是 -名义×0.0007，多一分都不行。

    这条同时钉住「费用不是按两边各收一次的名义」和「成本不重复计」：
    写成 0.09% 或 (进+出) 各 0.07% 都会让这个数变成 -1.8 / -2.8。
    """
    p = D.pnl_of(100000.0, 99000.0, 100000.0, 0.07)
    assert p["net"] == pytest.approx(-p["notional"] * 0.0007)
    assert p["net"] == pytest.approx(-1.4)


def test_入场用的是传入的成交价():
    """表里 entry 必须能是**成交价**（100000.0）而不是计划价（100010.0）。

    口径写的是「entry 用实际成交价」，所以 qty 与 R 的分母都跟着它走：
    这里把两个价差 10 点，止损 99000 时 1R 一个是 1000 一个是 1010，
    R 就不再相等 —— 谁把 entry 换回计划价，这条会红。
    """
    a = D.pnl_of(100000.0, 99000.0, 100500.0, 0.07)
    b = D.pnl_of(100010.0, 99000.0, 100500.0, 0.07)
    assert a["r"] == pytest.approx(500.0 / 1000.0)
    assert b["r"] == pytest.approx(490.0 / 1010.0)   # (100500-100010)/1010
    assert abs(a["net"] - b["net"]) > 1e-6


def test_没有成交价就没有仓位也不许当0():
    """未成交的候选：`ok=False`（不可计算），**不是**「净盈亏 0 的胜/平」。"""
    for entry, stop in ((0.0, 99000.0), (100000.0, 0.0), (100000.0, 100000.0)):
        p = D.pnl_of(entry, stop, 100500.0, 0.07)
        assert p["ok"] is False
        assert p["why"], "拒绝时没给出原因，表里会显示成一个莫名其妙的 0"
        assert p["net"] == 0.0 and p["notional"] == 0.0


def test_统计里去掉最大一笔就是去掉最赚的那笔():
    """`_stats` / `_print_stats` 的「去掉最大一笔」= 去掉 net 最大的那笔。

    用户判断标准就是这一条，所以它必须按**金额最大**去，不是「按绝对值」
    ——去掉最大亏损会把结果变好看，那是另一种美化。
    """
    vals = [-5.0, 100.0, -2.0]
    n, total, mean, wins, wr = D._stats(vals)
    assert (n, total, wins) == (3, 93.0, 1)
    assert mean == pytest.approx(31.0)
    rest = [v for v in vals if v != max(vals)]
    n2, total2, mean2, wins2, wr2 = D._stats(rest)
    assert (n2, total2, wins2) == (2, -7.0, 0)
    assert mean2 == pytest.approx(-3.5)
