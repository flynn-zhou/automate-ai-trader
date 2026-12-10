# -*- coding: utf-8 -*-
"""T219：幽灵计划 —— 交易所说单没了，计划必须跟着终结。

2026-12-10 生产实证（这不是构造场景，是当天真实发生的那一条）：

    17:30:11  系统挂出 AI-pend-26e6835246f368b6（BUY LIMIT 47491.20）
    17:31:06  这张单在交易所侧变成 CANCELED
    17:31:12  账本核对**明确发现了**，日志写「已回写」
    17:31+    而 pending_theses 那一行到 18:00 仍是 ARMED，每根 K 继续推进
    17:54/59  挂单对账：交易所 1 张 / 本地 1 张 / 一致 1（不含这条）

两套账各自都「平」，交界处漏了一条。危害不是陈旧记录：那条计划的
入场价在现价下方，价格一旦触及，状态机会按「价格穿过 = 成交」判成
持仓，再给一个**不存在的仓位**挂止损 —— 2026-11-24 就是这个形状。

本文件钉死五件事：

  ① 账本核对发现「交易所已撤」→ 计划必须落终态（agent 只回写账本不算完成）。
  ② 挂单对账要覆盖 thesis 一侧：ARMED 却没有对应挂单 = 幽灵，必须计数并处理。
  ③ 查不到真实终态**不动手**（与 _resolve_vanished 同一条纪律）。
  ④ FILLED 不在这里判 —— 成交与出场的判定权在状态机。
  ⑤ 已是终态的行不被后来的核对覆盖（复盘要对得上账）。

★ 每条守卫都要能靠「删掉修复」变红，否则测试是假的（见 test_mark 系列）。
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from ai_trader.config import AppCfg
from ai_trader.trading import pending_thesis_store as PTS
from ai_trader.trading import thesis as T
from ai_trader.trading.engine import DecisionEngine, pending_client_id


@pytest.fixture(autouse=True)
def _loop_guard():
    """整个用例期间挂着一个事件循环（py3.9：asyncio.run 会把循环置空，
    而引擎构造函数本身就会碰 get_event_loop）。"""
    lp = asyncio.new_event_loop()
    asyncio.set_event_loop(lp)
    try:
        yield lp
    finally:
        try:
            lp.close()
        finally:
            asyncio.set_event_loop(None)


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class _Feed:
    src = "WS"

    def __init__(self, px=100.0):
        self.px = px
        self.cfg = type("C", (), {"market": type("M", (), {
            "fapi_base": "http://x", "http_proxy": ""})()})()
        self.hub = type("H", (), {"publish": staticmethod(lambda m: None)})()

    def agg(self):
        return self

    def current(self, iv):
        return type("B", (), {"high": self.px, "low": self.px,
                              "close": self.px, "open": self.px})()


class _Ord:
    def __init__(self, status):
        self.status = status


class _Ex:
    """假交易所：query_order 由 status/found 控制，并记录被查过谁。"""
    name = "paper"
    supports_pending = True

    def __init__(self, status="CANCELED", found=True, cancel_ok=True):
        self.status = status
        self.found = found
        self.cancel_ok = cancel_ok
        self.cancels = []
        self.queries = []

    async def equity(self):
        return {"equity": 100.0}

    async def cancel_order(self, order_id="", client_id="", **kw):
        self.cancels.append({"order_id": order_id, "client_id": client_id})
        return self.cancel_ok

    async def query_order(self, client_id="", **kw):
        self.queries.append(client_id)
        if not self.found:
            return None
        return _Ord(self.status)


class _DB:
    def __init__(self):
        self.risks = []

    def log_order(self, d): pass
    def log_fill(self, d): pass
    def close_trade(self, d): pass
    def log_decision(self, d): pass

    def log_risk(self, k, m):
        self.risks.append((k, m))


def _store(tmp_path, name="p.db"):
    return PTS.PendingThesisStore(str(tmp_path / name))


def _row(tid, state=T.ARMED, bar_ts=1796876100000, order_price=48787.9,
         stop_price=49500.0):
    return {"thesis_id": tid, "kind": "上升三引线假突破限价单",
            "side": "up", "state": state, "bar_ts": bar_ts,
            "order_price": order_price, "stop_price": stop_price,
            "target_price": 46000.0, "filled_ts": 0, "exit_ts": 0,
            "next_index": 0, "next_bar_ts": 0}


def _eng(tmp_path, status="CANCELED", found=True):
    cfg = AppCfg()
    cfg.trading.strategy = "pending"
    ex = _Ex(status=status, found=found)
    db = _DB()
    st = _store(tmp_path)
    e = DecisionEngine(cfg, _Feed(), ex, db, guard=None, pending_store=st)
    e.pending = st
    e.ex = ex
    return e, st, ex, db


def _remote(*cids):
    return [{"client_id": c} for c in cids]


# ---------------------------------------------------------------- 存储层
def test_mark_terminal_writes_state_and_note(tmp_path):
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    assert st.mark_terminal("t1", T.CANCELLED, "交易所已撤") is True
    g = st.get("t1")
    assert g["state"] == T.CANCELLED
    assert "交易所已撤" in str(g.get("note") or "")


def test_mark_terminal_refuses_non_terminal(tmp_path):
    """★ 守卫：它只表达「事实已经终结了这条计划」。
    允许写回 ARMED 就等于给「复活」开了后门（T218 那类缺陷的形状）。"""
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    with pytest.raises(ValueError):
        st.mark_terminal("t1", T.ARMED, "不该允许")
    assert st.get("t1")["state"] == T.ARMED


def test_mark_terminal_does_not_overwrite_terminal(tmp_path):
    """★ 守卫：第一次终结的原因更接近事实，后来的核对不许改写。"""
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    assert st.mark_terminal("t1", T.CANCELLED, "第一次：交易所已撤") is True
    assert st.mark_terminal("t1", T.EXPIRED, "第二次：过期") is False
    g = st.get("t1")
    assert g["state"] == T.CANCELLED
    assert "第一次" in str(g.get("note") or "")


def test_mark_terminal_missing_row_returns_false(tmp_path):
    st = _store(tmp_path)
    assert st.mark_terminal("nope", T.CANCELLED, "x") is False


# ------------------------------------------------ client_id → 计划
def test_thesis_of_client_id_maps_exact(tmp_path):
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    cid = pending_client_id("t1")
    assert e._thesis_of_client_id(cid) == "t1"
    # 精确比对：别的前缀 / 别的哈希都不许命中
    assert e._thesis_of_client_id("AI-SLP-1796876757438") == ""
    assert e._thesis_of_client_id("") == ""


# ------------------------------------------------ 幽灵：ARMED 但交易所没有单
def test_ghost_cancel_settles_thesis(tmp_path):
    """★★ 本任务的核心回归（就是 2026-12-10 那条）。

    初态必须是 ARMED 且**没有任何成交/平仓事实** —— 这样
    _block_state_rewind 里「已有成交」那些旧分支都挡不住，
    唯一能让它变绿的只有新写的这条路径。
    """
    e, st, ex, db = _eng(tmp_path, status="CANCELED")
    st.upsert_thesis(_row("t1", state=T.ARMED))
    cid = pending_client_id("t1")

    stats = run(e._reconcile_pending_ghosts(_remote()))   # 交易所一张单都没有

    assert stats["ghost"] == 1
    assert stats["settled"] == 1
    assert st.get("t1")["state"] == T.CANCELLED
    assert ex.queries == [cid], "必须真的去问交易所那张单的终态"
    assert any(k == "pending_ghost_settled" for k, _ in db.risks)


def test_ghost_expired_maps_to_expired(tmp_path):
    e, st, ex, db = _eng(tmp_path, status="EXPIRED")
    st.upsert_thesis(_row("t1", state=T.ARMED))
    run(e._reconcile_pending_ghosts(_remote()))
    assert st.get("t1")["state"] == T.EXPIRED


def test_ghost_rejected_maps_to_invalidated(tmp_path):
    e, st, ex, db = _eng(tmp_path, status="REJECTED")
    st.upsert_thesis(_row("t1", state=T.ARMED))
    run(e._reconcile_pending_ghosts(_remote()))
    assert st.get("t1")["state"] == T.INVALIDATED


def test_ghost_filled_left_to_fill_path(tmp_path):
    """★ 守卫：成交不走这里。成交与出场要落 filled_ts / 手数 / 出场计划，
    判定权在状态机；在这里抢着写一遍就是第二份几何推理。"""
    e, st, ex, db = _eng(tmp_path, status="FILLED")
    st.upsert_thesis(_row("t1", state=T.ARMED))
    stats = run(e._reconcile_pending_ghosts(_remote()))
    assert stats["filled"] == 1
    assert stats["settled"] == 0
    assert st.get("t1")["state"] == T.ARMED


def test_ghost_unknown_is_not_touched(tmp_path):
    """★ 守卫：查不清就不改。把不知道写成已撤销，会凭空吞掉一笔真实成交。"""
    e, st, ex, db = _eng(tmp_path, found=False)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    stats = run(e._reconcile_pending_ghosts(_remote()))
    assert stats["unknown"] == 1
    assert stats["settled"] == 0
    assert st.get("t1")["state"] == T.ARMED


def test_ghost_present_in_remote_is_left_alone(tmp_path):
    """正常情形：单还在交易所上，一个查询都不该发（否则每轮都在打接口）。"""
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    cid = pending_client_id("t1")
    stats = run(e._reconcile_pending_ghosts(_remote(cid)))
    assert stats["checked"] == 1
    assert stats["ghost"] == 0
    assert ex.queries == []
    assert st.get("t1")["state"] == T.ARMED


def test_ghost_only_checks_armed(tmp_path):
    """EXPECTED 本来就不该有单，不许被当成幽灵。"""
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.EXPECTED))
    stats = run(e._reconcile_pending_ghosts(_remote()))
    assert stats["checked"] == 0
    assert stats["ghost"] == 0
    assert ex.queries == []
    assert st.get("t1")["state"] == T.EXPECTED


# ------------------------------------------------ 账本核对 → 计划状态
def _diff(cid, st="CANCELED", otype="LIMIT", old="NEW"):
    return {"client_id": cid, "old_status": old, "new_status": st,
            "side": "BUY", "otype": otype, "qty": 0.02, "stop_price": 0.0}


def test_ledger_diff_cancel_settles_thesis(tmp_path):
    """★★ 同一个事实必须传导到计划状态（17:31:12 那一条）。"""
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    cid = pending_client_id("t1")

    e._on_ledger_diff(_diff(cid, st="CANCELED"))

    assert st.get("t1")["state"] == T.CANCELLED
    assert any(k == "pending_ghost_settled" for k, _ in db.risks)


def test_ledger_diff_expired_settles_expired(tmp_path):
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    e._on_ledger_diff(_diff(pending_client_id("t1"), st="EXPIRED"))
    assert st.get("t1")["state"] == T.EXPIRED


def test_ledger_diff_stop_order_does_not_touch_theses(tmp_path):
    """止损单（AI-SLP-）对不上任何计划：不许改计划，也不许抛。"""
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    e._on_ledger_diff(_diff("AI-SLP-1796876757438", st="CANCELED",
                            otype="STOP_MARKET"))
    assert st.get("t1")["state"] == T.ARMED


def test_ledger_diff_filled_does_not_terminate(tmp_path):
    """★ 守卫：账本说 FILLED 时不许判终态 —— 成交要走状态机落账。"""
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    e._on_ledger_diff(_diff(pending_client_id("t1"), st="FILLED"))
    assert st.get("t1")["state"] == T.ARMED
