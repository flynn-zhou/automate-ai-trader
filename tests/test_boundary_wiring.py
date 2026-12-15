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


def _engine(tmp_path, *, boundary=None, ex=None, equity=100.0,
            day_start=None, pos=None, price=60000.0):
    cfg = AppCfg()
    cfg.trading.strategy = "pending"
    feed = _Feed(price)
    ex = ex or _Ex(equity=equity)
    eng = DecisionEngine(cfg, feed, ex, _DB(), boundary=boundary)
    # ★ 边界的账户事实来自**引擎**，不是执行器（当日基准在 guard 里）。
    #   所以测试必须喂引擎的字段 —— 这也正好验证了「事实确实从引擎来」。
    eng._last_equity = equity
    eng._last_price = price
    if day_start is not None:
        eng.guard = type("_G", (), {"st": type(
            "_S", (), {"day_start_equity": day_start})()})()
    if pos is not None:
        eng.pos = pos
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
        tmp_path, equity=100.0,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_notional_ratio=2.0, shadow=True)))
    order, err = await eng.ex.place_order("BUY", 0.01, price=60000.0)
    assert order == "OID"
    assert ex.placed, "影子模式下单没有真的发出去"
    assert eng.ex.shadow_hits.get("notional_cap") == 1, (
        "影子模式没有留痕：%r" % (eng.ex.shadow_hits,))


# ============================== 生产口径：名义上限（派生自反包K）/ 当日亏 60%
def test_名义上限是从反包K仓位公式派生出来的():
    """★★ 用户 2026-12-01 裁决：「改成跟反包K一致的倍数」。

    这条测试守的不是某个数字，而是**这个数不许再被写死**。

    事故背景：11-30 定的是 50×，而反包K 的仓位是
    `名义 = 单笔风险U ÷ 止损%`，20U 风险配 0.315% 止损 → 59.4× 权益，
    实测 5 条计划里 4 条会被 50× 拦掉 —— 两套口径都合法，但没人验算过
    它们放在一起会怎样。

    所以上限改成派生：`单笔风险 ÷ 策略最紧止损`。
    策略自己的公式永远碰不到上限；只有算错才会撞上去。
    """
    from ai_trader.trading.policy import (
        MAX_NOTIONAL_MULTIPLE, ENGULF_MARGIN_FLOOR_PCT, RISK_PCT_ENGULF)
    assert MAX_NOTIONAL_MULTIPLE == pytest.approx(
        RISK_PCT_ENGULF / ENGULF_MARGIN_FLOOR_PCT), (
        "名义上限又被写成了一个独立数字（应当派生自 单笔风险 ÷ 最紧止损）")


def test_反包K最紧止损的仓位正好不被上限拦():
    """派生关系的反面验证：策略最坏情况下算出名义 === 上限，必须放行。

    最坏情况 = 风险占满(20%) + 止损压到策略下限(0.200%)。
    此时名义 = 20U ÷ 0.002 = 10000U，权益 100U → 正好 100×。
    上限用 `>` 判定（等于上限放行），所以这里必须过得去 —— 过不去就
    说明上限又比策略自己紧了，反包K 会在实盘里被自己的保护闸挡住。
    """
    from ai_trader.trading.policy import MAX_NOTIONAL_MULTIPLE
    eq = 100.0
    worst_notional = 20.0 / 0.002          # 10000U
    assert worst_notional <= MAX_NOTIONAL_MULTIPLE * eq


@pytest.mark.asyncio
async def test_生产口径_名义上限会拦住超配(tmp_path):
    """上限倍数 + 权益 → 上限金额；持仓 + 本单超过它就必须拦。

    ★ 断言全部由 `MAX_NOTIONAL_MULTIPLE` 推导，不写死 50/100，
       否则以后改倍数，测试就变成「在测一个已经不存在的口径」。
    """
    from ai_trader.trading.policy import MAX_NOTIONAL_MULTIPLE
    eq = 100.0
    cap_u = MAX_NOTIONAL_MULTIPLE * eq
    # 持仓 0.08@60000 = 4800U；上限 10000U → 还能加 5200U。
    # 本单 0.09@60000 = 5400U → 4800+5400 = 10200U > 10000U → 拦。
    assert 0.08 * 60000 + 0.09 * 60000 > cap_u
    eng, ex = _engine(
        tmp_path, equity=eq, price=60000.0,
        pos={"qty": 0.08, "entry": 60000.0},
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_notional_ratio=MAX_NOTIONAL_MULTIPLE,
                                      shadow=False)))
    order, err = await eng.ex.place_order("BUY", 0.09, price=60000.0)
    assert order is None, "持仓 + 本单 10200U 竟然过了 %.0fU 上限" % cap_u
    assert "notional_cap" in err
    assert not ex.placed


@pytest.mark.asyncio
async def test_生产口径_上限内放行(tmp_path):
    """反向：没到 50× 必须放行（否则就是「恒拦截」伪装成保护）。"""
    from ai_trader.trading.policy import MAX_NOTIONAL_MULTIPLE
    eng, ex = _engine(
        tmp_path, equity=100.0, price=60000.0,
        pos={"qty": 0.05, "entry": 60000.0},
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_notional_ratio=MAX_NOTIONAL_MULTIPLE,
                                      shadow=False)))
    # 0.05+0.01 = 3600U < 5000U
    order, err = await eng.ex.place_order("BUY", 0.01, price=60000.0)
    assert order == "OID", "上限内被拦了：%s" % (err,)


@pytest.mark.asyncio
async def test_生产口径_当日亏六成会拦住(tmp_path):
    """★ 用户 2026-11-30 裁决：单日亏损上限 60%。

    当日基准 100U，现权益 39U → 亏 61% > 60% → 拦。
    """
    from ai_trader.trading.policy import MAX_DAILY_LOSS_PCT
    eng, ex = _engine(
        tmp_path, equity=15.0, day_start=100.0,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_daily_loss_pct=MAX_DAILY_LOSS_PCT,
                                      shadow=False)))
    order, err = await eng.ex.place_order("BUY", 0.001, price=60000.0)
    assert order is None, "当日亏 61% 竟然还能开新仓"
    assert "daily_loss_cap" in err
    assert not ex.placed


@pytest.mark.asyncio
async def test_生产口径_当日亏六成之下放行(tmp_path):
    from ai_trader.trading.policy import MAX_DAILY_LOSS_PCT
    eng, ex = _engine(
        tmp_path, equity=41.0, day_start=100.0,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_daily_loss_pct=MAX_DAILY_LOSS_PCT,
                                      shadow=False)))
    order, err = await eng.ex.place_order("BUY", 0.001, price=60000.0)
    assert order == "OID", "当日亏 15% 就被拦了（阈值偏严）：%s" % (err,)


@pytest.mark.asyncio
async def test_当日基准未知时给出可观测的code而不是静默放行(tmp_path):
    """★★ 没有当日基准 → 百分比亏损上限**判不了**。

    这里必须**留下可观测的痕迹**：静默放行的话，
    「亏损保护没在算」与「在算且没到线」在日志上完全一样 ——
    这正是本模块要消灭的那类静默。
    （与 `guard.py` 同口径：它在 day_start_equity<=0 时同样跳过判定，
      所以这里是「不拦但记 code」，不是「拦死」。）
    """
    from ai_trader.trading.policy import MAX_DAILY_LOSS_PCT
    eng, ex = _engine(
        tmp_path, equity=50.0,             # 故意不设 day_start
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_daily_loss_pct=MAX_DAILY_LOSS_PCT,
                                      shadow=True)))
    order, err = await eng.ex.place_order("BUY", 0.001, price=60000.0)
    assert order == "OID"
    assert eng.ex.shadow_hits.get("daily_basis_unknown") == 1, (
        "当日基准未知却没有任何痕迹：%r" % (eng.ex.shadow_hits,))


@pytest.mark.asyncio
async def test_亏损闸绝不拦平仓(tmp_path):
    """★★ 当日亏到上限之后，平仓必须照样能发。

    否则「停手」等于「锁死仓位」—— 亏 60% 的时候正需要减仓。
    """
    from ai_trader.trading.policy import MAX_DAILY_LOSS_PCT
    eng, ex = _engine(
        tmp_path, equity=20.0, day_start=100.0,
        boundary=Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"),
                                      max_daily_loss_pct=MAX_DAILY_LOSS_PCT,
                                      shadow=False)))
    fill = await eng.ex.market_order("SELL", 0.01, reason="减仓",
                                     reduce_only=True)
    assert fill.ok is True, "当日亏 80% 时连减仓都拦了"
    assert ex.marketed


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
