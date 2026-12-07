# -*- coding: utf-8 -*-
"""exit_price_known 不许说谎（T162，2026-12-06）。

## 事故

12-05 的两行（trades 93/94）内部自相矛盾：

    close_reason     = 「实盘对账：交易所已无此仓（价未知，按入场价占位）」
    exit_price       = 44509.14   ← 就是入场价，抄了一遍
    pnl_gross        = 0.0
    exit_price_known = 1          ← **说「价格可信」**

真实结果是 -7.33（含费 -7.91）。因为这一列说「可信」，任何按 trades
算盈亏的统计都会把它当成「真打平」收下。

## 两层机制，都得堵

① 列默认 1 = 「没说就可信」。开仓 INSERT 和 trade_close 的 UPDATE
   都没有写这一列 → 占位价天然带上了「可信」标记。默认值改 0。
② trade_close 的 UPDATE 语句压根没列这一列 —— 平仓时改不了它。
   现在一定写入。

## 单一来源

这个值的唯一依据是 **exit_price 本身**（0/None = 价未知）。
调用方算好了就传；没传就由 exit_price 推。**绝不从 close_reason 的文案
反推** —— 自由文本不能当判据，那正是 12-04 加这一列的原因。
"""
import os
import sqlite3
import tempfile
import time

from ai_trader.trade_db import TradeDB


def _db():
    p = os.path.join(tempfile.mkdtemp(), 'k.db')
    d = TradeDB(p)
    d.start()
    return d, p


def _flush():
    time.sleep(1.2)


def _row(p, tid):
    c = sqlite3.connect(p)
    try:
        return c.execute('select exit_price, pnl_gross, exit_price_known,'
                         ' close_reason from trades where id=?', (tid,)).fetchone()
    finally:
        c.close()


def _open(db, ts=1000):
    db.log_trade({'symbol': 'BTCUSDT', 'side': 'short', 'qty': 0.026,
                  'entry_ts': ts, 'entry_price': 44509.14, 'paper': 0,
                  'origin': 'system', 'fill_key': 'P|%s' % ts})
    _flush()


def test_占位平仓必须标成价格未知():
    '★★ 事故回归：exit_price 抄了入场价、盈亏记 0，就必须说「价不可信」。'
    db, p = _db()
    try:
        _open(db)
        db.close_trade({'symbol': 'BTCUSDT', 'side': 'short', 'qty': 0.026,
                        'entry_ts': 1000, 'entry_price': 44509.14,
                        'exit_ts': 2000, 'exit_price': 44509.14,
                        'pnl_gross': 0.0, 'pnl_net': 0.0, 'paper': 0,
                        'exit_price_known': 0,
                        'close_reason': '交易所已无此仓（价未知，按入场价占位）'})
        _flush()
        ex, pnl, known, _ = _row(p, 1)
        assert known == 0, '价未知的占位平仓被标成了「价格可信」'
    finally:
        db.stop()


def test_真实成交价必须标成已知():
    db, p = _db()
    try:
        _open(db)
        db.close_trade({'symbol': 'BTCUSDT', 'side': 'short', 'qty': 0.026,
                        'entry_ts': 1000, 'entry_price': 44509.14,
                        'exit_ts': 2000, 'exit_price': 44792.30,
                        'pnl_gross': -7.3294, 'pnl_net': -7.91, 'paper': 0,
                        'exit_price_known': 1, 'close_reason': '止损'})
        _flush()
        _, _, known, _ = _row(p, 1)
        assert known == 1, '真实成交价被标成了「不可信」—— 统计会漏掉真交易'
    finally:
        db.stop()


def test_调用方没传时由exit_price推导():
    '★ 单一来源是 exit_price，不是 close_reason 的文案。'
    db, p = _db()
    try:
        _open(db)
        # 没传 exit_price_known，且 exit_price=0（价未知）
        db.close_trade({'symbol': 'BTCUSDT', 'side': 'short', 'qty': 0.026,
                        'entry_ts': 1000, 'entry_price': 44509.14,
                        'exit_ts': 2000, 'exit_price': 0.0,
                        'pnl_gross': 0.0, 'pnl_net': 0.0, 'paper': 0,
                        'close_reason': '价格是 0'})
        _flush()
        assert _row(p, 1)[2] == 0, 'exit_price=0 却标成已知'
    finally:
        db.stop()


def test_文案说未知但价是真的时以价为准():
    '★ 自由文本不能当判据：close_reason 里恰好有「价未知」字样也不许翻转结论。'
    db, p = _db()
    try:
        _open(db)
        db.close_trade({'symbol': 'BTCUSDT', 'side': 'short', 'qty': 0.026,
                        'entry_ts': 1000, 'entry_price': 44509.14,
                        'exit_ts': 2000, 'exit_price': 44792.30,
                        'pnl_gross': -7.3294, 'pnl_net': -7.91, 'paper': 0,
                        'close_reason': '备注：另一笔是价未知的，这笔有真价'})
        _flush()
        assert _row(p, 1)[2] == 1, '有真实成交价却被文案里的「价未知」否掉了'
    finally:
        db.stop()


def test_开仓行的默认值是不可信():
    '★★ 默认值就是声明：没说就得取保守的那个（不可信），不是乐观的那个。'
    db, p = _db()
    try:
        _open(db)
        assert _row(p, 1)[2] == 0, (
            'exit_price_known 默认成了「可信」—— 占位价会天然带谎')
    finally:
        db.stop()


def test_老库迁移出来的默认值也是不可信():
    '★ 新库的列在 CREATE TABLE 里，走不到迁移 —— 必须单独测迁移那条路。'
    p = os.path.join(tempfile.mkdtemp(), 'old.db')
    c = sqlite3.connect(p)
    c.executescript(
        'CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT,'
        ' symbol TEXT NOT NULL, side TEXT NOT NULL, qty REAL NOT NULL,'
        ' entry_ts INTEGER NOT NULL, entry_price REAL NOT NULL,'
        ' exit_ts INTEGER, exit_price REAL);')
    c.execute("insert into trades(symbol,side,qty,entry_ts,entry_price)"
              " values('BTCUSDT','short',0.026,1,100.0)")
    c.commit()
    c.close()
    d = TradeDB(p)
    d.start()
    try:
        _flush()
        c = sqlite3.connect(p)
        try:
            row = c.execute('select exit_price_known from trades').fetchone()
        finally:
            c.close()
        assert row[0] == 0, (
            '老库迁移出来的默认值是 1（可信）—— 所有历史占位价都会被当成真价')
    finally:
        d.stop()


def test_按id关仓也要写这一列():
    '★ trade_close 有两条 UPDATE：按 id 精确、按 entry_ts 模糊。两条都得写。'
    db, p = _db()
    try:
        _open(db)
        db.close_trade({'id': 1, 'symbol': 'BTCUSDT', 'side': 'short',
                        'qty': 0.026, 'entry_ts': 1000,
                        'entry_price': 44509.14, 'exit_ts': 2000,
                        'exit_price': 44509.14, 'pnl_gross': 0.0,
                        'pnl_net': 0.0, 'paper': 0,
                        'exit_price_known': 0,
                        'close_reason': '交易所已无此仓（价未知，按入场价占位）'})
        _flush()
        row = _row(p, 1)
        # ★ 必须先确认这次平仓**真的落库了**：UPDATE 写坏时整批 flush 会失败，
        #   行留在"未平仓"状态，而那一列的旧值恰好也是 0 —— 只看 known
        #   会让一条根本没执行的 UPDATE 冒充通过（变异闸当场抓到了这一点）。
        assert row is not None, '按 id 关仓后这一行不见了'
        c = sqlite3.connect(p)
        try:
            ex_ts, ex_px = c.execute(
                'select exit_ts, exit_price from trades where id=1').fetchone()
        finally:
            c.close()
        assert ex_ts, '按 id 关仓根本没落库（UPDATE 语句写坏了）'
        assert row[2] == 0, (
            '按 id 关仓的那条 UPDATE 没写 exit_price_known，'
            '开仓时的默认值会一直留着，平仓改不动它')
    finally:
        db.stop()