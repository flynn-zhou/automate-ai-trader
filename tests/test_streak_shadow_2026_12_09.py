# -*- coding: utf-8 -*-
"""连赢影子拦截观测（2026-12-09 用户裁定）—— 用行为钉住。

用户要的是「先记事件、不真拦，攒够 30 次再判」。所以这里钉的是：
  · 连赢判定只数**本策略**的已平仓单（别的策略不许混进来）
  · 连赢没达标时**一条都不许记**（否则观测变成噪声源）
  · 同一个计划重复观测只记一条（每轮都会重算，不去重会灌水）
  · 观测**绝不改变计划列表**（它是「不拦截」，动了就违背需求）
  · 事后能靠 thesis_id 前缀回填真实盈亏
"""

import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import streak_shadow as SS      # noqa: E402
from ai_trader.trading import break_support as BS     # noqa: E402

K1 = BS.KIND
K2 = BS.KIND_MIRROR
NOW = 1_796_742_000_000


class _P(object):
    """最小的 Plan 替身：只要观测用到的那几个字段。"""

    def __init__(self, kind, direction, bar_ts, entry=100.0, stop=110.0,
                 target=80.0, pricing="break_support"):
        self.kind = kind
        self.direction = direction
        self.bar_ts = bar_ts
        self.order_price = entry
        self.stop_price = stop
        self.target_price = target
        self.evidence = {"pricing": pricing}


def _trade_db(path, rows):
    """rows = [(thesis_id, pnl_net, exit_ts)] → 建一个最小 trades 库。"""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, thesis_id TEXT,"
                " pnl_net REAL, exit_ts INTEGER)")
    for i, (tid, pnl, ex) in enumerate(rows):
        con.execute("INSERT INTO trades VALUES (?,?,?,?)", (i + 1, tid, pnl, ex))
    con.commit()
    con.close()


def _tid(kind, direction, bar_ts, price="100.0"):
    return SS.thesis_key(kind, direction, bar_ts) + "|" + price


# --------------------------------------------------------- 纯函数

def test_从thesis_id里取kind():
    assert SS.parse_kind("15m反包K|down|1796748300000|46287.79") == "15m反包K"
    assert SS.parse_kind("") == "", "老成交 thesis_id 是空串，必须当作非本策略"
    assert SS.parse_kind(None) == ""


def test_连赢只数尾部连续且亏损会中断():
    r = [(1, +5.0, K1), (2, +3.0, K1), (3, +1.0, K1)]
    assert SS.streak_of(r)["streak"] == 3
    r2 = [(1, +5.0, K1), (2, -3.0, K1), (3, +1.0, K1)]
    assert SS.streak_of(r2)["streak"] == 1, "中间的亏损必须把连赢打断"
    r3 = [(1, +5.0, K1), (2, 0.0, K1)]
    assert SS.streak_of(r3)["streak"] == 0, "0 收益不是赢，用户说的是连赢"


def test_连赢达标才ready():
    assert SS.streak_of([(1, +1.0, K1)])["ready"] is False
    assert SS.streak_of([(1, +1.0, K1), (2, +1.0, K1)])["ready"] is True


def test_按方向分开统计也能达标():
    """做空连赢两单、做多没有 —— 整体口径仍应判为要记录。"""
    r = [(1, +1.0, K1), (2, +1.0, K1)]
    st = SS.should_record(r)
    assert st["record"] is True
    assert st["by_kind"][K1]["ready"] is True
    assert st["by_kind"][K2]["ready"] is False


# --------------------------------------------------------- 只认本策略

def test_别的策略的成交不算进连赢(tmp_path):
    db = str(tmp_path / "t.db")
    _trade_db(db, [("15m反包K|down|1|100.0", +9.0, 10),
                   ("15m反包K|down|2|100.0", +9.0, 20)])
    assert SS.closed_results(db) == [], \
        "别的策略连赢再多也不该让本策略触发观测"


def test_本策略成交按时间旧到新返回且只取白名单(tmp_path):
    db = str(tmp_path / "t.db")
    _trade_db(db, [(_tid(K1, "down", 100), +1.0, 10),
                   ("别的策略|x|1|1.0", -1.0, 20),
                   (_tid(K2, "up", 200), -2.0, 30)])
    got = SS.closed_results(db)
    assert [x[2] for x in got] == [K1, K2], "只认白名单且按 exit_ts 升序"
    assert got[0][0] == 10 and got[1][0] == 30


def test_没有thesis_id的老成交不算(tmp_path):
    db = str(tmp_path / "t.db")
    _trade_db(db, [("", +9.0, 10), ("", +9.0, 20)])
    assert SS.closed_results(db) == []


# --------------------------------------------------------- observe

def test_连赢没达标一条都不记(tmp_path):
    tdb = str(tmp_path / "t.db")
    sdb = str(tmp_path / "s.db")
    _trade_db(tdb, [])
    plans = [_P(K1, "down", 100)]
    out = SS.observe(plans, tdb, sdb, NOW)
    assert out["added"] == 0
    assert SS.report(sdb)["total"] == 0, "没连赢就记事件，观测会变成噪声源"


def test_连赢达标时记录一条且带全字段(tmp_path):
    tdb = str(tmp_path / "t.db")
    sdb = str(tmp_path / "s.db")
    _trade_db(tdb, [(_tid(K1, "down", 10), +1.0, 10),
                   (_tid(K1, "down", 20), +2.0, 20)])
    plans = [_P(K1, "down", 300, entry=47150.2, stop=47696.0, target=46058.6)]
    out = SS.observe(plans, tdb, sdb, NOW)
    assert out["added"] == 1
    assert out["streak"] == 2
    con = sqlite3.connect(sdb)
    try:
        row = con.execute("SELECT streak, kind, direction, bar_ts,"
                          " order_price, stop_price, risk_pts, outcome"
                          " FROM streak_shadow_events").fetchone()
    finally:
        con.close()
    assert row[0] == 2 and row[1] == K1 and row[2] == "down" and row[3] == 300
    assert abs(row[4] - 47150.2) < 1e-6
    assert abs(row[6] - (47696.0 - 47150.2)) < 1e-6, "风险距离要落库，判定用得上"
    assert row[7] is None, "刚记下的还没有结论"


def test_同一个计划重复观测只记一条(tmp_path):
    tdb = str(tmp_path / "t.db")
    sdb = str(tmp_path / "s.db")
    _trade_db(tdb, [(_tid(K1, "down", 10), +1.0, 10),
                   (_tid(K1, "down", 20), +2.0, 20)])
    plans = [_P(K1, "down", 300)]
    SS.observe(plans, tdb, sdb, NOW)
    out2 = SS.observe(plans, tdb, sdb, NOW + 300000)
    # ★ 必须同时断言「没有报错」：把 INSERT OR IGNORE 换成 INSERT 时，
    #   主键冲突会被 observe 的兜底 except 吞掉，added 同样是 0 ——
    #   只断言 added==0 分不清「去重生效」和「写库炸了」。
    assert "error" not in out2, "重复观测应当被静默忽略，不该报错：%r" % (
        out2.get("error"),)
    assert out2["added"] == 0, "计划每轮重算，不去重会把影子表灌满"
    assert SS.report(sdb)["total"] == 1


def test_观测绝不改变计划列表(tmp_path):
    """它是「不拦截」——若返回值或入参被改动，就等于真拦了。"""
    tdb = str(tmp_path / "t.db")
    sdb = str(tmp_path / "s.db")
    _trade_db(tdb, [(_tid(K1, "down", 10), +1.0, 10),
                   (_tid(K1, "down", 20), +2.0, 20)])
    plans = [_P(K1, "down", 300), _P(K2, "up", 300)]
    before = list(plans)
    SS.observe(plans, tdb, sdb, NOW)
    assert plans == before, "计划列表被改动了 —— 那就是拦截，不是观测"
    assert len(plans) == 2


def test_影子库路径为空时是空操作(tmp_path):
    tdb = str(tmp_path / "t.db")
    _trade_db(tdb, [(_tid(K1, "down", 10), +1.0, 10),
                   (_tid(K1, "down", 20), +2.0, 20)])
    out = SS.observe([_P(K1, "down", 300)], tdb, "", NOW)
    assert out["added"] == 0 and "error" not in out


def test_成交库不存在时不抛异常(tmp_path):
    sdb = str(tmp_path / "s.db")
    out = SS.observe([_P(K1, "down", 300)], str(tmp_path / "nope.db"), sdb, NOW)
    assert out["added"] == 0, "库不在时连赢数只能是 0，且不许抛"


# --------------------------------------------------------- 回填与判定

def test_事后按thesis_id前缀回填真实盈亏(tmp_path):
    """一亏一赢，**两个 outcome 标签都要钉** —— 只断言均值的话，
    把胜负判反了均值依然对得上（-37.5 还是 -37.5），测不出来。"""
    tdb = str(tmp_path / "t.db")
    sdb = str(tmp_path / "s.db")
    _trade_db(tdb, [(_tid(K1, "down", 10), +1.0, 10),
                   (_tid(K1, "down", 20), +2.0, 20)])
    SS.observe([_P(K1, "down", 300), _P(K2, "up", 400)], tdb, sdb, NOW)
    con = sqlite3.connect(tdb)
    con.execute("INSERT INTO trades VALUES (99, ?, ?, ?)",
                (_tid(K1, "down", 300, "47150.2"), -37.5, 500))
    con.execute("INSERT INTO trades VALUES (100, ?, ?, ?)",
                (_tid(K2, "up", 400, "48000.0"), +12.0, 600))
    con.commit()
    con.close()
    assert SS.backfill(tdb, sdb, NOW) == 2
    rep = SS.report(sdb)
    assert rep["intercepted"]["n"] == 2
    assert rep["unsettled"] == 0
    con = sqlite3.connect(sdb)
    try:
        got = dict((r[0], (r[1], r[2])) for r in con.execute(
            "SELECT direction, outcome, pnl_net FROM streak_shadow_events"))
    finally:
        con.close()
    assert got["down"][0] == "loss", "亏的单必须记 loss"
    assert got["up"][0] == "win", "赚的单必须记 win"
    assert abs(rep["intercepted"]["mean_pnl"] - ((-37.5 + 12.0) / 2.0)) < 1e-6


def test_回填不认前缀扩展出的假匹配(tmp_path):
    """事件的 bar_ts=300，库里只有 bar_ts=3001 的成交。
    前缀匹配若丢掉竖线分隔符，`...|300%` 会误中 `...|3001|...`。
    所以这里必须回填 0 条。"""
    tdb = str(tmp_path / "t.db")
    sdb = str(tmp_path / "s.db")
    _trade_db(tdb, [(_tid(K1, "down", 10), +1.0, 10),
                   (_tid(K1, "down", 20), +2.0, 20)])
    SS.observe([_P(K1, "down", 300)], tdb, sdb, NOW)
    con = sqlite3.connect(tdb)
    con.execute("INSERT INTO trades VALUES (98, ?, ?, ?)",
                (_tid(K1, "down", 3001, "47150.2"), +50.0, 500))
    con.commit()
    con.close()
    assert SS.backfill(tdb, sdb, NOW) == 0, \
        "把 bar_ts=3001 的成交回填到 bar_ts=300 的事件上 —— 匹配键少了分隔符"
    assert SS.report(sdb)["unsettled"] == 1


def test_没到阈值时判语是攒不够(tmp_path):
    tdb = str(tmp_path / "t.db")
    sdb = str(tmp_path / "s.db")
    _trade_db(tdb, [(_tid(K1, "down", 10), +1.0, 10),
                   (_tid(K1, "down", 20), +2.0, 20)])
    SS.observe([_P(K1, "down", 300)], tdb, sdb, NOW)
    rep = SS.report(sdb, min_n=30)
    assert "还不够结论" in rep["verdict"]


def test_攒够了且期望为负才说支持拦截(tmp_path):
    sdb = str(tmp_path / "s.db")
    con = sqlite3.connect(sdb)
    SS._ensure(con)
    for i in range(31):
        con.execute("INSERT INTO streak_shadow_events"
                    " (thesis_key, created_ms, need, streak, kind,"
                    "  direction, bar_ts, entry_basis, outcome, pnl_net)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    ("k%d" % i, NOW, 2, 2, K1, "down", i,
                     "break_support", "loss" if i else "win",
                     -10.0 if i else 5.0))
    con.commit()
    con.close()
    rep = SS.report(sdb, min_n=30)
    assert rep["intercepted"]["n"] == 31
    assert rep["intercepted"]["mean_pnl"] < 0
    assert "得到支持" in rep["verdict"]


def test_攒够了但期望不为负时必须说放弃(tmp_path):
    sdb = str(tmp_path / "s.db")
    con = sqlite3.connect(sdb)
    SS._ensure(con)
    for i in range(30):
        con.execute("INSERT INTO streak_shadow_events"
                    " (thesis_key, created_ms, need, streak, kind,"
                    "  direction, bar_ts, entry_basis, outcome, pnl_net)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    ("j%d" % i, NOW, 2, 2, K1, "down", i,
                     "break_support", "win", 10.0))
    con.commit()
    con.close()
    rep = SS.report(sdb, min_n=30)
    assert "不为负" in rep["verdict"], "拦住还能赚的单，规则必须被否掉"


# ------------------------------------------------- 接线（plan_source）

def test_PlanSource按区间库目录推导两个库路径(tmp_path):
    """生产三库都在 data/ 下，所以不该逼 main.py 再多传两个路径 ——
    少一处可漂移的配置。显式传空串则是关掉观测。"""
    from ai_trader.trading.plan_source import PlanSource
    d = str(tmp_path)
    src = PlanSource(range_db=os.path.join(d, "market_range.db"))
    assert src.trade_db == os.path.join(d, "market_trade.db")
    assert src.shadow_db == os.path.join(d, "streak_shadow.db")
    assert PlanSource(range_db="r.db", shadow_db="").shadow_db == ""
    assert PlanSource(range_db="r.db", trade_db="x.db").trade_db == "x.db"


def test_坏影子库路径也只返回error不抛():
    """观测是纯附加动作，任何 IO 故障都不许冒泡到出单链路。"""
    res = SS.observe([_P(K1, "down", 300)], "", os.path.join(os.getcwd(), "tests"),
                     NOW)
    assert "error" in res and res["added"] == 0
