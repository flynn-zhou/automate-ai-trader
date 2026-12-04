# -*- coding: utf-8 -*-
"""P1-1：统计口径必须排除占位出场价的行。

12-04 那 6 笔里 3 笔（−55.83U）是对账接管的账务修复，不是策略交易。
混进统计会得出「策略在亏钱」的错误结论，于是去改本来没问题的参数。
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "tools"))

import stats_scope  # noqa: E402


def _mkdb(tmp_path, with_col=True, rows=None):
    db = str(tmp_path / "t.db")
    con = sqlite3.connect(db)
    col = ", exit_price_known INTEGER DEFAULT 1" if with_col else ""
    con.execute("""CREATE TABLE trades (
        id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, qty REAL,
        entry_ts INTEGER, entry_price REAL, exit_ts INTEGER, exit_price REAL,
        pnl_gross REAL, pnl_net REAL, fee REAL, close_reason TEXT,
        paper INTEGER%s)""" % col)
    con.commit()
    for r in (rows or []):
        con.execute("INSERT INTO trades (exit_ts, exit_price, pnl_gross, "
                    "close_reason, exit_price_known) VALUES (?,?,?,?,?)", r)
    con.commit()
    con.close()
    return db


def test_unpriced_rows_are_excluded(tmp_path):
    db = _mkdb(tmp_path, rows=[
        (1000, 51000.0, -10.0, "止损", 1),     # 真实
        (2000, 52000.0, 20.0, "止盈", 1),      # 真实
        (3000, 56070.8, 0.0, "价未知，按入场价占位", 0),   # 占位
    ])
    sc = stats_scope.inspect(db)
    assert sc.migrated is True
    assert sc.ok_rows == 2, "占位行没被排除"
    assert sc.unpriced_rows == 1
    assert sc.total_closed == 3
    # 提示必须说清楚排了几笔
    assert "1" in sc.warning() and "占位" in sc.warning()


def test_where_clause_filters_unpriced(tmp_path):
    db = _mkdb(tmp_path, rows=[
        (1000, 51000.0, -10.0, "止损", 1),
        (3000, 56070.8, 0.0, "占位", 0),
    ])
    sc = stats_scope.inspect(db)
    con = sqlite3.connect(db)
    got = con.execute("SELECT COUNT(*) FROM trades WHERE %s" % sc.where
                      ).fetchone()[0]
    bad = con.execute("SELECT COUNT(*) FROM trades WHERE %s"
                      % sc.where_unpriced).fetchone()[0]
    con.close()
    assert got == 1 and bad == 1


def test_unmigrated_db_is_reported_not_silently_trusted(tmp_path):
    """★ 列不存在时不许静默当成「全部可信」。

    本仓库最贵的一类缺陷就是沉默的失效：数字照给、什么都不说，
    读者以为它是可信的。
    """
    db = _mkdb(tmp_path, with_col=False, rows=[])
    sc = stats_scope.inspect(db)
    assert sc.migrated is False
    assert "未迁移" in sc.warning(), "库没迁移却不告诉读者"
    assert "不可全信" in sc.warning()


def test_migrated_db_without_placeholders_is_quiet(tmp_path):
    db = _mkdb(tmp_path, rows=[(1000, 51000.0, -10.0, "止损", 1)])
    sc = stats_scope.inspect(db)
    assert sc.warning() == "", "没有占位行却还在报警，等于喊狼来了"


def test_production_style_default_is_known(tmp_path):
    """老行没有显式写标记 → 默认按 1（可信）。

    这只是**迁移期**的兜底；生产侧的标记由 _settle_close 在记账那一刻写。
    """
    db = _mkdb(tmp_path, rows=[(1000, 51000.0, -10.0, "止损", None)])
    sc = stats_scope.inspect(db)
    assert sc.ok_rows == 1 and sc.unpriced_rows == 0
