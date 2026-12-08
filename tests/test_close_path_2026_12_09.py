# -*- coding: utf-8 -*-
"""平仓链路的三个缺陷（2026-12-09，trades#129 事故）。

## 交易所 userTrades 事实（不要再重新推翻）

  trades#129 = 15m反包K 做空 0.022
    入场  01:00:11  SELL 0.022 @46291.50（两腿 0.002+0.020，费 0.0463+0.4629）
    平仓  01:24:14  BUY  0.022 @46567.70，realizedPnl -6.0764，费 0.5122
    真实净亏 -7.0979

  而账本当时记的是：exit_price=46287.79（= 入场价占位）、pnl_net=-0.5092
  （只扣了手续费）、close_reason「价未知，按入场价占位」。

## 这个文件钉住的三件事

  1. **未知出场价不许占位成入场价**（也不许留一个"看起来可信"的盈亏数字）。
     文件：ai_trader/trading/engine.py  _settle_close / _book_thesis_exit
           ai_trader/trade_db.py      close_trade 的写入收口
  2. **ALREADY_GONE 要回读持仓定论**，拿到交易所定论前不许把本地账本
     推进成终态。文件：account/consistency.py、account/gateway.py、
     trading/engine.py（_pending_cancel）
  3. **状态机不许回到 ARMED**：已有 filled_ts / exit_ts 的行不许重新武装。
     文件：trading/pending_thesis_store.py、trading/engine.py

## 为什么每条都要能"真失败"

这个仓库历史上出现过「测试假通过」（断言了实现细节、没断言行为）。
所以这里的断言一律落在**落库的数据**与**函数返回值**上，
并在本文件交付时做过变异测试（把实现改坏 → 这些测试必须变红）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.account import consistency as CN            # noqa: E402
from ai_trader.account.gateway import OrderGateway        # noqa: E402
from ai_trader.account.store import AccountStore          # noqa: E402
from ai_trader.trade_db import TradeDB                    # noqa: E402
from ai_trader.trading import engine as E                 # noqa: E402
from ai_trader.trading import pending_thesis_store as PTS  # noqa: E402


# ======================================================================
# 1. 未知出场价：不许占位成入场价、不许留可信的盈亏数字
# ======================================================================

class _DB_Stub(object):
    def __init__(self):
        self.closes = []
        self.trades = []

    def close_trade(self, t):
        self.closes.append(t)

    def log_trade(self, t):
        self.trades.append(t)

    def log_risk(self, *a, **k):
        pass


class _SettleStub(object):
    """只够跑 _settle_close 的桩，用的是**产品真实现**。"""

    def __init__(self):
        self.db = _DB_Stub()
        self.tcfg = types.SimpleNamespace(symbol="BTCUSDT", strategy="pending")
        self.pending = types.SimpleNamespace()

    _lots_of = staticmethod(E.DecisionEngine._lots_of)
    _push_lot = staticmethod(E.DecisionEngine._push_lot)
    _settle_close = E.DecisionEngine._settle_close


def _pos_long(fee=0.0):
    return {"side": "long", "qty": 0.02, "entry": 46291.50,
            "entry_ts": 1796710800000, "fee": fee, "stop": 46567.70,
            "target": 45200.0, "paper": 0,
            "lots": [{"qty": 0.02, "entry": 46291.50,
                      "ts": 1796710800000, "fee": fee}]}


def test_价未知时exit_price写0而不是入场价():
    """★★ 事故回归：exit_price 抄一遍入场价，等于在库里造了一个假平仓价。

    这两个东西必须能被区分开：
        真平在入场价（价格回到原点）        → exit_price = 入场价, known=1
        根本不知道平在哪（价未知）          → exit_price = 0,     known=0
    合并成同一个数之后，任何拿 exit_price 复盘的人都读到一条假的价格。
    """
    st = _SettleStub()
    pos = _pos_long()
    entry = float(pos["entry"])
    st._settle_close(pos, 0.02, 0.0, 0.0, "实盘对账：交易所已无此仓",
                     exit_ts=1796711654000)
    rows = st.db.closes
    assert rows, "平仓必须落库（否则这一行永远开着，重启后变成幽灵仓）"
    for r in rows:
        assert float(r["exit_price"]) == 0.0, (
            "价未知时 exit_price 被写成了 %.2f（= 入场价 %.2f）——"
            "库里多了一条看起来像真平仓价的假价格" % (float(r["exit_price"]), entry))
        assert int(r["exit_price_known"]) == 0, "价未知却标成可信"


def test_价未知时盈亏列是None而不是一个可信的数字():
    """★★ 事故回归：真亏 -7.10U，账本记成 -0.5092（只有手续费）。

    「只扣手续费」这个数字最坏的地方不是算错，而是它**看起来像真的**
    —— 任何人看报表都会认为这笔只亏了 5 毛。0 也一样（会被读成打平）。
    所以价未知时盈亏列必须是 NULL：SQL 的 SUM/AVG 会跳过它，语义就是
    「没有结论」，而不是「结论是打平」。
    """
    st = _SettleStub()
    st._settle_close(_pos_long(fee=0.5092), 0.02, 0.0, 0.0,
                     "实盘对账：交易所已无此仓", exit_ts=1796711654000)
    for r in st.db.closes:
        assert r.get("pnl_gross") is None, (
            "价未知却写了一个毛盈亏 %r —— 它会冒充真实结果" % (r.get("pnl_gross"),))
        assert r.get("pnl_net") is None, (
            "价未知却写了一个净盈亏 %r（-fee 会让真亏 -7.10 变成 -0.51）"
            % (r.get("pnl_net"),))
        # 手续费是**真的花了**，照记 —— 别因为价未知就把成本也丢掉
        assert float(r["fee"]) > 0, "手续费必须照记（真金白银已经付了）"


def test_价未知时close_reason有前置标记():
    """标记必须在**最前面**：这一列会被 [:200] 截断，写尾巴上会被理由挤掉。"""
    st = _SettleStub()
    st._settle_close(_pos_long(), 0.02, 0.0, 0.0,
                     "实盘对账：交易所已无此仓", exit_ts=1796711654000)
    cr = str(st.db.closes[0]["close_reason"])
    assert cr.startswith("【出场价未知"), (
        "价未知的平仓行没有前置标记，事后无法一眼看出这笔没结算：%r" % cr)
    assert "按入场价占位" not in cr, (
        "close_reason 还写着「按入场价占位」—— 但现在已经不占位了，"
        "文案与行为必须一致：%r" % cr)


def test_真实成交价照常按价差记盈亏():
    """对照组：有真价时行为一个字都不许变（否则等于用修复制造新缺陷）。"""
    st = _SettleStub()
    st._settle_close(_pos_long(fee=0.0463), 0.02, 46567.70, 0.5122,
                     "止损出局", exit_ts=1796712254000)
    r = st.db.closes[0]
    assert float(r["exit_price"]) == pytest.approx(46567.70)
    assert int(r["exit_price_known"]) == 1
    assert float(r["pnl_gross"]) == pytest.approx(
        (46567.70 - 46291.50) * 0.02, abs=1e-6)
    assert float(r["pnl_net"]) == pytest.approx(
        (46567.70 - 46291.50) * 0.02 - 0.0463 - 0.5122, abs=1e-6)
    assert not str(r["close_reason"]).startswith("【出场价未知"), (
        "有真价的平仓行被误标成未定价")


# ---------------------------------------------------------------- 落库收口

def _db(tmp_path):
    p = str(tmp_path / "trades.db")
    d = TradeDB(p)
    d.start()
    return d, p


def _flush():
    time.sleep(1.2)


def _open(db, ts=1000):
    db.log_trade({"symbol": "BTCUSDT", "side": "short", "qty": 0.022,
                  "entry_ts": ts, "entry_price": 46291.50, "paper": 0,
                  "origin": "system", "fill_key": "P|K1"})


def test_交易库拒绝给价未知的行写可信盈亏(tmp_path):
    """★ 写入侧收口：将来任何调用点（脚本/补账工具）都造不出这种行。

    这一条测的是**库**，不是引擎 —— 引擎已经不再传了，
    但"同一件事只有一处判据"才对得起这个仓库的血泪史。
    """
    db, p = _db(tmp_path)
    try:
        _open(db)
        db.close_trade({"symbol": "BTCUSDT", "side": "short", "qty": 0.022,
                        "entry_ts": 1000, "entry_price": 46291.50,
                        "exit_ts": 2000, "exit_price": 0.0,
                        "pnl_gross": 0.0, "pnl_net": -0.5092, "fee": 0.5092,
                        "paper": 0, "exit_price_known": 0,
                        "close_reason": "价未知"})
        _flush()
        c = sqlite3.connect(p)
        try:
            row = c.execute("SELECT exit_price, pnl_gross, pnl_net, fee,"
                            " exit_price_known FROM trades WHERE id=1").fetchone()
        finally:
            c.close()
        assert row is not None and row[4] == 0, "这条平仓根本没落库/标记错"
        assert row[1] is None and row[2] is None, (
            "价未知的行仍然带着盈亏数字（毛 %r / 净 %r）—— 它会冒充真实结果"
            % (row[1], row[2]))
        assert float(row[3]) == pytest.approx(0.5092), "手续费不该被清掉"
    finally:
        db.stop()


def test_交易库由exit_price推导时也清空盈亏(tmp_path):
    """调用方没传 exit_price_known 时，判据是 exit_price 本身（单一来源）。"""
    db, p = _db(tmp_path)
    try:
        _open(db)
        db.close_trade({"symbol": "BTCUSDT", "side": "short", "qty": 0.022,
                        "entry_ts": 1000, "entry_price": 46291.50,
                        "exit_ts": 2000, "exit_price": 0.0,
                        "pnl_gross": 0.0, "pnl_net": -0.5092, "fee": 0.5092,
                        "paper": 0, "close_reason": "价未知"})
        _flush()
        c = sqlite3.connect(p)
        try:
            known, net = c.execute(
                "SELECT exit_price_known, pnl_net FROM trades WHERE id=1"
            ).fetchone()
        finally:
            c.close()
        assert known == 0 and net is None, (
            "没传标记时没有由 exit_price=0 推出「不可信」并清空盈亏：%r/%r"
            % (known, net))
    finally:
        db.stop()


def test_交易库对真价行一个字都不改(tmp_path):
    """对照组：有真价的行照旧记盈亏（别把修复做成"所有行都变 NULL"）。"""
    db, p = _db(tmp_path)
    try:
        _open(db)
        db.close_trade({"symbol": "BTCUSDT", "side": "short", "qty": 0.022,
                        "entry_ts": 1000, "entry_price": 46291.50,
                        "exit_ts": 2000, "exit_price": 46567.70,
                        "pnl_gross": -6.0764, "pnl_net": -7.0979,
                        "fee": 1.0214, "paper": 0,
                        "close_reason": "止损"})
        _flush()
        c = sqlite3.connect(p)
        try:
            known, gross, net = c.execute(
                "SELECT exit_price_known, pnl_gross, pnl_net FROM trades"
                " WHERE id=1").fetchone()
        finally:
            c.close()
        assert known == 1
        assert gross == pytest.approx(-6.0764)
        assert net == pytest.approx(-7.0979)
    finally:
        db.stop()


# ======================================================================
# 2. ALREADY_GONE：回读持仓定论，定论前不许推进账本终态
# ======================================================================

# ---------------------------------------------------------------- 事实接线

class _MirrorStub:
    def __init__(self, snap):
        self._snap = snap

    def snapshot(self):
        return self._snap


class _StoreStub:
    def ledger_view(self):
        return {}


def _svc(snap):
    from ai_trader.account import service as SVC
    svc = object.__new__(SVC.AccountService)
    svc.mirror = _MirrorStub(snap)
    svc.store = _StoreStub()
    return svc


def test_账户事实必须区分没取到持仓与真的空仓():
    """★★ 判据的燃料一旦接错，前面三条修法全部退化成猜。

    snap 里没有 positions 键 = 镜像没给这份事实 → positions_known=False
    → 一律不准下"已成交/已撤"的结论。
    有 positions 键（哪怕是空列表）= 我确实知道现在是空仓 → 才允许下结论。
    """
    assert _svc({"orders": []}).facts().positions_known is False, (
        "没取到持仓却被当成\"已知空仓\" —— 一次镜像抖动就会伪造一笔成交")
    flat = _svc({"orders": [], "positions": []}).facts()
    assert flat.positions_known is True, (
        "镜像明确给了空持仓列表，却没被当成已知事实 —— 判据永远推不出结论")
    assert flat.positions == []
    assert flat.net_position() == ""


_CID = "AI-pend-6c5d9a5f6f5aaf1c"


def _facts(**kw):
    row = {"status": "NEW", "thesis_id": "T1", "side": "SELL",
           "reduce_only": True, "origin": "SYSTEM"}
    row.update(kw.pop("row", {}) or {})
    base = dict(ledger={_CID: row}, exchange_alive=set(),
                stale=False, open_orders=0)
    base.update(kw)
    return CN.Facts(**base)


def _judge(facts):
    return CN.judge_cancel({"client_id": _CID, "reason": "state",
                            "is_ours": None, "warrant": None,
                            "reduce_only": False}, facts)


def test_挂单不在簿且持仓已不在_判为已成交():
    """★★ 事故判据：出场单不在簿 **且** 它守护的仓位没了 → 它是成交了。

    旧实现只凭挂单簿说「多为已成交/已撤」，调用方按"目的达成"把账本补成
    CANCELED —— 真实成交被本地记成"撤销"，从此消失。
    """
    v = _judge(_facts(positions=[], positions_known=True))
    assert v.code == CN.GONE_FILLED, (
        "持仓都没了还说「多为已成交/已撤」—— 这次有证据，必须下结论：%r"
        % (v.code,))
    assert v.ledger_status == "FILLED", (
        "账本要写 FILLED（已成交）；写 CANCELED 等于抹掉这笔真实成交")


def test_挂单不在簿但持仓仍在_判为已撤而非成交():
    """对照组：仓位还在 → 那张单确实是撤了/过期了，不是成交。"""
    v = _judge(_facts(positions=[{"side": "short", "qty": 0.022}],
                      positions_known=True))
    assert v.code == CN.ALREADY_GONE
    assert v.ledger_status == "CANCELED", "仓位还在却被判成成交（会伪造平仓）"


def test_没取到持仓时不下结论():
    """★★ positions=[] 有两种含义：真空仓 / 根本没取到。

    拿"没取到"去推"已成交"，等于网络一抖就伪造一笔成交；
    拿它去推"已撤"，等于把真实成交抹掉。所以两条都不许推。
    """
    v = _judge(_facts(positions=[], positions_known=False))
    assert v.code == CN.ALREADY_GONE, (
        "没有持仓事实却把结论升级成 GONE_FILLED —— 那是猜的成交")
    assert v.ledger_status == "", (
        "证据不足时账本必须保持原状（不许推进成终态）：%r" % (v.ledger_status,))


def test_开仓单不许凭账户净持仓推断成交():
    """开仓单恒有歧义：账户里有仓分不清是本单成交还是别人的手工仓
    （2026-11-24 事故：用户手单被"洗"成策略仓）。"""
    v = _judge(_facts(positions=[{"side": "short", "qty": 0.028}],
                      positions_known=True,
                      row={"reduce_only": False, "side": "SELL"}))
    assert v.ledger_status == "", (
        "开仓单凭「账户里有仓」就判成交 —— 这正是把用户手单记成自己的老路")
    assert v.code == CN.ALREADY_GONE


# ---------------------------------------------------------------- 网关落账

class _Live:
    """最小执行器替身（网关只用到 cfg / 写方法）。"""

    def __init__(self, cancel_ok=True):
        self.cfg = types.SimpleNamespace(
            trading=types.SimpleNamespace(symbol="BTCUSDT"))
        self._cancel_ok = cancel_ok
        self.cancelled = []

    async def cancel_order(self, order_id="", client_id="", symbol=None):
        self.cancelled.append(client_id)
        return self._cancel_ok


def _gw(tmp_path, facts, cancel_ok=True):
    store = AccountStore(str(tmp_path / "account.db"))
    store.ledger_upsert(_CID, origin="SYSTEM", purpose="entry",
                        thesis_id="T1", symbol="BTCUSDT", side="SELL",
                        otype="STOP_MARKET", qty=0.022, price=0.0,
                        stop_price=46290.0, reduce_only=True,
                        status="NEW")
    gw = OrderGateway(_Live(cancel_ok), store, on_event=lambda e: None,
                      facts_provider=lambda: facts)
    return gw, store


@pytest.mark.asyncio
async def test_网关把已成交的撤单记成FILLED(tmp_path):
    """★★ 事故回归：账本被补成 CANCELED = "我们撤掉了"，实际是成交。"""
    facts = _facts(positions=[], positions_known=True)
    gw, store = _gw(tmp_path, facts)
    try:
        ok = await gw.cancel_order(client_id=_CID, reason="state")
        assert ok is True
        st = store.ledger_view()[_CID]["status"]
        assert st == "FILLED", (
            "挂单不在簿 + 持仓已不在，账本却被记成 %r —— 真实成交被本地抹掉" % st)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_网关在证据不足时不动账本(tmp_path):
    """★★ 定论前不许推进终态：账本必须还是 NEW（留给人/下一轮）。"""
    facts = _facts(positions=[], positions_known=False)
    gw, store = _gw(tmp_path, facts)
    try:
        await gw.cancel_order(client_id=_CID, reason="state")
        st = store.ledger_view()[_CID]["status"]
        assert st == "NEW", (
            "证据不足却把账本推进成终态 %r —— 一次网络抖动就把状态焊死了" % st)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_网关对确实是撤掉的单照旧记CANCELED(tmp_path):
    """对照组：仓位仍在 = 那张单确实撤了/过期了，账本照旧记 CANCELED。"""
    facts = _facts(positions=[{"side": "short", "qty": 0.022}],
                   positions_known=True)
    gw, store = _gw(tmp_path, facts)
    try:
        await gw.cancel_order(client_id=_CID, reason="state")
        assert store.ledger_view()[_CID]["status"] == "CANCELED"
    finally:
        store.close()


# ---------------------------------------------------------------- 引擎撤单

class _Order:
    def __init__(self, status="FILLED", executed_qty=0.022):
        self.status = status
        self.executed_qty = executed_qty
        self.client_id = ""
        self.order_id = "1"
        self.qty = executed_qty
        self.price = 46291.50
        self.stop_price = 0.0
        self.reduce_only = True


class _Ex:
    def __init__(self, cancel_ok=False, order=None):
        self._cancel_ok = cancel_ok
        self._order = order
        self.cancelled = []

    async def cancel_order(self, order_id="", client_id="", symbol=None,
                           reason=None, warrant=None):
        self.cancelled.append(client_id)
        return self._cancel_ok

    async def query_order(self, order_id="", client_id="", symbol=None):
        return self._order


class _Db:
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def kinds(self):
        return [k for k, _ in self.risks]


def _eng(ex):
    st = types.SimpleNamespace(ex=ex, db=_Db(),
                               tcfg=types.SimpleNamespace(symbol="BTCUSDT"))
    st._pending_cancel = types.MethodType(E.DecisionEngine._pending_cancel, st)
    st._cancel_says_filled = types.MethodType(
        E.DecisionEngine._cancel_says_filled, st)
    return st


def _act(reason="幽灵成交", state_after=""):
    return types.SimpleNamespace(kind="cancel", thesis_id="T1",
                                 reason=reason, state_after=state_after,
                                 price=0.0)


@pytest.mark.asyncio
async def test_撤单被拒但交易所说已成交时不算撤单失败():
    """★★ 事故回归：挂单已不在簿 → 单其实成交了 → 不许当成"撤单失败"重试。

    旧实现只看 cancel_order 的 bool：False → 记 pending_cancel_failed →
    上层不 mark_applied → 下一轮同一个动作再来一遍（界面「尝试 1/12」）。
    """
    st = _eng(_Ex(cancel_ok=False, order=_Order("FILLED", 0.022)))
    got = await st._pending_cancel(_act())
    assert got is True, (
        "交易所明确这张单已成交，却仍返回 False → 平仓/撤单会无限重试")
    assert "pending_cancel_target_already_filled" in st.db.kinds(), (
        "必须留一条风险事件（成交与撤单被混淆过，事后要能查）")


@pytest.mark.asyncio
async def test_撤单被拒且查不到成交时仍然是失败():
    """对照组：查不到成交 = 不知道 ≠ 成交。照样返回 False 重试。"""
    st = _eng(_Ex(cancel_ok=False, order=None))
    got = await st._pending_cancel(_act())
    assert got is False, (
        "查不到成交却当成撤单成功 —— 那张单可能还挂在交易所上（孤儿单）")


@pytest.mark.asyncio
async def test_抬价撤旧时发现已成交不许挂新单():
    """★★ 抬价路径的特殊纪律：撤旧必须真撤掉才能挂新。

    如果旧单其实已经成交了，返回 True 会让调用方**再挂一张**，
    于是同一笔风险下两次（反手开仓）。所以这条路径必须返回 False。
    """
    st = _eng(_Ex(cancel_ok=False, order=_Order("FILLED", 0.022)))
    got = await st._pending_cancel(_act(reason="thesis_chase",
                                        state_after="ARMED"))
    assert got is False, (
        "旧单已成交却让抬价路径继续挂新单 —— 那是同一笔风险下两次")
    assert "pending_chase_cancel_but_filled" in st.db.kinds()


# ======================================================================
# 3. 状态机不许回到 ARMED
# ======================================================================

def _store(tmp_path, **row):
    st = PTS.PendingThesisStore(str(tmp_path / "pending.db"))
    base = {"thesis_id": "15m反包K|down|1796748300000|46287.7900",
            "kind": "15m反包K", "direction": "down", "family": "engulf",
            "order_price": 46287.79, "stop_price": 46565.2,
            "target_price": 45200.0, "order_type": "LIMIT",
            "horizon_min": 90, "horizon_bars": 0, "stale_distance": 0.0,
            "surprise_pts": 0.0, "bar_ts": 1796748300000,
            "state": "FILLED", "next_index": 3, "next_bar_ts": 1796748900000,
            "armed_at_bar": 2, "armed_at_sub_ts": 1796748900000,
            "armed_bar_ts": 1796748300000, "fill_bar_ts": 0,
            "armed_ref_close": 46287.79, "ambiguous": False, "note": ""}
    base.update(row)
    st.upsert_thesis(base)
    return st, base


def test_有成交事实的行不许写回ARMED(tmp_path):
    """★★ 事故回归：filled_ts 已经在库里的行被写回 ARMED。

    后果不是"多跑一轮"：状态机认为单还挂着 → 每轮重算挂单/撤单/平仓 →
    平仓重试永不终止（界面「尝试 1/12」），已成交的单还会被重新挂出去。
    """
    st, base = _store(tmp_path)
    st.set_fill(base["thesis_id"], 1796749875000, 46291.50)   # 02:11:45
    row = dict(base, state="ARMED")
    st.upsert_thesis(row)
    got = st.get(base["thesis_id"])
    assert got["state"] == "FILLED", (
        "有 filled_ts 的行被写回 %r —— 平仓重试会永不终止" % got["state"])
    st.close()


def test_有平仓事实的行不许写回EXPECTED(tmp_path):
    """对照组/第二条：exit_ts 已经写了，更不许退回"等挂单"。"""
    st, base = _store(tmp_path)
    st.set_exit(base["thesis_id"], 1796749876000, 47763.2, -5.3185,
                note="x", priced=True)
    st.upsert_thesis(dict(base, state="EXPECTED"))
    assert st.get(base["thesis_id"])["state"] == "FILLED", (
        "已有 exit_ts 的行被写回 EXPECTED")
    st.close()


def test_没有成交事实的行仍然允许回退ARMED(tmp_path):
    """对照组：状态机误判成交（交易所说 NEW）时，本来就要能改回 ARMED。

    修复不能把这条**必要**的回退也堵死 —— 那会让真实的新状态进不来。
    """
    st, base = _store(tmp_path)
    assert int(st.get(base["thesis_id"])["filled_ts"] or 0) == 0
    st.upsert_thesis(dict(base, state="ARMED"))
    assert st.get(base["thesis_id"])["state"] == "ARMED", (
        "没有成交事实的行也被拒绝回退 —— 状态机再也改不回来了")
    st.close()


def test_终态行不许写回ARMED(tmp_path):
    """终态是单向的：CLOSED_* 之后重新武装 = 同一笔计划再开一次仓。"""
    st, base = _store(tmp_path, state="CLOSED_SL")
    st.upsert_thesis(dict(base, state="ARMED"))
    assert st.get(base["thesis_id"])["state"] == "CLOSED_SL"
    st.close()


def test_回退判据_有事实时保持终态():
    """把 7994 那段的分支抽成纯函数后单独钉住（变异门禁的落点）。"""
    tid = "T1"
    no_fact = {"thesis_id": tid, "filled_ts": 0, "exit_ts": 0}
    filled = {"thesis_id": tid, "filled_ts": 1796749875000, "exit_ts": 0}
    closed = {"thesis_id": tid, "filled_ts": 0, "exit_ts": 1796749876000}
    terms = ("CLOSED_TP", "CLOSED_SL", "CLOSED_THESIS")
    # 没有事实 + 没有仓 + 本轮也没平 → 允许回退（这是原本正确的行为）
    assert E._should_roll_back_terminal("CLOSED_SL", no_fact, 0.0, False, terms)
    # 有成交事实 → 不许回退
    assert not E._should_roll_back_terminal("CLOSED_SL", filled, 0.0, False, terms)
    # 有平仓事实 → 不许回退
    assert not E._should_roll_back_terminal("CLOSED_TP", closed, 0.0, False, terms)
    # 仓位还在 → 不是这个分支
    assert not E._should_roll_back_terminal("CLOSED_SL", no_fact, 0.01, False, terms)
    # 本轮刚合法平掉 → 终态成立
    assert not E._should_roll_back_terminal("CLOSED_SL", no_fact, 0.0, True, terms)
    # 非终态 → 不管
    assert not E._should_roll_back_terminal("ARMED", no_fact, 0.0, False, terms)


def test_纠正误判成交时必须看成交事实(tmp_path):
    """_correct_false_fill 是公开方法（自检/补单脚本会直接调）。

    判据必须写在函数自己身上：只靠调用方"保证只在 filled_ts=0 时调"，
    就是这个仓库失效过很多次的那类保证。
    """
    st, base = _store(tmp_path)
    st.set_fill(base["thesis_id"], 1796749875000, 46291.50)
    eng = types.SimpleNamespace(
        pending=st, db=_Db(),
        _push=lambda *a, **k: None)
    E.DecisionEngine._correct_false_fill(
        eng, base["thesis_id"], dict(st.get(base["thesis_id"])), "NEW")
    got = st.get(base["thesis_id"])
    assert got["state"] == "FILLED", (
        "已有 filled_ts 的行被改回 %r —— 重新武装了已经成交的预期"
        % got["state"])
    assert "pending_false_fill_refused" in eng.db.kinds()
    st.close()


def test_纠正误判成交_没有事实时照旧改回ARMED(tmp_path):
    """对照组：真·误判成交（没有 filled_ts）必须还能纠正，否则会永久冻结。"""
    st, base = _store(tmp_path)
    eng = types.SimpleNamespace(pending=st, db=_Db(),
                                _push=lambda *a, **k: None)
    row = dict(st.get(base["thesis_id"]))
    assert int(row.get("filled_ts") or 0) == 0
    E.DecisionEngine._correct_false_fill(eng, base["thesis_id"], row, "NEW")
    got = st.get(base["thesis_id"])
    assert got["state"] == "ARMED", (
        "没有成交事实的正确纠正被拦住了 —— 状态机永久卡在 FILLED")
    st.close()
