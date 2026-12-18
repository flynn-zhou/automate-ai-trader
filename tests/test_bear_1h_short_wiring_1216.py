# -*- coding: utf-8 -*-
"""「熊市1h反弹ema200做空」的**生产接线**守门测试（2026-12-16）。

钉住：
  1. 登记齐：kind 单一来源、独立通道双闸、公共止盈豁免、连亏阈值、不进 KINDS；
  2. plan_source：只在 1h 收盘那一根（:45）判；事件 + 门控 → 一条
     SELL LIMIT @ 事件 1h 收盘价、止损 = 事件止损、target=0、family=reversal、
     claim_ts = 最后一根 15m 的 ts；非整点不产单；门控关不产单；计数留痕；
  3. to_thesis：horizon_min / stale_distance **置 0**（别的策略的 90 分钟 / stale
     衰减套到这条上会静默改掉出场）；
  4. thesis 状态机：LIMIT 成交（下一根 15m high ≥ 挂单价）→ 30m 放量（≥ 前 48 个
     30m 桶最大量）在该 30m 收盘平，reason=bear_vol_spike；不放量不触发；
     止损（15m high ≥ stop）按 stop 平；没有 90 分钟过期。
"""
from __future__ import annotations

import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import bear_1h_short as B  # noqa: E402
from ai_trader.trading import pending_plan as P  # noqa: E402
from ai_trader.trading import policy as POL  # noqa: E402
from ai_trader.trading import plan_source as PS  # noqa: E402
from ai_trader.trading import thesis as T  # noqa: E402

HOUR = 3_600_000
Q15 = 900_000


# ---------------------------------------------------------------- 合成 1h（复用纯模块测试的形状）
def _base_closes():
    closes = [100.0 + 60.0 * k / 119.0 for k in range(120)]
    closes += [160.0 - 60.0 * k / 450.0 for k in range(1, 451)]
    return closes


def _touch_tuples():
    closes = _base_closes()
    bars = P._Bar_ts = None  # noqa
    def to1h(cl):
        out = []
        for i, c in enumerate(cl):
            o = cl[i - 1] if i > 0 else c
            out.append((i * HOUR, o, max(o, c), min(o, c), c))
        return out
    d = B.prep_1h(to1h(closes))
    e200 = d["e200"][-1]
    c0 = closes[-1]
    for k in range(1, 31):
        closes.append(c0 + (e200 * 0.97 - c0) * k / 30.0)
    d = B.prep_1h(to1h(closes))
    i = len(closes)
    lvl = d["e200"][-1]
    closes.append(lvl * 0.985)
    closes.append(closes[-1] * 0.99)
    t = to1h(closes)
    ts, o, h, l, c = t[i]
    t[i] = (ts, o, max(h, lvl * 1.005), l, c)
    return t


def _ctx_from_1h(t1h):
    """把最后一根 1h 拆成 4 根 15m（b1h 只给前面的历史，当前 1h 由 15m 现拼）。"""
    ts, o, h, l, c = t1h[-1]
    b15 = [
        P._Bar(ts, o, h, o, o),
        P._Bar(ts + Q15, o, o, o, o),
        P._Bar(ts + 2 * Q15, o, o, o, o),
        P._Bar(ts + 3 * Q15, o, h, o, c),
    ]
    b1h = [P._Bar(*x) for x in t1h[:-1]]
    # ★ 2026-12-17：必须用**真实** PlanContext（此前用 SimpleNamespace 伪造
    #   bars_1h 属性，把「PlanContext 没有 bars_1h」这个 bug 整个盖住了 ——
    #   生产里 getattr(ctx, "bars_1h", ()) 恒为 ()，新策略每轮 :no_bars）。
    return P.PlanContext(bars15=b15, book=T.LineBook(), bars_1h=b1h)


def test_plan_context_exposes_bars_1h_property():
    """2026-12-17 修复：PlanContext 必须有公开的 `bars_1h`（= `_h1`）。

    事故：plan_source 读 `getattr(ctx, "bars_1h", ())`，而 PlanContext 只有 `_h1`
    → 恒为 () → 新策略上线后每轮 `:no_bars`、0 次真实扫描。
    """
    t1h = _touch_tuples()
    ctx = _ctx_from_1h(t1h)
    assert isinstance(ctx, P.PlanContext)
    assert len(ctx.bars_1h) == len(t1h) - 1
    assert [int(b.ts) for b in ctx.bars_1h] == [int(x[0]) for x in t1h[:-1]]
    assert ctx.bars_1h is ctx._h1, "bars_1h 必须就是 _h1 这份存储（不是拷贝）"


def test_plan_source_no_bars_when_1h_empty(monkeypatch):
    """1h 序列为空 → `:no_bars`（防回归：这个计数是「没数据」的唯一痕迹）。"""
    t1h = _touch_tuples()
    ctx = _ctx_from_1h(t1h)
    ctx.set_bars_1h([])
    monkeypatch.setattr(B, "gate_open", lambda *a, **k: (True, -0.40))
    plans, stats = PS.PlanSource._bear_1h_short_plans(types.SimpleNamespace(), ctx)
    assert plans == []
    assert stats.get("%s:no_bars" % B.KIND) == 1


# ---------------------------------------------------------------- 1. 登记
def test_wiring_registered():
    K = B.KIND
    assert P.KIND_BEAR_1H_SHORT == K == T.BEAR_1H_SHORT_KIND
    assert P.BEAR_1H_SHORT_ENABLED is True
    assert K in P.STANDALONE_KINDS
    assert P.standalone_enabled(K) is True
    assert P.standalone_enabled("不存在的形态") is False
    assert K not in P.KINDS and K not in P.ENABLED_KINDS
    assert P.POSITION_MULT[K] == 1.0
    # 公共止盈豁免：走 KIND_POLICY_EXTRA，被 == 钉死的两个常量一字不动
    assert POL.is_public_tp_exempt(K) is True
    assert POL.is_public_tp_exempt(P.KIND_CHAN_PB) is True
    assert POL.is_public_tp_exempt(P.KIND_WICKS) is False
    assert POL.PUBLIC_TP_EXEMPT_KINDS == frozenset({P.KIND_MPIN})
    assert POL.CONSECUTIVE_LOSS_PAUSE_OVERRIDE == {P.KIND_MPIN: 8}
    assert POL.consecutive_loss_pause(K, 3) == 8


# ---------------------------------------------------------------- 2. plan_source
def test_plan_source_emits_at_hour_close(monkeypatch):
    t1h = _touch_tuples()
    ctx = _ctx_from_1h(t1h)
    # 门控逻辑本身由纯模块测试钉住；这里只测接线（事件 + 门控放行 → 计划字段）
    monkeypatch.setattr(B, "gate_open", lambda *a, **k: (True, -0.40))
    ps = types.SimpleNamespace()  # 只借用未绑定方法
    plans, stats = PS.PlanSource._bear_1h_short_plans(ps, ctx)
    assert len(plans) == 1, stats
    pl = plans[0]
    last_ts = int(ctx.bars15[-1].ts)          # = 1h 开盘 + 45min
    assert pl.kind == B.KIND
    assert pl.direction == P.DOWN
    assert pl.order_type == T.ORDER_LIMIT
    assert pl.claim_ts == last_ts and pl.bar_ts == last_ts
    assert pl.bar_index == len(ctx.bars15) - 1
    assert pl.bar_space == "15m"
    assert pl.order_price == pytest.approx(t1h[-1][4])     # 事件 1h 收盘价
    assert pl.stop_price > pl.order_price
    sig = B.detect_events(t1h)[0]
    assert pl.stop_price == pytest.approx(sig["stop"])
    assert pl.target_price == 0.0
    assert pl.family == T.FAMILY_REVERSAL
    assert pl.evidence["gate_ok"] is True
    assert pl.evidence["detector"] == "bear_1h_short.evaluate"
    assert stats.get("%s:产出" % B.KIND) == 1
    assert stats.get("%s:信号" % B.KIND) == 1


def test_plan_source_no_plan_off_hour_close(monkeypatch):
    t1h = _touch_tuples()
    ctx = _ctx_from_1h(t1h)
    monkeypatch.setattr(B, "gate_open", lambda *a, **k: (True, -0.40))
    # 最后一根 15m 不是 :45（挪到 :30）→ 不是 1h 收盘 → 不产单
    for b in ctx.bars15:
        b.ts -= Q15
    plans, stats = PS.PlanSource._bear_1h_short_plans(types.SimpleNamespace(), ctx)
    assert plans == []
    assert stats.get("%s:非整点收盘" % B.KIND) == 1


def test_plan_source_gate_closed_no_plan(monkeypatch):
    t1h = _touch_tuples()
    ctx = _ctx_from_1h(t1h)
    monkeypatch.setattr(B, "gate_open", lambda *a, **k: (False, -0.10))
    plans, stats = PS.PlanSource._bear_1h_short_plans(types.SimpleNamespace(), ctx)
    assert plans == []
    assert stats.get("%s:门控关闭" % B.KIND) == 1


def test_plan_source_disabled_no_plan(monkeypatch):
    t1h = _touch_tuples()
    ctx = _ctx_from_1h(t1h)
    monkeypatch.setattr(P, "BEAR_1H_SHORT_ENABLED", False)
    plans, stats = PS.PlanSource._bear_1h_short_plans(types.SimpleNamespace(), ctx)
    assert plans == []
    assert stats.get("%s:未启用" % B.KIND) == 1


# ---------------------------------------------------------------- 3. to_thesis
def test_to_thesis_zeroes_horizon_and_stale(monkeypatch):
    t1h = _touch_tuples()
    ctx = _ctx_from_1h(t1h)
    monkeypatch.setattr(B, "gate_open", lambda *a, **k: (True, -0.40))
    pl = PS.PlanSource._bear_1h_short_plans(types.SimpleNamespace(), ctx)[0][0]
    th = P.to_thesis(pl)
    assert th.kind == B.KIND
    assert th.horizon_min == 0 and th.horizon_bars == 0
    assert th.stale_distance == 0.0
    assert th.family == T.FAMILY_REVERSAL
    assert th.target_price == 0.0
    assert th.order_type == T.ORDER_LIMIT
    assert th.stop_price == pytest.approx(pl.stop_price)
    # 别的 kind 的默认 90 分钟没有被改掉
    assert P.PendingParams().horizon_min == 90


# ---------------------------------------------------------------- 4. 状态机
def _flat15(n=130, v=10.0, base_ts=0):
    return [P._Bar(base_ts + k * Q15, 100.0, 100.0, 100.0, 100.0, v)
            for k in range(n)]


def _bear_thesis(order_price=100.0, stop_price=105.0):
    return T.Thesis(thesis_id="bear-test", kind=B.KIND, direction=T.DOWN,
                    order_price=order_price, stop_price=stop_price,
                    target_price=0.0, order_type=T.ORDER_LIMIT,
                    family=T.FAMILY_REVERSAL, horizon_min=0)


def _claim_at(i):
    def _c(i2, bars, book):
        return (i2 == i), {}
    return _c


def test_thesis_limit_fill_then_vol_exit():
    bars = _flat15(130, v=10.0)
    # 第 101 根（ts=101*15m，奇数 → 是 30m 桶的第二根）：上影摸到挂单价 100.0 → 成交
    bars[101] = P._Bar(101 * Q15, 100.0, 100.5, 99.5, 100.0, 10.0)
    # 第 103 根是 [102,103] 这个 30m 桶的第二根：两根量 50+50=100 > 历史最大 20
    bars[102] = P._Bar(102 * Q15, 100.0, 100.2, 99.8, 100.0, 50.0)
    bars[103] = P._Bar(103 * Q15, 100.0, 100.2, 99.8, 99.9, 50.0)
    th = _bear_thesis()
    res = T.run(th, bars, T.LineBook(), claim=_claim_at(100))
    assert res.states() == ["EXPECTED", "ARMED", "FILLED", "CLOSED_THESIS"]
    rs = "".join(res.reasons())
    assert "30m 放量" in rs, rs
    assert "99.90" in rs, rs


def test_thesis_no_vol_no_exit_then_stop():
    bars = _flat15(130, v=10.0)
    bars[101] = P._Bar(101 * Q15, 100.0, 100.5, 99.5, 100.0, 2.0)  # 成交
    # 成交后的桶量都很小（4 < 历史最大 20）→ 放量出场永不触发
    for k in range(100, 130):
        if k not in (101, 110):
            bars[k] = P._Bar(k * Q15, 100.0, 100.0, 100.0, 100.0, 2.0)
    # 第 110 根上影打到止损 105（桶量 2+2=4 < 20 → 先到止损）
    bars[110] = P._Bar(110 * Q15, 100.0, 105.5, 100.0, 100.0, 2.0)
    th = _bear_thesis()
    res = T.run(th, bars, T.LineBook(), claim=_claim_at(100))
    assert res.terminal is True
    rs = "".join(res.reasons())
    assert "30m 放量" not in rs, rs
    assert "105.00" in rs, rs


def test_vol_exit_skips_bucket_containing_fill():
    """★ 2026-12-16 回归（增强 Bug 审查）：成交根在 30m 桶的第一根（:00/:30）时，
    成交根所在的桶**不参与**放量判定（桶量含成交根的量 → 会提前误触发放量出场）。
    口径：桶起点 ts0 > fill_15m_ts（与 docstring + 研究 bi0+1 一致）。"""
    bars = _flat15(130, v=10.0)
    # claim 在第 99 根（奇数），第 100 根（偶数 = 30m 桶第一根）上影摸到挂单价 → 成交
    bars[100] = P._Bar(100 * Q15, 100.0, 100.5, 99.5, 100.0, 10.0)
    # 成交桶 [100,101] 量 = 10 + 60 = 70（≥ 历史最大 20）—— 但含成交根，**不许触发**
    bars[101] = P._Bar(101 * Q15, 100.0, 100.2, 99.8, 100.0, 60.0)
    # 下一个桶 [102,103] 量 = 50 + 50 = 100 ≥ 历史最大 70 → 在第 103 根收盘平
    bars[102] = P._Bar(102 * Q15, 100.0, 100.2, 99.8, 100.0, 50.0)
    bars[103] = P._Bar(103 * Q15, 100.0, 100.2, 99.8, 100.0, 50.0)
    bars[103] = P._Bar(103 * Q15, 100.0, 100.2, 99.8, 99.3, 50.0)
    th = _bear_thesis()
    res = T.run(th, bars, T.LineBook(), claim=_claim_at(99))
    assert res.states() == ["EXPECTED", "ARMED", "FILLED", "CLOSED_THESIS"], res.states()
    rs = "".join(res.reasons())
    assert "30m 放量" in rs, rs
    assert "99.30" in rs, ("成交桶被误判成放量桶（应排除）：%s" % rs)
    # 直接对纯函数钉一次：成交在桶第一根 → 该桶第二根 i=101 不触发
    assert T._bear_vol_exit(bars, 101, 100 * Q15) is None
    assert T._bear_vol_exit(bars, 103, 100 * Q15) is not None


def test_thesis_volume_threshold_not_met():
    """桶量没到历史最大值 → 不平仓，一直拿到数据末尾（停在 FILLED，terminal=False）。"""
    bars = _flat15(130, v=10.0)
    bars[101] = P._Bar(101 * Q15, 100.0, 100.5, 99.5, 100.0, 2.0)  # 成交
    for k in range(100, 130):
        if k != 101:
            bars[k] = P._Bar(k * Q15, 100.0, 100.0, 100.0, 100.0, 2.0)
    bars[102] = P._Bar(102 * Q15, 100.0, 100.0, 100.0, 100.0, 8.0)   # 桶量 10 < 20
    bars[103] = P._Bar(103 * Q15, 100.0, 100.2, 99.8, 100.0, 2.0)
    th = _bear_thesis()
    res = T.run(th, bars, T.LineBook(), claim=_claim_at(100))
    assert "30m 放量" not in "".join(res.reasons())
    assert res.terminal is False
