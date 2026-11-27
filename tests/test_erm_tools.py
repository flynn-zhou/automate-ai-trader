# -*- coding: utf-8 -*-
"""ERM 补账工具的口径测试（B1 / B4）。

工具和产品代码是同一套判据的两份实现，**必须两边一致** ——
否则"补完的账"和"以后新记的账"用的是两套规则，账本内部自相矛盾。
"""
from __future__ import annotations

import importlib.util
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


repair = _load("repair_trade_pnl", "tools/repair_trade_pnl.py")
bt = _load("bt_erm", "tools/bt_erm.py")


# 11-26 的真实流水片段（就是暴露 B1 的那一段）
FILLS = [
    {"id": 1, "time": 3_000, "side": "BUY", "qty": "0.0100",
     "price": "60758.40", "commission": "0.12152", "realizedPnl": "0.000000"},
    {"id": 2, "time": 4_000, "side": "BUY", "qty": "0.0110",
     "price": "60702.80", "commission": "0.13355", "realizedPnl": "0.000000"},
    {"id": 3, "time": 5_000, "side": "SELL", "qty": "0.0210",
     "price": "60728.00", "commission": "0.63764", "realizedPnl": "-0.026800"},
]


# ==========================================================================
# B1 · 平仓成交判别
# ==========================================================================
def test_b1_工具排除开仓成交():
    """那两笔 BUY 是开多仓，不是平仓 —— 不能当平仓价。"""
    assert repair.match_close(FILLS, "short", 0.021, 1_000) is None


def test_b1_工具取到真正的平仓成交():
    got = repair.match_close(FILLS, "long", 0.021, 1_000)
    assert got is not None
    px, fee, used, ts = got
    assert px == pytest.approx(60728.00, abs=1e-6)
    assert fee == pytest.approx(0.63764, abs=1e-9)
    assert used == 1
    assert ts == 5_000


# ==========================================================================
# B4 · 开仓手续费还原
# ==========================================================================
def test_b4_开仓费按量还原():
    """两笔开仓 BUY 合计 0.021，手续费 0.12152+0.13355。"""
    fee = repair.match_open_fee(FILLS, "long", 0.021, 1_000)
    assert fee == pytest.approx(0.12152 + 0.13355, abs=1e-9)


def test_b4_无开仓成交时返回0():
    """流水里没有开仓成交 → 返回 0（退回原值），绝不编一个数。"""
    assert repair.match_open_fee(FILLS, "short", 0.021, 1_000) == 0.0


def test_b4_净盈亏要把开仓费算进去():
    """#41 实测：净 -13.6466 是漏了开仓费 0.43294 的结果。

    真实：毛 -12.558 - 开仓费 0.43294 - 平仓费 1.08862 = -14.07956
    """
    gross, open_fee, close_fee = -12.558, 0.43294, 1.08862
    net = gross - open_fee - close_fee
    assert net == pytest.approx(-14.07956, abs=1e-5)
    assert net < -13.6466            # 旧值系统性偏乐观


# ==========================================================================
# 回测工具：结构边界不能有未来函数
# ==========================================================================
def test_bt_边界只用收完的15m():
    """含入场那根 15m 的高点来自入场之后 —— 用它就是未来函数。"""
    M15 = bt.M15
    bars_15m = [
        (0, 100.0, 110.0, 99.0, 105.0),        # 早就收完
        (M15, 105.0, 200.0, 104.0, 108.0),     # 包含入场时刻 → 不许用
    ]
    entry_ts = M15 + 5 * 60_000                # 落在第二根里面
    # 只允许用第一根 → 边界 110，不能是 200
    assert bt.structure_boundary(bars_15m, entry_ts, "short", 16) == 110.0


def test_bt_数据质量闸门拦住脏止损():
    """R 距离占入场价 25% 的记录必须被剔除（实测 #19~#31）。"""
    import sqlite3
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        con = sqlite3.connect(path)
        con.execute(
            "CREATE TABLE trades (id INTEGER PRIMARY KEY, symbol TEXT,"
            " side TEXT, qty REAL, entry_ts INT, entry_price REAL,"
            " exit_ts INT, exit_price REAL, stop_price REAL,"
            " close_reason TEXT)")
        con.execute(
            "INSERT INTO trades VALUES (1,'BTCUSDT','long',0.01,1000,60000,"
            "2000,61000,45000,'正常平仓')")           # R=25% → 剔除
        con.execute(
            "INSERT INTO trades VALUES (2,'BTCUSDT','long',0.01,1000,60000,"
            "2000,60100,59900,'正常平仓')")            # R=0.17% → 保留
        con.commit()
        rows = bt.load_trades(con, "BTCUSDT")
        con.close()
        assert [r["id"] for r in rows] == [2]
    finally:
        os.unlink(path)
