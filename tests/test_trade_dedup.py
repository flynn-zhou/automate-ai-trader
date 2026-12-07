# -*- coding: utf-8 -*-
"""同一笔真实成交只许记一行（T161，2026-12-06）。

## 事故

12-05 那笔空仓（交易所真实 0.026）在 trades 里被记了两行：

    id=93  entry_ts=13:50:15  qty=0.026
    id=94  entry_ts=14:00:15  qty=0.026

两行 exit_ts / stop / target / pnl / mfe / mae 逐字相同。引擎把两行相加，
本地仓量就成了 0.052 —— 而交易所只有 0.026。

这一个错解释了全部下游：止盈单要求 0.052（交易所按真实仓位裁成 0.026）、
止损**条件单不裁剪**所以挂着 0.052、平仓被 -2022 拒、
guard_state 报「交易所比本地账少 0.026」。

## 为什么按时间戳去重拦不住

两行 entry_ts 差 10 分钟（那是重挂单的时刻），所以任何基于时间的唯一键
都放它们过去。真实成交的身份只有两处给得出：

    · 挂单策略 → 它自己那份 thesis（一个 thesis 至多一笔真实持仓）
    · 趋势策略 → 入场单的交易所 order_id

靠**唯一索引**拦，不靠业务代码先查再插：先查后插在重放/并发时有窗口，
约束才是真的约束。
"""
import os
import sqlite3
import tempfile
import time

import pytest

from ai_trader.trade_db import TradeDB


def _db():
    p = os.path.join(tempfile.mkdtemp(), 't.db')
    d = TradeDB(p)
    d.start()
    return d, p


def _wait(db, want=1, timeout=3.0):
    '等单写线程把队列落库（它是批量/0.4 秒刷一次）。'
    end = time.time() + timeout
    while time.time() < end:
        rows = db.trades_count() if hasattr(db, 'trades_count') else None
        if rows is not None and rows >= want:
            return
        time.sleep(0.05)


def _rows(p):
    c = sqlite3.connect(p)
    try:
        return c.execute('select id, entry_ts, qty, fill_key from trades').fetchall()
    finally:
        c.close()


def _flush(db):
    '等单写线程把队列落库：它 0.4 秒刷一批（batch<50 时）。等 1.2 秒最稳。'
    time.sleep(1.2)


def test_同一笔真实成交记两次只留一行():
    '★★ 事故回归：id 93/94 那种重复记账必须被拦下。'
    db, p = _db()
    try:
        t = {'symbol': 'BTCUSDT', 'side': 'short', 'qty': 0.026,
             'entry_ts': 1796449815341, 'entry_price': 44509.14,
             'open_reason': '挂单成交', 'paper': 0, 'origin': 'system',
             'fill_key': 'P|thesis-abc'}
        db.log_trade(t)
        # 同一笔成交的第二次记账（entry_ts 不同 —— 正是事故的样子）
        t2 = dict(t, entry_ts=1796450415740)
        db.log_trade(t2)
        _flush(db)
        rows = _rows(p)
        assert len(rows) == 1, '同一笔成交被记成了 %d 行：%r' % (len(rows), rows)
        assert rows[0][2] == 0.026
    finally:
        db.stop()


def test_重复记账要留痕而不是静默吞掉():
    '被拦下这件事必须可审计 —— 否则我们又会以为「从来没重复过」。'
    db, p = _db()
    try:
        t = {'symbol': 'BTCUSDT', 'side': 'short', 'qty': 0.026,
             'entry_ts': 1, 'entry_price': 100.0, 'paper': 0,
             'fill_key': 'P|dup'}
        db.log_trade(t)
        db.log_trade(dict(t, entry_ts=2))
        _flush(db)
        c = sqlite3.connect(p)
        try:
            kinds = [r[0] for r in c.execute('select kind from risk_events')]
        finally:
            c.close()
        assert 'trade_duplicate_blocked' in kinds, (
            '重复被拦下了但没留痕，等于没人知道曾经重复过：%r' % (kinds,))
    finally:
        db.stop()


def test_不同成交可以分别记一行():
    '闸门不许把两笔真交易误判成重复 —— 那比原来的 bug 更严重。'
    db, p = _db()
    try:
        for i, (ts, key) in enumerate([(10, 'T|111'), (20, 'T|222')]):
            db.log_trade({'symbol': 'BTCUSDT', 'side': 'long', 'qty': 0.01 + i,
                          'entry_ts': ts, 'entry_price': 100.0, 'paper': 0,
                          'fill_key': key})
        _flush(db)
        rows = _rows(p)
        assert len(rows) == 2, '两笔不同成交被误判成重复：%r' % (rows,)
    finally:
        db.stop()


def test_没有fill_key的行不受唯一约束():
    '老数据/未接线的行必须照旧能写 —— 一刀切会把历史账写不进去。'
    db, p = _db()
    try:
        for ts in (1, 2):
            db.log_trade({'symbol': 'BTCUSDT', 'side': 'long', 'qty': 0.01,
                          'entry_ts': ts, 'entry_price': 100.0, 'paper': 1})
        _flush(db)
        assert len(_rows(p)) == 2
    finally:
        db.stop()


def test_唯一索引在迁移之后真的建起来了():
    '★ 光有列不算约束：索引没建起来这道闸就是关着的（第 6 类空跑）。'
    db, p = _db()
    try:
        c = sqlite3.connect(p)
        try:
            names = [r[0] for r in c.execute(
                "select name from sqlite_master where type='index'")]
        finally:
            c.close()
        assert 'idx_trade_fill' in names, (
            '唯一索引没建起来，重复记账这道闸是关着的：%r' % (names,))
    finally:
        db.stop()


def test_挂单与趋势的填键形状不同():
    '两个路径的成交身份必须能区分：thesis 身份 vs 交易所 order_id。'
    from ai_trader.trading.engine import _pending_fill_key, _trend_fill_key
    assert _pending_fill_key('x') == 'P|x'
    F = type('F', (), {'order_id': '12345'})
    assert _trend_fill_key(F(), 'BTCUSDT', 'long', 1) == 'T|12345'
    # 拿不到 order_id 时退化成 symbol|side|ts，但仍是「这笔入场」的身份
    assert _trend_fill_key(type('F', (), {})(), 'BTCUSDT', 'long', 7) == \
        'T|BTCUSDT|long|7'


def test_填键必须逐字持有身份_不许截到认不出():
    '★★ 截断不能把不同成交截成同一个键 —— 那会让真两笔被误判成重复。'
    from ai_trader.trading.engine import _pending_fill_key, _trend_fill_key
    tid = '下跌三引线假突破限价单|up|1795481700000|61178.1000'
    # 正常长度必须**逐字完整**（不是"长度够短就行"）
    assert _pending_fill_key(tid) == 'P|' + tid
    F = type('F', (), {'order_id': '123456789'})
    assert _trend_fill_key(F(), 'BTCUSDT', 'long', 1) == 'T|123456789'
    # 超长才允许截断，且截断后仍应是原键的前缀（不是另造一个键）
    long_tid = tid * 3
    k = _pending_fill_key(long_tid)
    assert len(k) <= 120
    assert ('P|' + long_tid).startswith(k)