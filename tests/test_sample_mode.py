# -*- coding: utf-8 -*-
"""样本生成模式（带预算上限）的回归测试。

用户 2026-12-08 裁决：「上带预算上限的版本」。

危险方向是**放松**：一旦某条路径静默放宽量能闸、或预算闸失效，
系统就会在没有上限的情况下加速亏钱。所以测试全部压在
「默认必须不放松」「打穿必须持久关掉」这两侧。
"""
from __future__ import annotations

import inspect
import sqlite3

import pytest

from ai_trader import settings as S
from ai_trader.trading import pending_plan as P


class _Shim(object):
    def __init__(self, store, db=None):
        self.settings = store
        self.db = db

    def _push(self, *a, **k):
        pass


class _FakeDB(object):
    def __init__(self, cum_r=0.0, n=0):
        self.cum_r, self.n = cum_r, n
        self.risks = []

    def realized_r_since(self, since_ts=0):
        return self.cum_r, self.n

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))


def _st(tmp_path):
    return S.SettingsStore(str(tmp_path / "s.db"))


def _state(shim):
    from ai_trader.trading.engine import _sample_mode_state
    return _sample_mode_state(shim)


def test_默认关闭且量能表是常态(tmp_path) -> None:
    st = _st(tmp_path)
    got = _state(_Shim(st, _FakeDB()))
    assert got["on"] is False
    assert got["scale"] == 1.0
    assert got["vol_by_tag"] == P.WINDOW_VOL_MULT_BY_TAG


def test_没有settings时按关闭() -> None:
    class _Bare(object):
        pass
    got = _state(_Bare())
    assert got["on"] is False
    assert got["vol_by_tag"] == P.WINDOW_VOL_MULT_BY_TAG


def test_打开后量能表变松(tmp_path) -> None:
    st = _st(tmp_path)
    st.set_sample_mode(True, now_ms=1000)
    got = _state(_Shim(st, _FakeDB()))
    assert got["on"] is True
    assert got["vol_by_tag"] == P.SAMPLE_VOL_MULT_BY_TAG
    assert got["scale"] == S.DEFAULT_SAMPLE_SCALE


def test_样本门槛必须比常态松() -> None:
    for tag, normal in P.WINDOW_VOL_MULT_BY_TAG.items():
        assert P.SAMPLE_VOL_MULT_BY_TAG[tag] < normal


def test_样本仓位必须更小() -> None:
    assert P.SAMPLE_POSITION_SCALE == 0.5


def test_预算未打穿时继续运行(tmp_path) -> None:
    st = _st(tmp_path)
    st.set_sample_mode(True, now_ms=1000, budget_r=50.0)
    got = _state(_Shim(st, _FakeDB(cum_r=-49.9, n=10)))
    assert got["on"] is True
    assert got["cum_r"] == pytest.approx(-49.9)


def test_预算打穿时自动关闭并持久化(tmp_path) -> None:
    st = _st(tmp_path)
    st.set_sample_mode(True, now_ms=1000, budget_r=50.0)
    db = _FakeDB(cum_r=-50.0, n=30)
    got = _state(_Shim(st, db))
    assert got["on"] is False
    assert got["halted"] is True
    assert got["vol_by_tag"] == P.WINDOW_VOL_MULT_BY_TAG
    assert st.sample_mode()["on"] is False
    assert any(k == "sample_mode_budget_halt" for k, _ in db.risks)


def test_关闭之后重启不会复活(tmp_path) -> None:
    st = _st(tmp_path)
    st.set_sample_mode(True, now_ms=1000, budget_r=10.0)
    path = st.path
    st.close()
    st2 = S.SettingsStore(path)
    _state(_Shim(st2, _FakeDB(cum_r=-11.0, n=5)))
    st2.close()
    st3 = S.SettingsStore(path)
    try:
        assert st3.sample_mode()["on"] is False
    finally:
        st3.close()


def test_预算为0视为不设限() -> None:
    assert P.sample_budget_exhausted(-1000.0, 0.0) is False
    assert P.sample_budget_exhausted(-1000.0, -5.0) is False


def test_预算判据用小于等于() -> None:
    assert P.sample_budget_exhausted(-50.0, 50.0) is True
    assert P.sample_budget_exhausted(-50.01, 50.0) is True
    assert P.sample_budget_exhausted(-49.99, 50.0) is False


def test_预算判据不吃怪值() -> None:
    assert P.sample_budget_exhausted("坏值", 50.0) is False
    assert P.sample_budget_exhausted(-60.0, None) is False


def test_模式关闭时仓位系数等于形态系数() -> None:
    assert P.sample_position_scale(False, 0.5) == 0.5
    assert P.sample_position_scale(False, 1.0) == 1.0


def test_模式打开时再乘五折() -> None:
    assert P.sample_position_scale(True, 1.0) == pytest.approx(0.5)
    assert P.sample_position_scale(True, 0.5) == pytest.approx(0.25)


def test_非法extra回落1点0() -> None:
    assert P.sample_position_scale(True, 0) == pytest.approx(0.5)
    assert P.sample_position_scale(True, None) == pytest.approx(0.5)


def test_量能表返回副本不许被就地改() -> None:
    t = P.sample_vol_by_tag(False)
    t[P.TAG_BREAKOUT] = 999.0
    assert P.WINDOW_VOL_MULT_BY_TAG[P.TAG_BREAKOUT] != 999.0


def test_plan_source_每轮现读量能表() -> None:
    from ai_trader.trading import plan_source as PS
    src = inspect.getsource(PS.PlanSource._windows)
    assert "vol_by_tag_provider" in src


def test_main_取不到时回落常态表() -> None:
    from ai_trader import main as M
    src = inspect.getsource(M.pending_source_for)
    assert "sample_state" in src
    assert "sample_vol_by_tag(False)" in src


def test_仓位倍数走唯一算法() -> None:
    from ai_trader.trading import engine as E
    assert E._P_sample_scale(P.KIND_WICKS, False) == 0.5
    assert E._P_sample_scale(P.KIND_WICKS, True) == pytest.approx(0.25)
    assert E._P_sample_scale(P.KIND_EMA_REJECT, False) == 1.0
    assert E._P_sample_scale(P.KIND_EMA_REJECT, True) == pytest.approx(0.5)


def test_接管仓不计入预算(tmp_path) -> None:
    from ai_trader.trade_db import TradeDB
    db = TradeDB(str(tmp_path / "t.db"))
    db.start()
    try:
        con = sqlite3.connect(db._path)
        con.execute("INSERT INTO trades (symbol,side,qty,entry_ts,entry_price,exit_ts,exit_price,stop_price,target_price,open_reason,pnl_gross,fee,pnl_net) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("BTCUSDT", "long", 1.0, 1, 100.0, 2, 90.0, 90.0, 0.0,
                     "signal", -10.0, 0.0, -10.0))
        con.execute("INSERT INTO trades (symbol,side,qty,entry_ts,entry_price,exit_ts,exit_price,stop_price,target_price,open_reason,pnl_gross,fee,pnl_net) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("BTCUSDT", "long", 1.0, 1, 100.0, 2, 50.0, 0.0, 0.0,
                     "实盘对账接管", -50.0, 0.0, -50.0))
        con.commit()
        con.close()
        cum_r, n = db.realized_r_since(0)
        assert n == 1
        assert cum_r == pytest.approx(-1.0)
    finally:
        db.stop()

def test_默认预算必须在本金耗尽前生效() -> None:
    """★★ 核心：一个永远等不到的「上限」是假保险。

    生产口径：本金 100U、risk_pct=8、模式半仓 → 每笔风险 4U，
    账户在 25R 耗尽。预算必须**明显小于 25R**，否则它不会先生效，
    而配置页上它看起来还很安全。（最初写的 50R = 本金的 200%，
    就是这种假保险。）
    """
    capital, risk_pct = 100.0, 8.0
    per_trade = capital * risk_pct / 100.0 * P.SAMPLE_POSITION_SCALE
    assert per_trade > 0
    budget_usd = P.DEFAULT_SAMPLE_BUDGET_R * per_trade
    exhaust_r = capital / per_trade
    assert budget_usd < capital, \
        "预算 %.0fR = %.0fU 已超过本金 %.0fU，账户会先耗尽" % (
            P.DEFAULT_SAMPLE_BUDGET_R, budget_usd, capital)
    assert P.DEFAULT_SAMPLE_BUDGET_R < exhaust_r, \
        "预算 %.1fR 不低于账户耗尽点 %.1fR，等于永远不会触发" % (
            P.DEFAULT_SAMPLE_BUDGET_R, exhaust_r)
    assert P.DEFAULT_SAMPLE_BUDGET_R >= 8.0, "也别收得太死，要能跑出样本"
