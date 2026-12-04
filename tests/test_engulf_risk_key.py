# -*- coding: utf-8 -*-
"""反包K 的**专属风险预算键**（`sizing.risk_pct_engulf`）。

为什么需要这个键（而不是直接用 `sizing.risk_pct`）
--------------------------------------------------

`_pending_size` 是所有挂单形态共用的定仓入口，`sizing.risk_pct` 也是共用的。
反包K 按用户 2026-11-26 裁决要 20U 风险（本金 100U → 20%），而三引线/倒V/
EMA 拒绝 三条形态仍在 8.0 上**实盘**跑。

实测把共用键从 8.0 抬到 20.0 的副作用（本金 100U、杠杆上限 55×、兜底 0.03）：

    | 止损%  | 8% 手数 | 20% 手数 | 倍数  | 严重性 |
    |--------|---------|----------|-------|--------|
    | 0.30   | 0.0350  | 0（拒单）| —     | 由能开变拒单 |
    | 0.50   | 0.0300  | 0.0570   | 1.90× | **敞口放大近一倍** |
    | 0.80   | 0.0300  | 0.0370   | 1.23× | 放大 |
    | 1.547  | 0.0200  | 0.0200   | 1.00× | 不变（三引线实况）|

所以反包K 必须走独立键。这些测试钉的就是「两条路互不串门」。
"""
from __future__ import annotations

import io
import os
import types

import pytest

from ai_trader.trading import engine as ENG
from ai_trader.trading import engulf as E

KIND_3 = "上涨三引线假突破限价单"


def _engine(*, risk_pct=8.0, engulf_pct=0.0, lev=55.0, capital=100.0):
    params = {
        "sizing.capital": capital,
        "sizing.risk_pct": risk_pct,
        "sizing.leverage": lev,
        "sizing.margin_cap_pct": 100.0,
    }
    if engulf_pct is not None:
        params["sizing.risk_pct_engulf"] = engulf_pct
    return types.SimpleNamespace(
        _sizing_params=lambda: dict(params),
        _qty_step=lambda: 0.001,
        _min_notional=lambda: 5.0)


def _size(st, stop_pct, kind, entry=60880.8):
    stop = entry * (1.0 + stop_pct / 100.0)
    ctx = {"kind": kind}
    qty, why = ENG.DecisionEngine._pending_size(
        st, entry, stop, "LIMIT", risk_scale=1.0, min_qty=0.0, out=ctx)
    return qty, why, ctx


class TestEngulfOwnRiskKey:
    def test_反包用专属键(self):
        """专属键 20% → 反包按 20U 预算定仓（不钉手数，钉"风险用满 20U"）。"""
        from ai_trader.trading.pending_plan import PendingParams, round_trip_costs
        entry = 60880.8
        st = _engine(risk_pct=8.0, engulf_pct=20.0)
        qty, why, ctx = _size(st, 0.60, E.KIND_ENGULF)
        assert qty > 0, why
        # 实际风险 = 手数 × (止损距离 + 往返成本)，必须用满 20U 预算
        _cw, cost_pts = round_trip_costs(entry, "LIMIT", PendingParams())
        risk = qty * (entry * 0.0060 + cost_pts)
        assert risk == pytest.approx(20.0, rel=0.10), (
            "反包应把 20U 预算用满，实际 %.2fU（手数 %.4f）" % (risk, qty))

    def test_三引线不受专属键影响(self):
        """★★ 这是本条改动的**全部意义**：老形态必须还在 8U 上跑。

        同一个引擎实例、同一个止损，反包和三引线拿到的风险预算不同。
        """
        st = _engine(risk_pct=8.0, engulf_pct=20.0)
        q_e, _, _ = _size(st, 0.60, E.KIND_ENGULF)
        q_3, why_3, _ = _size(st, 0.60, KIND_3)
        assert q_3 > 0, why_3
        assert q_e > q_3, (
            "反包 20U 预算应比三引线 8U 更大：反包 %.4f vs 三引线 %.4f"
            % (q_e, q_3))

    def test_专属键为0时回落共用键(self):
        """0 = 未设置 → 沿用 `sizing.risk_pct`（与改动前逐字一致）。"""
        st0 = _engine(risk_pct=8.0, engulf_pct=0.0)
        st_none = _engine(risk_pct=8.0, engulf_pct=None)
        st_3 = _engine(risk_pct=8.0, engulf_pct=0.0)
        a, _, _ = _size(st0, 0.60, E.KIND_ENGULF)
        b, _, _ = _size(st_none, 0.60, E.KIND_ENGULF)
        c, _, _ = _size(st_3, 0.60, KIND_3)
        assert a == pytest.approx(c), "反包在 0 时应与三引线同预算"
        assert b == pytest.approx(c), "缺这个键时必须等价于 0（回落）"

    def test_专属键只在反包路径生效(self):
        """★ 即使给了专属键，非反包形态也必须读共用键。

        实现上靠 `_allow_shrink`（= kind 是反包）做门。若哪天有人把它
        改成"有专属键就用"，三条形态会静默改用反包的风险预算。
        """
        st = _engine(risk_pct=8.0, engulf_pct=20.0)
        _, _, ctx = _size(st, 0.60, KIND_3)
        # 三引线 8U 预算、0.60% 止损、55x → 风险应远小于 20U
        assert ctx.get("risk_usd", 0.0) < 12.0, (
            "三引线拿到了反包的风险预算：%r" % (ctx.get("risk_usd"),))

    def test_专属键存在时反包仍可压风险(self):
        """专属键 + 窄止损 → 装不下时压风险而不是拒单（方案甲-2）。

        ★★ 2026-12-04 修口径：原来这条靠 `lev=55.0` 制造「装不下」。
           杠杆上限已被用户裁决去掉（改为交易所物理上限 125），
           所以「装不下」现在**只能**由保证金本身造成 —— 于是判据改成
           「实际承担的风险严格小于风险预算」，而不是写死一个 20.0
           （那个数是旧上限 55 的副产品，上限一变它就变成假断言）。
        """
        capital, pct = 114.0, 20.0
        budget = capital * pct / 100.0
        st = _engine(risk_pct=8.0, engulf_pct=pct, capital=capital)
        qty, why, ctx = _size(st, 0.20, E.KIND_ENGULF)
        assert qty > 0, why
        risk = float(ctx.get("risk_usd", 0.0))
        assert 0.0 < risk < budget - 1e-6, (
            "保证金装不下 20%% 预算时应当**压风险**：实测承担 %.2fU，"
            "预算 %.2fU（相等或超额都说明压风险失效）" % (risk, budget))


class TestSettingsKey:
    """配置键本身：默认值、校验、以及 `apply_to` 是否写进 cfg。"""

    def _store(self, tmp_path):
        from ai_trader.settings import SettingsStore
        return SettingsStore(str(tmp_path / "settings.db"))

    def test_默认是0即未设置(self, tmp_path):
        s = self._store(tmp_path)
        assert s.risk_pct_engulf() == 0.0
        s.close()

    def test_可写可读(self, tmp_path):
        s = self._store(tmp_path)
        s.set_risk_pct_engulf(20.0)
        assert s.risk_pct_engulf() == pytest.approx(20.0)
        s.close()

    def test_拒绝非法值(self, tmp_path):
        s = self._store(tmp_path)
        for bad in (-1, 101, float("nan"), float("inf")):
            with pytest.raises(ValueError):
                s.set_risk_pct_engulf(bad)
        s.close()

    def test_apply_to写进TradingCfg(self, tmp_path):
        s = self._store(tmp_path)
        s.set_risk_pct_engulf(20.0)
        cfg = types.SimpleNamespace()
        s.apply_to(cfg)
        assert cfg.risk_pct_engulf == pytest.approx(20.0)
        s.close()

    def test_不污染sizing三元组(self, tmp_path):
        """★ `sizing()` 被 Web 预览/校验共同依赖，不许被这个新键撑大。"""
        s = self._store(tmp_path)
        s.set_risk_pct_engulf(20.0)
        assert len(s.sizing()) == 3
        assert "sizing.risk_pct_engulf" not in s.sizing()
        s.close()


def test_引擎参数快照带上专属键():
    """`_sizing_params()` 必须把它带下去，否则 `_pending_size` 永远读不到。"""
    st = types.SimpleNamespace(tcfg=types.SimpleNamespace(
        paper_balance=100.0, risk_pct=8.0, max_leverage=55.0,
        risk_pct_engulf=20.0))
    snap = ENG.DecisionEngine._sizing_params(st)
    assert snap["sizing.risk_pct_engulf"] == pytest.approx(20.0)


def test_旧配置缺字段时退化成0():
    """`TradingCfg` 是可替换对象；缺字段必须退化成"沿用共用键"，不能抛。"""
    st = types.SimpleNamespace(tcfg=types.SimpleNamespace(
        paper_balance=100.0, risk_pct=8.0, max_leverage=55.0))
    snap = ENG.DecisionEngine._sizing_params(st)
    assert snap["sizing.risk_pct_engulf"] == 0.0


def test_config默认值存在():
    from ai_trader.config import TradingCfg
    assert TradingCfg().risk_pct_engulf == 0.0
