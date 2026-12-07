# -*- coding: utf-8 -*-
"""甲方案（R = max(15m 左侧结构位, K×波动率)；止盈 max 对称；杠杆无上限）的验收测试。

★ 这一组测试钉三件事，每件都对应一次真实事故或一次已确认的设计裁决：

    1. 止损**不能**再从杠杆倒推（那是恒等式，永远等于上限允许值）。
    2. 风险侧用 max、收益侧用 min 会把 R:R 压成负期望 —— 生产实测
       min 口径 R:R 中位 0.74、57.8% 的单子目标比止损还近。
    3. 结构位必须是「决策时刻已收盘」的 15m 算出来的 —— 用未收盘那根
       等于未来数据，回测会变好看、实盘不报错。
"""

import pytest

from ai_trader.trading import pending_plan as P
from ai_trader.trading import thesis as T


class _Bar(object):
    __slots__ = ("ts", "o", "h", "l", "c")

    def __init__(self, ts, o, h, l, c):
        self.ts, self.o, self.h, self.l, self.c = (int(ts), float(o), float(h),
                                                   float(l), float(c))


def _ctx(b15=(), b5=()):
    return P.PlanContext(bars15=list(b15), book=None,
                         bars_1h=[], bars_5m=list(b5))


def _flat5(n, amp, step=300000, t0=1000000):
    """n 根振幅都等于 amp 的 5m（h = 100+amp, l = 100）。"""
    return [_Bar(t0 + i * step, 100.0, 100.0 + amp, 100.0, 105.0)
            for i in range(n)]


# ------------------------------------------------------- 1. 那笔 50831.70


def _the_trade_params():
    # max_stop_pct 保留 83x 那一档的值：新口径必须**无视**它。
    return P.PendingParams(max_stop_pct=0.2819)


def test_那笔单_结构位与波动率联合定价():
    """入场 50831.70：结构止损 753.40、3×波动 888.90 → R=888.90。

    同时钉住止盈侧的 max：6×波动 1777.80 > 0.8×结构 651.76 → 取 1777.80。
    """
    params = _the_trade_params()
    pp = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                       struct_stop_dist=753.40, struct_target_dist=814.70,
                       vol5_med=296.30)
    assert pp.stop_distance == pytest.approx(888.90, abs=0.02)
    assert pp.stop_price == pytest.approx(49942.80, abs=0.02)
    assert pp.target_price == pytest.approx(52609.50, abs=0.02)
    assert pp.evidence["gross_rr"] == pytest.approx(2.00, abs=0.02)
    assert pp.evidence["stop_from"] == "vol5"
    assert pp.evidence["target_from"] == "vol5"


def test_那笔单_止损不再由杠杆决定():
    """把 max_stop_pct 从 0.2819 改成 1.6182（22x），R 必须**一点不变**。

    这就是「不再从杠杆倒推」的可执行定义：换原厂默认值，结果不变。
    """
    a = P.plan_prices(50831.70, P.UP, 1568.10, 266.10,
                      P.PendingParams(max_stop_pct=0.2819),
                      struct_stop_dist=753.40, struct_target_dist=814.70,
                      vol5_med=296.30)
    b = P.plan_prices(50831.70, P.UP, 1568.10, 266.10,
                      P.PendingParams(max_stop_pct=1.6182),
                      struct_stop_dist=753.40, struct_target_dist=814.70,
                      vol5_med=296.30)
    assert a.stop_distance == b.stop_distance
    assert a.target_price == b.target_price


# --------------------------------------------------- 2. max/max 而不是 max/min


def test_止盈侧必须取max_不许取min():
    """结构止盈很近时，目标仍要跟上波动率 —— 否则 R:R 掉进负期望。

    ★ 2026-12-07（RR 地板）后这条测试的期望值变了，但**意图没变**：
      结构止盈 0.8×100 = 80 点，若取 min 目标只有 80 点，比止损还近。
      取 max 得到 1777.80（= 6 × 296.30），本来是 1.778R —— 
      而 1.778R 仍然小于 2R，于是被地板拉到 **2R = 2000**。
      所以这里断言的「目标必须比止损远」现在以 2R 的硬形式成立，
      另有一条测试（tests/test_min_rr_floor.py）专门钉地板本身。
    """
    params = _the_trade_params()
    pp = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                       struct_stop_dist=1000.0, struct_target_dist=100.0,
                       vol5_med=296.30)
    # 结构止盈 80 点没被采用（vol5 的 1777.80 更大），再被地板抬到 2R=2000
    assert pp.target_price - 50831.70 == pytest.approx(2000.0, abs=0.02)
    assert pp.target_price - 50831.70 > pp.stop_distance, "目标必须比止损远"
    assert pp.evidence["target_from"] == "vol5→RR地板(2.0R)"


def test_止盈侧结构胜出时用structure():
    params = _the_trade_params()
    pp = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                       struct_stop_dist=888.90, struct_target_dist=5000.0,
                       vol5_med=296.30)
    assert pp.target_price - 50831.70 == pytest.approx(0.8 * 5000.0, abs=0.02)
    assert pp.evidence["target_from"] == "structure"


def test_结构止损更宽时用structure():
    params = _the_trade_params()
    pp = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                       struct_stop_dist=2000.0, struct_target_dist=4000.0,
                       vol5_med=296.30)
    assert pp.stop_distance == pytest.approx(2000.0, abs=0.02)
    assert pp.evidence["stop_from"] == "structure"


# --------------------------------------------------------- 3. 缺输入时退回


def test_没有结构位时只用波动率():
    params = _the_trade_params()
    pp = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                       vol5_med=296.30)
    assert pp.stop_distance == pytest.approx(888.90, abs=0.02)
    assert isinstance(pp.evidence["struct_stop_dist"], type(None))
    assert pp.evidence["stop_from"] == "vol5"


def test_结构位和波动率都没有时退回振幅口径_不许给零():
    """两边都取不到 → 用 amp_dist 兜底；给 0 会让下游除零且看着像合法计划。"""
    params = _the_trade_params()
    pp = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                       struct_stop_dist=None, vol5_med=None)
    # 没传任何结构输入 → 走老口径（不是 0）
    assert pp.stop_distance > 0


def test_legacy开关下老口径逐字不变():
    """`pricing="legacy"` 必须逐字复现旧口径（回滚与 A/B 的唯一依据）。

    ★ 这条以前叫「完全不传新参数时老口径不变」，靠「没传结构位」隐式选口径。
      加显式开关时它立刻变红（392.02 vs 106.71）—— 正好证明那个隐式判据
      是错的：默认口径已经是 structural，不传结构位**不会**退回旧口径。
    """
    params = P.PendingParams(max_stop_pct=0.2819, pricing="legacy")
    pp = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                       order_type=T.ORDER_LIMIT)
    legacy = P._stop_distance(50831.70, P.amp_stop_distance(1568.10, 266.10,
                                                            params), params,
                              order_type=T.ORDER_LIMIT)
    assert pp.stop_distance == pytest.approx(round(legacy, 2), abs=0.02)
    assert pp.evidence["stop_from"] == "legacy"
    assert pp.evidence["pricing"] == "legacy"
    assert pp.evidence["stop_rule"].startswith("formula")


def test_默认口径是structural():
    """出厂默认必须是新口径，否则部署了也没生效（沉默的失效）。"""
    assert P.PendingParams().pricing == "structural"


def test_非法pricing必须报错():
    with pytest.raises(ValueError):
        P.plan_prices(100.0, P.UP, 10.0, 5.0,
                      P.PendingParams(pricing="whatever"))


def test_pricing必须进evidence():
    """每一笔都要能查是哪种口径定的价，否则回滚后分不清历史单子。"""
    a = P.plan_prices(100.0, P.UP, 10.0, 5.0,
                      P.PendingParams(pricing="structural"),
                      struct_stop_dist=3.0, vol5_med=2.0)
    b = P.plan_prices(100.0, P.UP, 10.0, 5.0,
                      P.PendingParams(max_stop_pct=1.0, pricing="legacy"))
    assert a.evidence["pricing"] == "structural"
    assert b.evidence["pricing"] == "legacy"


# ------------------------------------------------- 4. 止盈被关键线收紧仍生效

def test_关键线收紧在新口径下仍然生效():
    """弱背景 cap 仍然能收紧 —— 但下限是 **1R**，不是「随便多近都行」。

    ★★ 2026-12-08 改（审计 A5）：这条测试原先把 `target_cap=51000.0` 当成
    合法收紧，而按本组参数它的距离是：

        止损 dist = 888.90，cap 距离 = |51000 − 50831.70| = 168.30
        → **0.189R**

    也就是「止损 1R、止盈 0.19R」—— 这不是收紧，是负盈亏比，而下游只
    检查「两条线都在」就放行，不报错。所以旧断言把这个 bug 固化成了
    「正确行为」。

    新口径：cap 只在 `cap_dist >= 1R` 时施加；仍允许收到 **min_rr 以下**
    （用户的弱背景口径就是「别太高」，现实关键线常在 1R~2R 之间），
    但绝不允许低于 1R。
    """
    params = _the_trade_params()
    # ① 0.189R 的 cap 必须被拒，目标退回地板 2R
    pp = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                       struct_stop_dist=753.40, struct_target_dist=814.70,
                       vol5_med=296.30, target_cap=51000.0)
    dist = abs(pp.stop_price - pp.order_price)
    assert abs(51000.0 - 50831.70) < dist, "本用例的前提变了：cap 已不再低于 1R"
    assert pp.evidence["target_cap_line"] is None
    assert pp.target_price == pytest.approx(50831.70 + params.min_rr * dist,
                                            abs=0.02)
    assert "不施加 cap" in pp.evidence["target_from"]

    # ② 高于 1R 的关键线仍然照常收紧，且允许低于 min_rr
    cap_ok = 50831.70 + 1.2 * dist
    pp2 = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                        struct_stop_dist=753.40, struct_target_dist=814.70,
                        vol5_med=296.30, target_cap=cap_ok)
    assert pp2.target_price == pytest.approx(cap_ok, abs=0.02)
    assert pp2.evidence["target_cap_line"] == pytest.approx(cap_ok, abs=0.02)
    r2 = abs(pp2.target_price - pp2.order_price) / dist
    assert 1.0 <= r2 < params.min_rr, "应当是「收到 1~2R 之间」的合法收紧"


# ----------------------------------------------------- 5. 波动率中位数的定义


def test_波动率取最近12根的中位数而不是单根():
    """单根振幅在 106.9~347.1 之间跳，中位数把它们压平。"""
    amps = [100.0] * 6 + [400.0] * 6
    b5 = [_Bar(1000000 + i * 300000, 100.0, 100.0 + a, 100.0, 105.0)
          for i, a in enumerate(amps)]
    ctx = _ctx(b5=b5)
    # 决策时刻在最后一根收盘之后
    close_ms = b5[-1].ts + 300000
    med = ctx.vol5_median_at(close_ms, 12)
    assert med is not None
    assert med == pytest.approx(250.0, abs=1e-6)
    # 单根（最后一根）是 400 —— 与新口径不同，证明它真的没用单根
    assert ctx.amp5_at(close_ms) == pytest.approx(400.0)


def test_波动率窗口太小必须报错():
    ctx = _ctx(b5=_flat5(12, 100.0))
    with pytest.raises(ValueError):
        ctx.vol5_median_at(1000000 + 12 * 300000, 2)


def test_5m数据不足时返回None():
    ctx = _ctx(b5=_flat5(5, 100.0))
    assert ctx.vol5_median_at(1000000 + 5 * 300000, 12) is None


# ------------------------------------------- 6. 结构位必须用「已收盘」的 15m


def test_结构位不许用尚未收盘的那根15m():
    """最后一根 15m 若在决策时刻还没走完，它的高低点包含未来价格。"""
    b15 = [
        _Bar(900000, 1.0, 10.0, 5.0, 6.0),
        _Bar(1800000, 1.0, 11.0, 4.0, 6.0),
        _Bar(2700000, 1.0, 12.0, 3.0, 6.0),      # 摆动低点 3.0
        _Bar(3600000, 1.0, 11.0, 4.0, 6.0),
        _Bar(4500000, 1.0, 10.0, 5.0, 6.0),
        _Bar(5400000, 1.0, 10.0, 1.0, 6.0),      # ← 决策时刻这根还没收
    ]
    ctx = _ctx(b15=b15)
    # 决策时刻正好落在最后一根的起点（它要到起点+15 分钟才收）
    close_ms = 5400000
    low, _ = ctx.structure_at(close_ms, 8.0, pivot=1)
    assert low is None or low >= 3.0, "不许取到尚未收盘那根的低点 1.0"
    # 已收盘的口径（下一根收盘后）才允许看到它
    low2, _ = ctx.structure_at(5400000 + 900000, 8.0, pivot=1)
    assert low2 is not None


def test_没有15m序列时结构位返回None两个():
    ctx = _ctx()
    assert ctx.structure_at(1000000, 8.0, pivot=3) == (None, None)


# ------------------------------------------------------------- 7. 成本口径


def test_止损价必须落在结构位外侧而不是结构内():
    """止损不能为了「让出成本」而拉进结构内 —— 那就不是在赌那个结构。"""
    params = _the_trade_params()
    struct = 753.40
    vol = 3.0 * 296.30                     # 888.90 > 结构距离 → 取波动率
    pp = P.plan_prices(50831.70, P.UP, 1568.10, 266.10, params,
                       struct_stop_dist=struct, struct_target_dist=814.70,
                       vol5_med=296.30)
    dist = pp.order_price - pp.stop_price
    assert dist == pytest.approx(max(struct, vol), abs=0.02)
    # 关键：没有把成本从止损距离里扣掉
    assert dist > vol - 1e-6
