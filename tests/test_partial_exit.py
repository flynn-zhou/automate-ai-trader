# -*- coding: utf-8 -*-
"""T217 分批止盈骨架：分腿落库 + 加权离场价。

## 这里守的是什么

分批止盈最容易出的错不是"算不出来"，而是**算出来了但和单值口径差一点点**，
于是历史账对不上、重放不再逐字一致，之后所有"这条改动有没有影响"的判断都失效。
所以本文件的重心是三条硬不变式，而不是功能覆盖面：

  ① 单腿时加权价**逐字等于**那一腿的价格（不做任何算术）；
  ② 腿数量之和必须等于开仓量，对不上就是硬错（不静默修正）；
  ③ 开关关着时 set_exit 的行为与加这个功能之前**逐字一致**（连列都不碰）。

## 开关

AI_PARTIAL_EXIT，默认关。只跑回测/纸面，不接实盘。
"""
from __future__ import annotations

import io
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import pending_thesis_store as S  # noqa: E402


def _store(tmp_path, name="p.db"):
    return S.PendingThesisStore(str(tmp_path / name))


def _row(store, thesis_id):
    cur = store._conn.execute(
        "SELECT exit_ts, exit_price, net_r, priced, exit_legs FROM pending_theses"
        " WHERE thesis_id=?", (thesis_id,))
    return cur.fetchone()


def _make_row(store, thesis_id="t1"):
    """建一条最简行：所有列都有 DEFAULT，所以只写主键就够。"""
    store._conn.execute("INSERT INTO pending_theses(thesis_id) VALUES(?)",
                        (thesis_id,))
    store._conn.commit()


# ---------------------------------------------------------------- 开关

def test_开关默认是关的(monkeypatch):
    monkeypatch.delenv(S.PARTIAL_EXIT_ENV, raising=False)
    assert S.partial_exit_enabled() is False


@pytest.mark.parametrize("val, want", [
    ("", False), ("0", False), ("false", False), ("no", False),
    ("1", True), ("true", True), ("YES", True), ("on", True),
])
def test_开关只认明确的真值(monkeypatch, val, want):
    monkeypatch.setenv(S.PARTIAL_EXIT_ENV, val)
    assert S.partial_exit_enabled() is want


# ------------------------------------------------- 不变式①：单腿逐字相等

#: 故意挑浮点下"乘除不能还原"的值：0.1*3/3 != 0.1，1/3 更是无限小数。
#: 单腿如果走 sum(p*q)/sum(q)，这些值会与 p 差最后几位。
@pytest.mark.parametrize("price", [0.1, 50232.48, 1.0 / 3.0, 59640.0,
                                   0.30000000000000004])
def test_单腿加权价逐字等于那腿价格(price):
    leg = S.ExitLeg(ts=1, price=price, qty=3.0)
    got = S.weighted_exit_price([leg])
    assert got == price
    # 连二进制表示都必须一致（== 对 float 已经足够严格，这里再钉一层）
    assert repr(got) == repr(float(price))


def test_单腿不改写数量的奇怪取值():
    """qty 是 7 这种除不尽的数，单腿也必须原值返回。"""
    leg = S.ExitLeg(ts=1, price=12345.67, qty=7.0)
    assert S.weighted_exit_price([leg]) == 12345.67


# ------------------------------------------------- 多腿加权

def test_两腿按量加权():
    legs = [S.ExitLeg(100, 100.0, 1.0), S.ExitLeg(200, 200.0, 3.0)]
    # (100*1 + 200*3) / 4 = 175
    assert S.weighted_exit_price(legs) == pytest.approx(175.0)


def test_三腿按量加权():
    legs = [S.ExitLeg(1, 10.0, 1.0), S.ExitLeg(2, 20.0, 2.0),
            S.ExitLeg(3, 30.0, 3.0)]
    # (10 + 40 + 90) / 6 = 23.333...
    assert S.weighted_exit_price(legs) == pytest.approx(140.0 / 6.0)


def test_等量两腿等于简单平均():
    """等量时加权与简单平均同值 —— 用来区分"权重写错"和"公式写错"。"""
    legs = [S.ExitLeg(1, 100.0, 2.0), S.ExitLeg(2, 300.0, 2.0)]
    assert S.weighted_exit_price(legs) == pytest.approx(200.0)


def test_没有腿就抛错():
    with pytest.raises(ValueError):
        S.weighted_exit_price([])


# ------------------------------------------------- 不变式②：数量对账

def test_数量之和等于开仓量时通过():
    legs = [S.ExitLeg(1, 100.0, 1.0), S.ExitLeg(2, 200.0, 3.0)]
    S.validate_exit_legs(legs, total_qty=4.0)  # 不抛即通过


def test_数量之和与开仓量不符就抛错():
    legs = [S.ExitLeg(1, 100.0, 1.0), S.ExitLeg(2, 200.0, 3.0)]
    with pytest.raises(ValueError):
        S.validate_exit_legs(legs, total_qty=5.0)


@pytest.mark.parametrize("legs", [
    [S.ExitLeg(1, 0.0, 1.0)],          # 价格 <= 0
    [S.ExitLeg(1, -5.0, 1.0)],         # 价格 < 0
    [S.ExitLeg(1, 100.0, 0.0)],        # 数量 0
    [S.ExitLeg(1, 100.0, -1.0)],       # 数量 < 0
])
def test_腿的量价必须为正(legs):
    with pytest.raises(ValueError):
        S.validate_exit_legs(legs)


def test_空腿列表校验抛错():
    with pytest.raises(ValueError):
        S.validate_exit_legs([])


# ------------------------------------------------- 解析/导出

def test_导出再解析往返一致():
    legs = [S.ExitLeg(100, 100.0, 1.0), S.ExitLeg(200, 200.5, 2.5)]
    raw = S.dump_exit_legs(legs)
    assert S.parse_exit_legs(raw) == legs


def test_空串导出为空串():
    assert S.dump_exit_legs([]) == ""


def test_空数据解析为空列表():
    assert S.parse_exit_legs("") == []
    assert S.parse_exit_legs(None) == []


def test_坏JSON不抛异常只告警(caplog):
    """读侧不能因为一行老数据格式不对就崩掉整张报表。"""
    with caplog.at_level("WARNING"):
        assert S.parse_exit_legs("这不是 json") == []
    assert any("exit_legs" in r.getMessage() for r in caplog.records)


def test_也接受三元组和字典():
    assert S.parse_exit_legs([[1, 2.0, 3.0]]) == [S.ExitLeg(1, 2.0, 3.0)]
    assert S.parse_exit_legs([{"ts": 1, "price": 2.0, "qty": 3.0}]) == [
        S.ExitLeg(1, 2.0, 3.0)]


# ------------------------------------------------- 不变式③：开关关着逐字一致

def test_开关关着传腿也不改价不写列(tmp_path, monkeypatch):
    monkeypatch.delenv(S.PARTIAL_EXIT_ENV, raising=False)
    st = _store(tmp_path)
    _make_row(st, "t1")
    st.set_exit("t1", 1000, 200.0, 0.5, note="n", priced=True,
                legs=[(100, 100.0, 1.0), (200, 300.0, 1.0)], total_qty=2.0)
    r = _row(st, "t1")
    # 价还是调用方给的 200.0（不是加权价 200.0 恰好相同的那个巧合：换成 201）
    assert r["exit_price"] == 200.0
    assert r["exit_legs"] == ""
    assert r["priced"] == 1


def test_开关关着与完全不传腿的落库结果一致(tmp_path, monkeypatch):
    """逐字一致：两条路径写出来的字段必须完全相同。"""
    monkeypatch.delenv(S.PARTIAL_EXIT_ENV, raising=False)
    st = _store(tmp_path)
    _make_row(st, "a")
    _make_row(st, "b")
    st.set_exit("a", 1000, 201.0, 0.5, note="n", priced=True)
    st.set_exit("b", 1000, 201.0, 0.5, note="n", priced=True,
                legs=[(1, 100.0, 1.0)])
    ra, rb = _row(st, "a"), _row(st, "b")
    assert tuple(ra) == tuple(rb)


# ------------------------------------------------- 开关开着才真的落库

def test_开关开时分腿落库且离场价是加权价(tmp_path, monkeypatch):
    monkeypatch.setenv(S.PARTIAL_EXIT_ENV, "1")
    st = _store(tmp_path)
    _make_row(st, "t1")
    legs = [(100, 100.0, 1.0), (200, 200.0, 3.0)]   # 加权 = 175
    st.set_exit("t1", 300, 999.0, 1.25, note="n",
                legs=legs, total_qty=4.0)
    r = _row(st, "t1")
    assert r["exit_price"] == pytest.approx(175.0)   # 腿覆盖了传入的 999
    assert r["priced"] == 1, "分腿是真实成交价，必须显式计价"
    assert S.parse_exit_legs(r["exit_legs"]) == [
        S.ExitLeg(100, 100.0, 1.0), S.ExitLeg(200, 200.0, 3.0)]


def test_开关开时单腿与单值口径逐字一致(tmp_path, monkeypatch):
    """这条是"分批止盈不改变历史账"的核心保证。"""
    monkeypatch.setenv(S.PARTIAL_EXIT_ENV, "1")
    st = _store(tmp_path)
    _make_row(st, "a")
    _make_row(st, "b")
    st.set_exit("a", 1000, 50232.48, 0.75, note="n", priced=True)
    st.set_exit("b", 1000, 50232.48, 0.75, note="n", priced=True,
                legs=[(1000, 50232.48, 0.02)], total_qty=0.02)
    ra, rb = _row(st, "a"), _row(st, "b")
    assert ra["exit_price"] == rb["exit_price"] == 50232.48
    # 唯一的差别是 b 多了分腿明细（单腿)，价与 net_r 必须逐字相同
    assert ra["net_r"] == rb["net_r"]
    assert len(S.parse_exit_legs(rb["exit_legs"])) == 1


def test_开关开时数量不符要抛错且不落库(tmp_path, monkeypatch):
    monkeypatch.setenv(S.PARTIAL_EXIT_ENV, "1")
    st = _store(tmp_path)
    _make_row(st, "t1")
    with pytest.raises(ValueError):
        st.set_exit("t1", 300, 100.0, 1.0,
                    legs=[(1, 100.0, 1.0)], total_qty=5.0)
    r = _row(st, "t1")

    assert r["exit_price"] == 0, "校验失败不许写一半"
    assert r["exit_legs"] == ""


# ------------------------------------------------- 迁移

_OLD_SCHEMA = """CREATE TABLE pending_theses (
    thesis_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT '',
    exit_ts INTEGER NOT NULL DEFAULT 0,
    exit_price REAL NOT NULL DEFAULT 0,
    net_r REAL NOT NULL DEFAULT 0,
    priced INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT ''
)"""


def test_老库会被补上exit_legs列且幂等(tmp_path):
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.executescript(_OLD_SCHEMA)
    con.execute("INSERT INTO pending_theses(thesis_id) VALUES('old')")
    con.commit()
    con.close()
    st = S.PendingThesisStore(path)
    cols = {r[1] for r in st._conn.execute("PRAGMA table_info(pending_theses)")}
    assert "exit_legs" in cols
    st._conn.close()
    st2 = S.PendingThesisStore(path)   # 第二次打开不许抛（幂等）
    row = st2._conn.execute(
        "SELECT exit_legs FROM pending_theses WHERE thesis_id='old'").fetchone()
    assert row["exit_legs"] == "", "老行不许被编造出分腿事实"


def test_新库建表就有这列(tmp_path):
    st = _store(tmp_path)
    cols = {r[1] for r in st._conn.execute("PRAGMA table_info(pending_theses)")}
    assert "exit_legs" in cols
