# -*- coding: utf-8 -*-
"""连赢观测必须**数单**不数行（T196，2026-12-09）。

`trades` 的一行是**一个 lot**，不是一个仓位（BOOK-1：同向加仓会追加 lot，
不同价的两腿不能被压成均价）。一个仓位平仓时逐腿各写一行，于是同一个
**决策**在库里变成 2~3 行。

原来 `closed_results()` 一行一个结果 → 一次「连赢」决策被算成两次连赢，
`need=2` 会过早触发。这是本任务要找的那类错误的典型：把行数当成了单数。
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import streak_shadow as SS      # noqa: E402
from ai_trader.trading import break_support as BS     # noqa: E402

K1 = BS.KIND


def _db(path, rows):
    """rows = [(thesis_id, pnl_net, exit_ts)] → 最小 trades 库。"""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, thesis_id TEXT,"
                " pnl_net REAL, exit_ts INTEGER)")
    for i, (tid, pnl, ex) in enumerate(rows):
        con.execute("INSERT INTO trades VALUES (?,?,?,?)", (i + 1, tid, pnl, ex))
    con.commit()
    con.close()
    return path


def _tid(bar_ts, price="100.0"):
    return "%s|down|%d|%s" % (K1, bar_ts, price)


def test_一个仓位两腿只算一个结果(tmp_path):
    """同一个 thesis_id 的两行 = 一个仓位的两条腿，必须合并成一个结果。"""
    db = _db(str(tmp_path / "t.db"), [(_tid(100), +1.0, 10),
                                      (_tid(100), +2.0, 12)])
    got = SS.closed_results(db)
    assert len(got) == 1, "两腿被当成两个结果了：%r" % (got,)
    ts, pnl, k = got[0]
    assert abs(pnl - 3.0) < 1e-9, "盈亏必须求和，实际 %r" % (pnl,)
    assert ts == 12, "平仓时刻取最晚一腿，实际 %r" % (ts,)


def test_同一仓位两腿都是赢_连赢只加一(tmp_path):
    """这是这次要修的 bug：一腿算一个连赢 → 一次决策被算成连赢两次。"""
    db = _db(str(tmp_path / "t.db"), [(_tid(100), +1.0, 10),
                                      (_tid(100), +2.0, 12)])
    st = SS.streak_of(SS.closed_results(db), need=2)
    assert st["streak"] == 1, (
        "同一仓位的两腿被算成连赢 %d 次 —— 数的是行不是单" % st["streak"])
    assert st["ready"] is False, "连赢 1 次不该满足 need=2"


def test_两个仓位各一腿_连赢二(tmp_path):
    """真正的两次决策才该算连赢 2。"""
    db = _db(str(tmp_path / "t.db"), [(_tid(100), +1.0, 10),
                                      (_tid(200), +2.0, 20)])
    st = SS.streak_of(SS.closed_results(db), need=2)
    assert st["streak"] == 2
    assert st["ready"] is True


def test_一赢一亏合计为正算一个赢(tmp_path):
    """合并后看的是这个仓位的**净**结果，不是每腿各判一次。"""
    db = _db(str(tmp_path / "t.db"), [(_tid(100), +5.0, 10),
                                      (_tid(100), -2.0, 11)])
    got = SS.closed_results(db)
    assert len(got) == 1 and got[0][1] > 0, "净额 +3 应算一个赢：%r" % (got,)


def test_没有thesis_id的老成交仍不算(tmp_path):
    db = _db(str(tmp_path / "t.db"), [("", +9.0, 10), ("", +9.0, 20)])
    assert SS.closed_results(db) == [], "不属于任何策略的成交不许进观测"


def test_排序仍是旧到新(tmp_path):
    db = _db(str(tmp_path / "t.db"), [(_tid(300), +1.0, 30),
                                      (_tid(100), +1.0, 10),
                                      (_tid(200), +1.0, 20)])
    assert [x[0] for x in SS.closed_results(db)] == [10, 20, 30]