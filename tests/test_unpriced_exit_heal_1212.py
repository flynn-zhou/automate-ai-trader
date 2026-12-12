# -*- coding: utf-8 -*-
"""未定价出场自愈：终态但 `priced=0` 的行要能补回真实出场价。

为什么单独写这个文件（2026-12-12）：
  生产 40 笔已平仓里 23 笔 `exit_price`/`net_r` 全 0。逐个查下来是两类：
    21 笔是 11-20~11-26 遗留（那时 `set_exit` 零调用，出场事实没落库）；
    3 笔是近期平仓那一刻确实拿不到价。
  更要紧的是两本账没连起来：`trades` 有 109 行真价，却只有 5 行带 thesis_id。

  所以要证明的是三件事：
    ① 只在「时间窗内唯一/可加权的一笔反向成交」有证据时才补（不猜）；
    ② 补不上就老实留着 priced=0（绝不把入场价伪装成平仓价）；
    ③ 判据锚在 exit_ts 上：连平仓时刻都不知道的行，不去编。
"""
import types

import pytest

from ai_trader.trading.pending_thesis_store import PendingThesisStore

BAR = 1797000000000


def _row(tid="t1", direction="up", order=100.0, stop=90.0, state="CLOSED_TP"):
    return {"thesis_id": tid, "kind": "k", "direction": direction,
            "family": "f", "bar_ts": BAR, "state": state,
            "order_price": order, "stop_price": stop, "target_price": 120.0,
            "note": "", "next_index": 0, "next_bar_ts": 0}


class _Stub:
    """只提供 _heal_unpriced_exits 真正会碰的三个属性。"""

    def __init__(self, store, fills=None, boom=False):
        self.pending = store
        self._fills = list(fills or [])
        self._boom = boom
        self.risk = []
        self.ex = types.SimpleNamespace(user_trades=self._user_trades)
        self.db = types.SimpleNamespace(log_risk=self._log_risk)

    async def _user_trades(self, days_back=30, max_pages=10):
        if self._boom:
            raise RuntimeError("REST 挂了")
        return list(self._fills)

    def _log_risk(self, kind, detail=""):
        self.risk.append((kind, detail))


def _engine():
    from ai_trader.trading.engine import DecisionEngine
    return DecisionEngine


def _mk(tmp_path, rows, priced_ts=None):
    st = PendingThesisStore(str(tmp_path / "p.db"))
    for r in rows:
        st.upsert_thesis(r);
    return st


# ---------------------------------------------------------------- store 查询
def test_unpriced_closed_only_returns_unpriced_terminal(tmp_path):
    # c 从创建起就是 ARMED：先建成终态再改回 ARMED 会被
    # _block_state_rewind 拦下（那是另一条正确的守卫，不是本用例的对象）。
    st = _mk(tmp_path, [_row("a"), _row("b"), _row("c", state="ARMED")])
    # a：终态 + 未定价 → 应被返回
    st.set_exit("a", BAR + 60000, 0.0, 0.0, note="价未知", priced=False)
    # b：终态 + 已定价 → 不该返回
    st.set_exit("b", BAR + 60000, 110.0, 1.0, note="真价", priced=True)
    got = [r["thesis_id"] for r in st.unpriced_closed()]
    assert got == ["a"], got
    st.close()


def test_unpriced_closed_respects_limit(tmp_path):
    rows = [_row("t%d" % i) for i in range(5)]
    st = _mk(tmp_path, rows)
    for i in range(5):
        st.set_exit("t%d" % i, BAR + 60000, 0.0, 0.0, priced=False)
    assert len(st.unpriced_closed(2)) == 2
    st.close()


# ---------------------------------------------------------------- 自愈主行为
@pytest.mark.asyncio
async def test_heals_single_fill_in_window(tmp_path):
    st = _mk(tmp_path, [_row("t1", direction="up", order=100.0, stop=90.0)])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, note="价未知", priced=False)
    fills = [{"ts": BAR + 61000, "side": "SELL", "qty": 1.0, "price": 110.0}]
    eng = _Stub(st, fills)
    out = await _engine()._heal_unpriced_exits(eng)
    assert out["healed"] == 1, out
    row = st.get("t1")
    assert abs(row["exit_price"] - 110.0) < 1e-9
    assert int(row["priced"]) == 1
    # 入场 100 / 止损 90 → 1R=10；(110-100)/10 = +1.0R
    assert abs(float(row["net_r"]) - 1.0) < 1e-6
    st.close()


@pytest.mark.asyncio
async def test_heals_short_direction(tmp_path):
    st = _mk(tmp_path, [_row("t1", direction="down", order=100.0, stop=110.0,
                        state="CLOSED_SL")])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, priced=False)
    fills = [{"ts": BAR + 62000, "side": "BUY", "qty": 1.0, "price": 110.0}]
    out = await _engine()._heal_unpriced_exits(_Stub(st, fills))
    assert out["healed"] == 1, out
    row = st.get("t1")
    # 做空：1R=10，(110-100)*-1/10 = -1.0R
    assert abs(float(row["net_r"]) + 1.0) < 1e-6
    st.close()


@pytest.mark.asyncio
async def test_multiple_fills_use_qty_weighted_price(tmp_path):
    st = _mk(tmp_path, [_row("t1", order=100.0, stop=90.0)])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, priced=False)
    fills = [{"ts": BAR + 61000, "side": "SELL", "qty": 3.0, "price": 110.0},
             {"ts": BAR + 62000, "side": "SELL", "qty": 1.0, "price": 106.0}]
    out = await _engine()._heal_unpriced_exits(_Stub(st, fills))
    assert out["healed"] == 1, out
    # 加权 = (3*110 + 1*106)/4 = 109
    assert abs(float(st.get("t1")["exit_price"]) - 109.0) < 1e-9
    st.close()


# ---------------------------------------------------------------- 不许编价
@pytest.mark.asyncio
async def test_no_fill_does_not_fabricate(tmp_path):
    st = _mk(tmp_path, [_row("t1")])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, note="价未知", priced=False)
    out = await _engine()._heal_unpriced_exits(_Stub(st, []))
    assert out["healed"] == 0
    row = st.get("t1")
    assert float(row["exit_price"]) == 0.0
    assert int(row["priced"]) == 0
    st.close()


@pytest.mark.asyncio
async def test_fill_outside_window_does_not_fabricate(tmp_path):
    st = _mk(tmp_path, [_row("t1")])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, priced=False)
    # 差 5 分钟 > ±3 分钟窗口
    fills = [{"ts": BAR + 360000, "side": "SELL", "qty": 1.0, "price": 110.0}]
    out = await _engine()._heal_unpriced_exits(_Stub(st, fills))
    assert out["healed"] == 0
    assert float(st.get("t1")["exit_price"]) == 0.0
    st.close()


@pytest.mark.asyncio
async def test_wrong_side_not_matched(tmp_path):
    st = _mk(tmp_path, [_row("t1", direction="up")])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, priced=False)
    # 做多是卖出平仓；给一笔同向 BUY 不该被当成平仓
    fills = [{"ts": BAR + 61000, "side": "BUY", "qty": 1.0, "price": 110.0}]
    out = await _engine()._heal_unpriced_exits(_Stub(st, fills))
    assert out["healed"] == 0
    assert float(st.get("t1")["exit_price"]) == 0.0
    st.close()


@pytest.mark.asyncio
async def test_sentinel_exit_ts_is_skipped(tmp_path):
    st = _mk(tmp_path, [_row("t1")])
    st.set_fill("t1", BAR, 100.0)
    # 遗留行：exit_ts≈0（连什么时候平的都不知道）
    st.set_exit("t1", 0, 0.0, 0.0, priced=False)
    fills = [{"ts": 0, "side": "SELL", "qty": 1.0, "price": 110.0}]
    out = await _engine()._heal_unpriced_exits(_Stub(st, fills))
    assert out["healed"] == 0
    assert out["skipped"] == 1, out
    assert float(st.get("t1")["exit_price"]) == 0.0
    st.close()


@pytest.mark.asyncio
async def test_missing_stop_is_not_priced(tmp_path):
    st = _mk(tmp_path, [_row("t1", order=100.0, stop=0.0)])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, priced=False)
    fills = [{"ts": BAR + 61000, "side": "SELL", "qty": 1.0, "price": 110.0}]
    out = await _engine()._heal_unpriced_exits(_Stub(st, fills))
    # 没有止损就量不出 R —— 宁可"量不了"，也不写一个假的 0
    assert out["healed"] == 0
    assert int(st.get("t1")["priced"]) == 0
    st.close()


@pytest.mark.asyncio
async def test_throttle_skips_second_call(tmp_path):
    st = _mk(tmp_path, [_row("t1")])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, priced=False)
    fills = [{"ts": BAR + 61000, "side": "SELL", "qty": 1.0, "price": 110.0}]
    eng = _Stub(st, fills)
    E = _engine()
    first = await E._heal_unpriced_exits(eng)
    assert first["healed"] == 1, first
    second = await E._heal_unpriced_exits(eng)
    assert second["healed"] == 0 and second["checked"] == 0, second
    st.close()


@pytest.mark.asyncio
async def test_user_trades_failure_does_not_raise(tmp_path):
    st = _mk(tmp_path, [_row("t1")])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, priced=False)
    out = await _engine()._heal_unpriced_exits(_Stub(st, boom=True))
    assert out["healed"] == 0
    assert float(st.get("t1")["exit_price"]) == 0.0
    st.close()


# ---------------------------------------------------------------- 可观测性
@pytest.mark.asyncio
async def test_no_result_is_still_logged(tmp_path, caplog):
    """补不上也必须留一句 —— 静默返回会让"没接线"和"确认无解"分不开。"""
    import logging
    st = _mk(tmp_path, [_row("t1")])
    st.set_fill("t1", BAR, 100.0)
    st.set_exit("t1", BAR + 60000, 0.0, 0.0, priced=False)
    eng = _Stub(st, [])          # 流水里没有对应成交
    with caplog.at_level(logging.INFO, logger="ai_trader.trading.engine"):
        out = await _engine()._heal_unpriced_exits(eng)
    assert out["healed"] == 0
    assert any("未定价出场自愈" in (r.message or "") for r in caplog.records), \
        [r.message for r in caplog.records]
    st.close()


def test_cancelled_and_expired_are_not_unpriced_closed(tmp_path):
    """作废计划天然没有出场价 —— 不许被当成"未定价已平仓"。

    生产实证：第一版用 TERMINAL_STATES 过滤，作废行按 bar_ts 倒序把
    LIMIT 40 占满，真正的 23 条已平仓一条都进不来，自愈每轮空转且静默。
    """
    st = _mk(tmp_path, [_row("c1", state="CANCELLED"),
                        _row("c2", state="EXPIRED"),
                        _row("c3", state="INVALIDATED"),
                        _row("ok", state="CLOSED_TP")])
    for tid in ("c1", "c2", "c3", "ok"):
        st.set_exit(tid, BAR + 60000, 0.0, 0.0, priced=False)
    got = [r["thesis_id"] for r in st.unpriced_closed(40)]
    assert got == ["ok"], got
    st.close()
