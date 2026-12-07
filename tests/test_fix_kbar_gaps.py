# -*- coding: utf-8 -*-
"""K 线缺口修复（T171，2026-12-07 事故）。

## 事故

5m 演化管线从 2026-12-05 05:55 起静默停摆 2.4 天：

    K 线不等间隔：第 1499 根 ts=1796421300000 与第 1500 根 ts=1796421900000
    相差 600000 ms，期望 300000

1796421300000 = 12-05 05:55，1796421900000 = 12-05 06:05
→ **market.db 原生 5m 少了 06:00 那一根**。

`ingest_kbar.py` 的连续性校验是对的（拦住「静默画错数据」），
但它是**硬失败**：一根源数据缺失，后面所有 5m 都再也落不了库。
唯一信号是新鲜度闸的 WARN —— 所以它能停 2.4 天。

## 本工具的立场

★ 修**源数据**，不放宽校验。
  校验存在的理由正是「宁可停摆，也不要让下游在错数据上跑」；
  把它改宽容 = 用一个已知会沉默的错误，换一个已知会响的告警。
"""
import sqlite3

import pytest

from tools import fix_kbar_gaps as F

SYM = 'BTCUSDT'
IV5 = 300000
IV1 = 60000


def _db(tmp_path, one_min_ts, five_min_ts):
    p = tmp_path / 'market.db'
    c = sqlite3.connect(str(p))
    c.execute('CREATE TABLE bars (symbol TEXT, interval_ms INTEGER,'
              ' open_time INTEGER, o REAL, h REAL, l REAL, c REAL,'
              ' v REAL, q REAL, n INTEGER, b REAL, s REAL, updated_at INTEGER)')
    for i, ts in enumerate(one_min_ts):
        c.execute('INSERT INTO bars (symbol,interval_ms,open_time,o,h,l,c,v)'
                  ' VALUES (?,?,?,?,?,?,?,?)',
                  (SYM, IV1, ts, 100 + i, 101 + i, 99 + i, 100.5 + i, 1.0))
    for ts in five_min_ts:
        c.execute('INSERT INTO bars (symbol,interval_ms,open_time,o,h,l,c,v)'
                  ' VALUES (?,?,?,?,?,?,?,?)',
                  (SYM, IV5, ts, 1.0, 2.0, 0.5, 1.5, 5.0))
    c.commit()
    c.close()
    return str(p)


def _full_bucket(base):
    return [base + i * IV1 for i in range(5)]


def test_完整缺口能被找到(tmp_path):
    b1, b2 = 1796421300000, 1796421600000
    one = _full_bucket(b1) + _full_bucket(b2)
    db = _db(tmp_path, one, [b1])
    con = sqlite3.connect(db)
    g = F.find_gaps(con, SYM, IV5)
    con.close()
    assert g['missing'] == [b2], (
        '缺了 06:00 那根 5m 却没找到 —— 这正是停摆 2.4 天的那个缺口')
    assert g['partial'] == []


def test_半桶不许补(tmp_path):
    """★ 只补「1m 完整覆盖」的桶。

    半桶补出来的 K 线看起来完全合法，实际少了下影线 ——
    那比缺一根危险得多，因为它不会触发任何校验。
    """
    b1, b2 = 1796421300000, 1796421600000
    one = _full_bucket(b1) + _full_bucket(b2)[:3]
    db = _db(tmp_path, one, [b1])
    con = sqlite3.connect(db)
    g = F.find_gaps(con, SYM, IV5)
    con.close()
    assert g['missing'] == [], '半桶被当成可补 → 会造出假 K 线'
    assert g['partial'] == [b2], '半桶必须单独报出来，不能静默'


def test_没有缺口时是干净的(tmp_path):
    b1 = 1796421300000
    db = _db(tmp_path, _full_bucket(b1), [b1])
    con = sqlite3.connect(db)
    g = F.find_gaps(con, SYM, IV5)
    con.close()
    assert g['missing'] == [] and g['partial'] == []


def test_聚合口径与ingest一致(tmp_path):
    """★ 必须复用 ingest 的那一份 _bucket_rows：两份聚合就会有一份先被修。"""
    b1 = 1796421300000
    db = _db(tmp_path, _full_bucket(b1), [])
    con = sqlite3.connect(db)
    rows = F.build_rows(con, SYM, IV5, [b1])
    con.close()
    assert len(rows) == 1
    ts, o, h, l, c, v = rows[0]
    assert ts == b1
    assert o == 100.0, 'o 必须取桶内第一根'
    assert c == 104.5, 'c 必须取桶内最后一根'
    assert h == 105.0, 'h 必须取桶内最大'
    assert l == 99.0, 'l 必须取桶内最小'
    assert v == pytest.approx(5.0), 'v 必须求和'


def test_默认只报告不写库(tmp_path):
    '生产数据默认只读：不带 --apply 不许改。'
    b1, b2 = 1796421300000, 1796421600000
    db = _db(tmp_path, _full_bucket(b1) + _full_bucket(b2), [b1])
    rc = F.main(['--db', db, '--symbol', SYM, '--interval', str(IV5)])
    con = sqlite3.connect(db)
    n = con.execute('SELECT COUNT(*) FROM bars WHERE interval_ms=?', (IV5,)).fetchone()[0]
    con.close()
    assert rc == 1, '有缺口时退出码必须是 1（可进定时器）'
    assert n == 1, '没加 --apply 却写库了'


def test_apply后缺口真的没了(tmp_path):
    b1, b2 = 1796421300000, 1796421600000
    db = _db(tmp_path, _full_bucket(b1) + _full_bucket(b2), [b1])
    rc = F.main(['--db', db, '--symbol', SYM, '--interval', str(IV5), '--apply'])
    assert rc == 0
    con = sqlite3.connect(db)
    g = F.find_gaps(con, SYM, IV5)
    con.close()
    assert g['missing'] == [], '补完仍有缺口 —— 「修好了」只是错觉'


def test_qnb留NULL不留0(tmp_path):
    """★ 1m 里没有成交额/笔数。留 0 会变成「这根没有成交」，那是假数据；
    NULL 才是「不知道」。
    """
    b1 = 1796421300000
    db = _db(tmp_path, _full_bucket(b1), [])
    F.main(['--db', db, '--symbol', SYM, '--interval', str(IV5), '--apply'])
    con = sqlite3.connect(db)
    q = con.execute('SELECT q, n FROM bars WHERE interval_ms=?', (IV5,)).fetchone()
    con.close()
    assert q == (None, None), '把「不知道」写成了 0 → 下游会当成零成交'


def test_没有缺口时退出码0(tmp_path):
    b1 = 1796421300000
    db = _db(tmp_path, _full_bucket(b1), [b1])
    assert F.main(['--db', db, '--symbol', SYM, '--interval', str(IV5)]) == 0


def test_库不存在时明确失败(tmp_path):
    assert F.main(['--db', str(tmp_path / 'nope.db')]) == 2

def test_补完仍有缺口必须报失败(tmp_path, monkeypatch):
    """★ 工具的**退出码**是定时器唯一的判断依据。

    如果补不干净却返回 0，定时器会认为「好了」，
    而管线照样停在原地 —— 那又是一个静默失效。
    """
    b1, b2 = 1796421300000, 1796421600000
    db = _db(tmp_path, _full_bucket(b1) + _full_bucket(b2), [b1])
    # 模拟「只补了一半」：build_rows 什么都不给
    monkeypatch.setattr(F, 'build_rows', lambda *a, **kw: [])
    rc = F.main(['--db', db, '--symbol', SYM, '--interval', str(IV5), '--apply'])
    assert rc == 1, '补完仍有缺口却返回 0 → 定时器以为好了，管线继续停摆'
