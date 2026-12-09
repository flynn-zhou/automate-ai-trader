# -*- coding: utf-8 -*-
"""同向多单限制 + 挂单必须落库（2026-12-09 用户裁决）。

用户原话：「策略参数：要限制同向多单」；
事故形状：「系统挂了两单0.02BTC的空限价单，价格相差在100以内」。

要拦的是「同向累积暴露」，不是「重复计划」：
  · 去重合并的是同一根 bar 上的重复计划；
  · 那两单分属 1796796900000 / 1796764800000，是两个合法独立信号，
    限价 47585.6 与 47528.6 相差 57 点，各 0.02 → 等于对同一观点加倍下注。
"""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import engine as E


class Store:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def live(self, limit=200):
        self.calls += 1
        return list(self.rows)


class DB:
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def kinds(self):
        return [k for k, _ in self.risks]


def _st(rows, cap=None, gap=None):
    st = types.SimpleNamespace()
    st.pending = Store(rows)
    st.db = DB()
    st.pushed = []
    st._push = lambda t, b, **k: st.pushed.append((t, b))
    st.tcfg = types.SimpleNamespace(
        symbol="BTCUSDT",
        max_same_dir_live=cap,
        same_dir_min_gap_pts=gap)
    st._gate_pending_same_dir = lambda i, c: E.DecisionEngine._gate_pending_same_dir(st, i, c)
    return st


def _intent(side, px, tid="new1"):
    return types.SimpleNamespace(side=side, entry=px, thesis_id=tid)


def _row(side, px, tid):
    return {"thesis_id": tid, "side": side, "entry": px}


async def _go(st, intent):
    return await E.DecisionEngine._gate_pending_same_dir(st, intent, {}), st


@pytest.mark.asyncio
async def test_同向已有两张时第三张不挂():
    st = _st([_row("short", 47000.0, "a"), _row("short", 46500.0, "b")])
    r, st = await _go(st, _intent("short", 45000.0))
    assert r is not None and not r.ok
    assert "上限" in r.detail
    assert "pending_same_dir_capped" in st.db.kinds()
    assert st.pushed, "拦了却不推送，用户又得自己发现"


@pytest.mark.asyncio
async def test_同向差值不到一百点只保留先挂的那张():
    st = _st([_row("short", 47585.6, "先挂的")])
    r, st = await _go(st, _intent("short", 47528.6))   # 相差 57 点（生产真实数字）
    assert r is not None and not r.ok
    assert "57" in r.detail, "原因里要写出实际相差点数：%r" % (r.detail,)
    assert "先挂的" in r.detail, "原因里要点名是哪张挡住：%r" % (r.detail,)
    assert "pending_same_dir_too_close" in st.db.kinds()


@pytest.mark.asyncio
async def test_同向差值超过阈值且没到上限就放行():
    st = _st([_row("short", 47585.6, "老的")])
    r, st = await _go(st, _intent("short", 47000.0))   # 差 585 点
    assert r is None or r.ok, "差得够远却拦了：%r" % (getattr(r, "detail", r),)
    assert not st.db.risks


@pytest.mark.asyncio
async def test_反向单不受同向限制影响():
    st = _st([_row("short", 47000.0, "a"), _row("short", 46500.0, "b")])
    r, st = await _go(st, _intent("long", 47999.0))
    assert r is None or r.ok, "做多的单被做空的额度拦了：%r" % (getattr(r, "detail", r),)


@pytest.mark.asyncio
async def test_同一个thesis自己不算进同向计数():
    st = _st([_row("short", 47000.0, "a"), _row("short", 46500.0, "same")])
    r, st = await _go(st, _intent("short", 45000.0, tid="same"))
    assert r is None or r.ok, "把自己算成重复，等于永不再挂"


@pytest.mark.asyncio
async def test_没有计划存储时放行不许误拦():
    st = _st([])
    del st.pending
    r = await E.DecisionEngine._gate_pending_same_dir(st, _intent("short", 47000.0), {})
    assert r is None or r.ok, "读不到计划表就拦单，会丢掉真实信号"


@pytest.mark.asyncio
async def test_计划表抛异常也必须放行并留痕():
    st = _st([])
    class Boom:
        def live(self, limit=200):
            raise RuntimeError("库坏了")
    st.pending = Boom()
    r = await E.DecisionEngine._gate_pending_same_dir(st, _intent("short", 47000.0), {})
    assert r is None or r.ok, "判不出来就拦单，会丢掉真实信号"
    assert "pending_same_dir_check_failed" in st.db.kinds(), \
        "闸静默失效了却没留痕：%r" % (st.db.risks,)


@pytest.mark.asyncio
async def test_参数可配_上限改为一就只许一张():
    st = _st([_row("short", 47000.0, "a")], cap=1)
    r, st = await _go(st, _intent("short", 45000.0))
    assert r is not None and not r.ok
    assert "上限 1" in r.detail


@pytest.mark.asyncio
async def test_参数可配_阈值调小后差五十点就不再冲突():
    """阈值是「多近才算同一笔」，调小 = 放宽。差 50 点、阈值 10 → 放行。"""
    st = _st([_row("short", 47000.0, "a")], gap=10.0)
    r, st = await _go(st, _intent("short", 47050.0))
    assert r is None or r.ok, "阈值 10 却把相差 50 点的单拦了：%r" % (getattr(r, "detail", r),)


@pytest.mark.asyncio
async def test_参数可配_阈值调大后差五十点就算冲突():
    st = _st([_row("short", 47000.0, "a")], gap=200.0)
    r, st = await _go(st, _intent("short", 47050.0))
    assert r is not None and not r.ok
    assert "200" in r.detail