# -*- coding: utf-8 -*-
"""作废幽灵行工具的用例：默认不写、保留最早 entry_ts、绝不误删真两笔。"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                + "/tools")
import retire_ghost_trades as R                      # noqa: E402

SCHEMA = """
CREATE TABLE trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side TEXT, qty REAL,
  entry_ts INTEGER, entry_price REAL, exit_ts INTEGER, exit_price REAL,
  pnl_net REAL, close_reason TEXT, origin TEXT)
"""


def _db(path, rows=()):
    con = sqlite3.connect(str(path))
    con.executescript(SCHEMA)
    for r in rows:
        con.execute("INSERT INTO trades(symbol,side,qty,entry_ts,entry_price,"
                    "exit_ts,exit_price,pnl_net,close_reason,origin)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)", r)
    con.commit()
    return con


def _ghost_pair():
    return [("BTCUSDT", "long", 0.01, 1000, 60758.35, 9000, 60758.35,
             -0.1215, "占位", ""),
            ("BTCUSDT", "long", 0.01, 2000, 60758.35, 9000, 60758.35,
             -0.1215, "占位", "")]


def test_keeps_earliest_drops_later(tmp_path, monkeypatch):
    p = tmp_path / "t.db"
    _db(p, _ghost_pair()).close()
    monkeypatch.setattr(sys, "argv",
                        ["retire", "--db", str(p), "--apply", "--journal",
                         str(tmp_path / "j.jsonl")])
    assert R.main() == 0
    con = sqlite3.connect(str(p))
    ids = [r[0] for r in con.execute("SELECT id FROM trades ORDER BY id")]
    assert ids == [1], "没保留最早 entry_ts 的真身：%s" % ids
    n = con.execute("SELECT COALESCE(SUM(pnl_net),0) FROM trades").fetchone()[0]
    assert abs(float(n) - (-0.1215)) < 1e-9, "重复计入的亏损没被去掉"
    assert os.path.exists(str(tmp_path / "j.jsonl")), "没写审计日志"
    con.close()


def test_dry_run_writes_nothing(tmp_path, monkeypatch):
    p = tmp_path / "t.db"
    _db(p, _ghost_pair()).close()
    before = p.read_bytes()
    monkeypatch.setattr(sys, "argv", ["retire", "--db", str(p)])
    assert R.main() == 0
    assert p.read_bytes() == before, "dry-run 竟然改了库"


def test_real_two_closes_untouched(tmp_path, monkeypatch):
    """★ #52/#53、#57/#58 那种真两笔（平仓价不同）绝不能被删。"""
    p = tmp_path / "t.db"
    _db(p, [("BTCUSDT", "long", 0.001, 1000, 59587.0, 2000, 59693.6,
             0.0767, "接管仓减仓", ""),
            ("BTCUSDT", "long", 0.001, 1000, 59587.0, 3000, 59787.3,
             0.1704, "接管仓出场", "")]).close()
    before = p.read_bytes()
    monkeypatch.setattr(sys, "argv",
                        ["retire", "--db", str(p), "--apply", "--journal",
                         str(tmp_path / "j.jsonl")])
    assert R.main() == 0
    assert p.read_bytes() == before, "把两笔真平仓当成幽灵删了"


def test_backup_is_created_before_delete(tmp_path, monkeypatch):
    p = tmp_path / "t.db"
    _db(p, _ghost_pair()).close()
    monkeypatch.setattr(sys, "argv",
                        ["retire", "--db", str(p), "--apply", "--journal",
                         str(tmp_path / "j.jsonl")])
    assert R.main() == 0
    baks = [f for f in os.listdir(str(tmp_path)) if ".bak-ghost-" in f]
    assert baks, "删除前没有备份"
    b = sqlite3.connect(str(tmp_path / baks[0]))
    assert b.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 2, \
        "备份不是删除前的状态"
    b.close()
