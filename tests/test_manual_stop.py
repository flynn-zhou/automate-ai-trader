# -*- coding: utf-8 -*-
"""T218：人工终止入口。

用户的诉求原话是：「假如系统出了一个计划，但是我想单方面终止，有入口吗？
能不能在执行链路给我一个入口，单方面直接终止，并记录人工终止」。

当时的答案是**没有**：web 34 个路由里全是读接口，唯一的 cancel/close
只是把动作渲染成时间线，不是输入口。

这份测试钉死三件事：

  ① **意图必须粘住**。thesis_id 是确定性的（kind|dir|bar_ts|price），
     引擎每轮会重算并用 upsert_thesis 覆盖 state。如果「人工终止」只写成
     state=CANCELLED，而撤单还没成功、或者状态机把状态退回 EXPECTED，
     这条计划就**复活**了 —— 用户以为按过了，系统下一轮又把单挂出去。
     所以意图要与执行结果分开存，且优先级高于状态机。这是本任务的核心。

  ② **撤单必须是真的**。曾经的做法是 put_action(kind="cancel") 然后写
     「已撤 N 张」—— 但 pending_actions() 全仓没有生产调用点，那张单
     从来没被撤过。一条与事实相反的记录比没有记录更能把排查带偏。
     所以这里断言：撤单调用真的发生了、client_id 口径正确、
     撤失败**不许**写终态。

  ③ **已成交不平仓**（用户 2026-12-10 决定）。那是另一笔真金白银的动作，
     不该藏在「终止计划」按钮后面。
"""
import asyncio
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from ai_trader.config import AppCfg
from ai_trader.trading import pending_thesis_store as PTS
from ai_trader.trading import thesis as T
from ai_trader.trading.engine import DecisionEngine, pending_client_id


@pytest.fixture(autouse=True)
def _loop_guard():
    """整个用例期间都挂着一个事件循环。

    ★ 为什么不用 asyncio.run：Python 3.9 下 asyncio.run 结束时会把当前循环
      置空，而**引擎构造函数本身**就会碰 asyncio.get_event_loop()。于是
      第一个用例过后，后面每个用例在 _eng() 里就抛
      "There is no current event loop in thread MainThread"。
      这不是被测代码的缺陷，是 3.9 的用例环境问题。
    """
    lp = asyncio.new_event_loop()
    asyncio.set_event_loop(lp)
    try:
        yield lp
    finally:
        while _RUNNING_LOOPS:
            _lp, _th = _RUNNING_LOOPS.pop()
            try:
                _lp.call_soon_threadsafe(_lp.stop)
                _th.join(timeout=2)
                _lp.close()
            except Exception:                   # noqa: BLE001
                pass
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


class _Ex:
    """假交易所：记录撤单调用。`cancel_ok` 控制撤单成败。"""
    name = "paper"

    def __init__(self, cancel_ok=True):
        self.cancel_ok = cancel_ok
        self.cancels = []

    async def equity(self):
        return {"equity": 100.0}

    async def cancel_order(self, order_id="", client_id="", **kw):
        self.cancels.append({"order_id": order_id, "client_id": client_id})
        return self.cancel_ok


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


def _row(tid, state=T.ARMED, filled_ts=0, exit_ts=0, kind="15m反包K",
         bar_ts=1796876100000, order_price=48787.9, stop_price=49500.0):
    return {"thesis_id": tid, "kind": kind, "side": "down", "state": state,
            "bar_ts": bar_ts, "order_price": order_price,
            "stop_price": stop_price, "target_price": 46000.0,
            "filled_ts": filled_ts, "exit_ts": exit_ts,
            "next_index": 0, "next_bar_ts": 0}


def _eng(tmp_path, cancel_ok=True):
    cfg = AppCfg()
    cfg.trading.strategy = "pending"
    ex = _Ex(cancel_ok=cancel_ok)
    db = _DB()
    store = _store(tmp_path)
    e = DecisionEngine(cfg, _Feed(), ex, db, guard=None, pending_store=store)
    e.pending = store
    e.ex = ex
    return e, store, ex, db


# ---------------------------------------------------------------- 存储层
def test_set_manual_stop_writes_ts_and_note(tmp_path):
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1"))
    assert st.set_manual_stop("t1", 1796894400000, "人工终止：不要了") is True
    b = st.thesis_brief("t1")
    assert b["manual_stop_ts"] == 1796894400000
    assert "不要了" in b["manual_stop_note"]


def test_set_manual_stop_missing_row_returns_false(tmp_path):
    st = _store(tmp_path)
    assert st.set_manual_stop("nope", 1, "x") is False


def test_thesis_brief_missing_returns_none(tmp_path):
    st = _store(tmp_path)
    assert st.thesis_brief("nope") is None


# ------------------------------------------------- 核心：人工终止不许被复活
@pytest.mark.parametrize("want", [T.EXPECTED, T.ARMED])
def test_manual_stop_blocks_resurrect(tmp_path, want):
    """★★ 本任务的核心回归。

    场景必须还原成**真实**的那一个，否则测试是假的：

      计划在 ARMED（还活着）→ 用户按终止 → **撤单失败**（交易所拒/断线）
      → 状态只能留在 ARMED。此时引擎下一轮重算，拿同一个 thesis_id
      来 upsert（state=EXPECTED/ARMED），必须**不许**把"人工终止"这件事
      冲掉 —— 否则用户按过了、系统下一轮又把单挂出去。

    ★ 为什么初态不能用 CANCELLED（第一版就是这么写错的）：
      CANCELLED 是终态，守门里**原有**的分支「state 已是终态」就会拦住，
      于是这条测试在"删掉 manual_stop 分支"的变异下依然全绿 —— 它测的是
      旧分支，不是新分支。变异测试当场把这个漏洞抓出来了。
    """
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    # 先落意图（撤单失败的情形：状态还留着 ARMED）
    st.set_manual_stop("t1", 1796894400000, "人工终止：不做了")

    st.upsert_thesis(_row("t1", state=want))

    # 只有 manual_stop 分支挡得住：此时没有 filled_ts / exit_ts，
    # 旧 state=ARMED 也不是终态。
    assert st.get("t1")["state"] == T.ARMED


def test_guard_allows_normal_upsert_without_manual_stop(tmp_path):
    """控制组：没有人工终止时，正常推进必须照旧能写。

    这条防的是我"把闸焊死"—— 焊死会让状态机失去游标推进，
    制造新的冻结，比原缺陷更难查。
    """
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.EXPECTED))
    st.upsert_thesis(_row("t1", state=T.ARMED))
    assert st.get("t1")["state"] == T.ARMED


def test_guard_still_lets_manual_stop_row_go_terminal(tmp_path):
    """人工终止的行**可以**继续走向终态（撤单成功后落 CANCELLED）。

    守门只拦"写回活着的状态"，不拦"进终态" —— 否则撤单成功也落不了库。
    """
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    st.set_manual_stop("t1", 1796894400000, "人工终止")
    st.upsert_thesis(_row("t1", state=T.CANCELLED))
    assert st.get("t1")["state"] == T.CANCELLED


def test_migration_adds_columns_and_defaults_zero(tmp_path):
    """老库没有这两列：迁移要补上，且默认值必须是 0（= 没人终止过）。"""
    p = tmp_path / "old.db"
    c = sqlite3.connect(str(p))
    # 模拟一个"还没有 manual_stop 两列"的老库。除这两列外给足
    # thesis_brief / upsert 需要的列 —— 否则测的就不是迁移，
    # 而是"我这张表缺了多少列"。
    c.execute("CREATE TABLE pending_theses (thesis_id TEXT PRIMARY KEY,"
              " kind TEXT, state TEXT, bar_ts INTEGER,"
              " filled_ts INTEGER DEFAULT 0, exit_ts INTEGER DEFAULT 0,"
              " order_price REAL DEFAULT 0, stop_price REAL DEFAULT 0)")
    # 只写必须的几列，其余走建表默认值 —— 老库的真实形态就是这样。
    c.execute("INSERT INTO pending_theses (thesis_id, kind, state, bar_ts)"
              " VALUES (?,?,?,?)", ("old1", "15m反包K", "EXPECTED", 1))
    c.commit()
    c.close()

    st = PTS.PendingThesisStore(str(p))
    b = st.thesis_brief("old1")
    assert b["manual_stop_ts"] == 0
    assert b["manual_stop_note"] == ""
    # 幂等：再开一次不报错
    PTS.PendingThesisStore(str(p)).close()


# ---------------------------------------------------------------- 引擎层
def test_engine_refuses_when_filled(tmp_path):
    """已成交：只终止计划不平仓 —— 明确拒绝并指向平仓流程，且不撤单。"""
    e, st, ex, db = _eng(tmp_path)
    # ★ 成交事实必须走 set_fill，不能塞进 upsert 的行里：
    #   filled_ts 不在 upsert 的字段集里，正是为了不让"推进游标"顺手
    #   覆盖掉成交事实。测试也要走同一条正道，否则测的是我编的假状态。
    st.upsert_thesis(_row("t1", state=T.ARMED))
    assert st.set_fill("t1", 1796876200000, 48700.0) is True

    r = run(e.manual_stop("t1", "不想要了"))

    assert r["ok"] is False
    assert r.get("need_close") is True
    assert "不平仓" in r["detail"]
    assert ex.cancels == []                 # 不许动交易所
    assert st.thesis_brief("t1")["manual_stop_ts"] == 0   # 也没落意图


def test_engine_armed_cancel_ok_becomes_cancelled(tmp_path):
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))

    r = run(e.manual_stop("t1", "形态看错了"))

    assert r["ok"] is True
    assert r["state"] == T.CANCELLED
    assert r["cancelled_order"] is True
    assert st.get("t1")["state"] == T.CANCELLED
    # client_id 必须走统一口径，不许自己拼字符串
    assert [c["client_id"] for c in ex.cancels] == [pending_client_id("t1")]
    # 留痕
    assert any(k == "manual_stop" for k, _ in db.risks)
    assert "形态看错了" in st.get("t1")["note"]


def test_engine_cancel_fail_keeps_state_but_sticks_intent(tmp_path):
    """撤单失败：**不许**写终态（可能已成交），但意图必须已粘住。"""
    e, st, ex, db = _eng(tmp_path, cancel_ok=False)
    st.upsert_thesis(_row("t1", state=T.ARMED))

    r = run(e.manual_stop("t1", "先停一下"))

    assert r["ok"] is False
    assert r.get("cancel_failed") is True
    assert st.get("t1")["state"] == T.ARMED          # 状态没被谎报成终态
    assert st.thesis_brief("t1")["manual_stop_ts"] > 0   # 但意图在
    assert len(ex.cancels) == 1


def test_engine_cancel_fail_but_filled_means_need_close(tmp_path):
    """撤单返回 False 的真相：其实已经成交了。这时必须说"去平仓"。"""
    e, st, ex, db = _eng(tmp_path, cancel_ok=False)
    st.upsert_thesis(_row("t1", state=T.ARMED))

    orig = e.ex.cancel_order

    async def _cancel_then_fill(order_id="", client_id="", **kw):
        st.set_fill("t1", 1796876200000, 48700.0)
        return await orig(order_id=order_id, client_id=client_id, **kw)

    e.ex.cancel_order = _cancel_then_fill

    r = run(e.manual_stop("t1", "试试"))

    assert r["ok"] is False
    assert r.get("need_close") is True
    assert "已经成交" in r["detail"]


def test_engine_expected_no_order_cancels_without_exchange_call(tmp_path):
    """还没挂过单的计划：没有单可撤，直接终止，不必打扰交易所。"""
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.EXPECTED))

    r = run(e.manual_stop("t1", "还没挂，别挂了"))

    assert r["ok"] is True
    assert r["cancelled_order"] is False
    assert ex.cancels == []
    assert st.get("t1")["state"] == T.CANCELLED


def test_engine_terminal_row_records_intent_only(tmp_path):
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.EXPIRED))

    r = run(e.manual_stop("t1", "已经失效了也记一笔"))

    assert r["ok"] is True
    assert r.get("already_terminal") is True
    assert ex.cancels == []
    assert st.thesis_brief("t1")["manual_stop_ts"] > 0


def test_engine_second_call_is_idempotent(tmp_path):
    e, st, ex, db = _eng(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))

    r1 = run(e.manual_stop("t1", "第一次"))
    r2 = run(e.manual_stop("t1", "第二次"))

    assert r1["ok"] is True
    assert r2["ok"] is True and r2.get("already_terminal") is True
    assert len(ex.cancels) == 1          # 只撤一次


def test_engine_missing_thesis_is_a_clean_error(tmp_path):
    e, st, ex, db = _eng(tmp_path)
    r = run(e.manual_stop("nope", "x"))
    assert r["ok"] is False
    assert "没有这条计划" in r["detail"]


def test_engine_empty_thesis_id_rejected(tmp_path):
    e, st, ex, db = _eng(tmp_path)
    assert run(e.manual_stop("", "x"))["ok"] is False

# ---------------------------------------------------------------- web 接线
#: 用例期间启动的"真在跑"的事件循环（生产里 loop 跑在独立线程/进程上）
_RUNNING_LOOPS = []


def _running_loop():
    """起一个**真的在跑**的事件循环。

    ★ 为什么必须真的跑：端点用 asyncio.run_coroutine_threadsafe 投递，
      它要求目标循环正在另一个线程里 run_forever —— 传一个"建好但没跑"的
      循环进去，fut.result() 会一直等到超时，端点返回 502。
      第一版测试就是踩了这个：两个用例各卡 15 秒，还都怪在 502 上。
      ★ 也**不要**为了迁就测试在生产代码里加"loop 没跑就同步执行"的降级分支：
      那会让生产里真正的 loop 故障静默变成"串行执行"，比 502 更危险。
    """
    import threading
    lp = asyncio.new_event_loop()
    th = threading.Thread(target=lp.run_forever, daemon=True)
    th.start()
    _RUNNING_LOOPS.append((lp, th))
    return lp


def _client(tmp_path, cancel_ok=True):
    """造一个带引擎与事件循环的 Flask 客户端。

    ★ 这里被测的是**接线**：路由有没有挂上、参数校验、投递到引擎、
      HTTP 状态码对不对。撤单真伪由上面引擎层的用例负责 —— 两边分开测，
      混在一起时"接线对了但撤单是假的"这种错会被接线测试掩盖。
    """
    from ai_trader.web.app import create_app
    e, st, ex, db = _eng(tmp_path, cancel_ok=cancel_ok)
    lp = _running_loop()
    app = create_app(AppCfg(), _Feed(), engine=e, loop=lp)
    app.config["TESTING"] = True
    c = app.test_client()
    # 路由挂了 @_login_required：不登入会 302 到登录页（这本身就是正确行为），
    # 而这里要测的是端点本身，所以把登录态直接放进 session。
    with c.session_transaction() as s:
        s["logged_in"] = True
    return c, st, ex


def test_web_live_requires_engine(tmp_path):
    from ai_trader.web.app import create_app
    app = create_app(AppCfg(), _Feed())
    app.config["TESTING"] = True
    c = app.test_client()
    with c.session_transaction() as s:
        s["logged_in"] = True
    r = c.get("/api/pending/live")
    assert r.status_code == 503


def test_web_live_lists_stoppable_rows(tmp_path):
    c, st, ex = _client(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    st.upsert_thesis(_row("t2", state=T.ARMED))
    st.set_fill("t2", 1796876200000, 48700.0)
    j = c.get("/api/pending/live").get_json()
    assert j["ok"] is True
    by = {x["thesis_id"]: x for x in j["rows"]}
    assert by["t1"]["stoppable"] is True
    assert by["t2"]["stoppable"] is False      # 已成交不给终止
    assert by["t2"]["filled"] is True


def test_web_stop_requires_reason(tmp_path):
    c, st, ex = _client(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    r = c.post("/api/pending/thesis/stop", json={"thesis_id": "t1"})
    assert r.status_code == 400
    assert "原因必填" in r.get_json()["error"]
    assert ex.cancels == []


def test_web_stop_requires_thesis_id(tmp_path):
    c, st, ex = _client(tmp_path)
    r = c.post("/api/pending/thesis/stop", json={"reason": "x"})
    assert r.status_code == 400


def test_web_stop_end_to_end(tmp_path):
    c, st, ex = _client(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    r = c.post("/api/pending/thesis/stop",
               json={"thesis_id": "t1", "reason": "看错了形态"})
    assert r.status_code == 200
    j = r.get_json()
    assert j["ok"] is True and j["state"] == T.CANCELLED
    assert st.get("t1")["state"] == T.CANCELLED
    assert len(ex.cancels) == 1


def test_web_stop_on_filled_returns_409(tmp_path):
    c, st, ex = _client(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED))
    st.set_fill("t1", 1796876200000, 48700.0)
    r = c.post("/api/pending/thesis/stop",
               json={"thesis_id": "t1", "reason": "想停"})
    assert r.status_code == 409
    assert r.get_json()["need_close"] is True
    assert ex.cancels == []

