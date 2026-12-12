# -*- coding: utf-8 -*-
"""state 与 net_r 是两个轴（T246，2026-12-12 定死）。

背景：库里同时存在两条矛盾约定 ——
  · 状态机（thesis.py）：state 是**结局归因**，CLOSED_TP 覆盖
    「打止盈 / 惊喜K / 恐慌盘 / 观察线拒绝」四种，最后那种可能亏钱；
  · 平仓回写（engine._book_thesis_exit）：state 按 net_r>0 反推。

生产实证：10 笔已定价的 CLOSED_TP 里 3 笔净 R 为负。
谁拿 state 数胜率，谁就把这三笔算成了盈利。

这份测试锁三件事：
  ① 盈亏只有一个口径 `pnl_outcome()`，priced=0 一律 unknown（不是 flat）；
  ② 界面按 net_r 说真话，CLOSED_TP 亏钱时不许显示「已止盈」；
  ③ 矛盾发生时要留一条 canary 日志，而且**不许因此改写 state**。
"""
import logging

import pytest

from ai_trader.trading.pending_thesis_store import PendingThesisStore

BAR = 1797000000000


def _row(tid="t1", state="CLOSED_TP"):
    return {"thesis_id": tid, "kind": "k", "direction": "up", "family": "f",
            "bar_ts": BAR, "state": state, "order_price": 100.0,
            "stop_price": 90.0, "target_price": 120.0, "note": "",
            "next_index": 0, "next_bar_ts": 0}


# ---------------------------------------------------------------- ① 唯一口径
@pytest.mark.parametrize("priced,net_r,want", [
    (1, 0.65, "win"),
    (1, -0.73, "loss"),
    (1, 0.0, "flat"),
    (0, 0.0, "unknown"),
    (0, -0.73, "unknown"),   # 未定价就算填了数也不信
    (1, 1e-12, "flat"),      # 浮点噪声不算赢
    (1, -1e-12, "flat"),
])
def test_pnl_outcome(priced, net_r, want):
    assert PendingThesisStore.pnl_outcome(
        {"priced": priced, "net_r": net_r}) == want


def test_pnl_outcome_tolerates_garbage():
    assert PendingThesisStore.pnl_outcome({}) == "unknown"
    assert PendingThesisStore.pnl_outcome(
        {"priced": "x", "net_r": "y"}) == "unknown"


# ---------------------------------------------------------------- ③ 矛盾留痕但不改记
def test_canary_fires_when_tp_actually_lost(tmp_path, caplog):
    st = PendingThesisStore(str(tmp_path / "p.db"))
    st.upsert_thesis(_row("t1", state="CLOSED_TP"))
    with caplog.at_level(logging.WARNING,
                         logger="ai_trader.trading.pending_thesis_store"):
        st.set_exit("t1", BAR + 60000, 101.0, -0.727, priced=True)
    row = st.get("t1")
    # ★ 关键：state 不许被改。改了就是「静默归档」。
    assert row["state"] == "CLOSED_TP", row["state"]
    assert abs(float(row["net_r"]) + 0.727) < 1e-9
    assert any("是亏损" in (r.message or "") for r in caplog.records), \
        [r.message for r in caplog.records]
    st.close()


def test_canary_silent_when_tp_profited(tmp_path, caplog):
    st = PendingThesisStore(str(tmp_path / "p.db"))
    st.upsert_thesis(_row("t1", state="CLOSED_TP"))
    with caplog.at_level(logging.WARNING,
                         logger="ai_trader.trading.pending_thesis_store"):
        st.set_exit("t1", BAR + 60000, 110.0, 0.65, priced=True)
    assert not any("是亏损" in (r.message or "") for r in caplog.records)
    st.close()


# ---------------------------------------------------------------- ② 界面说真话
@pytest.mark.parametrize("state,priced,net_r,want_in,want_not_in", [
    ("CLOSED_TP", 1, -0.727, ["实际亏损", "-0.73R"], ["已止盈"]),
    ("CLOSED_TP", 1, 0.65, ["已止盈", "+0.65R"], []),
    ("CLOSED_SL", 1, -1.07, ["已止损", "-1.07R"], ["已止盈"]),
    ("CLOSED_TP", 0, 0.0, ["平仓价未知"], ["R "]),
    ("CLOSED_THESIS", 1, -0.25, ["已按计划退出", "-0.25R"], []),
])
def test_closed_verdict_state_truthful(state, priced, net_r,
                                      want_in, want_not_in):
    from ai_trader.web.app import _closed_verdict
    out = _closed_verdict(state, {"priced": priced, "net_r": net_r})
    for s in want_in:
        assert s in out, out
    for s in want_not_in:
        assert s not in out, out


def test_closed_verdict_never_fabricates_r_when_unpriced():
    from ai_trader.web.app import _closed_verdict
    # 未定价时 net_r 里可能残留一个 0.0，绝不许把它显示成「打平」
    out = _closed_verdict("CLOSED_TP", {"priced": 0, "net_r": 0.0})
    assert "0.00R" not in out
    assert "未知" in out
