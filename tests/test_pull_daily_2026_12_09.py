# -*- coding: utf-8 -*-
"""按天拉数据回本地（T204）—— 用行为钉住。

用户要求「保证无网络也可以使用」，所以这里钉的重点不是「能拉」，而是
**断了也不会有坏数据**：幂等、整片替换、原子写、拉完自校验。
"""
import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import pull_daily as PD                                  # noqa: E402

LO, HI = PD.day_bounds("2026-12-08")


def _src(path, rows, table="kbar_evolution"):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE %s (ts INTEGER, symbol TEXT, close REAL)" % table)
    con.executemany("INSERT INTO %s VALUES (?,?,?)" % table, rows)
    con.commit()
    con.close()
    return path


def test_一天的边界是UTC的86400000毫秒():
    lo, hi = PD.day_bounds("1970-01-02")
    assert (lo, hi) == (86400000, 172800000), "必须是 UTC，不能受本地时区影响"


def test_只拉当天的行(tmp_path):
    src = _src(str(tmp_path / "k.db"),
               [(LO - 1, "BTC", 1.0), (LO, "BTC", 2.0),
                (HI - 1, "BTC", 3.0), (HI, "BTC", 4.0)])
    res = PD.pull_day({"data/kbar.db": src}, str(tmp_path / "mirror"), "2026-12-08")
    got = [r for r in res if r["table"] == "kbar_evolution"][0]
    assert got["rows"] == 2, "只该有 [lo, hi) 两行，实际 %r" % (got,)
    assert got["min_ts"] == LO and got["max_ts"] == HI - 1


def test_重跑同一天逐字节等价且不重复(tmp_path):
    src = _src(str(tmp_path / "k.db"), [(LO + i, "BTC", float(i)) for i in range(5)])
    dest = str(tmp_path / "mirror")
    PD.pull_day({"data/kbar.db": src}, dest, "2026-12-08")
    p = os.path.join(dest, "2026-12-08", "kbar_evolution.db")
    first = con_rows(p)
    PD.pull_day({"data/kbar.db": src}, dest, "2026-12-08")
    assert con_rows(p) == first, "重跑不许变成 10 行"
    assert len(first) == 5


def con_rows(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT * FROM kbar_evolution ORDER BY ts").fetchall()
    finally:
        con.close()


def test_不留tmp残file(tmp_path):
    src = _src(str(tmp_path / "k.db"), [(LO + 1, "BTC", 1.0)])
    dest = str(tmp_path / "mirror")
    PD.pull_day({"data/kbar.db": src}, dest, "2026-12-08")
    leftovers = [f for f in os.listdir(os.path.join(dest, "2026-12-08"))
                 if f.endswith(".tmp")]
    assert leftovers == [], "原子写失败会留 .tmp：%r" % (leftovers,)


def test_源库缺失时跳过而不是崩(tmp_path):
    res = PD.pull_day({"data/kbar.db": str(tmp_path / "nope.db")},
                      str(tmp_path / "mirror"), "2026-12-08")
    skipped = [r for r in res if "skipped" in r]
    assert len(skipped) == len(PD.TABLES), "源库不可用应逐表 skip，不是抛异常"


def test_行数不符必须报错而不是静默(tmp_path, monkeypatch):
    src = _src(str(tmp_path / "k.db"), [(LO + 1, "BTC", 1.0)])
    cols, rows = PD.dump_rows(sqlite3.connect(src), "kbar_evolution", "ts", LO, HI)
    p = PD.write_day(str(tmp_path / "d"), "kbar_evolution", cols, rows)
    # 源端报 2 行、本地只有 1 行 → 必须抛
    with pytest.raises(RuntimeError):
        PD.verify("kbar_evolution", "ts", rows + rows, cols, p, LO, HI)


def test_上次崩溃留下的tmp不许污染这次的结果(tmp_path):
    """断线/崩溃会留下 .tmp。重跑必须**从干净状态开始**，不能往旧的里追加。

    这条是补的：第一版测试只覆盖成功路径，把「不清旧 .tmp」这个变异放过了。
    而 .tmp 残留恰恰是「拉了一半断线」的真实后果 —— 那正是要防的场景。
    """
    src = _src(str(tmp_path / "k.db"), [(LO + 1, "BTC", 1.0), (LO + 2, "BTC", 2.0)])
    dest = os.path.join(str(tmp_path / "mirror"), "2026-12-08")
    os.makedirs(dest, exist_ok=True)
    stale = os.path.join(dest, "kbar_evolution.db.tmp")
    con = sqlite3.connect(stale)
    con.execute("CREATE TABLE kbar_evolution (ts INTEGER, symbol TEXT, close REAL)")
    con.execute("INSERT INTO kbar_evolution VALUES (1, 'OLD', 999.0)")
    con.commit()
    con.close()
    PD.pull_day({"data/kbar.db": src}, str(tmp_path / "mirror"), "2026-12-08")
    rows = con_rows(os.path.join(dest, "kbar_evolution.db"))
    assert len(rows) == 2, "残留 .tmp 被复用了：%r" % (rows,)
    assert all(r[1] == "BTC" for r in rows), "旧数据混进来了：%r" % (rows,)


def test_表不存在时该表跳过(tmp_path):
    src = _src(str(tmp_path / "k.db"), [(LO + 1, "BTC", 1.0)], table="other")
    res = PD.pull_day({"data/kbar.db": src}, str(tmp_path / "mirror"), "2026-12-08")
    kb = [r for r in res if r["table"] == "kbar_evolution"][0]
    assert "skipped" in kb