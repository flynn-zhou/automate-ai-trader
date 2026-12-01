"""撤单凭证 + 「风险超标禁止撤单换仓」红线的回归。

## 守的是什么

2026-12-01 09:00 生产事故：系统为挂出自己那张 `SELL 0.02 @59640`，
在一秒内撤掉用户两张低位做多单（`0.04@56423`、`0.03@56823`）。
撤单前 1 秒它自己刚算出「兜底使实际风险 19.3U > 设定 R 8.0U」——
知道这笔单超标 2.4 倍，还是开了，并为此拆了用户的单。
空单随后以 60310.10 平掉，亏 13.4U（权益 12.5%）。

用户裁决：「可以撤单…差钱就撤，系统没有开仓策略出来，干嘛撤我的单，
需要的时候可以撤」。

所以这里守三条：
  1. 不差钱 → 一张都不许撤
  2. 本笔风险已超设定 → 一张都不许撤（红线）
  3. 两条撤单路径（保证金闸 / 降杠杆）都必须过同一道凭证

★ 第 3 条为什么单独有测试：只在保证金闸加红线，降杠杆那条就是后门，
  而它撤得更狠（全清而不是够用即停）。09:00 的第二张单正是从那儿没的。
"""
from __future__ import annotations

import pytest

from ai_trader.trading.cancel_warrant import CancelWarrant, judge


# 09:00 那笔单的真实数字，全部来自生产日志与交易所流水。
_REAL = dict(
    need_margin=54.22,
    avail_margin=5.36,
    risk_u=19.3,          # 「兜底使实际风险 19.3U」
    risk_cap_u=8.0,       # 「> 设定 R 8.0U」
)


# ---------------------------------------------------------------- 判据本身

def test_风险超标就不许为它撤人工单_用09_00真实数字():
    w = judge("tid", "挂单开仓", **_REAL)
    assert not w.granted, (
        "本笔风险 19.3U 已超设定 8.0U，不许为它撤人工单；"
        "该拦的是这笔单，不是用户的单")
    assert "超" in w.deny_reason
    assert "19.30" in w.deny_reason and "8.00" in w.deny_reason, (
        "拒绝理由必须写出两个数字，否则事后无法复核，实际：%s" % w.deny_reason)


def test_不差钱一张都不许撤():
    """用户的经线：够用就不许动我的单。

    为什么单独测：`_reclaim_margin` 只在不够时被调用，但降杠杆那条路径
    一旦触发就是全清 —— 两条路径共用 judge() 才能保证同一条纪律。
    """
    w = judge("tid", "挂单开仓", need_margin=50.0, avail_margin=52.72,
              risk_u=8.0, risk_cap_u=8.0)
    assert not w.granted
    assert "不差钱" in w.deny_reason
    assert w.shortfall < 0


def test_差钱且风险合规才放行():
    w = judge("tid", "挂单开仓", need_margin=100.0, avail_margin=52.72,
              risk_u=8.0, risk_cap_u=8.0)
    assert w.granted, "差钱 + 风险没超 → 用户明确授权过，应当放行"
    assert abs(w.shortfall - 47.28) < 1e-6, "缺口必须是 need-avail"


def test_风险未知也不许撤():
    """未知不等于安全 —— 本仓库的既有铁律。"""
    w = judge("tid", "挂单开仓", need_margin=100.0, avail_margin=10.0,
              risk_u=0.0, risk_cap_u=0.0)
    assert not w.granted
    assert "读不到" in w.deny_reason


def test_风险刚好等于上限算合规_超一点点就不算():
    ok = judge("t", "p", 100.0, 10.0, risk_u=8.0, risk_cap_u=8.0)
    assert ok.granted
    bad = judge("t", "p", 100.0, 10.0, risk_u=8.0001, risk_cap_u=8.0)
    assert not bad.granted, "容差是 0：兜底已经让过一次，不能再让第二次"


def test_凭证摘要带齐四个数_可落库可复核():
    w = judge("tid-1", "挂单开仓（三引线）", **_REAL)
    s = w.summary()
    for v in ("54.22", "5.36", "48.86", "19.30", "8.00"):
        assert v in s, "摘要缺 %s，实际：%s" % (v, s)


# ------------------------------------------------------- 两条路径的闸门

class _Ex:
    """只记录「有没有被撤」，不模拟任何行情。"""

    name = "live"

    def __init__(self):
        self.cancelled = []

    async def open_orders(self):
        return [_Order("aos_user_a", 0.04, 56423.0),
                _Order("aos_user_b", 0.03, 56823.0)]

    async def query_order(self, client_id=""):
        return None

    async def cancel_order(self, client_id="", order_id=""):
        self.cancelled.append(client_id)
        return True

    async def available_margin(self):
        return 63.23


class _Order:
    def __init__(self, cid, qty, px):
        self.client_id = cid
        self.qty = qty
        self.price = px
        self.stop_price = 0.0
        self.reduce_only = False
        self.order_id = "1"
        self.working = True


def _engine(ex):
    from ai_trader.trading.engine import DecisionEngine
    eng = DecisionEngine.__new__(DecisionEngine)
    eng.ex = ex
    return eng


@pytest.mark.asyncio
async def test_没有凭证时_保证金闸那张路径一张都不撤():
    ex = _Ex()
    eng = _engine(ex)
    freed, kept, failed = await eng._reclaim_margin("tid", 54.22, warrant=None)
    assert (freed, kept, failed) == (0, 0, 0)
    assert ex.cancelled == [], "没有凭证却撤了 %r" % (ex.cancelled,)


@pytest.mark.asyncio
async def test_没有凭证时_降杠杆那张路径一张都不撤():
    """★ 这条是防止红线被绕过：降杠杆路径撤得更狠（全清）。"""
    ex = _Ex()
    eng = _engine(ex)
    n = await eng._clear_foreign_orders("tid", warrant=None)
    assert n == 0
    assert ex.cancelled == [], "没有凭证却撤了 %r" % (ex.cancelled,)


@pytest.mark.asyncio
async def test_有凭证才撤_且够用即停():
    ex = _Ex()
    eng = _engine(ex)
    eng.db = _Db()
    eng._push = lambda *a, **k: None
    w = CancelWarrant(thesis_id="tid", purpose="挂单开仓", need_margin=54.22,
                      avail_margin=5.36, shortfall=48.86, risk_u=8.0,
                      risk_cap_u=8.0, granted=True)
    freed, _kept, _failed = await eng._reclaim_margin("tid", 54.22, warrant=w)
    assert freed == 1, "够用即停：撤第 1 张后可用 63.23 ≥ 54.22，不该撤第 2 张"
    assert len(ex.cancelled) == 1


class _Db:
    def __init__(self):
        self.events = []

    def log_risk(self, kind, detail=""):
        self.events.append((kind, detail))


@pytest.mark.asyncio
async def test_撤了人工单必须留痕带凭证():
    ex = _Ex()
    eng = _engine(ex)
    eng.db = _Db()
    eng._push = lambda *a, **k: None
    w = CancelWarrant(thesis_id="tid", purpose="挂单开仓（三引线）",
                      need_margin=54.22, avail_margin=5.36, shortfall=48.86,
                      risk_u=8.0, risk_cap_u=8.0, granted=True)
    await eng._reclaim_margin("tid", 54.22, warrant=w)
    kinds = [k for k, _ in eng.db.events]
    assert "pending_foreign_order_cancelled" in kinds
    det = [d for k, d in eng.db.events
           if k == "pending_foreign_order_cancelled"][0]
    assert "凭证" in det and "54.22" in det, (
        "落库必须带凭证摘要，否则事后无法回答「凭什么撤」，实际：%s" % det)


@pytest.mark.asyncio
async def test_撤了人工单必须推送():
    """09:00 撤了两张单却一条推送都没有，用户 8 小时后才发现。"""
    ex = _Ex()
    eng = _engine(ex)
    eng.db = _Db()
    pushes = []
    eng._push = lambda title, body, **k: pushes.append((title, body, k))
    w = CancelWarrant(thesis_id="tid", purpose="挂单开仓", need_margin=54.22,
                      avail_margin=5.36, shortfall=48.86, risk_u=8.0,
                      risk_cap_u=8.0, granted=True)
    await eng._reclaim_margin("tid", 54.22, warrant=w)
    assert len(pushes) == 1, "撤一张单必须推一条，实际推了 %d 条" % len(pushes)
    assert "撤单" in pushes[0][0]
    assert "aos_user_a" in pushes[0][1]
    # 撤销不该被节流：节流会让「撤了三张只报一张」变成新的静默。
    assert pushes[0][2].get("min_gap_s") == 0
