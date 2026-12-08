# -*- coding: utf-8 -*-
"""2026-12-08 -2022 根因修复的回归测试（修复 1/2/3/4 全覆盖）。

证据链（全部来自生产实录，不是推断）：

  17:40  本地手数 0.180000 > 交易所真实持仓 0.020000 -> 按真实挂 0.020000
  17:50  本地手数 0.260000 > 交易所真实持仓 0.020000 -> 按真实挂 0.020000
  35 分钟内止盈单被撤挂 122 次，撤单原因全是同一个：
    「止盈价/手数变化 46960.5000->46960.5000 / 0.020000->0.260000」
  价格一个 tick 都没动，只有手数在涨；而 trades 表里那一行始终是正确的
  0.02（fill_key 唯一索引挡住了重复 INSERT）—— 所以是「库对、内存错」。

根因链：
  _pending_book_fill 把 thesis_id 只写在 self.pos 内存里 ->
  pos 每 5 分钟被 _pos_from_row 从账里重建一次，不带 thesis_id ->
  守卫 _thesis_in_pos() 永远 False -> 同一笔成交被重新落账 ->
  _push_lot 每次追加一整腿 -> pos["qty"] 膨胀 ->
  钳位在「对齐比较」之后执行（存的是钳位值、比的是钳位前值）->
  每 3 秒判「手数变化」-> 撤旧挂新 -> 撞减仓额度 -> -2022 一天 532 次。

本文件钉住四件事：
  修复 1  thesis_id 必须落库、必须被 _pos_from_row 带出
  修复 2  落账记增量，重复调用不再追加
  修复 3  钳位在「对齐比较」之前（止盈单 + 地板单两条路径）
  修复 4  本地与真实持仓偏离超一个步长 -> CRITICAL + 风险事件
"""
import asyncio
import os
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ai_trader.trading import engine as E          # noqa: E402
import test_pending_chain as _tpc                  # noqa: E402


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


def _quiet_unlink(path):
    """Windows 上 sqlite 连接没关干净时 unlink 会 WinError 32。

    临时文件清不掉不该让测试变红 —— 断言的是库结构，不是文件系统。
    """
    try:
        os.unlink(path)
    except OSError:
        pass

def _mkdb():
    from ai_trader import trade_db as TD
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    # 只构造：与其它测试一致，迁移在 __init__ 里完成。
    # 不要去调 init()/migrate() —— 那条路径在连接未打开时会 c=None 崩。
    db = TD.TradeDB(path)
    db.start()          # 建表 + _migrate 都在这里
    return db, path


# ---------------------------------------------------------- 修复 1：库层

def test_trades表必须有thesis_id列():
    """修复 1 的地基：列不存在，_pos_from_row 就读不到，守卫继续失效。"""
    db, path = _mkdb()
    try:
        c = sqlite3.connect(path)
        cols = [r[1] for r in c.execute("PRAGMA table_info(trades)")]
        c.close()
        assert "thesis_id" in cols, "trades 缺 thesis_id 列：%r" % (cols,)
    finally:
        try:
            db.close()
        except Exception:
            pass
        _quiet_unlink(path)


def test_老库迁移会补上thesis_id列():
    """老库的 trades 表早就存在，CREATE TABLE IF NOT EXISTS 不加列。

    不测这条，线上那个库迁移后依然没有这一列，而本地新建的库是好的 ——
    测试全绿、生产继续坏。
    """
    from ai_trader import trade_db as TD
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " symbol TEXT NOT NULL, side TEXT NOT NULL, qty REAL NOT NULL,"
                  " entry_ts INTEGER NOT NULL, entry_price REAL NOT NULL)")
        c.commit()
        c.close()
        db = TD.TradeDB(path)
        db.start()      # 老表在这里被 ALTER 补列
        c = sqlite3.connect(path)
        cols = [r[1] for r in c.execute("PRAGMA table_info(trades)")]
        c.close()
        assert "thesis_id" in cols, "迁移没补 thesis_id：%r" % (cols,)
        try:
            db.close()
        except Exception:
            pass
    finally:
        _quiet_unlink(path)


# ------------------------------------------------------ 修复 2：增量落账

def _pos(qty, tid="", tq=None):
    p = {"side": "long", "qty": qty, "entry": 61689.8, "stop": 60735.71,
         "target": 65682.79, "entry_ts": 1795140000000,
         "open_reason": "挂单成交", "paper": 0,
         "lots": [{"qty": qty, "entry": 61689.8, "ts": 1795140000000,
                   "fee": 0.0}]}
    if tid:
        p["thesis_id"] = tid
    if tq is not None:
        p["thesis_qty"] = tq
    return p


def test_同一笔成交重复落账不会让仓位膨胀():
    """这就是 0.02 -> 0.18 -> 0.26 的那个膨胀。

    模拟生产：守卫因为 thesis_id 丢失而失效，落账被重复调用。
    book_qty 是累计成交量，不是「这次新成交」。重复落账必须一个都不加。
    """
    st = _tpc._engine_stub(pos=_pos(0.005, tid="selfcheck-1",
                                   tq={"selfcheck-1": 0.005}))
    before = float(st.pos["qty"])
    _run(E.DecisionEngine._pending_book_fill(st, _tpc._thesis()))
    after = float(st.pos["qty"])
    assert after == pytest.approx(before), \
        "重复落账让仓位从 %.6f 涨到 %.6f" % (before, after)


def test_落账两次后仓位只等于累计成交量():
    """从空仓开始落账两次：最终 qty 必须等于累计成交量，不是两倍。"""
    st = _tpc._engine_stub(pos={})
    th = _tpc._thesis()
    _run(E.DecisionEngine._pending_book_fill(st, th))
    first = float(st.pos["qty"])
    _run(E.DecisionEngine._pending_book_fill(st, th))
    assert float(st.pos["qty"]) == pytest.approx(first), \
        "第二次落账又加了一整腿：%.6f -> %.6f" % (first, float(st.pos["qty"]))


def test_真加仓仍然要累加():
    """反向锚点：增量口径不能把真的加仓也吃掉。

    已有一条 thesis 的仓 0.005，来一条新的 thesis 也成交 0.005 ——
    这是用户明确要的「系统单加仓行为」，必须累加。
    """
    st = _tpc._engine_stub(pos=_pos(0.005, tid="old-thesis",
                                   tq={"old-thesis": 0.005}))
    _run(E.DecisionEngine._pending_book_fill(st, _tpc._thesis()))
    assert float(st.pos["qty"]) == pytest.approx(0.010), \
        "真加仓被增量口径吃掉了，仓位还是 %.6f" % float(st.pos["qty"])


def test_落账必须把thesis_id写进trade行():
    """修复 1 的写入端：不写进账里，重建时就拿不回来。"""
    st = _tpc._engine_stub(pos={})
    _run(E.DecisionEngine._pending_book_fill(st, _tpc._thesis()))
    assert st.db.trades, "没落账"
    assert st.db.trades[0].get("thesis_id") == "selfcheck-1", \
        "trade 行没带 thesis_id：%r" % (st.db.trades[0],)


# -------------------------------------------- 修复 1b：重建时必须带出来

_ROW = {"id": 1, "side": "long", "qty": 0.02, "entry_price": 60000.0,
        "entry_ts": 1795140000000, "stop_price": 59000.0,
        "target_price": 62000.0, "fee": 0.0, "open_reason": "挂单成交",
        "thesis_id": "selfcheck-1", "max_hold_bars": 600}


def test_pos_from_row会带出thesis_id():
    """整条因果链的断点就在这里。

    落账时明明写了 thesis_id，但 pos 每 5 分钟被这里重建，重建不带 ->
    _thesis_in_pos() 判「没记过」-> 重复落账。
    """
    st = _tpc._engine_stub(pos={})
    st._warn_if_stop_unreachable = lambda *a, **kw: None
    pos = E.DecisionEngine._pos_from_row(st, dict(_ROW))
    assert pos.get("thesis_id") == "selfcheck-1", \
        "重建出来的 pos 没有 thesis_id：%r" % (pos.get("thesis_id"),)


def test_重建后的pos能让守卫认出自己():
    """端到端：重建 -> _thesis_in_pos 必须为 True，守卫才挡得住重复落账。"""
    st = _tpc._engine_stub(pos={})
    st._warn_if_stop_unreachable = lambda *a, **kw: None
    st._thesis_in_pos = lambda tid: (str(st.pos.get("thesis_id") or "") == tid)
    st.pos = E.DecisionEngine._pos_from_row(st, dict(_ROW))
    assert st._thesis_in_pos("selfcheck-1") is True


# --------------------------------------------------------- 修复 4：不变量

class _PosEx(object):
    def __init__(self, qty):
        self._qty = qty

    async def position(self):
        return {"qty": -self._qty}


def test_本地手数远超真实持仓要记风险事件():
    """0.26 vs 0.02 是 13 倍，任何取整都解释不了 -> 必须升级到 CRITICAL。

    以前它和「取整差一点」共用一条 WARNING，一天几千行，把真异常淹没了。
    """
    risks = []
    got = _run(E._clamp_qty_to_real_pos(
        _PosEx(0.02), lambda k, d="": risks.append((k, d)), 0.26,
        "止盈单", 0.001))
    assert got == pytest.approx(0.02), "仍要按真实持仓钳位"
    kinds = [k for k, _ in risks]
    assert "pos_qty_diverged" in kinds, \
        "超一个步长的偏离没记风险事件，只有：%r" % (kinds,)
    assert risks[-1][1].find("0.26") >= 0 and risks[-1][1].find("0.02") >= 0


def test_取整级别的偏差不算不变量被打破():
    """反向锚点：差在步长内是正常取整，不该升级成事故。"""
    risks = []
    got = _run(E._clamp_qty_to_real_pos(
        _PosEx(0.02), lambda k, d="": risks.append((k, d)), 0.0200000001,
        "止盈单", 0.001))
    assert got == pytest.approx(0.02)
    assert "pos_qty_diverged" not in [k for k, _ in risks]


# ------------------------------------------ 修复 3：钳位在对齐比较之前

class _AlignEx(object):
    """只提供对齐判定需要的那些东西。"""

    name = "live"

    def __init__(self, real):
        self.real = real
        self.placed = []
        self.cancelled = []

    async def position(self):
        return {"qty": -self.real}

    async def round_price(self, p):
        return round(float(p), 1)

    async def place_order(self, *a, **kw):
        self.placed.append(kw)
        return SimpleNamespace(order_id="oid-new",
                               client_id=kw.get("client_id")), None

    async def open_orders(self):
        return []


async def _live_order(px, qty):
    return SimpleNamespace(
        status="NEW", order_id="oid-old", client_id="AI-TPT-1",
        price=float(px), qty=float(qty), executed_qty=0.0)


async def _ro_ok(oid, *a, **kw):
    return True


async def _no_order(*a, **kw):
    return None


def _target_stub(real, local_qty, state):
    st = SimpleNamespace()
    ex = _AlignEx(real)
    st.ex = ex
    st.db = _tpc.FakeDB()
    st.tcfg = SimpleNamespace(strategy="pending", symbol="BTCUSDT")
    st.pos = {"side": "long", "qty": local_qty, "entry": 47000.0,
              "stop": 48444.2, "target": 46960.5,
              "entry_ts": 1796721859189, "thesis_id": "t1"}
    st._system_target = dict(state)
    st._is_pending = lambda: True
    st._qty_step = lambda: 0.001
    st._norm_side = lambda s: ("long" if str(s).lower() in ("long", "buy")
                               else "short")
    st._stop_fail_once = lambda *a, **kw: None
    st._book_system_target_fill = lambda *a, **kw: None
    # 必须返回「这张单还活在交易所上」：产品在步骤①先去问交易所，
    #   查不到就会清空状态（那是正确的容错），于是走不到撤单分支。
    st._query_system_target_order = lambda *a, **kw: _live_order(46960.5, 0.02)
    st._find_system_target_on_exchange = _no_order
    st._verify_reduce_only = _ro_ok
    st._system_target_state = lambda: getattr(st, "_system_target", {})
    st._cancel_system_target_order = _mk_cancel(ex)
    return st, ex


def _mk_cancel(ex):
    async def _c(why=""):
        ex.cancelled.append(why)
        st_target = None
    return _c


def test_本地手数膨胀时对齐判据仍然成立_不该撤挂():
    """修复 3 的行为断言（止盈单）。

    本地 qty 0.26（膨胀值），交易所真实 0.02，
    状态里记的是已经挂出去那张：价 46960.5 / 量 0.02。
    正确行为：钳位 0.26 -> 0.02，与状态里的 0.02 相等 -> 判已对齐返回。
    改之前：拿钳位前的 0.26 比 0.02 -> 永不相等 -> 每 3 秒撤旧挂新。
    """
    st, ex = _target_stub(real=0.02, local_qty=0.26,
                          state={"oid": "oid-old", "cid": "AI-TPT-1",
                                 "px": 46960.5, "qty": 0.02})
    _run(E.DecisionEngine._maintain_system_target(st, 46500.0))
    assert ex.placed == [], "本地手数膨胀导致重挂：%r" % (ex.placed,)
    assert ex.cancelled == [], "本地手数膨胀导致撤单：%r" % (ex.cancelled,)


def test_手数真的变了要撤旧挂新():
    """反向锚点：状态里的量和真实持仓对不上时，仍然必须重挂。"""
    st, ex = _target_stub(real=0.05, local_qty=0.05,
                          state={"oid": "oid-old", "cid": "AI-TPT-1",
                                 "px": 46960.5, "qty": 0.02})
    _run(E.DecisionEngine._maintain_system_target(st, 46500.0))
    assert ex.cancelled, "手数从 0.02 变成 0.05，却没撤旧单"
    assert ex.placed, "手数变了，却没挂新单"


def test_pos_from_row会播种账本():
    """闭环：账本必须跟着重建一起生成。

    不播种的话，重建后 _prev = 0 → _add = 全量 → 又追加一整腿，
    修复 2 的第二道保险形同虚设。
    """
    st = _tpc._engine_stub(pos={})
    st._warn_if_stop_unreachable = lambda *a, **kw: None
    pos = E.DecisionEngine._pos_from_row(st, dict(_ROW))
    led = pos.get("thesis_qty")
    assert isinstance(led, dict), "重建没播种账本：%r" % (led,)
    assert led.get("selfcheck-1") == pytest.approx(0.02), (
        "账本初值必须是这一行自己的量，实际 %r" % (led,))


def test_重建之后再落账不会重复追加():
    """★ 端到端闭环：重建 pos → 再落一次同一笔成交 → 仓位不许变大。

    这一条同时覆盖修复 1b（带出 thesis_id）与账本播种 —— 缺任何一环，
    仓位就会在 0.02 的基础上再加 0.02（生产就是这么涨到 0.26 的）。
    """
    st = _tpc._engine_stub(pos={})
    st._warn_if_stop_unreachable = lambda *a, **kw: None
    st.pos = E.DecisionEngine._pos_from_row(st, dict(_ROW))
    before = float(st.pos["qty"])
    _run(E.DecisionEngine._pending_book_fill(st, _tpc._thesis()))
    assert float(st.pos["qty"]) == pytest.approx(before), (
        "重建后重复落账让仓位从 %.6f 涨到 %.6f"
        % (before, float(st.pos["qty"])))
