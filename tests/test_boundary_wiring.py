# -*- coding: utf-8 -*-
"""生产边界的**接线**测试：从引擎真实下单路径进去，确认边界真的在拦。

## 为什么必须有这个文件

`test_boundary.py` 测的是 `BoundaryExecutor` 自己的能力 —— 那是**隔离**测试。
隔离测试证明不了接线：即使引擎里根本不包装执行器，那 32 条也全绿。

这个项目已经因为「只测函数、不测接线」栽过两次：
  · `policy.describe()` 写好但零调用（2026-11-30，我自己犯的）；
  · BUS-A 里 `_blocked_gate` 裸名调用 → NameError，单元测试全绿，
    被 test_pending_wiring.py 抓到。

所以这里全部从 `DecisionEngine` 的真实入口进去，断言的是
**「引擎构造后 self.ex 是不是那个会拦的执行器」** 和
**「真正下单时单有没有被发出去」**。

★ 安全前提（也是本层的门槛）：`boundary=None` 时引擎**完全不包装**，
  行为与以前逐字节一致。所以这些测试不会改变任何既有测试的结果。
"""
import asyncio

import pytest

from ai_trader.config import AppCfg
from ai_trader.trading.boundary import Boundary, BoundaryCfg, BoundaryExecutor
from ai_trader.trading.engine import DecisionEngine


class _Hub:
    def publish(self, *a, **k):
        pass


class _Feed:
    def __init__(self, price=60000.0):
        self.last_price = price
        self.cfg = AppCfg()
        self.hub = _Hub()


class _DB:
    def __init__(self):
        self.risk = []
        self.orders = []
        self.fills = []
        self.decisions = []

    def log_order(self, d):
        self.orders.append(d)

    def log_fill(self, d):
        self.fills.append(d)

    def log_risk(self, *a, **k):
        self.risk.append((a, k))

    def log_decision(self, *a, **k):
        self.decisions.append((a, k))

    def log_trade(self, d):
        return 1

    def close_trade(self, d):
        pass


class _Ex:
    """会被拦的执行器替身：记录每一次真正被打到的下单。"""

    name = "fake"
    supports_pending = True

    def __init__(self, equity=100.0, day_pnl=0.0, price=60000.0):
        self.last_equity = equity
        self.day_realized_pnl = day_pnl
        self.last_price = price
        self.placed = []
        self.marketed = []

    async def equity(self):
        return {"balance": self.last_equity, "unrealized": 0.0,
                "equity": self.last_equity, "position_qty": 0.0,
                "position_side": ""}

    async def place_order(self, side, qty, **kw):
        self.placed.append((side, qty, kw))
        return ("OID", "")

    async def market_order(self, side, qty, **kw):
        self.marketed.append((side, qty, kw))
        from ai_trader.exchange.base import FillResult
        return FillResult(ok=True, price=self.last_price, qty=qty, fee=0.0,
                          order_id="FID", status="filled")


def _engine(tmp_path, *, boundary=None, ex=None):
    cfg = AppCfg()
    cfg.trading.strategy = "pending"
    feed = _Feed()
    ex = ex or _Ex()
    eng = DecisionEngine(cfg, feed, ex, _DB(), boundary=boundary)
    return eng, ex


# ================================================= 默认：完全不包装
def test_不传boundary时引擎用原执行器(tmp_path):
    """★ 门槛：用户还没裁决要不要强制生效，代码就不许改生产路径。"""
    eng, ex = _engine(tmp_path)
    assert eng.ex is ex, "没配边界却换了执行器 → 生产行为被悄悄改了"


def test_边界未配置任何上限时也不包装(tmp_path):
    """`BoundaryCfg()` 全空（连 kill 路径都没有）→ 不包装。

    ★ 为什么有这个区分：pass 进来一个全空的 Boundary 是「声明了要用边界、
      但什么都没配」。这时包装会让每次下单多走一层，
      却一条都判不了 —— 白增风险没有收益。

    ★ 反过来，**配了 kill 路径就必须包装**（见下一条）：
      kill switch 不需要任何数字裁决，是唯一可以零参数上线的保护，
      没理由等上限定了才生效。
    """
    eng, ex = _engine(tmp_path, boundary=Boundary(BoundaryCfg()))
    assert eng.ex is ex
    assert BoundaryCfg().active() is False


def test_只配kill路径也包装(tmp_path):
    """kill switch 零参数可用 → 配了路径就生效，不等上限。"""
    eng, ex = _engine(
        tmp_path,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"))))
    assert isinstance(eng.ex, BoundaryExecutor)


def test_配了上限就包装(tmp_path):
    eng, ex = _engine(
        tmp_path,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_notional_ratio=2.0)))
    assert isinstance(eng.ex, BoundaryExecutor)
    assert eng.ex.inner is ex, "代理必须包住原执行器，而不是替换它"


# ============================================ 真实下单路径确实被拦
@pytest.mark.asyncio
async def test_引擎挂单路径真的被kill_switch拦住(tmp_path):
    """从引擎的 `self.ex.place_order` 进去，确认单没有到执行器。"""
    (tmp_path / "KILL").write_text("测试停手", encoding="utf-8")
    eng, ex = _engine(
        tmp_path,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_notional_ratio=2.0, shadow=False)))
    order, err = await eng.ex.place_order("BUY", 0.01, price=60000.0)
    assert order is None, "kill switch 生效时单还是发出去了"
    assert "kill_switch" in err
    assert not ex.placed, "被拦的单到达了真实执行器"


@pytest.mark.asyncio
async def test_引擎市价开仓路径真的被拦(tmp_path):
    (tmp_path / "KILL").write_text("测试停手", encoding="utf-8")
    eng, ex = _engine(
        tmp_path,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_notional_ratio=2.0, shadow=False)))
    fill = await eng.ex.market_order("BUY", 0.001, reason="开仓")
    assert fill.ok is False
    assert "kill_switch" in (fill.reason or "")
    assert not ex.marketed


@pytest.mark.asyncio
async def test_引擎平仓路径在kill_switch下仍然通畅(tmp_path):
    """★★ 最重要的接线断言。

    引擎平仓一律走 `market_order(..., reduce_only=True)`
    （engine.py 里 3 处：接管仓减仓/出场、挂单平仓、策略平仓）。
    这些必须全部放行 —— 否则「停手」等于「连平仓也不行」。
    """
    (tmp_path / "KILL").write_text("测试停手", encoding="utf-8")
    eng, ex = _engine(
        tmp_path,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_notional_ratio=0.0001, shadow=False)))
    fill = await eng.ex.market_order("SELL", 0.001, reason="止损",
                                     reduce_only=True)
    assert fill.ok is True, "平仓被边界拦住了 —— 停手时连仓都平不掉"
    assert ex.marketed, "平仓单没有到达真实执行器"


@pytest.mark.asyncio
async def test_拦截会写boundary_blocked风险事件(tmp_path):
    """★ 不写库的拦截等于没发生：事后统计分不开
    「系统生病（order_failed）」与「系统被自己拦（boundary_blocked）」。"""
    (tmp_path / "KILL").write_text("x", encoding="utf-8")
    eng, _ = _engine(
        tmp_path,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_notional_ratio=2.0, shadow=False)))
    await eng.ex.place_order("BUY", 0.01, price=60000.0)
    names = [a[0] for a, _ in eng.db.risk if a]
    assert "boundary_blocked" in names, (
        "拦截没有写 risk 事件，实际记录：%r" % (names,))


@pytest.mark.asyncio
async def test_影子模式下真实下单照常发生(tmp_path):
    """影子期绝不能改变任何真实行为 —— 唯一的产物是记录。"""
    eng, ex = _engine(
        tmp_path,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_notional_ratio=2.0, shadow=True)))
    order, err = await eng.ex.place_order("BUY", 0.01, price=60000.0)
    assert order == "OID"
    assert ex.placed, "影子模式下单没有真的发出去"
    assert eng.ex.shadow_hits.get("notional_cap") == 1, (
        "影子模式没有留痕：%r" % (eng.ex.shadow_hits,))


# ==================================== 覆盖面：执行器只有这些出站口
def test_执行器出站口只经过代理(tmp_path):
    """★ 覆盖面的结构性保证：引擎只通过 `self.ex` 下单。

    这条断言的是**现状**（`self.ex.place_order` / `self.ex.market_order`
    是仅有的两个增加风险的入口），所以哪天有人绕过 `self.ex` 直接
    调别的执行器，这条会红 —— 让人必须来解释为什么多了一个出站口。
    """
    import glob
    import os
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    risky = []
    for p in glob.glob(os.path.join(root, "ai_trader/trading/*.py")):
        if os.path.basename(p) in ("boundary.py",):
            continue
        with open(p, encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                if re.search(r"\bex\.(place_order|market_order)\(", line):
                    risky.append("%s:%d" % (os.path.basename(p), i))
    # engine 里 place_order 1 处 + market_order 4 处（含 1 处注释说明）
    assert len(risky) <= 6, (
        "增加风险的下单点变多了（%d 处：%s）—— 每一处都必须走 self.ex，"
        "否则边界代理覆盖不到" % (len(risky), ", ".join(risky)))
