# -*- coding: utf-8 -*-
"""15m反包K 单档限价策略的单元测试。

覆盖点（对应 `ai_trader/trading/engulf.py` 与 `docs/SPEC-15m反包K策略.md`）：
  1. 形态判定 —— 尤其是**今开 == 前一根收盘**这种连续市场的常态，
     用严格不等号会漏掉，且不会报错（用户人工核对时发现的真 bug）。
  2. 三道闸：G2 振幅下限、G3 背景（ema50 之上）、G4 收盘强度（上影）。
     ★ G4 是本轮核心发现：大亏组上影中位 0.238，盈利组 0.145。
  3. 手续费倍数过滤器。
  4. 单档定价：入场 0.9×实体、止盈基数 = **振幅**（不是收盘−最低）。
  5. 风险系数 —— 单档恒 1.0，否则引擎反推出的档数会错（手数兜底跑偏）。
  6. 接线：`PlanSource.plans()` 里既有反包、又不污染原有三条形态；
     引擎把 `risk_scale` / `min_qty` 透传到 `_pending_size`。
"""
from __future__ import annotations

import types

import pytest

from ai_trader.trading import engulf as E
from ai_trader.trading import pending_plan as P
from ai_trader.trading import thesis as T

SPACE_MS = 900_000


def _bar(o, h, l, c, ts=0, v=0.0):
    return P._Bar(int(ts), float(o), float(h), float(l), float(c))


def _ctx(bars, *, ema50_ratio=0.99, no_line=False):
    """带 ema50@15m 的 PlanContext。

    Args:
        ema50_ratio: 均线 = 当根收盘 × 该系数。默认 0.99 → 价格在均线上方 1%，
            过 G3（≥0.6%）。传 1.05 则价格在均线下方 → `regime_not_up`。
        no_line: True → 空 LineBook（模拟背景线缺失 → `regime_line_missing`）。
    """
    book = T.LineBook()
    if not no_line:
        for b in bars:
            book.add({"line_key": T.TREND_SLOW_KEY, "ts": int(b.ts),
                      "line_price": float(b.c) * float(ema50_ratio),
                      "line_ready_ms": int(b.ts) + SPACE_MS})
    return P.PlanContext(bars15=bars, book=book,
                         bars_1h=[], bars_5m=[], windows=[])


def _flat(n=19, o=60000.0, h=60100.0, l=59900.0, c=60050.0):
    return [_bar(o, h, l, c, ts=i * SPACE_MS) for i in range(n)]


def _bars_ok():
    """一根必过所有闸的反包：振幅 1350 点、上影 0.037、实体 1200 点。"""
    bars = _flat()
    bars.append(_bar(60100.0, 60150.0, 59400.0, 59500.0, ts=19 * SPACE_MS))
    bars.append(_bar(59500.0, 60750.0, 59400.0, 60700.0, ts=20 * SPACE_MS))
    return bars


IDX = 20


def _bars_short_ok():
    """一根必过所有闸的**做空**反包（做多 `_bars_ok` 的严格镜像）。

    前一根阳线、当根阴线且实体吞没它：
        prev: o=59500 h=60150 l=59400 c=60100   （阳线）
        cur : o=60100 h=60750 l=59400 c=59500   （阴线，收在最低附近）
    下影 = (收 − 低)/振幅 = (59500-59400)/1350 ≈ 0.074 < 0.20 → 过 G4
    """
    bars = _flat()
    bars.append(_bar(59500.0, 60150.0, 59400.0, 60100.0, ts=19 * SPACE_MS))
    bars.append(_bar(60100.0, 60750.0, 59400.0, 59500.0, ts=20 * SPACE_MS))
    return bars


def _ctx_short(bars, *, ema50_ratio=1.01):
    """价格在背景线**下方**的 PlanContext（做空要过 G3 镜像闸）。

    ema50_ratio=1.01 → 均线 = 收盘 × 1.01 → 价格在均线下方约 1%，
    过 `dist <= -0.6%` 的做空背景闸。
    """
    return _ctx(bars, ema50_ratio=ema50_ratio)


# ---------------------------------------------------------------- 1. 形态判定
class TestEngulfing:
    def test_真实反包_今开恰好等于前收(self):
        """11-25 22:45 的真实四价：今开 57357.3 **恰好等于**前一根收盘。

        ★ 这是严格不等号（`b.o < p.c`）会漏掉的标准实体反包。
          连续市场里没有跳空时，今开 == 前收是**常态**而非例外。
        """
        prev = _bar(58156.6, 58265.0, 57320.1, 57357.3)
        cur = _bar(57357.3, 58237.1, 57256.5, 58209.6)
        assert E.is_up_engulfing(prev, cur) is True

    def test_真实反包_09点那根(self):
        """11-26 09:00：今开 60496.0 恰好等于前收 60496.0。"""
        prev = _bar(60623.9, 60631.4, 60437.9, 60496.0)
        cur = _bar(60496.0, 60784.1, 60440.0, 60766.0)
        assert E.is_up_engulfing(prev, cur) is True

    def test_真实反包_有跳空(self):
        """今开严格低于前收（跳空低开）也成立。"""
        prev = _bar(100.0, 101.0, 95.0, 96.0)
        cur = _bar(94.0, 105.0, 93.0, 104.0)
        assert E.is_up_engulfing(prev, cur) is True

    def test_上沿恰好相等也算反包(self):
        """当根收盘**恰好等于**前一根开盘 → 上沿刚好够到，算反包。

        ★ 与「今开 == 前收」是**两个独立的等号**，必须各有一条测试。
          只测下沿那一个，把上沿的 `>=` 写成 `>` 时不会有任何测试报警
          （变异测试实测存活过 —— 这就是补它的原因）。
        """
        prev = _bar(100.0, 101.0, 95.0, 96.0)      # 阴，开 100
        cur = _bar(96.0, 100.0, 95.0, 100.0)       # 阳，收 100 == 前开
        assert E.is_up_engulfing(prev, cur) is True

    def test_下沿恰好相等也算反包(self):
        """当根开盘**恰好等于**前一根收盘（= 22:45 那根的情形）。

        ★ 上沿必须**严格**吃穿（c > 前开），这样这条测试只锁下沿那个等号，
          与 `test_上沿恰好相等也算反包` 互不重叠 —— 否则一条坏了另一条
          仍然绿，掩盖问题。
        """
        prev = _bar(100.0, 101.0, 95.0, 96.0)      # 阴，收 96
        cur = _bar(96.0, 101.5, 95.0, 101.0)       # 阳，开 96 == 前收
        assert E.is_up_engulfing(prev, cur) is True

    def test_前一根不是阴线则不算(self):
        prev = _bar(96.0, 101.0, 95.0, 100.0)      # 阳
        cur = _bar(96.0, 105.0, 93.0, 104.0)
        assert E.is_up_engulfing(prev, cur) is False

    def test_当根不是阳线则不算(self):
        prev = _bar(100.0, 101.0, 95.0, 96.0)
        cur = _bar(96.0, 97.0, 90.0, 94.0)         # 阴
        assert E.is_up_engulfing(prev, cur) is False

    def test_实体没有包住前实体则不算(self):
        """上沿吃穿但下沿没包住（今开高于前收）→ 不算。"""
        prev = _bar(100.0, 101.0, 95.0, 96.0)
        cur = _bar(97.0, 102.0, 96.5, 101.0)       # 开 97 > 前收 96
        assert E.is_up_engulfing(prev, cur) is False

    def test_下沿没吃穿则不算(self):
        """下沿够低但上沿没到前开 → 不算。"""
        prev = _bar(100.0, 101.0, 95.0, 96.0)
        cur = _bar(92.0, 99.0, 91.0, 98.0)         # 收 98 < 前开 100
        assert E.is_up_engulfing(prev, cur) is False

    def test_做空镜像(self):
        prev = _bar(96.0, 101.0, 95.0, 100.0)      # 阳
        cur = _bar(100.0, 101.0, 94.0, 95.0)       # 阴，包住
        assert E.is_down_engulfing(prev, cur) is True
        assert E.is_up_engulfing(prev, cur) is False


# ---------------------------------------------------------------- 2. 度量
class TestMeasures:
    def test_振幅是最高减最低(self):
        assert E.amplitude(_bar(100.0, 130.0, 90.0, 120.0)) == pytest.approx(40.0)

    def test_上影比例(self):
        """(高 − 收) / 振幅。大亏组中位 0.238，盈利组 0.145。"""
        b = _bar(100.0, 200.0, 100.0, 180.0)       # amp 100, 上影 20
        assert E.up_shadow_ratio(b) == pytest.approx(0.20)

    def test_阴线形态的上影比例(self):
        """阴线时 (h − c) 是整根上影，值会很大 —— 但这策略只做阳线。"""
        b = _bar(200.0, 200.0, 100.0, 110.0)       # amp 100, 上影 90
        assert E.up_shadow_ratio(b) == pytest.approx(0.90)

    def test_振幅为零时上影返回1即不通过(self):
        """一字板：无法判断收盘强度 → 谨慎地当成不通过（返回 1.0）。"""
        b = _bar(100.0, 100.0, 100.0, 100.0)
        assert E.up_shadow_ratio(b) == pytest.approx(1.0)
        assert E.closed_strong_ok(b) is False

    def test_amp_ratio是相对被包线(self):
        prev = _bar(100.0, 110.0, 90.0, 95.0)      # 前振幅 20
        cur = _bar(95.0, 130.0, 90.0, 128.0)       # 当前振幅 40
        assert E.amp_ratio(prev, cur) == pytest.approx(2.0)

    def test_被包线振幅为零时返回inf(self):
        prev = _bar(100.0, 100.0, 100.0, 100.0)
        cur = _bar(100.0, 130.0, 90.0, 128.0)
        assert E.amp_ratio(prev, cur) == float("inf")
        assert E.amp_ratio_ok(prev, cur, limit=1.5) is False


# ---------------------------------------------------------------- 3. 三道闸
class TestGates:
    def test_G2振幅下限(self):
        assert E.amplitude_ok(_bar(0.0, 180.0, 0.0, 150.0)) is True    # 恰好 180
        assert E.amplitude_ok(_bar(0.0, 179.9, 0.0, 150.0)) is False

    def test_G4上影边界_恰好020通过(self):
        b = _bar(100.0, 200.0, 100.0, 180.0)       # (200-180)/100 = 0.20
        assert E.up_shadow_ratio(b) == pytest.approx(0.20)
        assert E.closed_strong_ok(b) is True

    def test_G4上影边界_02001拒绝(self):
        """★ 边界往外一点点就必须拒绝 —— 变异体把 `<=` 改成 `<` 时靠它抓。"""
        b = _bar(100.0, 200.0, 100.0, 179.999)     # 上影 0.20001
        assert E.up_shadow_ratio(b) > 0.20
        assert E.closed_strong_ok(b) is False

    def test_G4_025必须拒绝(self):
        """SPEC §8.2 的验收要求：构造 up_shadow = 0.25 的K线，断言不出单。"""
        b = _bar(100.0, 200.0, 100.0, 175.0)       # 上影 0.25
        assert E.up_shadow_ratio(b) == pytest.approx(0.25)
        assert E.closed_strong_ok(b) is False

    def test_G5默认关闭(self):
        """`MAX_AMP_RATIO = None` → 恒通过（对应 SPEC 待定 P1）。"""
        assert E.MAX_AMP_RATIO is None
        prev = _bar(100.0, 101.0, 99.0, 100.5)     # 前振幅 2
        cur = _bar(100.5, 200.0, 100.0, 199.0)     # 当前振幅 100
        assert E.amp_ratio_ok(prev, cur) is True
        # 显式给阈值时才生效
        assert E.amp_ratio_ok(prev, cur, limit=1.5) is False

    def test_G3距离计算(self):
        assert E.regime_distance_pct(101.0, 100.0) == pytest.approx(1.0)
        assert E.regime_distance_pct(99.0, 100.0) == pytest.approx(-1.0)

    def test_G3只认上一根已收盘(self):
        """★ 均线必须取 i−1 根的值 —— 用 i 根就是未来函数。"""
        bars = _bars_ok()
        ctx = _ctx(bars)
        ok, dist = E.regime_ok(ctx, IDX)
        assert ok is True
        assert dist == pytest.approx(1.0 / 0.99 * 100.0 - 100.0, abs=0.05)

    def test_G3背景线取不到时返回None(self):
        """fail-closed：调用方拿到 None 必须拒绝，不许静默放行。"""
        bars = _bars_ok()
        ok, dist = E.regime_ok(_ctx(bars, no_line=True), IDX)
        assert ok is None
        assert dist != dist        # nan


# ---------------------------------------------------------------- 4. 手续费闸
class TestRCostGate:
    def test_够大就通过(self):
        assert E.r_cost_ok(60000.0, 1300.0) is True

    def test_太小则拒绝(self):
        assert E.r_cost_ok(60000.0, 100.0) is False

    def test_边界附近不抛异常(self):
        thr = E.MIN_R_COST_MULT * 60000.0 * E.ROUND_TRIP_FEE
        assert E.r_cost_ok(60000.0, thr) is True
        assert E.r_cost_ok(60000.0, thr - 0.01) is False

    def test_费率是支付方向maker往返(self):
        """★ 止盈走**限价单** = 预期路径 → maker 往返 0.0004。

        旧版是 0.0007（入场 maker + 出场 taker）。改这个是本轮
        「止盈改限价单」的直接后果，口径必须钉住。
        """
        assert E.ROUND_TRIP_FEE == pytest.approx(0.0004)
        assert E.ROUND_TRIP_FEE_TAKER == pytest.approx(0.0007)

    def test_价格为零时拒绝(self):
        assert E.r_cost_ok(0.0, 1000.0) is False

    def test_一R为零时拒绝(self):
        assert E.r_cost_ok(60000.0, 0.0) is False


# ---------------------------------------------------------------- 5. 波动率近期性
class TestVolRecency:
    """★ 这些测试守的是一个**已从闸门移除**的工具函数。

    移除原因见 `vol_recency_ok` 的 docstring：本轮全部验证（n=64 /
    +0.311R）都是在**不带**这道闸的条件下跑出来的。函数保留是为了
    将来重新评估「波动率扩张是否新鲜」，语义本身仍然正确。
    """

    def _bars(self, max_at):
        out = []
        for i in range(20):
            amp = 500.0 if i == max_at else 100.0
            out.append(_bar(1000.0, 1000.0 + amp, 1000.0, 1000.0 + amp / 2,
                            ts=i * SPACE_MS))
        return out

    def test_最大振幅出现在最近十根内则通过(self):
        assert E.vol_recency_ok(self._bars(15), 19) is True

    def test_最大振幅在十根之前则不通过(self):
        assert E.vol_recency_ok(self._bars(2), 19) is False

    def test_没有波动率则不通过(self):
        bars = [_bar(1000.0, 1000.0, 1000.0, 1000.0, ts=i * SPACE_MS)
                for i in range(20)]
        assert E.vol_recency_ok(bars, 19) is False

    def test_样本不足则不通过(self):
        assert E.vol_recency_ok(self._bars(5), 5) is False


# ---------------------------------------------------------------- 6. 单档定价
class TestTranchePricing:
    def test_只有一档(self):
        assert len(E.TRANCHE_LEVELS) == 1
        assert E.TRANCHE_LEVELS[0] == pytest.approx(0.90)

    def test_档位与目标一一对应(self):
        assert len(E.TRANCHE_LEVELS) == len(E.TRANCHE_TARGETS)
        assert E.TRANCHE_TARGETS[0] == pytest.approx(0.60)

    def test_一条定价(self):
        bars = _bars_ok()
        rows = E.tranche_prices(bars[IDX], P.PendingParams())
        assert len(rows) == 1

    def test_入场价按实体百分比(self):
        """挂单 = 开盘 + 0.9 × 实体 = 59500 + 0.9×1200 = 60580。"""
        bars = _bars_ok()
        rows = E.tranche_prices(bars[IDX], P.PendingParams())
        assert rows[0]["entry"] == pytest.approx(60580.0)

    def test_止损是低于最低点一个tick(self):
        bars = _bars_ok()
        rows = E.tranche_prices(bars[IDX], P.PendingParams())
        assert rows[0]["stop"] == pytest.approx(59400.0 - 0.1)

    def test_止盈基数用振幅而不是收盘减最低(self):
        """★★ 这是用户当面纠正的口径错位，必须钉死。

            amp   = 60750 − 59400 = 1350   ← 正确基数
            c − l = 60700 − 59400 = 1300   ← 旧实现用的，差 50 点

            止盈 = 60580 + 0.6 × 1350 = 61390
            若误用 c−l：60580 + 0.6 × 1300 = 61360（少 30 点，且不报错）
        """
        bars = _bars_ok()
        rows = E.tranche_prices(bars[IDX], P.PendingParams())
        amp = 60750.0 - 59400.0
        assert rows[0]["amp"] == pytest.approx(amp)
        assert rows[0]["target"] == pytest.approx(60580.0 + 0.6 * amp)
        assert rows[0]["target"] != pytest.approx(60580.0 + 0.6 * 1300.0)

    def test_目标在入场之上止损之下(self):
        bars = _bars_ok()
        rows = E.tranche_prices(bars[IDX], P.PendingParams())
        r = rows[0]
        assert r["stop"] < r["entry"] < r["target"]

    def test_tick_size从参数取(self):
        """tick 由 `PendingParams.tick_size` 决定；缺省 0.1。"""
        bars = _bars_ok()
        pp = P.PendingParams(tick_size=0.5)
        rows = E.tranche_prices(bars[IDX], pp)
        assert rows[0]["stop"] == pytest.approx(59400.0 - 0.5)

    def test_阴阳不明的K线返回空(self):
        """实体 <= 0（阴线）→ 不产生定价，而不是产生一个反向单。"""
        b = _bar(100.0, 130.0, 90.0, 95.0)         # 阴
        assert E.tranche_prices(b, P.PendingParams()) == []


# ---------------------------------------------------------------- 7. 风险系数
class TestRiskScale:
    def test_单档系数是一(self):
        """★ 单档必须恒 1.0。引擎按 `tranches = 1/risk_scale` 反推档数 ——
        若这里还是 1/3，引擎会以为有三档，手数兜底按 0.01 算而不是 0.03。"""
        assert E.RISK_SCALE == pytest.approx(1.0)

    def test_反包形态返回一(self):
        assert E.risk_scale_for(E.KIND_ENGULF) == pytest.approx(1.0)

    def test_其它形态返回一(self):
        assert E.risk_scale_for("上涨三引线假突破限价单") == pytest.approx(1.0)
        assert E.risk_scale_for(None) == pytest.approx(1.0)


# ---------------------------------------------------------------- 8. 配置自检
class TestConfigGuards:
    def test_档位与目标长度齐(self):
        assert len(E.TRANCHE_LEVELS) == len(E.TRANCHE_TARGETS)

    def test_目标必须是正数(self, monkeypatch):
        monkeypatch.setattr(E, "TRANCHE_TARGETS", (-1.0,))
        with pytest.raises(ValueError):
            E._check_tranches()

    def test_长度不等会被抓(self, monkeypatch):
        monkeypatch.setattr(E, "TRANCHE_TARGETS", (1.0, 2.0))
        with pytest.raises(ValueError):
            E._check_tranches()

    def test_越界档位会被抓(self, monkeypatch):
        monkeypatch.setattr(E, "TRANCHE_LEVELS", (3.0,))
        with pytest.raises(ValueError):
            E._check_tranches()


# ---------------------------------------------------------------- 9. 出单
class TestDetect:
    def test_一条信号产出一条计划(self):
        plans, why = E.detect_engulf(IDX, _ctx(_bars_ok()), P.PendingParams())
        assert why == ""
        assert len(plans) == 1

    def test_计划带risk_scale且为一(self):
        plans, _ = E.detect_engulf(IDX, _ctx(_bars_ok()), P.PendingParams())
        assert plans[0].evidence["risk_scale"] == pytest.approx(1.0)

    def test_计划带stop_distance(self):
        """★ 丢了它 → `to_thesis()` 算出的 `stale_distance` = 0
        → 「挂单期跑偏永不撤销」。这是 2026-11-17 修过的洞，不能再漏。"""
        plans, _ = E.detect_engulf(IDX, _ctx(_bars_ok()), P.PendingParams())
        sd = plans[0].evidence.get("stop_distance")
        assert sd is not None and float(sd) > 0
        assert float(sd) == pytest.approx(
            abs(plans[0].order_price - plans[0].stop_price))

    def test_跑偏撤销距离不为零(self):
        plans, _ = E.detect_engulf(IDX, _ctx(_bars_ok()), P.PendingParams())
        th = P.to_thesis(plans[0], params=P.PendingParams())
        assert th.stale_distance > 0

    def test_计划通过Plan自校验(self):
        plans, _ = E.detect_engulf(IDX, _ctx(_bars_ok()), P.PendingParams())
        plans[0].validate(ref_price=60700.0)

    def test_是反转家族(self):
        plans, _ = E.detect_engulf(IDX, _ctx(_bars_ok()), P.PendingParams())
        assert plans[0].family == T.FAMILY_REVERSAL

    def test_是15m序列(self):
        plans, _ = E.detect_engulf(IDX, _ctx(_bars_ok()), P.PendingParams())
        assert plans[0].bar_space == "15m"

    def test_证据里记的是振幅不是收盘减最低(self):
        plans, _ = E.detect_engulf(IDX, _ctx(_bars_ok()), P.PendingParams())
        ev = plans[0].evidence
        assert ev["amp_points"] == pytest.approx(1350.0)
        assert ev["target_amp_multiple"] == pytest.approx(0.60)
        assert ev["up_shadow"] == pytest.approx(50.0 / 1350.0)
        assert ev["regime_line"] == T.TREND_SLOW_KEY
        assert ev["regime_min_pct"] == pytest.approx(0.6)

    # ---------------- 各道闸的拒绝原因 ----------------

    def test_G4不通过则不出单(self):
        """SPEC §8.2：up_shadow = 0.25 的K线必须不出单。"""
        bars = _flat()
        bars.append(_bar(60100.0, 60150.0, 59400.0, 59500.0, ts=19 * SPACE_MS))
        # 上影 (61200−60750)/1800 = 0.25
        bars.append(_bar(59500.0, 61200.0, 59400.0, 60750.0, ts=20 * SPACE_MS))
        plans, why = E.detect_engulf(IDX, _ctx(bars), P.PendingParams())
        assert plans == []
        assert why == "up_shadow_too_long"

    def test_G2振幅太小则不出单(self):
        bars = _flat()
        bars.append(_bar(59995.0, 60060.0, 59980.0, 59990.0, ts=19 * SPACE_MS))
        bars.append(_bar(59990.0, 60005.0, 59975.0, 60000.0, ts=20 * SPACE_MS))
        plans, why = E.detect_engulf(IDX, _ctx(bars), P.PendingParams())
        assert plans == []
        assert why == "amp_too_small"

    def test_G3价格在均线下方则不出单(self):
        plans, why = E.detect_engulf(IDX, _ctx(_bars_ok(), ema50_ratio=1.05),
                                     P.PendingParams())
        assert plans == []
        assert why == "regime_not_up"

    def test_G3背景线缺失则不出单(self):
        """fail-closed：缺线必须拒绝，不许静默放行（这条闸是最大单项收益）。"""
        plans, why = E.detect_engulf(IDX, _ctx(_bars_ok(), no_line=True),
                                     P.PendingParams())
        assert plans == []
        assert why == "regime_line_missing"

    def test_G5打开时按相对振幅拒绝(self, monkeypatch):
        monkeypatch.setattr(E, "MAX_AMP_RATIO", 1.5)
        bars = _flat()
        # 被包线振幅 13（很窄，且是阴线），反包振幅 1350 → ratio ≈ 103 >> 1.5
        bars.append(_bar(60105.0, 60108.0, 60095.0, 60100.0, ts=19 * SPACE_MS))
        bars.append(_bar(60100.0, 61450.0, 60100.0, 61400.0, ts=20 * SPACE_MS))
        plans, why = E.detect_engulf(IDX, _ctx(bars), P.PendingParams())
        assert plans == []
        assert why == "amp_ratio_too_large"

    def test_手续费闸_高价时振幅不够则不出单(self):
        """价格 79995 时 6 倍费 = 191.99 点 > 振幅 190 → 拒绝。

        ★ 这条闸在当前 BTC 价格区间（≈60000，阈值 146 点）不会触发，
          已被 G2（180 点）覆盖；它的意义在**未来价格更高时**才显现。
        """
        bars = _flat()
        bars.append(_bar(79900.0, 80050.0, 79800.0, 79850.0, ts=19 * SPACE_MS))
        bars.append(_bar(79850.0, 79995.0, 79805.0, 79995.0, ts=20 * SPACE_MS))
        plans, why = E.detect_engulf(IDX, _ctx(bars), P.PendingParams())
        assert plans == []
        assert why == "r_too_small_vs_fee"

    def test_没有反包就不出计划(self):
        bars = _bars_ok()
        bars[-2] = _bar(59500.0, 59600.0, 59400.0, 59550.0)   # 改成阳
        plans, why = E.detect_engulf(IDX, _ctx(bars), P.PendingParams())
        assert plans == []
        # ★ 2026-12-04：原因码从 `no_engulf` 细分。这里前一根被改成**阳线**，
        #   所以做多口径下失败的**恰好是第一条**（前一根必须是阴）——
        #   断言要指名这一条，否则「随便哪种不吞没」都能让它变绿。
        assert why == "prev_not_yin"

    def test_做空方向已启用_做多K上不出空单(self):
        """★ 契约变更（2026-11-28 用户要求打开反包做空）。

        原测试钉的是「做空方向未启用 → direction_not_supported」。
        做空打开后那个返回值不再存在，改钉两条更有意义的性质：
          1. 做多形态的 K 线上，**做空方向不该出单**（形态互斥）
          2. 做空方向**不再被 direction_not_supported 拦掉**
             —— 它现在是真跑判定，只是这一根不满足阴线反包
        """
        plans, why = E.detect_engulf(IDX, _ctx(_bars_ok()), P.PendingParams(),
                                     direction=T.DOWN)
        assert plans == [], "做多形态的K不该产出做空计划"
        # ★ 2026-12-04：`_bars_ok()` 的前一根是**阴线**，做空要求上一根是阳线，
        #   所以这里失败的**恰好是「前一根不是阳线」**这一条。
        assert why == "prev_not_yang", "做空方向应真正参与判定，实际 %r" % (why,)
        assert why != "direction_not_supported", "做空方向已启用"

    def test_做空镜像能产出计划(self):
        """阴线反包 + 价格在背景线下方 ≥0.6% → 做空单。

        镜像口径（与做多严格对称，不另调参——用户要求的是"打开"，
        不是"调参"，否则回测很差这件事分不清是形态还是调参）。
        """
        bars = _bars_short_ok()
        plans, why = E.detect_engulf(IDX, _ctx_short(bars), P.PendingParams(),
                                     direction=T.DOWN)
        assert why == "", "做空镜像应成立，实际未成立原因 %r" % (why,)
        assert len(plans) == 1
        p = plans[0]
        cur = bars[IDX]
        assert p.direction == T.DOWN
        # 挂单 = 开盘 − 0.9×|实体|（从开盘往下走 90% 实体）
        assert abs(p.order_price - (float(cur.o) - 0.9 * abs(float(cur.c) - float(cur.o)))) < 0.05
        # 止损在最高点之上（做空的尖在上方）
        assert p.stop_price > float(cur.h)
        # 止盈 = 挂单 − 0.6×振幅
        amp = float(cur.h) - float(cur.l)
        assert abs(p.target_price - (p.order_price - 0.6 * amp)) < 0.05

    def test_越界索引(self):
        plans, why = E.detect_engulf(0, _ctx(_bars_ok()), P.PendingParams())
        assert plans == []
        assert why == "no_bar"

    def test_detect统计各种原因(self):
        plans, stats = E.detect(_ctx(_bars_ok()), P.PendingParams())
        assert len(plans) == 1
        assert any(k.endswith(":ok") for k in stats)
        # ★ 2026-12-04：`no_engulf` 拆成四个可解释的原因码。
        #   这里断言「至少出现一个 G1 细分原因」，而不是钉死具体哪一个 ——
        #   本测试要验的是「detect() 会按原因分别计数」这件事本身。
        g1 = ("prev_not_yin", "prev_not_yang", "cur_not_yang", "cur_not_yin",
              "close_not_through_prev_open", "open_gap_over_tick")
        assert any(k.split(":")[-1] in g1 for k in stats), (
            "统计里应出现 G1 的细分原因码，实际 %r" % (sorted(stats)[:10],))
        assert not any(k.endswith(":no_engulf") for k in stats), (
            "粗粒度的 `no_engulf` 不该再出现（会被拆成可解释的原因）")


# ---------------------------------------------------------------- 10. 接线
class TestWiring:
    def test_计划源里同时有反包与原有形态(self, monkeypatch):
        """★ 反包必须是**追加**，不能挤掉原有三条形态。"""
        from ai_trader.trading import plan_source as PS
        calls = {}

        def fake_detect_all(ctx, params=None, **kw):
            calls["kw"] = kw
            return [], {"orig:ok": 1}

        monkeypatch.setattr(P, "detect_all", fake_detect_all)
        monkeypatch.setattr(PS.PlanSource, "context",
                            lambda self: P.PlanContext(
                                bars15=[], book=T.LineBook(), bars_1h=[],
                                bars_5m=[], windows=[]))
        monkeypatch.setattr(E, "detect",
                            lambda ctx, params=None, **kw: (
                                ["ENGULF_PLAN"], {"engulf:ok": 1}))
        plans, stats = PS.PlanSource(symbol="BTCUSDT").plans()
        assert "ENGULF_PLAN" in plans
        assert stats["orig:ok"] == 1
        assert stats["engulf:ok"] == 1
        assert calls["kw"]["kinds"] == P.ENABLED_KINDS
        assert calls["kw"]["require_window"] is True
        assert calls["kw"]["include_mirror"] is True

    def test_反包不在ENABLED_KINDS里(self):
        """★ 反包走独立通道；若混进 ENABLED_KINDS，
        `detect_all` 会去 `DETECTORS` 找它 → KeyError。"""
        assert E.KIND_ENGULF not in P.ENABLED_KINDS
        assert E.KIND_ENGULF not in P.KINDS
        assert E.KIND_ENGULF not in P.DETECTORS


# ---------------------------------------------------------------- 11. 引擎接线
class TestEngineWiring:
    def _loop(self, coro):
        import asyncio
        return asyncio.get_event_loop_policy().new_event_loop(
        ).run_until_complete(coro)

    def test_仓位闸把risk_scale透传给_pending_size(self):
        import asyncio
        from ai_trader.trading import engine as ENG
        seen = {}

        def fake_size(entry, stop, order_type="", risk_scale=1.0, min_qty=0.0,
                      position_mult=1.0, out=None):
            seen["risk_scale"] = risk_scale
            return 0.01, ""

        st = types.SimpleNamespace(_pending_size=fake_size)
        intent = types.SimpleNamespace(
            entry=60000.0, stop=59700.0, order_type="LIMIT",
            meta={"risk_scale": 1.0})
        self._loop(ENG.DecisionEngine._gate_pending_size(st, intent, {}))
        assert seen["risk_scale"] == pytest.approx(1.0)

    def test_没有meta时缺省全额(self):
        from ai_trader.trading import engine as ENG
        seen = {}

        def fake_size(entry, stop, order_type="", risk_scale=1.0, min_qty=0.0,
                      position_mult=1.0, out=None):
            seen["risk_scale"] = risk_scale
            return 0.01, ""

        st = types.SimpleNamespace(_pending_size=fake_size)
        intent = types.SimpleNamespace(
            entry=60000.0, stop=59700.0, order_type="LIMIT", meta={})
        self._loop(ENG.DecisionEngine._gate_pending_size(st, intent, {}))
        assert seen["risk_scale"] == pytest.approx(1.0)

    def test_风险系数非法时拒绝开仓(self):
        """0 或负数会让手数算成 inf/负数，必须当场拒绝。"""
        from ai_trader.trading import engine as ENG
        st = types.SimpleNamespace()
        qty, why = ENG.DecisionEngine._pending_size(
            st, 60000.0, 59700.0, "LIMIT", risk_scale=0.0)
        assert qty == 0.0
        assert "风险系数非法" in why

    def test_min_qty_for对反包用单笔兜底(self):
        """★ 单档后反包与普通形态同口径：100U → 0.02（2026-12-03 用户定 0.02）。

        这是 `RISK_SCALE = 1.0` 的直接后果 —— 引擎按 `1/risk_scale` 反推
        档数得到 1，于是走 `MIN_QTY_SINGLE_PER_100U`。若 RISK_SCALE 还是
        1/3，档数会算成 3，兜底变成 0.01，手数比设计小 3 倍。
        """
        from ai_trader.trading import engine as ENG
        assert ENG._min_qty_for(E.KIND_ENGULF, 100.0) == pytest.approx(0.020)
        assert ENG._min_qty_for("上涨三引线假突破限价单", 100.0
                                ) == pytest.approx(0.020)

    def test_风险红线按档摊(self):
        from ai_trader.trading import engine as ENG
        assert ENG._max_risk_share(100.0, 1.0) == pytest.approx(20.0)
        assert ENG._max_risk_share(100.0, 1.0 / 3.0) == pytest.approx(20.0 / 3.0)
        assert ENG._max_risk_share(200.0, 1.0) == pytest.approx(40.0)

    def test_仓位闸把min_qty透传给_pending_size(self):
        from ai_trader.trading import engine as ENG
        seen = {}

        def fake_size(entry, stop, order_type="", risk_scale=1.0, min_qty=0.0,
                      position_mult=1.0, out=None):
            seen["min_qty"] = min_qty
            seen["risk_scale"] = risk_scale
            return 0.02, ""

        st = types.SimpleNamespace(_pending_size=fake_size)
        intent = types.SimpleNamespace(
            entry=60000.0, stop=59700.0, order_type="LIMIT",
            meta={"risk_scale": 1.0, "min_qty": 0.03})
        self._loop(ENG.DecisionEngine._gate_pending_size(st, intent, {}))
        assert seen["min_qty"] == pytest.approx(0.03)
        assert seen["risk_scale"] == pytest.approx(1.0)

    def test_没有min_qty时缺省不兜底(self):
        from ai_trader.trading import engine as ENG
        seen = {}

        def fake_size(entry, stop, order_type="", risk_scale=1.0, min_qty=0.0,
                      position_mult=1.0, out=None):
            seen["min_qty"] = min_qty
            return 0.02, ""

        st = types.SimpleNamespace(_pending_size=fake_size)
        intent = types.SimpleNamespace(
            entry=60000.0, stop=59700.0, order_type="LIMIT", meta={})
        self._loop(ENG.DecisionEngine._gate_pending_size(st, intent, {}))
        assert seen["min_qty"] == 0.0

    def test_下单时把min_qty写进intent的meta(self):
        """反包 kind、本金 100U → meta["min_qty"] 必须是 0.03、系数 1.0。"""
        from ai_trader.trading import engine as ENG
        seen = {}

        class _Router:
            async def route(self, intent, ctx):
                seen["meta"] = dict(intent.meta or {})
                ctx["qty"] = 0.03
                return types.SimpleNamespace(placed=True)

        st = types.SimpleNamespace(
            tcfg=types.SimpleNamespace(strategy="pending"),
            _sizing_params=lambda: {"sizing.capital": 100.0},
            _pending_router=lambda: _Router())
        act = types.SimpleNamespace(
            kind="place_order", thesis_id="t1", reason="thesis_armed",
            price=60500.0, side="buy", order_type="LIMIT",
            bar_ts=1795000000000)
        thesis = types.SimpleNamespace(
            order_price=60500.0, stop_price=60400.0, target_price=60800.0,
            kind=E.KIND_ENGULF)
        self._loop(ENG.DecisionEngine._pending_place(st, act, thesis))
        assert seen["meta"]["min_qty"] == pytest.approx(0.020)
        assert seen["meta"]["risk_scale"] == pytest.approx(1.0)

    def test_下单时其他形态用单笔兜底(self):
        from ai_trader.trading import engine as ENG
        seen = {}

        class _Router:
            async def route(self, intent, ctx):
                seen["meta"] = dict(intent.meta or {})
                ctx["qty"] = 0.03
                return types.SimpleNamespace(placed=True)

        st = types.SimpleNamespace(
            tcfg=types.SimpleNamespace(strategy="pending"),
            _sizing_params=lambda: {"sizing.capital": 100.0},
            _pending_router=lambda: _Router())
        act = types.SimpleNamespace(
            kind="place_order", thesis_id="t1", reason="thesis_armed",
            price=60500.0, side="buy", order_type="LIMIT",
            bar_ts=1795000000000)
        thesis = types.SimpleNamespace(
            order_price=60500.0, stop_price=60400.0, target_price=60800.0,
            kind="上涨三引线假突破限价单")
        self._loop(ENG.DecisionEngine._pending_place(st, act, thesis))
        assert seen["meta"]["min_qty"] == pytest.approx(0.020)
        assert seen["meta"]["risk_scale"] == pytest.approx(1.0)

    def test_下单时把kind写进intent的meta(self):
        """★ 形态名必须跟着下单意图走。

        `_gate_pending_single_position`（单仓门）和
        `resolve_leverage(allow_shrink=...)`（装不下压风险还是拒单）都靠它，
        而从 `thesis_id` 解析是错的做法（拼接字符串，改格式就静默失效，
        失效方向恰好是"少拦一道 / 手数错三倍"，不报错）。
        """
        from ai_trader.trading import engine as ENG
        seen = {}

        class _Router:
            async def route(self, intent, ctx):
                seen["meta"] = dict(intent.meta or {})
                ctx["qty"] = 0.03
                return types.SimpleNamespace(placed=True)

        st = types.SimpleNamespace(
            tcfg=types.SimpleNamespace(strategy="pending"),
            _sizing_params=lambda: {"sizing.capital": 100.0},
            _pending_router=lambda: _Router())
        act = types.SimpleNamespace(
            kind="place_order", thesis_id="t1", reason="thesis_armed",
            price=60500.0, side="buy", order_type="LIMIT",
            bar_ts=1795000000000)
        thesis = types.SimpleNamespace(
            order_price=60500.0, stop_price=60400.0, target_price=60800.0,
            kind=E.KIND_ENGULF)
        self._loop(ENG.DecisionEngine._pending_place(st, act, thesis))
        assert seen["meta"]["kind"] == E.KIND_ENGULF

    def test_仓位闸把kind写进ctx(self):
        """★ ctx 是闸门之间传数据的唯一通道。

        `_pending_size` 从 `ctx["kind"]` 判断这一笔能不能"装不下就压风险"，
        所以 `_gate_pending_size` 必须在**调用前**把它写进去 ——
        写晚了就拿不到，行为会静默退回"拒单"。
        """
        from ai_trader.trading import engine as ENG
        seen = {}

        def fake_size(entry, stop, order_type="", risk_scale=1.0, min_qty=0.0,
                      position_mult=1.0, out=None):
            seen["kind"] = (out or {}).get("kind")
            return 0.01, ""

        st = types.SimpleNamespace(_pending_size=fake_size)
        intent = types.SimpleNamespace(
            entry=60000.0, stop=59700.0, order_type="LIMIT",
            meta={"risk_scale": 1.0, "kind": E.KIND_ENGULF})
        ctx = {}
        self._loop(ENG.DecisionEngine._gate_pending_size(st, intent, ctx))
        assert seen["kind"] == E.KIND_ENGULF

    def test_反包装不下时压风险而非拒单(self):
        """★ 装不下时压风险开单而不是拒单（2026-12-03 起对**所有形态**生效）。

        实测 61 笔信号里 33% 在 55 倍下装不下 20U 风险（最窄一笔要 140 倍）。
        拒单丢掉它们（41 笔 / +1.61 U/天）；压风险保留全部（61 笔 / +2.02 U/天），
        而「最大损失 20U」本来就是**上限**。
        """
        from ai_trader.trading import engine as ENG
        st = types.SimpleNamespace(
            _sizing_params=lambda: {
                "sizing.capital": 114.0, "sizing.risk_pct": 17.5,
                "sizing.leverage": 55.0, "sizing.margin_cap_pct": 100.0},
            _qty_step=lambda: 0.001,
            _min_notional=lambda: 5.0)
        # 止损 0.25%：55 倍下只装得下约 13.6U，请求 ~20U → 必须压不能拒
        qty, why = ENG.DecisionEngine._pending_size(
            st, 60000.0, 59850.0, "LIMIT", risk_scale=1.0, min_qty=0.0,
            out={"kind": E.KIND_ENGULF})
        assert qty > 0, why

        # ★★ 2026-12-03 用户裁决推翻了「非反包形态应拒单」：
        #    「第二条仓只有 60U 就用 60U，只有 30U 就用 30U，除非小于 20U」
        #    「防止除了信号没钱开仓，那我们生产跑测试的意义就没了」。
        #    所以非反包形态现在**也必须开出来**，只是风险被压到装得下的量。
        qty2, why2 = ENG.DecisionEngine._pending_size(
            st, 60000.0, 59850.0, "LIMIT", risk_scale=1.0, min_qty=0.0,
            out={"kind": "上涨三引线假突破限价单"})
        assert qty2 > 0, "非反包形态也不该拒单（有信号就要能开）：%s" % (why2,)
        # ★ 注意：本用例的配置里**没有** `sizing.risk_pct_engulf`，
        #   两个形态都回落到共用键 17.5%，且都被 55x 保证金上限压到 17.14U
        #   —— 所以手数**相同是正确的**，不能拿「手数不等」当判据。
        #   「专属键只在反包路径生效」由
        #   `tests/test_engulf_risk_key.py::test_三引线不受专属键影响` 覆盖。
        assert qty2 == pytest.approx(qty), (
            "同一份配置（无专属键）两个形态应算出同样手数：%r vs %r"
            % (qty2, qty))

    def test_capital_or_zero_正常读取(self):
        from ai_trader.trading import engine as ENG
        st = types.SimpleNamespace(
            _sizing_params=lambda: {"sizing.capital": 150.5})
        assert ENG._capital_or_zero(st) == pytest.approx(150.5)

    def test_capital_or_zero_配置异常也不炸(self):
        """★ 下单路径读配置失败必须退化，不能抛（否则每轮刷 error 日志）。"""
        from ai_trader.trading import engine as ENG
        st = types.SimpleNamespace(
            _sizing_params=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        assert ENG._capital_or_zero(st) == 0.0

    def test_兜底真的把生产手数顶上来(self):
        """端到端：三引线实况下，兜底必须把 0.008 顶到 0.02 以上。"""
        from ai_trader.trading import engine as ENG

        st = types.SimpleNamespace(
            _sizing_params=lambda: {
                "sizing.capital": 100.0, "sizing.risk_pct": 8.0,
                "sizing.leverage": 22.0,
                "sizing.margin_cap_pct": 100.0},
            _qty_step=lambda: 0.001,
            _min_notional=lambda: 5.0)

        bare, why = ENG.DecisionEngine._pending_size(
            st, 60880.8, 61822.35, "LIMIT", risk_scale=1.0, min_qty=0.0)
        assert bare > 0, why
        assert bare < 0.01

        floored, why = ENG.DecisionEngine._pending_size(
            st, 60880.8, 61822.35, "LIMIT", risk_scale=1.0,
            min_qty=ENG._min_qty_for("三引线", 100.0))
        assert floored > 0, why
        assert floored > bare * 2
        risk = floored * 60880.8 * 0.01547
        assert risk <= ENG._max_risk_share(100.0, 1.0) + 1e-6


# ------------------------------------------------- 12. 逐笔设交易所杠杆
class TestPlaceSetsExchangeLeverage:
    """★★ 杠杆必须**逐笔**设到交易所，否则爆仓会早于止损。

    交易所侧的杠杆决定爆仓距离 ``liq_dist = (1/L − mmr) × 100%``。
    账户停在 55 倍（启动时 main.py 设的）而这一笔的止损是 1.547%（三引线
    实测）时，liq_dist 只有 1.318% —— **爆仓早于止损**，止损单永远不会
    被触发，仓位先被强平。
    """

    def _loop(self, coro):
        import asyncio
        return asyncio.get_event_loop_policy().new_event_loop(
        ).run_until_complete(coro)

    def _engine(self, *, lev_calls=None, boom=False):
        class _Ex:
            async def set_leverage(self, lev):
                if boom:
                    raise RuntimeError("交易所不认这个杠杆")
                (lev_calls if lev_calls is not None else []).append(lev)

            async def place_order(self, *a, **kw):
                return {"orderId": 1, "status": "NEW"}, ""

        return types.SimpleNamespace(
            ex=_Ex(), db=types.SimpleNamespace(log_risk=lambda *a, **kw: None))

    def _intent(self):
        return types.SimpleNamespace(
            thesis_id="t1", side="long", order_type="LIMIT",
            entry=60500.0, stop=59400.0, target=61390.0,
            client_id="AI-pend-t1", reason="thesis_armed")

    def test_按这一笔的杠杆设交易所(self):
        from ai_trader.trading import engine as ENG
        calls = []
        st = self._engine(lev_calls=calls)
        ctx = {"qty": 0.01, "leverage": 33.3, "stop_pct": 1.0}
        self._loop(ENG.DecisionEngine._place_pending_order(
            st, self._intent(), ctx))
        assert calls == [33.3]

    def test_没有杠杆信息就不设(self):
        """ctx 里没有 leverage → 不动账户杠杆。

        宁可沿用账户现值，也不要拿 0 去设 —— 交易所会直接拒。
        """
        from ai_trader.trading import engine as ENG
        calls = []
        st = self._engine(lev_calls=calls)
        self._loop(ENG.DecisionEngine._place_pending_order(
            st, self._intent(), {"qty": 0.01}))
        assert calls == []

    def test_设杠杆失败不中止下单(self):
        """★ 设失败**不能**变成新的拒单源。

        这一笔在 `resolve_leverage` 里已经过了「liq_dist >= 2.5 × 止损」的
        安全判定，账户杠杆即便停在配置上限也仍然安全；这里降级为记一笔
        风险事件。若改成拒单，就会因为"交易所不认这个数值"让明明安全的
        单也开不出来 —— 凭空多了一个失败源。
        """
        from ai_trader.trading import engine as ENG
        logged = []
        st = self._engine(boom=True)
        st.db = types.SimpleNamespace(
            log_risk=lambda kind, detail="": logged.append(kind))
        out = self._loop(ENG.DecisionEngine._place_pending_order(
            st, self._intent(), {"qty": 0.01, "leverage": 55.0}))
        assert out is not None
        assert "pending_set_leverage_failed" in logged

    def test_纸面执行器没有set_leverage也能下单(self):
        """纸面/假执行器没有 `set_leverage` → 跳过，不许 AttributeError。"""
        from ai_trader.trading import engine as ENG

        class _NoLev:
            async def place_order(self, *a, **kw):
                return {"orderId": 2, "status": "NEW"}, ""

        st = types.SimpleNamespace(
            ex=_NoLev(),
            db=types.SimpleNamespace(log_risk=lambda *a, **kw: None))
        out = self._loop(ENG.DecisionEngine._place_pending_order(
            st, self._intent(), {"qty": 0.01, "leverage": 55.0}))
        assert out is not None


# ---------------------------------------------------------------- 12. 名字
def test_策略名叫15m反包K():
    """★ 策略名会进 `thesis_id` / 决策行 / 风险事件 / 订单备注 ——
    改名漏一处，统计表就会按两个名字各算一半，而**不会报错**。"""
    import io
    import os

    assert E.KIND_ENGULF == "15m反包K"

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = io.open(os.path.join(root, "ai_trader", "trading", "engulf.py"),
                  encoding="utf-8").read()
    code = "\n".join(
        ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
    assert "实体反包三档限价单" not in code, (
        "engulf.py 的**代码**里还残留旧策略名 → thesis_id / 统计会分裂")


def test_名字进thesis_id():
    plan = P.Plan(kind=E.KIND_ENGULF, direction=T.UP,
                  order_type=T.ORDER_LIMIT, bar_index=0, bar_ts=1795659000000,
                  order_price=60800.0, stop_price=60700.0,
                  target_price=61000.0, bar_space=E.BAR_SPACE,
                  family=T.FAMILY_REVERSAL)
    th = P.to_thesis(plan)
    assert E.KIND_ENGULF in th.thesis_id
    assert th.kind == E.KIND_ENGULF