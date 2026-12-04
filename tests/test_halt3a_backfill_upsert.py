# -*- coding: utf-8 -*-
"""HALT3-A：补记工具必须先找占位行，不许再插一行。

生产证据（market_trade.db）
--------------------------
    #26  「实盘对账：交易所已无此仓」  qty=0.032  exit=entry=56123  pnl=0
         exit_ts=1795244404727   ← 对账那一刻，比真实平仓晚 2.9 小时
    #44  「实盘补记：账本漏记，按交易所成交流水补」 qty=0.032
         exit=55790.6  pnl=-11.8887  exit_ts=1795233967241 ← 真实平仓

同一笔仓两条行：一条 0 盈亏幽灵行 + 一条真价行。
笔数、胜率、净盈亏全被污染。

为什么原来抓不住：`audit()` 按 **exit_ts** 匹配账本行，而占位行的
exit_ts 是「对账发现仓没了」的时刻，不是成交时刻 —— 差 2.9 小时，
远超 35 分钟窗口 → 判成漏账 → 又插一行。

修法：补记前按**开仓侧**三要素（side + qty + entry_ts 窗口）找占位行，
命中就地 UPDATE（exit_*/pnl_*/close_reason），不新增。
"""
from __future__ import annotations

import sqlite3
import sys
import os

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                + "/tools")
import audit_missing_trades as A                    # noqa: E402


SCHEMA = """
CREATE TABLE trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side TEXT, qty REAL,
  entry_ts INTEGER, entry_price REAL, exit_ts INTEGER, exit_price REAL,
  stop_price REAL, target_price REAL, pnl_gross REAL, fee REAL, pnl_net REAL,
  mfe REAL, mae REAL, open_reason TEXT, close_reason TEXT, decision_id TEXT,
  paper INTEGER, max_hold_bars INTEGER, strategy TEXT, origin TEXT)
"""


def _db(rows=()):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    for r in rows:
        con.execute(
            "INSERT INTO trades(symbol,side,qty,entry_ts,entry_price,exit_ts,"
            "exit_price,pnl_gross,fee,pnl_net,open_reason,close_reason,"
            "origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", r)
    con.commit()
    return con


def _plan(side="long", qty=0.032, entry=56123.0, entry_ts=1795233858133,
          exit_px=55790.6, exit_ts=1795233967241):
    gross = (exit_px - entry) * qty
    if side == "short":
        gross = -gross
    return {"side": side, "qty": qty, "entry": entry, "entry_ts": entry_ts,
            "exit": exit_px, "exit_ts": exit_ts, "open_fee": 0.0,
            "close_fee": 0.0, "gross": gross, "net": gross, "n_open": 1}


def test_finds_production_placeholder_shape():
    """复刻 #26 的形状：占位行 exit_ts 晚 2.9 小时，仍必须被认出来。"""
    con = _db([("BTCUSDT", "long", 0.032, 1795233915242, 56123.0,
                1795244404727, 56123.0, 0.0, 0.0, 0.0,
                "实盘对账接管", "实盘对账：交易所已无此仓", "")])
    hit = A.find_placeholder(con, _plan(), 0)
    assert hit is not None, "占位行没被认出来 → 会再插一条重复行"
    assert hit[0] == 1
    assert hit[2] == 1795244404727


def test_no_placeholder_returns_none():
    """真漏账（库里什么都没有）必须返回 None，否则会张冠李戴。"""
    con = _db()
    assert A.find_placeholder(con, _plan(), 0) is None


def test_normal_same_size_trade_is_not_hijacked():
    """★ 最关键的一条：一笔**正常**的同量同向交易不许被误当成占位行。

    ★ 这一行必须落在 **5 分钟窗口内** —— 否则它会被时间判据挡掉，
    「不看占位标记」这个变异就**存活**了（反证抓到过一次），
    等于 `_looks_ph` / `_late` 那道判据变成没测到的死代码。
    所以这里把 entry_ts 放在真实开仓之后 60 秒，只留占位标记这道关：

    它有真实 exit_price（≠ entry）、close_reason 不带占位标记、
    exit_ts 就在真实成交附近 → 不是占位行，补记必须走 INSERT。
    """
    con = _db([("BTCUSDT", "long", 0.032, 1795233858133 + 60000, 56123.0,
                1795233967241, 55790.6, -11.0, 0.0, -11.0,
                "接管", "守卫 REDUCE：P0 紧急", "manual")])
    assert A.find_placeholder(con, _plan(), 0) is None, \
        "正常的同量交易被误判成占位行 → 会把别人的账改写掉"


def test_wrong_side_or_qty_not_matched():
    con = _db([("BTCUSDT", "short", 0.032, 1795233915242, 56123.0,
                1795244404727, 56123.0, 0.0, 0.0, 0.0,
                "接管", "实盘对账：交易所已无此仓", ""),
               ("BTCUSDT", "long", 0.5, 1795233915242, 56123.0,
                1795244404727, 56123.0, 0.0, 0.0, 0.0,
                "接管", "实盘对账：交易所已无此仓", "")])
    assert A.find_placeholder(con, _plan(), 0) is None


def test_entry_window_rejects_far_away_placeholder():
    """entry_ts 差太多就不是同一笔（占位行 entry_ts 是接管时刻，会偏一点，
    但不能偏一小时以上）。"""
    con = _db([("BTCUSDT", "long", 0.032, 1795233915242 - 7200000, 56123.0,
                1795244404727, 56123.0, 0.0, 0.0, 0.0,
                "接管", "实盘对账：交易所已无此仓", "")])
    assert A.find_placeholder(con, _plan(), 0) is None


def test_production_false_positive_65_rejected():
    """★ 生产 dry-run 抓到的真实误判：trades #65 不是待补记那笔的占位行。

    交易所成交流水（UTC）：
        22:41:24 BUY 0.04 @59689      ← 待补记那笔的真实开仓
        23:07:21 BUY 0.015 @59715     ← #65 的真实开仓（**另一笔**）
        23:00:44 SELL 0.015 @59933.90 ← 待补记那笔的平仓

    #65: entry_ts=1796166636457(23:10:36)、entry=59715、qty=0.015、
          exit=entry、pnl=0、close_reason 带「价未知」→ 长得像占位行。
    但它与待补记那笔**同向同量、开仓时刻差 29 分钟**，只是不同的成交。
    60 分钟窗口会把它错认成占位行 → 把真价写进别人的行。
    """
    con = _db([("BTCUSDT", "long", 0.015, 1796166636457, 59715.00000000001,
                1796177532421, 59715.00000000001, 0.0, 0.0, 0.0,
                "接管",
                "RESTART-1 重复记账清理（同一笔成交被接管两次，此量从未存在）",
                "manual")])
    # 待补记那笔：开仓 22:41:24，平仓 23:00:44 @59933.90
    p = _plan(side="long", qty=0.015, entry=59689.0,
              entry_ts=1796155284000, exit_px=59933.90,
              exit_ts=1796156444000)
    assert A.find_placeholder(con, p, 0) is None, \
        "#65 被错认成待补记那笔的占位行 → 会把真价写进别人的行"


def test_apply_plan_updates_in_place_end_to_end():
    """端到端（直接调 apply_plan）：IV 占位行必须被就地改写，库里仍是 1 行。

    ★ 这一条是反证抓出来的：原来这段逻辑埋在 main() 里，测试碰不到，
    于是「删掉占位行检测」这个变异**存活**。抽成 apply_plan() 之后才测得到。
    """
    con = _db([("BTCUSDT", "long", 0.032, 1795233915242, 56123.0,
                1795244404727, 56123.0, 0.0, 0.0, 0.0,
                "实盘对账接管", "实盘对账：交易所已无此仓", "")])
    p = _plan()
    n_upd, n_ins = A.apply_plan(con, [p], 0)
    assert (n_upd, n_ins) == (1, 0), \
        "占位行没被就地改写（upd=%d ins=%d）→ 库里会多一条重复行" % (
            n_upd, n_ins)
    n = con.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    assert n == 1, "补记后变成了 %d 行 —— 又插了一条重复行" % n
    row = con.execute("SELECT exit_price, pnl_net, close_reason FROM trades"
                      ).fetchone()
    assert abs(float(row["exit_price"]) - 55790.6) < 1e-6
    assert abs(float(row["pnl_net"]) - p["net"]) < 1e-9
    assert "补记" in str(row["close_reason"])


def test_apply_plan_inserts_real_missing():
    """真的漏账（库里没有对应行）必须走 INSERT。"""
    con = _db()
    n_upd, n_ins = A.apply_plan(con, [_plan()], 0)
    assert (n_upd, n_ins) == (0, 1), "真漏账没被补进去（upd=%d ins=%d）" % (
        n_upd, n_ins)
    assert con.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1


def test_updates_in_place_instead_of_inserting():
    """历史用例保留：手工复刻 apply_plan 的 UPDATE 语义。"""
    con = _db([("BTCUSDT", "long", 0.032, 1795233915242, 56123.0,
                1795244404727, 56123.0, 0.0, 0.0, 0.0,
                "实盘对账接管", "实盘对账：交易所已无此仓", "")])
    p = _plan()
    _ph = A.find_placeholder(con, p, 0)
    assert _ph is not None
    con.execute(
        "UPDATE trades SET exit_ts=?, exit_price=?, stop_price=0,"
        " target_price=0, pnl_gross=?, fee=?, pnl_net=?, close_reason=?"
        " WHERE id=?",
        (p["exit_ts"], p["exit"], p["gross"],
         p["open_fee"] + p["close_fee"], p["net"],
         "实盘对账：按交易所成交流水补记（1 笔开仓，原按入场价占位）",
         _ph[0]))
    con.commit()
    n = con.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    assert n == 1, "补记后变成了 %d 行 —— 又插了一条重复行" % n
    row = con.execute("SELECT exit_price, pnl_net, close_reason FROM trades"
                      ).fetchone()
    assert abs(float(row["exit_price"]) - 55790.6) < 1e-6
    # 生产那条 pnl_net=-11.8887 里含 1.2518 手续费；本用例 fee=0，
    # 所以期望值就是纯价差：(55790.6 - 56123.0) * 0.032 = -10.6368
    assert abs(float(row["pnl_net"]) - p["net"]) < 1e-9, \
        "就地改写后的 pnl_net 不等于按真实成交价算出来的值"
    assert "补记" in str(row["close_reason"])


def test_source_has_guard_before_insert():
    """源码锚点：find_placeholder 必须出现在 INSERT 之前。"""
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                     + "/tools", "audit_missing_trades.py")
    src = open(p, encoding="utf-8").read()
    assert "find_placeholder(" in src
    assert src.rindex("find_placeholder(con, p") < src.index("INSERT INTO trades")
