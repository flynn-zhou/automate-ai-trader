# -*- coding: utf-8 -*-
"""S4 守门（2026-12-17 用户裁决）：计划出生预检 + 重试上限 12→3。

用户裁决原文：「S4 确认」—— 方案内容（strategy_game_theory_analysis §5）：
  · 计划「出生」即预检侧向（挂单价已在现价错误一侧，执行端必拒）
  · 同向多单限制产单侧预检（复用执行端 `_same_dir_reason`，不写第二份）
  · 保证金预检（只拦「连撤人工单凭证都批不出来」的单 —— S3 保持原样）
  · 重试上限 12→2~3，超限即 INVALIDATED（僵尸判据不变）

钉住：
1. 四类出口（stale_side/same_dir/sizing_fail/margin_short）在单元级行为正确；
2. 侧向判据唯一来源 = thesis.entry_stale_reason（与执行端 _stale_entry_reason 共用）；
3. 保证金预检**不拦**「凭证能批」的单（S3 reclaim 流程原样保留）；
4. 预检不过不落库，但必须留计数（本轮:价格带外/同向受限…）+ risk 事件 + 日志；
5. 生产行字段（direction/order_price）同向预检也要认；
6. 阈值：MAX_PLACE_ATTEMPTS=3、STALE_KILL_AFTER_FAILURES=2（且 < 僵尸上限）；
7. 正常计划（预检全过）落库不受影响。
"""
from __future__ import annotations

import inspect
import logging
import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
TESTS = os.path.join(ROOT, "tests")
if TESTS not in sys.path:
    sys.path.insert(0, TESTS)

import test_pending_harvest_stats as _h        # noqa: E402
import test_pending_silent_gates as _sil       # noqa: E402

from ai_trader.trading import engine as E      # noqa: E402
from ai_trader.trading import pending_plan as P    # noqa: E402
from ai_trader.trading import thesis as T      # noqa: E402

_plan = _sil._plan


# ---------------------------------------------------------------- 桩

class _Store(object):
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.new_rows = []

    def live(self, limit=200):
        return list(self.rows)

    def add_if_new(self, row):
        self.new_rows.append(dict(row))
        return True


class _DB(object):
    def __init__(self):
        self.risks = []
        self.scans = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def log_scan_stats(self, bar_ts, n_plans, stats):
        self.scans.append({"bar_ts": bar_ts, "n_plans": n_plans,
                           "stats": dict(stats or {})})

    def kinds(self):
        return [k for k, _ in self.risks]


def _pre(pl, *, feed_px=0.0, rows=None, bars=None, size=None, need=None,
         avail=None, stale=False):
    """搭一个只跑 `_birth_precheck` 的桩（桩上只放用到的能力）。"""
    st = types.SimpleNamespace()
    st.db = _DB()
    st.tcfg = types.SimpleNamespace(symbol="BTCUSDT")
    if feed_px is not None:
        st.feed = types.SimpleNamespace(last_price=feed_px)
    st.pending = _Store(rows) if rows is not None else None
    if size is not None:
        st._pending_size = size
    if need is not None:
        st._pending_need_margin = need
    if avail is not None:
        st.account = types.SimpleNamespace(
            snapshot=lambda: {"available": avail, "stale": stale})
    return E.DecisionEngine._birth_precheck(st, pl, bars, bars), st


def _bar(c, ts=1795500000000):
    return types.SimpleNamespace(open_time=ts, open=c, high=c, low=c,
                                 close=c, volume=1.0)


# ---------------------------------------------------------------- 1. 侧向
def test_侧向_做多限价挂在现价上方出生即拒():
    pl = _plan(order_price=60000.0, stop_price=59000.0)   # UP LIMIT = 往下成交
    (code, why), st = _pre(pl, feed_px=59500.0)
    assert code == "stale_side", (code, why)
    assert "60000.00" in why and "59500.00" in why
    assert "高于现价" in why


def test_侧向_做空限价挂在现价下方出生即拒():
    pl = _plan(direction=T.DOWN, order_price=60000.0, stop_price=61000.0,
               target_price=58000.0)                     # DOWN LIMIT = 往上成交
    (code, why), _ = _pre(pl, feed_px=60500.0)
    assert code == "stale_side", (code, why)
    assert "低于现价" in why


def test_侧向_方向正确就算现价差一点也放行():
    pl = _plan(order_price=60000.0, stop_price=59000.0)
    (code, why), _ = _pre(pl, feed_px=60500.0)             # 现价在上方，LIMIT 买正确
    assert code == "", (code, why)
    pl2 = _plan(direction=T.DOWN, order_price=60000.0, stop_price=61000.0,
                target_price=58000.0)
    (code2, why2), _ = _pre(pl2, feed_px=59500.0)          # 现价在下方，LIMIT 卖正确
    assert code2 == "", (code2, why2)


def test_取不到实时价时用最后一根K收盘当参考价():
    pl = _plan(order_price=60000.0, stop_price=59000.0)
    (code, why), _ = _pre(pl, feed_px=None, bars=[_bar(59500.0)])
    assert code == "stale_side", (code, why)
    (code2, _), _ = _pre(pl, feed_px=None, bars=[_bar(60500.0)])
    assert code2 == ""


def test_没有现价也没有K线_未知不等于不行_放行():
    pl = _plan(order_price=60000.0, stop_price=59000.0)
    (code, why), _ = _pre(pl, feed_px=None, bars=None)
    assert code == "", (code, why)


def test_侧向判据唯一来源_thesis_entry_stale_reason():
    """执行端与出生预检必须共用 thesis.entry_stale_reason 这一份。"""
    assert "entry_stale_reason" in inspect.getsource(
        E.DecisionEngine._stale_entry_reason)
    # 四种方向×类型组合的判失效行为
    assert T.entry_stale_reason(100.0, T.UP, T.ORDER_LIMIT, 95.0)   # 往下成交却在下方
    assert T.entry_stale_reason(100.0, T.DOWN, T.ORDER_STOP, 95.0)   # 往下成交却在下方
    assert T.entry_stale_reason(100.0, T.DOWN, T.ORDER_LIMIT, 105.0)  # 往上成交却在下方
    assert not T.entry_stale_reason(100.0, T.UP, T.ORDER_LIMIT, 105.0)
    assert not T.entry_stale_reason(100.0, T.UP, T.ORDER_STOP, 95.0)
    assert not T.entry_stale_reason(100.0, T.DOWN, T.ORDER_LIMIT, 95.0)
    assert not T.entry_stale_reason(100.0, T.DOWN, T.ORDER_STOP, 105.0)
    assert T.entry_stale_reason(0.0, T.UP, T.ORDER_LIMIT, 100.0) == ""
    assert T.entry_stale_reason(100.0, T.UP, T.ORDER_LIMIT, 0.0) == ""


# ---------------------------------------------------------------- 2. 同向
def test_同向预检_生产行字段direction_order_price_认得出():
    pl = _plan(direction=T.DOWN, order_price=60000.0, stop_price=61000.0,
               target_price=58000.0)
    # 现价 59500：DOWN LIMIT 60000 方向正确（往上成交挂在现价上方）
    rows = [{"thesis_id": "old|down|ts|60000", "direction": "down",
             "order_price": 60000.0}]
    (code, why), _ = _pre(pl, feed_px=59500.0, rows=rows)
    assert code == "same_dir", (code, why)
    assert "too_close" not in why and "相差" in why


def test_同向预检_已达上限也拦():
    pl = _plan(direction=T.DOWN, order_price=60000.0, stop_price=61000.0,
               target_price=58000.0)
    rows = [{"thesis_id": "a", "direction": "down", "order_price": 50000.0},
            {"thesis_id": "b", "direction": "down", "order_price": 40000.0}]
    (code, why), _ = _pre(pl, feed_px=59500.0, rows=rows)
    assert code == "same_dir", (code, why)
    assert "上限" in why


def test_反向同向单不误拦():
    pl = _plan(order_price=60000.0, stop_price=59000.0)   # UP
    rows = [{"thesis_id": "shortone", "direction": "down", "order_price": 60000.0}]
    (code, why), _ = _pre(pl, feed_px=60500.0, rows=rows)
    assert code == "", (code, why)


def test_同向缺存储或抛异常_预检放行不挡后续():
    pl = _plan(order_price=60000.0, stop_price=59000.0)
    (code, why), _ = _pre(pl, feed_px=60500.0, rows=None)
    assert code == "", (code, why)
    st = types.SimpleNamespace()
    st.db = _DB()
    st.tcfg = types.SimpleNamespace(symbol="BTCUSDT")
    st.feed = types.SimpleNamespace(last_price=60500.0)

    class _Boom(object):
        def live(self, limit=200):
            raise RuntimeError("库坏了")

    st.pending = _Boom()
    sized = []

    def _size(entry, stop, otype, risk_scale=1.0, min_qty=0.0,
              position_mult=1.0, out=None):
        sized.append(True)
        return 0.0, "风控拒绝：定仓不可行"

    st._pending_size = _size
    code2, why2 = E.DecisionEngine._birth_precheck(st, pl, None, None)
    assert code2 == "sizing_fail", (code2, why2)
    assert sized == [True], "同向判据坏了就跳过后续预检 → 会把定仓不可行漏进放置端"


# ---------------------------------------------------------------- 3. 定仓
def test_定仓算不出正手数_出生即拒():
    pl = _plan(order_price=60000.0, stop_price=59000.0)
    (code, why), _ = _pre(
        pl, feed_px=60500.0,
        size=lambda *a, **kw: (0.0, "风控拒绝：最小名义额不足"))
    assert code == "sizing_fail", (code, why)
    assert "最小名义额" in why


def test_定仓qty为正_通过():
    pl = _plan(order_price=60000.0, stop_price=59000.0)

    def _size(entry, stop, otype, risk_scale=1.0, min_qty=0.0,
              position_mult=1.0, out=None):
        if out is not None:
            out.update({"leverage": 20.0, "risk_actual": 8.0, "risk_cap": 20.0})
        return 0.01, ""

    (code, why), _ = _pre(pl, feed_px=60500.0, size=_size)
    assert code == "", (code, why)


# ---------------------------------------------------------------- 4. 保证金
def _sized(qty=0.01, risk_actual=8.0, risk_cap=20.0):
    def _size(entry, stop, otype, risk_scale=1.0, min_qty=0.0,
              position_mult=1.0, out=None):
        if out is not None:
            out.update({"leverage": 20.0, "risk_actual": risk_actual,
                        "risk_cap": risk_cap})
        return qty, ""
    return _size


def test_保证金不足但凭证能批_出生放行_S3保持原样():
    """★ S3 先保持原样：风险没超设定、可用保证金紧 → 放置端会去撤外来单腾钱，
    出生预检不许把它拦死（拦死 = 悄悄废掉 reclaim 流程）。"""
    pl = _plan(order_price=60000.0, stop_price=59000.0)
    (code, why), _ = _pre(pl, feed_px=60500.0, size=_sized(risk_actual=8.0,
                                                          risk_cap=20.0),
                          need=lambda q, e, lev: 5.0, avail=1.0, stale=False)
    assert code == "", (code, why)


def test_保证金不足且风险已超设定_凭证不批_出生即拒():
    pl = _plan(order_price=60000.0, stop_price=59000.0)
    (code, why), _ = _pre(pl, feed_px=60500.0, size=_sized(risk_actual=30.0,
                                                          risk_cap=20.0),
                          need=lambda q, e, lev: 5.0, avail=1.0, stale=False)
    assert code == "margin_short", (code, why)
    assert "可用保证金" in why and "凭证" in why


def test_保证金够用或镜像过期_不拦():
    pl = _plan(order_price=60000.0, stop_price=59000.0)
    (code, _), _ = _pre(pl, feed_px=60500.0, size=_sized(),
                        need=lambda q, e, lev: 5.0, avail=100.0)
    assert code == ""
    (code2, _), _ = _pre(pl, feed_px=60500.0, size=_sized(),
                         need=lambda q, e, lev: 5.0, avail=1.0, stale=True)
    assert code2 == ""


def test_没有账户镜像_保证金预检不适用_放行():
    pl = _plan(order_price=60000.0, stop_price=59000.0)
    (code, why), _ = _pre(pl, feed_px=60500.0, size=_sized())
    assert code == "", (code, why)


# ---------------------------------------------------------------- 5. 采集接线
class _HStore(_h._Store):
    def __init__(self, rows=None, fresh=True):
        _h._Store.__init__(self, fresh=fresh)
        self.rows = list(rows or [])

    def live(self, limit=200):
        return list(self.rows)


def _harvest_env(plan, rows=None):
    st = _h._env([plan])
    st.pending = _HStore(rows=rows)
    st.feed = types.SimpleNamespace(last_price=60500.0)
    return st


def test_采集_出生预检不过不落库_但留统计与risk事件():
    b15 = _h._bars15(3, start_ts=1795500000000)
    cur15 = b15[-1].ts
    pl = _plan(bar_ts=cur15, claim_ts=cur15, order_price=60000.0,
               stop_price=59000.0)
    # 同向已有一张 UP（生产行形状：direction + order_price），限价差 0 → too_close
    st = _harvest_env(pl, rows=[{"thesis_id": "old|up|ts|60000",
                                 "direction": "up", "order_price": 60000.0}])
    E.DecisionEngine._pending_harvest(st, st._b15, st._b5)
    assert st.pending.new_rows == [], "预检不过的计划不许落库"
    stats = st.db.scans[0]["stats"]
    lbl = P.variant_label(pl)
    assert stats.get("本轮:同向受限") == 1, stats
    assert stats.get("本轮:%s:同向受限" % lbl) == 1, stats
    assert stats.get("本轮:落库") == 0
    assert "pending_birth_same_dir" in st.db.risk_kinds(), st.db.risks


def test_采集_侧向计划出生即拒并记价格带外():
    b15 = _h._bars15(3, start_ts=1795500000000)
    cur15 = b15[-1].ts
    pl = _plan(bar_ts=cur15, claim_ts=cur15, order_price=60000.0,
               stop_price=59000.0)
    st = _harvest_env(pl, rows=[])
    st.feed = types.SimpleNamespace(last_price=59500.0)   # 现价在挂单价下方
    E.DecisionEngine._pending_harvest(st, st._b15, st._b5)
    assert st.pending.new_rows == []
    stats = st.db.scans[0]["stats"]
    assert stats.get("本轮:价格带外") == 1, stats
    assert "pending_birth_stale_side" in st.db.risk_kinds()


def test_采集_预检全过的正常计划照常落库():
    b15 = _h._bars15(3, start_ts=1795500000000)
    cur15 = b15[-1].ts
    pl = _plan(bar_ts=cur15, claim_ts=cur15, order_price=60000.0,
               stop_price=59000.0)
    st = _harvest_env(pl, rows=[])
    E.DecisionEngine._pending_harvest(st, st._b15, st._b5)
    assert len(st.pending.new_rows) == 1, "正常计划被预检误拦了"
    stats = st.db.scans[0]["stats"]
    assert stats.get("本轮:落库") == 1
    assert stats.get("本轮:价格带外") == 0
    assert not any(k.startswith("pending_birth_") for k in st.db.risk_kinds())


# ---------------------------------------------------------------- 6. 阈值/常量
def test_重试上限12改为3_且失效阈值严格更小():
    assert E.MAX_PLACE_ATTEMPTS == 3
    assert E.STALE_KILL_AFTER_FAILURES == 2
    assert 0 < E.STALE_KILL_AFTER_FAILURES < E.MAX_PLACE_ATTEMPTS, (
        "失效阈必须严格小于僵尸上限，否则失效收口永远走不到（旧 bug 的形状）")
    with open(os.path.join(ROOT, "ai_trader", "web", "app.py"),
              encoding="utf-8") as f:
        app = f.read()
    assert "MAX_PLACE_ATTEMPTS = 12" not in app, "app.py 兜底还写死 12"
    assert "MAX_PLACE_ATTEMPTS = 3" in app
    with open(os.path.join(ROOT, "ai_trader", "trading", "engine.py"),
              encoding="utf-8") as f:
        eng = f.read()
    assert "MAX_PLACE_ATTEMPTS = 12" not in eng


def test_四个出口的中文名与统计键都登记了():
    for k, cn in (("stale_side", "价格带外"), ("same_dir", "同向受限"),
                  ("sizing_fail", "定仓不可行"), ("margin_short", "保证金不足")):
        assert E._ROUND_CN.get(k) == cn, (k, E._ROUND_CN.get(k))
    src = inspect.getsource(E.DecisionEngine._pending_harvest)
    assert "_birth_precheck" in src
