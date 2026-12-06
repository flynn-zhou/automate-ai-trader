# -*- coding: utf-8 -*-
"""账本终态核对（T158，2026-12-06）。

生产事故：AI-SLP-1796449815341 在交易所侧已经 algoStatus=CANCELED
（algoId=3000002500005544，14:37:44 撤销），order_ledger 却停在 NEW
**近 17 小时**。四条链路各管一段，交界处谁都不管。

这些测试钉住三件事：
  1. 查清终态 → 回写账本（否则 17 小时的假象还会再出现）
  2. 查不清 → **绝不改**（把"不知道"写成"已撤销"会让一笔真实成交消失）
  3. 中间态 → 不改（账本本来就没说错）
"""
import asyncio

import pytest

from ai_trader.account.ledger_settler import LedgerSettler, FINAL_STATES


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


class _Store:
    """最小账本替身：只实现核对器用到的那三个方法。"""

    def __init__(self, rows):
        self._rows = [dict(r) for r in rows]
        self.written = []

    def ledger_unsettled(self, limit=200):
        return [dict(r) for r in self._rows]

    def ledger_set_status(self, cid, status, ts=0):
        self.written.append((cid, status))
        for r in self._rows:
            if r["client_id"] == cid:
                r["status"] = status
        return True


class _Order:
    def __init__(self, status, **kw):
        self.status = status
        self.order_id = kw.get("order_id", "1")
        self.executed_qty = kw.get("executed_qty", 0.0)
        self.avg_price = kw.get("avg_price", 0.0)


class _Ex:
    def __init__(self, mapping):
        self._m = mapping
        self.asked = []

    async def query_order(self, order_id="", client_id=""):
        self.asked.append(client_id)
        v = self._m.get(client_id)
        if isinstance(v, Exception):
            raise v
        return v


def _row(cid="AI-SLP-1796449815341", status="NEW", otype="STOP_MARKET"):
    return {"client_id": cid, "origin": "SYSTEM", "purpose": "engine",
            "side": "BUY", "otype": otype, "qty": 0.052, "price": 0.0,
            "stop_price": 45050.4, "reduce_only": True, "status": status,
            "created_ts": 1796449815696, "updated_ts": 1796450418523}


def test_条件单在交易所已撤销时账本必须跟着改():
    """★ 事故本身：账本 NEW，交易所 CANCELED —— 必须回写。"""
    store = _Store([_row()])
    ex = _Ex({"AI-SLP-1796449815341": _Order("CANCELED")})
    seen = []
    s = LedgerSettler(store, ex, on_diff=seen.append)
    diffs = _run(s.tick(now_ms=1_800_000_000_000))

    assert store.written == [("AI-SLP-1796449815341", "CANCELED")], (
        "账本没跟着交易所走 —— 这正是那 17 小时假象的来源：%r"
        % (store.written,))
    assert len(diffs) == 1
    assert diffs[0]["old_status"] == "NEW"
    assert diffs[0]["new_status"] == "CANCELED"
    assert seen and seen[0]["new_status"] == "CANCELED"
    assert s.stats["settled"] == 1


def test_查不清时绝对不许改账本():
    """★★ 把「不知道」写成「已撤销」，会让一张可能已成交的单从此消失。

    这条与 engine._resolve_vanished 的口径必须一致：
    查不到就保持原样，不猜。
    """
    store = _Store([_row()])
    ex = _Ex({"AI-SLP-1796449815341": None})       # 查不到
    s = LedgerSettler(store, ex)
    diffs = _run(s.tick(now_ms=1_800_000_000_000))
    assert store.written == [], "查不清却改了账本：%r" % (store.written,)
    assert diffs == []
    assert s.stats["unknown"] == 1


def test_查询抛异常时不许改账本():
    store = _Store([_row()])
    ex = _Ex({"AI-SLP-1796449815341": RuntimeError("网络抖了")})
    s = LedgerSettler(store, ex)
    _run(s.tick(now_ms=1_800_000_000_000))
    assert store.written == []
    assert s.stats["failed"] == 1


def test_中间态不回写():
    """交易所说还挂着（NEW / PARTIALLY_FILLED）→ 账本本来就没说错。"""
    for st in ("NEW", "PARTIALLY_FILLED"):
        store = _Store([_row()])
        ex = _Ex({"AI-SLP-1796449815341": _Order(st)})
        s = LedgerSettler(store, ex)
        _run(s.tick(now_ms=1_800_000_000_000))
        assert store.written == [], "%s 是中间态却被回写了" % st


def test_只回写终态那几种():
    assert set(FINAL_STATES) == {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}
    for st in FINAL_STATES:
        store = _Store([_row()])
        ex = _Ex({"AI-SLP-1796449815341": _Order(st)})
        s = LedgerSettler(store, ex)
        _run(s.tick(now_ms=1_800_000_000_000))
        assert store.written == [("AI-SLP-1796449815341", st)]


def test_同一张单两次核对之间要隔开():
    """3 秒一轮不许每轮都打接口 —— 否则账本里几十张单会打爆限频。"""
    store = _Store([_row()])
    ex = _Ex({"AI-SLP-1796449815341": _Order("NEW")})
    s = LedgerSettler(store, ex, interval_ms=60_000)
    _run(s.tick(now_ms=1_800_000_000_000))
    _run(s.tick(now_ms=1_800_000_000_000 + 30_000))    # 30 秒后：还没到点
    assert len(ex.asked) == 1, "没到间隔又查了一次：%r" % (ex.asked,)
    _run(s.tick(now_ms=1_800_000_000_000 + 61_000))    # 61 秒后：到点了
    assert len(ex.asked) == 2


def test_没有store或执行器时安静返回():
    assert _run(LedgerSettler(None, _Ex({})).tick()) == []
    assert _run(LedgerSettler(_Store([]), None).tick()) == []


def test_差异回调抛异常不许影响核对():
    store = _Store([_row()])
    ex = _Ex({"AI-SLP-1796449815341": _Order("CANCELED")})

    def boom(d):
        raise RuntimeError("推送挂了")

    s = LedgerSettler(store, ex, on_diff=boom)
    diffs = _run(s.tick(now_ms=1_800_000_000_000))
    # 账本已经改了；回调炸了不该把这一轮废掉
    assert store.written == [("AI-SLP-1796449815341", "CANCELED")]
    assert len(diffs) == 1
