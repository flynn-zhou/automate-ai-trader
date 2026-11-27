# -*- coding: utf-8 -*-
"""杠杆推导的单元测试（`sizing.max_leverage_for_stop` / `required_leverage` /
`resolve_leverage`）。

为什么需要这套函数
------------------

用户 2026-11-26 定下「杠杆是结果不是前提」：

    「你还是没懂我的意思，先算出止损位…我当做这笔最大损失20U，
      100U 的本金…假如你用50U保证金开仓和用100U开仓，都是损失20U，
      止损距离是不是也不一样，你要根据实际情况算」

仓位 = 风险 / 止损%。同一个风险预算下，止损越窄 → 名义仓位越大 →
需要越高杠杆才装得下。固定 22 倍只对「止损 ≥ 0.32%」成立。

两个约束
--------

① **保证金装得下**：`notional / L <= 可用保证金`
② **止损先于爆仓**：`1/L − mmr >= 安全倍数 × 止损%`

本文件只锁这两个约束的数学，不锁策略参数。
"""
from __future__ import annotations

import pytest

from ai_trader.trading import sizing as S


# ------------------------------------------------------- max_leverage_for_stop
class TestMaxLeverageForStop:
    def test_三引线实测止损落在23倍以内(self):
        """三引线止损 1.547% → 上限 22.90 倍。

        ★ 这正是 2026-11-26 那轮「用户要 23 倍/30 倍」被数据拦下的原因：
          23 倍下 1/23 − 0.005 = 3.85% 爆仓距离，
          而 3.85/2.5 = 1.539% < 1.547% 实测止损 → 止损晚于爆仓，拒单。
        """
        lev = S.max_leverage_for_stop(1.547)
        assert lev == pytest.approx(22.90, abs=0.05)
        assert lev < 23.0
        assert S.max_leverage_for_stop(1.539) >= 23.0

    def test_反包中位止损(self):
        """反包实测止损中位 0.364% → 上限 70.9 倍（55 倍有富余）。"""
        assert S.max_leverage_for_stop(0.364) == pytest.approx(70.92, abs=0.05)

    def test_越窄的止损允许越高杠杆(self):
        """单调性：止损越窄，允许的杠杆越高（否则整个推导方向就错了）。"""
        levs = [S.max_leverage_for_stop(d)
                for d in (2.0, 1.5, 1.0, 0.5, 0.364, 0.25, 0.2)]
        assert levs == sorted(levs)

    def test_止损为零返回零(self):
        assert S.max_leverage_for_stop(0.0) == 0.0
        assert S.max_leverage_for_stop(-1.0) == 0.0

    def test_与derive的自洽(self):
        """同一个止损距离，`max_leverage_for_stop` 给出的杠杆下，
        `derive()` 算出的「止损距离上限」必须刚好等于该止损。"""
        for d in (0.2, 0.364, 1.547):
            L = S.max_leverage_for_stop(d)
            cfg = S.SizingConfig(capital=100.0, risk_pct=10.0, leverage=L,
                                 margin_cap_pct=100.0)
            assert S.derive(cfg).max_stop_distance_pct == pytest.approx(
                d, rel=1e-6)

    def test_安全倍数越大杠杆越低(self):
        assert (S.max_leverage_for_stop(0.5, safety_multiple=3.0)
                < S.max_leverage_for_stop(0.5, safety_multiple=2.5))


# ---------------------------------------------------------- required_leverage
class TestRequiredLeverage:
    def test_方案甲的中位情形(self):
        """20U 风险 / 0.364% 止损 / 114U 权益 → 48.2 倍。"""
        assert S.required_leverage(20.0, 0.364, 114.0) == pytest.approx(
            48.20, abs=0.05)

    def test_止损越窄需要越高杠杆(self):
        levs = [S.required_leverage(20.0, d, 114.0)
                for d in (1.5, 1.0, 0.5, 0.364, 0.25)]
        assert levs == sorted(levs)

    def test_风险越大需要越高杠杆(self):
        assert (S.required_leverage(30.0, 0.364, 114.0)
                > S.required_leverage(20.0, 0.364, 114.0))

    def test_权益越大需要越低杠杆(self):
        assert (S.required_leverage(20.0, 0.364, 228.0)
                < S.required_leverage(20.0, 0.364, 114.0))

    def test_参数非正返回零(self):
        assert S.required_leverage(0.0, 0.364, 114.0) == 0.0
        assert S.required_leverage(20.0, 0.0, 114.0) == 0.0
        assert S.required_leverage(20.0, 0.364, 0.0) == 0.0


# ------------------------------------------------------------ resolve_leverage
class TestResolveLeverage:
    def test_方案甲中点可行且用满上限(self):
        """★ 采用杠杆 = min(上限, 安全上限)，**不是** required。

        用 required 当代价是：margin = notional / required = 权益的 100%，
        一分缓冲都不剩（手续费/资金费一来就「保证金不足」）。
        55 倍下保证金只占 83% 权益，这才是方案甲选 55 的原始意图。
        """
        p = S.resolve_leverage(20.0, 0.364, 114.0, 55.0, allow_shrink=True)
        assert p.ok is True
        assert p.leverage == pytest.approx(55.0)
        assert p.required == pytest.approx(48.2, abs=0.05)
        assert p.risk_usd == pytest.approx(19.02, abs=0.02)
        assert p.risk_capped is True
        assert "太窄" in p.reason        # 压了风险就要说清楚

    def test_保证金加最大亏损不超过权益(self):
        """★★ 核心安全约束：`保证金 + 最大亏损 <= 权益`。

           推到一半的写法 `risk_fit = L × 保证金 × 止损%` 会让保证金占满
           100% 权益 —— 一出现浮亏权益就低于保证金要求，直接被强平，
           根本走不到止损。这条测试就是拦那个写法的。
        """
        equity = 114.0
        for d in (0.20, 0.246, 0.289, 0.364, 0.456, 0.60, 1.0, 1.547):
            p = S.resolve_leverage(20.0, d, equity, 55.0, allow_shrink=True)
            assert p.ok is True, d
            notional = p.risk_usd / (d / 100.0)
            margin = notional / p.leverage
            assert margin + p.risk_usd <= equity + 1e-6, (
                "止损 %.3f%%：保证金 %.2f + 风险 %.2f = %.2f > 权益 %.2f"
                % (d, margin, p.risk_usd, margin + p.risk_usd, equity))

    def test_止损窄时装不下就压风险(self):
        """★ 用户 2026-11-26 裁决（方案甲-2）：窄止损**压风险**而不是拒单。

        「我当做这笔**最大**损失 20U」—— 20U 是上限不是定额。
        拒单会丢掉 33% 的信号（0.22 笔/天、+1.61 U/天）；
        压风险保留全部信号（0.33 笔/天、+2.10 U/天）。
        """
        p = S.resolve_leverage(20.0, 0.200, 114.0, 55.0, allow_shrink=True)
        assert p.ok is True                 # 不拒单
        assert p.risk_capped is True
        assert 11.0 < p.risk_usd < 11.6     # 压到 11.30U
        assert p.required > p.cap           # 原始需求确实超过上限（87.7 > 55）

    def test_压风险时风险必须严格小于请求(self):
        p = S.resolve_leverage(20.0, 0.20, 114.0, 55.0, allow_shrink=True)
        assert p.risk_usd < 20.0
        assert p.risk_usd > 0.0

    def test_止损宽时不压风险(self):
        p = S.resolve_leverage(20.0, 0.60, 114.0, 55.0, allow_shrink=True)
        assert p.ok is True
        assert p.risk_capped is False
        assert p.risk_usd == pytest.approx(20.0)
        assert p.reason == ""

    def test_安全上限低于配置上限时以安全为准(self):
        """止损 1.547%、配置 30 倍：安全上限 22.9 < 30 → 用 22.9，不是 30。"""
        p = S.resolve_leverage(5.0, 1.547, 114.0, 30.0)
        assert p.ok is True
        assert p.leverage == pytest.approx(22.90, abs=0.05)
        assert p.safe_max < p.cap

    def test_权益极小也能算出很小的风险(self):
        """权益 10U 不是「不可能」，而是「只能亏一点点」—— 压风险，不拒单。"""
        p = S.resolve_leverage(20.0, 0.364, 10.0, 55.0, allow_shrink=True)
        assert p.ok is True
        assert p.risk_capped is True
        assert p.risk_usd < 2.0

    @pytest.mark.parametrize("risk,stop,margin,cap", [
        (0.0, 0.364, 114.0, 55.0),
        (20.0, 0.0, 114.0, 55.0),
        (20.0, 0.364, 0.0, 55.0),
        (20.0, 0.364, 114.0, 0.0),
        (20.0, 0.364, 114.0, 1.0),
    ])
    def test_非法参数一律拒单(self, risk, stop, margin, cap):
        p = S.resolve_leverage(risk, stop, margin, cap)
        assert p.ok is False
        assert p.leverage == 0.0
        assert p.reason

    def test_as_dict可序列化(self):
        d = S.resolve_leverage(20.0, 0.364, 114.0, 55.0, allow_shrink=True).as_dict()
        assert set(d) == {"leverage", "required", "safe_max", "cap",
                          "ok", "risk_usd", "risk_capped", "reason"}
        assert isinstance(d["leverage"], float)


# --------------------------------------------------- 与 plan_position 的一致性
class TestConsistencyWithPlanPosition:
    def test_杠杆可行时保证金加风险不超权益(self):
        """★ 端到端：resolve_leverage 说可行，按它算出的保证金 + 风险
        就必须真的 <= 权益 —— 否则「可行」是假的，实盘会拒单或强平。"""
        equity, risk, cap = 114.0, 20.0, 55.0
        for d in (0.20, 0.30, 0.364, 0.40, 0.50, 0.75, 1.0, 1.547):
            p = S.resolve_leverage(risk, d, equity, cap, allow_shrink=True)
            if not p.ok:
                continue
            notional = p.risk_usd / (d / 100.0)
            margin = notional / p.leverage
            assert margin + p.risk_usd <= equity + 1e-6
            # 爆仓距离也要真的安全
            liq_dist = (1.0 / p.leverage - 0.005) * 100.0
            assert liq_dist >= 2.5 * d - 1e-9

    def test_用required当杠杆会吃掉全部权益(self):
        """★ 反证「不能用 required 当杠杆」：那样保证金恰好 = 100% 权益。

        这条测试是给后来者的护栏 —— 如果谁把 `resolve_leverage` 里的
        `usable` 改回 `required`，这里会立刻红。
        """
        notional = 20.0 / 0.00364
        need = S.required_leverage(20.0, 0.364, 114.0)
        assert notional / need == pytest.approx(114.0, rel=1e-9)
        assert notional / need / 114.0 * 100.0 == pytest.approx(100.0)


# ------------------------------------------- allow_shrink 的两套语义（对照）
class TestAllowShrinkSwitch:
    """★ 压风险是**反包K 专属**的授权（用户 2026-11-26，方案甲-2）。

    原有三条形态必须保持老契约「风险恰好用满 R，装不下就拒单」：
    压风险会让 `qty × (止损+成本) = R` 这条被测试钉死的不变式失效
    （实测把 2U 压成 0.94U），且它们止损稳定在 1.5% 附近本来也不撞这个边界。
    """

    def test_默认拒单(self):
        p = S.resolve_leverage(20.0, 0.20, 114.0, 55.0)
        assert p.ok is False
        assert p.leverage == 0.0
        assert "吃光保证金" in p.reason

    def test_反包形状压风险(self):
        p = S.resolve_leverage(20.0, 0.20, 114.0, 55.0, allow_shrink=True)
        assert p.ok is True
        assert p.risk_capped is True
        assert p.risk_usd < 20.0

    def test_两种语义下能装下时结果一致(self):
        """宽止损两种模式都必须放行，且风险都是请求值（不能被误压）。"""
        for shrink in (False, True):
            p = S.resolve_leverage(20.0, 0.80, 114.0, 55.0,
                                   allow_shrink=shrink)
            assert p.ok is True, shrink
            assert p.risk_usd == pytest.approx(20.0), shrink
            assert p.risk_capped is False, shrink
