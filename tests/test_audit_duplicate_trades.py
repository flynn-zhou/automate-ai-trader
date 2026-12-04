# -*- coding: utf-8 -*-
"""ghost scan 自检（只读）。"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                + "/tools")
import audit_duplicate_trades as G                   # noqa: E402

SCHEMA = """
CREATE TABLE trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side TEXT, qty REAL,
  entry_ts INTEGER, entry_price REAL, exit_ts INTEGER, exit_price REAL,
  pnl_net REAL, close_reason TEXT, origin TEXT)
"""


def _db(rows=()):
    con = sqlite3.connect(":memory:")
    con.executescript(SCHEMA)
    for r in rows:
        con.execute("INSERT INTO trades(symbol,side,qty,entry_ts,entry_price,"
                    "exit_ts,exit_price,pnl_net,close_reason,origin)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)", r)
    con.commit()
    return con


def test_finds_production_ghost_shape():
    """复刻 #76/#77：除 entry_ts 外逐字段相同。"""
    con = _db([("BTCUSDT", "long", 0.113, 1796286597435, 56070.8,
                1796286883571, 56070.8, -1.2672, "占位", "system"),
               ("BTCUSDT", "long", 0.113, 1796286612097, 56070.8,
                1796286883571, 56070.8, -1.2672, "占位", "system")])
    hits = G.scan(con)
    assert len(hits) == 1, "没把成对幽灵认成一组"
    ids = [r["id"] for r in hits[0][1]]
    assert ids == [1, 2]


def test_float_tail_does_not_split_group():
    """59715.00000000001 与 59715 是同一个价，不许被拆成两组。"""
    con = _db([("BTCUSDT", "long", 0.015, 1796166636457, 59715.00000000001,
                1796177532421, 59715.00000000001, 0.0, "清理", "manual"),
               ("BTCUSDT", "long", 0.015, 1796168648597, 59715.0,
                1796177532421, 59715.0, 0.0, "清理", "manual")])
    assert len(G.scan(con)) == 1, "浮点尾巴把同一组拆开了"


def test_different_qty_not_grouped():
    con = _db([("BTCUSDT", "long", 0.113, 1, 56070.8, 2, 56070.8, 0, "", ""),
               ("BTCUSDT", "long", 0.114, 1, 56070.8, 2, 56070.8, 0, "", "")])
    assert G.scan(con) == []


def test_different_price_not_grouped():
    """★ 关键：真的分两笔平仓（价格不同）不许被当成幽灵。"""
    con = _db([("BTCUSDT", "long", 0.001, 1, 59587.0, 2, 59693.6, 0.076, "", ""),
               ("BTCUSDT", "long", 0.001, 1, 59587.0, 3, 59787.3, 0.170, "", "")])
    assert G.scan(con) == [], "价格不同说明是两笔真平仓，不能被误判成幽灵"


def test_different_exit_ts_not_grouped():
    con = _db([("BTCUSDT", "long", 0.113, 1, 56070.8, 2, 56070.8, 0, "", ""),
               ("BTCUSDT", "long", 0.113, 1, 56070.8, 3, 56070.8, 0, "", "")])
    assert G.scan(con) == []


def test_single_row_never_flagged():
    con = _db([("BTCUSDT", "long", 0.113, 1, 56070.8, 2, 56070.8, 0, "", "")])
    assert G.scan(con) == []


def test_earliest_entry_is_presumed_real():
    """接管只会迟到不会早到 —— 最早的 entry_ts 是最可能的真身。"""
    con = _db([("BTCUSDT", "long", 0.015, 1796166636457, 59715.0,
                1796177532421, 59715.0, 0.0, "", ""),
               ("BTCUSDT", "long", 0.015, 1796168648597, 59715.0,
                1796177532421, 59715.0, 0.0, "", "")])
    _key, rows = G.scan(con)[0]
    assert min(rows, key=lambda r: r["entry_ts"])["id"] == 1


def test_readonly_connection_is_used():
    """脚本必须以只读方式开库 —— 审计工具绝不许写账本。"""
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                     + "/tools", "audit_duplicate_trades.py")
    src = open(p, encoding="utf-8").read()
    assert "mode=ro" in src, "审计脚本不是只读打开 → 有写坏账本的风险"
