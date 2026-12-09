# -*- coding: utf-8 -*-
"""硬停只拦最终下单，不掐断策略链路 + 硬停每小时提醒（2026-12-09 用户裁决）。

用户原话：「硬停了为什么系统开仓策略也停了？硬停拦住最终开仓下单就行，
别的都要照常运行啊，否则怎么测生产？？执行链路写失败原因是硬停就行！」

原来的行为：`can_open()` 在策略链路**入口**就 return，于是硬停期间生产上
看不出这一根到底有没有信号、算出来多大仓 —— 策略等于被静默关停。

现在的约定（这个文件钉的就是它）：
  · 特征/风控/仓位/决策全部照常算完、照常落库；
  · 只有**最终那一次下单**被拒绝；
  · 拒绝时执行链路上必须写明「原因是硬停」。
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.config import AppCfg
from ai_trader.exchange.base import FillResult
from ai_trader.trading.engine import DecisionEngine
from ai_trader import sentinel as S

WHY = "硬停测试：账实不符"


class _Hub:
    def publish(self, *a, **k): pass


class Feed:
    def __init__(self):
        self.last_price = 30000.0
        self.cfg = AppCfg()
        self.hub = _Hub()


class Guard:
    """可切换的闸：halted=True 时 can_open 返回 (False, WHY)。"""
    def __init__(self, halted):
        self.halted = halted
        self.asked = 0

    def can_open(self):
        self.asked += 1
        return (False, WHY) if self.halted else (True, "")


class Exec:
    """记账执行器：记下 market_order 被调了几次。"""
    name = "spot"

    def __init__(self):
        self.calls = 0
        self.pos_qty = 0.0

    async def equity(self):
        return {"balance": 100.0, "unrealized": 0.0, "equity": 100.0,
                "position_qty": self.pos_qty,
                "position_side": "long" if self.pos_qty else ""}

    async def market_order(self, side, qty, reason="", reduce_only=False,
                           client_id=""):
        self.calls += 1
        self.pos_qty += qty
        return FillResult(ok=True, price=30000.0, qty=qty, fee=0.03,
                          order_id="x", status="filled")


class DB:
    def __init__(self):
        self.trades, self.fills, self.risks, self.decisions = [], [], [], []

    def log_order(self, d): pass

    def log_fill(self, d): self.fills.append(d)

    def log_trade(self, d):
        self.trades.append(d)
        return len(self.trades)

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def log_decision(self, *a, **k):
        self.decisions.append((a, k))


def _eng(halted):
    cfg = AppCfg()
    cfg.trading.strategy = "trend"
    cfg.trading.exec_market = "spot"
    feed = Feed()
    ex = Exec()
    eng = DecisionEngine(cfg, feed, ex, DB())
    eng.db = DB()
    eng.guard = Guard(halted)
    return eng, ex


async def _go(eng):
    plan = eng._trend_plan(30000.0, 100.0, {"ok": True})
    assert plan.ok
    await eng._open({"name": "trend_up", "reason": "测试"}, plan,
                    30000.0, 100.0, 1700000000000, {}, {})
    return plan


@pytest.mark.asyncio
async def test_硬停时一张单都不许发出去():
    eng, ex = _eng(halted=True)
    await _go(eng)
    assert ex.calls == 0, "硬停期间竟然下了 %d 次单" % ex.calls
    assert eng.pos is None, "没下成单却记了仓位"


@pytest.mark.asyncio
async def test_硬停被拒绝时执行链路必须写明原因是硬停():
    eng, ex = _eng(halted=True)
    await _go(eng)
    reasons = [d for k, d in eng.db.risks if k == "open_blocked_by_halt"]
    assert reasons, "没有留痕：以后没法知道这一根被硬停拦了（%r）" % (eng.db.risks,)
    assert "硬停" in reasons[0], "留痕里没写原因是硬停：%r" % (reasons[0],)
    assert WHY in reasons[0], "留痕里没带原始停因：%r" % (reasons[0],)


@pytest.mark.asyncio
async def test_硬停时链路仍然跑完并落决策():
    eng, ex = _eng(halted=True)
    await _go(eng)
    assert eng.db.decisions, "链路被掐断了：一条决策都没落"
    blob = str(eng.db.decisions[0])
    assert "硬停" in blob, "决策里没有硬停原因：%s" % blob[:200]


@pytest.mark.asyncio
async def test_闸放行时照常下单():
    eng, ex = _eng(halted=False)
    await _go(eng)
    assert ex.calls == 1, "闸放行却没下单"
    assert eng.pos is not None
    assert not [d for k, d in eng.db.risks if k == "open_blocked_by_halt"]


# ------------------------------------------------ 哨兵：硬停每小时提醒

def _sdb(tmp_path, halted=True, halt_ts=None):
    p = str(tmp_path / "t.db")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE guard_state (id INTEGER PRIMARY KEY,"
                " halted_hard INTEGER, halt_kind TEXT, halt_reason TEXT,"
                " halt_ts INTEGER)")
    con.execute("INSERT INTO guard_state VALUES (1,?,?,?,?)",
                (1 if halted else 0, "mismatch" if halted else "",
                 WHY if halted else "", int(halt_ts or 0)))
    con.commit()
    con.close()
    return p


def _sentinel(tmp_path, **kw):
    sent = []
    s = S.Sentinel(_sdb(tmp_path, **kw), str(tmp_path / "m.db"),
                   notify=lambda t, b: sent.append((t, b)))
    return s, sent


def test_硬停不到一小时不推(tmp_path):
    now = 1796790000000
    s, sent = _sentinel(tmp_path, halt_ts=now - 1800000)
    s._halt_reminder(now)
    assert sent == [], "刚亮红灯就推，会抢戏：%r" % (sent,)


def test_硬停超过一小时推一次并带停因(tmp_path):
    now = 1796790000000
    s, sent = _sentinel(tmp_path, halt_ts=now - 7200000)
    s._halt_reminder(now)
    assert len(sent) == 1, "该推一次：%r" % (sent,)
    title, body = sent[0]
    assert "硬停" in title
    assert WHY in body, "提醒里必须带原始停因：%r" % (body,)
    assert "人工" in body or "复位" in body, "必须说清会不会自己好：%r" % (body,)


def test_一小时内不重复推(tmp_path):
    now = 1796790000000
    s, sent = _sentinel(tmp_path, halt_ts=now - 7200000)
    s._halt_reminder(now)
    s._halt_reminder(now + 60000)     # 一分钟后再问
    assert len(sent) == 1, "节流失效，会变成告警疲劳：%r" % (sent,)
    s._halt_reminder(now + 3700000)   # 一小时后再问
    assert len(sent) == 2, "过了一小时该再提醒一次：%r" % (sent,)


def test_没有硬停时不推且清掉节流(tmp_path):
    now = 1796790000000
    s, sent = _sentinel(tmp_path, halted=False)
    s._halt_remind_ts = now
    s._halt_reminder(now + 10000000)
    assert sent == []
    assert s._halt_remind_ts == 0, "解除后节流戳要清掉，下次硬停才能立刻提醒"