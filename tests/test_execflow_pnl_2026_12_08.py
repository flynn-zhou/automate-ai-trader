# -*- coding: utf-8 -*-
"""执行链路 · 终态行必须显示胜负与盈亏 U（2026-12-08）。

用户原话
--------
「/account 或执行链路页面上，已结束的单子看不出赢还是输、赚了多少 U」。

为什么这条不是"多显示一个字段"那么简单
------------------------------------
执行链路的数据源是 pending_theses（一条**计划**的生命周期），
盈亏只在 trades 表（一笔**成交**）。两边靠 trades.thesis_id 关联。
真正会出错的是**判断"这个数可不可信"这一步**：

* exit_price_known = 0 表示出场价是**占位价**（按入场价抄的），
  这一行的 pnl 恰好等于 -fee，读起来像"亏了一点点"，其实是"价未知"。
  T162（2026-12-06）事故就是这个形状：把"价未知"当成"打平"。
  **硬规矩：这种行宁可写「价未知」，也绝不显示一个假数字。**
* 计划作废/没挂出去时**根本没有成交记录**，那不是"打平"，是"没有这一笔"。
* 同一 thesis_id 可能有**多行账**（T161 重复记账事故）：
  正确的做法是取最后平仓的那一行，**不是把两行相加**（相加正是事故成因）。

本文件钉后端口径 + 跑一遍真实渲染（node），两边都要成立。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from ai_trader.web.app import _pnl_payload, _thesis_pnl_map, create_app

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(ROOT, "tests", "execflow_wl_2026_12_08.js")

TID = "15m反包K|down|1796293500000|55000.0000"
NOW = 1796297600000


# --------------------------------------------------------------- 造库

def _mkdb(path, with_exit_price_known=True, with_thesis_id=True):
    c = sqlite3.connect(str(path))
    cols = ["id INTEGER PRIMARY KEY AUTOINCREMENT",
            "side TEXT", "qty REAL", "entry_ts INTEGER", "entry_price REAL",
            "exit_ts INTEGER", "exit_price REAL",
            "pnl_gross REAL", "fee REAL DEFAULT 0", "pnl_net REAL",
            "close_reason TEXT", "paper INTEGER DEFAULT 1"]
    if with_thesis_id:
        cols.append("thesis_id TEXT DEFAULT ''")
    if with_exit_price_known:
        cols.append("exit_price_known INTEGER DEFAULT 0")
    c.execute("CREATE TABLE trades (%s)" % ",".join(cols))
    c.commit()
    return c


def _ins(c, tid=TID, exit_ts=NOW - 60000, pnl_net=None, pnl_gross=None,
         exit_price_known=1, close_reason="", paper=0, **kw):
    if not hasattr(_ins, "_cols"):
        _ins._cols = None
    cols = {r[1] for r in c.execute("PRAGMA table_info(trades)").fetchall()}
    data = {"side": "short", "qty": 0.0012, "entry_ts": NOW - 3600000,
            "entry_price": 55000.0, "exit_ts": exit_ts,
            "exit_price": 54600.0, "pnl_gross": pnl_gross,
            "pnl_net": pnl_net, "close_reason": close_reason,
            "paper": paper}
    if "thesis_id" in cols:
        data["thesis_id"] = tid
    if "exit_price_known" in cols:
        data["exit_price_known"] = exit_price_known
    data.update(kw)
    keys = list(data)
    c.execute("INSERT INTO trades (%s) VALUES (%s)"
              % (",".join(keys), ",".join("?" * len(keys))),
              tuple(data[k] for k in keys))
    c.commit()


class _FakeTDB:
    """只实现执行链路用到的那两个只读入口。"""

    def __init__(self, path):
        self._path = str(path)

    def _ro(self):
        return sqlite3.connect(self._path)

    def recent_risks(self, limit=400, since_ts=0):
        return []


class _FakeStore:
    def __init__(self, rows):
        self._rows = rows

    def recent(self, limit=0):
        return self._rows

    def actions(self, tid):
        return []


def _row(tid=TID, state="CLOSED_TP", **kw):
    r = {"thesis_id": tid, "kind": "15m反包K", "direction": "down",
         "order_price": 55000.0, "stop_price": 55300.0,
         "target_price": 54600.0, "order_type": "LIMIT", "state": state,
         "bar_ts": NOW - 3600000, "horizon_min": 0, "horizon_bars": 0}
    r.update(kw)
    return r


def _cfg():
    return SimpleNamespace(
        web=SimpleNamespace(auth_token="", host="127.0.0.1", port=8090),
        store=SimpleNamespace(path="data/x.db"),
        trading=SimpleNamespace(mode="paper", strategy="pending",
                                symbol="BTCUSDT", exec_market="perp",
                                risk_pct=8.0, leverage=22.0,
                                api_key="", api_secret=""),
        strategies={},
        market=SimpleNamespace(http_proxy=""),
    )


def _feed():
    return SimpleNamespace(store=None, snapshot=lambda: {"src": "test", "bars": {}})


# ------------------------------------------------- 口径：胜 / 负 / 平

def test_盈利是胜_金额取净盈亏():
    p = _pnl_payload({"trade_id": 7, "exit_ts": 1, "pnl_net": 1.234,
                      "pnl_gross": 1.5, "exit_price_known": 1,
                      "close_reason": "TP", "paper": 0})
    assert p["known"] is True
    assert p["outcome"] == "win"
    assert p["u"] == 1.234
    assert p["src"] == "net", "有净盈亏时不该退回毛盈亏"


def test_亏损是负():
    p = _pnl_payload({"pnl_net": -7.91, "pnl_gross": -7.5,
                      "exit_price_known": 1})
    assert p["outcome"] == "loss"
    assert p["u"] == -7.91


def test_打平是平而不是负():
    """盈利=胜 / 亏损=负 / 打平=平 —— 三者必须是三态，不能二值化。"""
    p = _pnl_payload({"pnl_net": 0.0, "exit_price_known": 1})
    assert p["outcome"] == "flat"
    assert p["u"] == 0.0


def test_浮点噪声算打平():
    """1e-9 这种残差不是"赢了一点点"。"""
    p = _pnl_payload({"pnl_net": 1e-9, "exit_price_known": 1})
    assert p["outcome"] == "flat"


def test_净盈亏缺失时退回毛盈亏():
    p = _pnl_payload({"pnl_net": None, "pnl_gross": 2.0,
                      "exit_price_known": 1})
    assert p["known"] is True
    assert p["outcome"] == "win"
    assert p["u"] == 2.0
    assert p["src"] == "gross", "退回毛盈亏必须标出来源（未扣手续费）"


# ------------------------------------- ★ T162 硬规矩：价未知不许显示数字

def test_出场价未知时绝不显示数字():
    """exit_price_known=0 → 价未知，**不给任何数字**。

    这种行的 pnl 恒等于 -fee（出场价按入场价占位），
    显示出来就是"亏了一点点"，而真相是"这一笔我们不知道"。
    """
    p = _pnl_payload({"pnl_net": -0.5, "pnl_gross": -0.5,
                      "exit_price_known": 0, "close_reason": "RECONCILE"})
    assert p["known"] is False
    assert p["u"] is None, "价未知的行不许带数字（T162 事故形状）"
    assert p["outcome"] == "unknown", "价未知不能算成胜/负/平"
    assert p["reason"] == "price_unknown"


def test_价未知优先级高于盈亏列():
    """即使库里 pnl 有值，只要 exit_price_known=0 就不许显示。"""
    p = _pnl_payload({"pnl_net": 123.45, "exit_price_known": 0})
    assert p["u"] is None and p["known"] is False


def test_没有成交记录说无成交():
    """作废/没挂出去的计划：不是"打平"，是"没有这一笔"。"""
    p = _pnl_payload(None)
    assert p["known"] is False
    assert p["u"] is None
    assert p["reason"] == "no_trade"


def test_有成交记录但盈亏为空说盈亏未知():
    p = _pnl_payload({"pnl_net": None, "pnl_gross": None,
                      "exit_price_known": 1})
    assert p["known"] is False
    assert p["u"] is None
    assert p["reason"] == "no_pnl"


# ------------------------------------------------------- 关联口径

def test_按thesis_id关联到成交(tmp_path):
    db = tmp_path / "t.db"
    c = _mkdb(db)
    _ins(c, TID, pnl_net=-7.91)
    _ins(c, "别的计划|up|1796293500000|1.0", pnl_net=99.0)
    c.close()

    m = _thesis_pnl_map(_FakeTDB(db), [TID])
    assert TID in m, "按 thesis_id 没关联上"
    assert m[TID]["pnl_net"] == -7.91
    assert "别的计划|up|1796293500000|1.0" not in m, "把别人的盈亏挂到了这一条上"


def test_同一thesis多行账取最后平仓那行而不是相加(tmp_path):
    """★ T161（重复记账事故）：同一 thesis 两行账，相加就是这个事故本身。"""
    db = tmp_path / "t.db"
    c = _mkdb(db)
    _ins(c, TID, exit_ts=NOW - 120000, pnl_net=2.0)      # 旧的一行
    _ins(c, TID, exit_ts=NOW - 60000, pnl_net=-3.0)      # 新的一行
    c.close()

    m = _thesis_pnl_map(_FakeTDB(db), [TID])
    assert m[TID]["pnl_net"] == -3.0, (
        "取到了旧行或把两行相加（%r）—— 相加正是 T161 事故的成因"
        % (m[TID]["pnl_net"],))


def test_未平仓行不覆盖已平仓行(tmp_path):
    db = tmp_path / "t.db"
    c = _mkdb(db)
    _ins(c, TID, exit_ts=NOW - 60000, pnl_net=1.5)
    _ins(c, TID, exit_ts=None, pnl_net=None)             # 更晚但还开着
    c.close()

    m = _thesis_pnl_map(_FakeTDB(db), [TID])
    assert m[TID]["exit_ts"] == NOW - 60000, "拿未平仓行盖掉了已平仓行"


def test_老库没有exit_price_known列按可信处理(tmp_path):
    """迁移前的老库没有这一列：按 trade_db.stats 的同一条约定当可信。"""
    db = tmp_path / "t.db"
    c = _mkdb(db, with_exit_price_known=False)
    _ins(c, TID, pnl_net=1.0)
    c.close()

    m = _thesis_pnl_map(_FakeTDB(db), [TID])
    assert m[TID]["exit_price_known"] == 1
    assert _pnl_payload(m[TID])["outcome"] == "win"


def test_老库没有thesis_id列时整体当未知(tmp_path):
    """关联字段都没有：不许猜，全部按"不知道"处理。"""
    db = tmp_path / "t.db"
    c = _mkdb(db, with_thesis_id=False)
    _ins(c, TID, pnl_net=1.0)
    c.close()
    assert _thesis_pnl_map(_FakeTDB(db), [TID]) == {}


def test_没有数据库对象时不炸():
    assert _thesis_pnl_map(None, [TID]) == {}
    assert _thesis_pnl_map(SimpleNamespace(), [TID]) == {}


# ------------------------------------------------- 接口真的把它接上了

def _exec_flow_items(tmp_path, rows, trade_rows):
    db = tmp_path / "t.db"
    c = _mkdb(db)
    for kw in trade_rows:
        _ins(c, **kw)
    c.close()

    engine = SimpleNamespace(pending=_FakeStore(rows))
    app = create_app(_cfg(), _feed(), engine=engine, tdb=_FakeTDB(db))
    app.config["TESTING"] = True
    r = app.test_client().get("/api/trade/exec-flow?limit=20")
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    return {it["id"]: it for it in r.get_json()["items"]}


def test_接口给终态行带上了盈亏(tmp_path):
    items = _exec_flow_items(
        tmp_path,
        [_row("TID-WIN", state="CLOSED_TP"),
         _row("TID-LOSS", state="CLOSED_SL"),
         _row("TID-UNK", state="CLOSED_SL"),
         _row("TID-ARMED", state="ARMED")],
        [{"tid": "TID-WIN", "pnl_net": 1.23, "exit_price_known": 1},
         {"tid": "TID-LOSS", "pnl_net": -7.91, "exit_price_known": 1},
         {"tid": "TID-UNK", "pnl_net": -0.12, "exit_price_known": 0}])

    assert items["TID-WIN"]["pnl"]["outcome"] == "win"
    assert items["TID-WIN"]["pnl"]["u"] == 1.23
    assert items["TID-LOSS"]["pnl"]["outcome"] == "loss"
    assert items["TID-LOSS"]["pnl"]["u"] == -7.91
    assert items["TID-UNK"]["pnl"]["u"] is None, "价未知的行带了数字"
    assert items["TID-UNK"]["pnl"]["reason"] == "price_unknown"
    assert items["TID-ARMED"]["pnl"] is None, (
        "还在途的计划不该有盈亏（还没发生的事不能说成 0）")


def test_接口对没有成交且无结局的行说无成交(tmp_path):
    """没有成交记录、thesis 行也没有结局 -> 只能说「无成交」。

    2026-12-08：这里补了一条回退 —— 成交表配不上时改读 thesis 行自带的
    结局（state / exit_price / net_r / priced）。所以「无成交」现在只在
    **两处都没有**的时候出现。这条用一条 priced=0、net_r=0 的行钉住它。
    """
    items = _exec_flow_items(tmp_path, [_row("TID-VOID", state="CANCELLED")], [])
    p = items["TID-VOID"]["pnl"]
    assert p["reason"] in ("no_trade", "no_pnl"), p
    assert p["u"] is None


def test_接口对历史已平仓行用thesis行的结局(tmp_path):
    """★ 用户实测：「执行链路历史数据没处理」。

    trades.thesis_id 是 2026-12-08 才加的列，在那之前平掉的成交
    thesis_id 全是空串 -> 成交表一条都配不上。历史行必须靠 thesis 行
    自带的结局（priced=1 / exit_price / net_r）给出胜负，不能一律说
    「无成交」。
    """
    row = _row("TID-OLD", state="CLOSED_TP")
    row["priced"] = 1
    row["exit_price"] = 47000.0
    row["order_price"] = 47500.0
    row["net_r"] = 1.25
    row["direction"] = "down"
    items = _exec_flow_items(tmp_path, [row], [])
    p = items["TID-OLD"]["pnl"]
    assert p["known"] or p["reason"] == "r_only", p
    assert p["outcome"] == "win", p
    assert p["src"] in ("row_gross", "row_r"), p


def test_历史未定价行绝不显示数字(tmp_path):
    """T162 硬规矩在回退路径上同样成立：priced=0 一律不给数字。"""
    row = _row("TID-UNPR", state="CLOSED_SL")
    row["priced"] = 0
    row["exit_price"] = 47000.0
    row["order_price"] = 47500.0
    row["net_r"] = -1.0
    items = _exec_flow_items(tmp_path, [row], [])
    p = items["TID-UNPR"]["pnl"]
    assert p["reason"] == "price_unknown", p
    assert p["u"] is None


# ------------------------------------------------------------ 渲染闸

@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")
def test_终态盈亏渲染闸全绿():
    r = subprocess.run(["node", HARNESS], capture_output=True, cwd=ROOT,
                       timeout=180)
    out = r.stdout.decode("utf-8", "replace")
    assert r.returncode == 0, out[-2500:]
    assert "✅" in out
