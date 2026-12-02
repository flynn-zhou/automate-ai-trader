# -*- coding: utf-8 -*-
"""重启恢复：**同一来源的多笔未平仓行必须合并，不能只留一行**。

2026-12-02 生产事故（每次部署重启都踩一次）：

    `trades` 是「一行 = 一个 lot」（BOOK-1）。一笔仓本来就对应多行：
    加仓、分批接管、部分平仓各写一行。而 `attach()` 原来对每个来源
    只保留**第一行**、把其余直接丢掉。

    它造成的不是「少恢复一点」，而是**永久累积的偏离**：

        本地账丢掉一部分 → 小于真实持仓
        → 紧接着对账把少掉的当「外来成交」再接管一次 → 又写一行
        → 而那一行描述的正是刚被丢掉的那笔量

    生产实测（12-02 三次重启后）未平仓 4 行合计 **0.080**，
    交易所 **0.050**，其中 #65/#67 是同一笔成交被记了两次
    （qty 都是 0.015、价都是 59715.00、entry_ts 都是 07:10:36）：

        #65 0.015 @59715.00 (07:10:36 manual)
        #66 0.035 @60073.77 (07:37:19 unknown)
        #67 0.015 @59715.00 (07:44:08 manual)   ← 与 #65 同一笔
        #70 0.015 @59652.00 (09:11:36 manual)

    每重启一次就多记一份：0.05 → 0.065 → 0.08 → 下次 0.115。

★ 这组测试钉的是**两条**方向相反的钉子：

    1. 多行必须**如实汇总**（不能丢行，否则越滚越多）
    2. 汇总出来比交易所多，必须交给**既有**的「交易所比本地账少」路径
       按真实成交平掉，而不是在恢复阶段去猜「哪几行是重复的」

  第 2 条尤其重要：在这里去重是拿本地数据否定本地数据，猜错的方向
  （少算）会让对账又接管一次，正好复现事故。真实持仓只有交易所知道。
"""
import logging

import pytest

from ai_trader.config import AppCfg
from ai_trader.guard import Guard
from ai_trader.trading import engine as E
from ai_trader.trading.trend import TrendStrategy
from ai_trader.trade_db import ADOPT_REASON

PX = 60000.0

#: 生产现场那 4 行，按 id 倒序（`db.open_trades()` 的真实顺序）。
PROD_ROWS = [
    {"id": 70, "symbol": "BTCUSDT", "side": "long", "qty": 0.015,
     "entry_ts": 1796191896000, "entry_price": 59652.00,
     "stop_price": 0.0, "target_price": 0.0, "open_reason": ADOPT_REASON,
     "paper": 0, "max_hold_bars": 10 ** 9, "fee": 0.0, "origin": "manual"},
    {"id": 67, "symbol": "BTCUSDT", "side": "long", "qty": 0.015,
     "entry_ts": 1796182236000, "entry_price": 59715.00,
     "stop_price": 0.0, "target_price": 0.0, "open_reason": ADOPT_REASON,
     "paper": 0, "max_hold_bars": 10 ** 9, "fee": 0.0, "origin": "manual"},
    {"id": 66, "symbol": "BTCUSDT", "side": "long", "qty": 0.035,
     "entry_ts": 1796179239000, "entry_price": 60073.77,
     "stop_price": 0.0, "target_price": 0.0, "open_reason": ADOPT_REASON,
     "paper": 0, "max_hold_bars": 10 ** 9, "fee": 0.0, "origin": "unknown"},
    {"id": 65, "symbol": "BTCUSDT", "side": "long", "qty": 0.015,
     "entry_ts": 1796182236000, "entry_price": 59715.00,
     "stop_price": 0.0, "target_price": 0.0, "open_reason": ADOPT_REASON,
     "paper": 0, "max_hold_bars": 10 ** 9, "fee": 0.0, "origin": "manual"},
]


class _Hub:
    def publish(self, *a, **k):
        pass


class _Feed:
    def __init__(self, px=PX):
        self.last_price = px
        self.cfg = AppCfg()
        self.hub = _Hub()
        self.src = "WS"
        self.bar_hooks = []
        self.agg = self

    def current(self, iv):
        px = self.last_price
        return type("B", (), {"high": px, "low": px, "close": px,
                              "open": px, "closed": True})()


class _ExFill:
    """带成交历史能力的执行器替身（`aos_*` = 用户手工单）。"""

    name = "live"
    supports_fill_history = True

    def __init__(self, qty, fills):
        self.qty = qty
        self.fills = fills

    async def equity(self):
        return {"balance": 100.0, "unrealized": 0.0,
                "equity": 100.0 + self.qty * PX,
                "position_qty": self.qty,
                "position_side": "long" if self.qty else ""}

    async def mark_price(self):
        return PX

    async def position(self):
        return {"qty": self.qty, "entry": PX,
                "side": "long" if self.qty else ""}

    async def recent_fills(self, days_back=7):
        return self.fills


class _DB:
    """只实现恢复 + 平仓记账需要的接口。"""

    def __init__(self, rows):
        self.rows = rows
        self.limits = []
        self.closed = []
        self.risks = []

    # --- 恢复路径 ---
    def open_trades(self, limit=5):
        self.limits.append(limit)
        return list(self.rows)[:limit]      # 像真库一样受 limit 约束

    def open_trade(self):
        return self.rows[0] if self.rows else None

    # --- 记账 ---
    def close_trade(self, d):
        self.closed.append(d)

    def log_risk(self, k, m):
        self.risks.append((k, m))

    def log_decision(self, *a, **k): pass
    def log_order(self, d): pass
    def log_fill(self, d): pass
    def log_equity(self, d): pass

    def log_trade(self, d):
        return 1


def _engine(rows, ex=None, guard=None):
    cfg = AppCfg()
    cfg.trading.strategy = "trend"
    cfg.trading.exec_market = "live"
    cfg.trading.sma_lookback = 5
    db = _DB(rows)
    g = guard if guard is not None else Guard(cfg)
    e = E.DecisionEngine(cfg, _Feed(), ex or _ExFill(0.0, []), db, guard=g)
    e.trend = TrendStrategy(cfg.trading, symbol="BTCUSDT")
    e.trend.seeded = True
    e.trend.need_reconcile = False
    return e, db, g


# ======================================================================
# 一、合并本身
# ======================================================================

def test_四次重启攒下的四行接管仓必须合并成一笔():
    """生产现场的 4 行 → 恢复成一笔 0.08（而不是只留 0.015）。"""
    e, _, _ = _engine(PROD_ROWS)
    e.attach()
    p = e.adopted_pos
    assert p is not None, "接管仓没恢复出来"
    assert p["qty"] == pytest.approx(0.08), (
        u"恢复出的持仓量 %r ≠ 各行之和 0.08。丢掉行会让本地账小于真实持仓，"
        u"接着对账又把少掉的当外来成交接管一次，账越滚越多。" % (p["qty"],))
    assert len(e._lots_of(p)) == 4, (
        u"4 行应该还原成 4 个 lot（一行就是一个 lot）")
    # 均价必须是按量加权的，不能是任何单行的价
    want = (0.015 * 59715.00 + 0.015 * 59715.00 + 0.035 * 60073.77
            + 0.015 * 59652.00) / 0.08
    assert p["entry"] == pytest.approx(want, abs=1e-6), (
        u"合并后的入场价必须是加权均价 %.4f，实际 %r" % (want, p["entry"]))


def test_合并后每个lot都要带上库里那一行的id():
    """没有 id，平仓只能按 (entry_ts, side) 模糊匹配。

    #65 和 #67 的 entry_ts 完全相同（同一毫秒被接管）——
    模糊匹配会把第二腿的平仓数据盖到第一腿那行上，剩下那行还开着，
    下次重启又被接管一次，正是这次要修的循环。
    """
    e, _, _ = _engine(PROD_ROWS)
    e.attach()
    ids = [l.get("id") for l in e._lots_of(e.adopted_pos)]
    assert ids == [70, 67, 66, 65], u"lot 必须各自带行 id，实际 %r" % (ids,)
    assert all(i for i in ids), u"有 lot 丢了 id：%r" % (ids,)


def test_只有一行时行为与以前完全一致():
    """兼容：老库/新仓只有一行，恢复结果不该有任何变化。"""
    one = [dict(PROD_ROWS[0], qty=0.02, entry_price=60000.0)]
    e, _, _ = _engine(one)
    e.attach()
    p = e.adopted_pos
    assert p["qty"] == pytest.approx(0.02)
    assert p["entry"] == pytest.approx(60000.0)
    assert len(e._lots_of(p)) == 1


def test_方向相反的两行不许相加(caplog):
    """合并是把量加在一起；方向相反时相加等于凭空造仓。

    `trades` 里真有可能躺着互相抵消的两笔（反向开仓还没被平掉）。
    这时只能保留最新一笔并报错，让对账去关，绝不能 sum。
    """
    rows = [dict(PROD_ROWS[0], qty=0.02, side="long"),
            dict(PROD_ROWS[1], qty=0.05, side="short")]
    e, _, _ = _engine(rows)
    with caplog.at_level(logging.ERROR):
        e.attach()
    p = e.adopted_pos
    assert p["qty"] == pytest.approx(0.02), (
        u"多空两行被加成了 %r —— 凭空造出一个更大的仓" % (p["qty"],))
    assert any("方向相反" in r.getMessage() for r in caplog.records), (
        u"方向相反时必须报错留痕，否则没人知道库里有互相抵消的两笔")


def test_恢复时读的行数上限不再只有五行():
    """`open_trades()` 默认只取 5 行，攒到第 6 行就会被静默丢掉。"""
    rows = [dict(PROD_ROWS[0], id=100 + i, qty=0.01) for i in range(8)]
    e, db, _ = _engine(rows)
    e.attach()
    assert db.limits and db.limits[0] >= 8, (
        u"恢复只请求了 %r 行 —— 数据库里 8 行未平仓，读不全就又丢行"
        % (db.limits,))
    assert e.adopted_pos["qty"] == pytest.approx(0.08), (
        u"8 行 × 0.01 应恢复成 0.08，实际 %r" % (e.adopted_pos["qty"],))


def test_接管仓恢复不派生系统止损(caplog):
    """裁决 C：接管仓的系统止损必须就是 0，恢复时不许「推一个再清掉」。

    ★ 以前 `_pos_from_row` 照样调 `_fallback_stop(adopted=True)` 推一个
      止损出来，紧接着 `_sync_adopted_stop_order` 一句
      `if stop > 0: pos["stop"] = 0.0` 把它原地清零 —— 推出来只为了丢掉，
      中间白打两条 CRITICAL「人工仓无止损价，按爆仓距离推导的 1.618%重算为
      58686.7」（生产每次重启 2 条，一行 lot 一条）。

      这不只是噪声：`stop=0` 在这里表达的是**裁决 C 的正常状态**
      （止损不由系统管），不是「数据脏了」。用 CRITICAL 描述正常状态，
      代价是这条日志再也提示不了真正的缺失。
    """
    with caplog.at_level(logging.DEBUG):
        e, _, _ = _engine(PROD_ROWS)
        e.attach()
    slot = e.adopted_pos
    assert float(slot.get("stop") or 0.0) == 0.0, (
        u"接管仓恢复出了系统止损 %r —— 裁决 C 说它必须是 0"
        % (slot.get("stop"),))
    assert len(e._lots_of(slot)) == 4, "合并逻辑不该被这条改动影响"
    crit = [r for r in caplog.records if r.levelno >= logging.CRITICAL]
    assert not crit, (
        u"恢复接管仓时打了 %d 条 CRITICAL（正常状态被报成告警）：%r"
        % (len(crit), [r.getMessage()[:80] for r in crit]))


def test_策略仓恢复仍然派生止损():
    """★ 别改过头：策略仓缺止损确实该补一个（那是真缺失，不是裁决 C）。"""
    row = dict(PROD_ROWS[0], open_reason="", origin="SYSTEM",
               stop_price=0.0)
    e, _, _ = _engine([row])
    e.attach()
    assert e.pos is not None
    assert float(e.pos.get("stop") or 0.0) > 0, (
        u"策略仓缺止损时没有兜底 —— 仓位会一直挂到跌破 SMA 才出场")


# ======================================================================
# 二、合并出来的「本地 > 交易所」靠既有路径收敛（不许硬停）
# ======================================================================

@pytest.mark.asyncio
async def test_端到端_重启后本地账比交易所多_按成交对齐不硬停():
    """生产现场：本地 0.08 / 交易所 0.05，差额由用户手工成交解释。

    修之前：恢复只留 1 行 → 本地 0.015 / 交易所 0.05 → 差 +0.035
            → 归因不了就是 unknown → **硬停**（每次重启都踩）。

    修之后：如实汇总 0.08 → 交易所少 0.03 → 走既有的
            「交易所比本地账少」路径按真实成交平掉 → 继续交易。
    """
    fills = [{"client_id": "aos_manual_cut", "qty": 0.03,
              "price": 59800.0, "commission": 0.02,
              "ts": 1796192000000, "side": "SELL"}]
    ex = _ExFill(0.05, fills)
    e, db, g = _engine(PROD_ROWS, ex=ex)
    e.attach()
    assert e.adopted_pos["qty"] == pytest.approx(0.08)

    await e.reconcile_live()

    ok, why = g.can_open()
    assert ok, ("重启后不该硬停，实际 can_open=%r（%s）" % (ok, why))
    assert g.st.halted_hard is False
    total = 0.0
    for slot in (e.pos, e.adopted_pos):
        if slot:
            total += abs(float(slot.get("qty") or 0.0))
    assert total == pytest.approx(0.05, abs=1e-9), (
        u"本地账必须对齐到交易所的 0.05，实际合计 %r" % (total,))
    assert any(k == "manual_position_closed" for k, _ in db.risks), (
        u"对齐必须留痕（risk=manual_position_closed）")


@pytest.mark.asyncio
async def test_端到端_多出来的部分按行id精确关账():
    """对齐时平掉的量必须落到**具体那几行**上（id 不能丢）。

    没有 id 就只能模糊匹配，而 #65/#67 的 entry_ts 一模一样 ——
    后果是同一行被关两次、另一行永远开着，下次重启又被接管。
    """
    fills = [{"client_id": "aos_manual_cut", "qty": 0.03,
              "price": 59800.0, "commission": 0.02,
              "ts": 1796192000000, "side": "SELL"}]
    e, db, _g = _engine(PROD_ROWS, ex=_ExFill(0.05, fills))
    e.attach()
    await e.reconcile_live()

    assert db.closed, "对齐时应该有平仓记账"
    ids = [d.get("id") for d in db.closed]
    assert all(i for i in ids), (
        u"平仓记录里丢了行 id：%r —— 只能退回 (entry_ts, side) 模糊匹配，"
        u"而 #65/#67 的 entry_ts 完全相同，会互相覆盖" % (ids,))
    assert len(set(ids)) == len(ids), (
        u"同一行被平了两次：%r（说明没按 id 精确关账）" % (ids,))
    assert sum(float(d.get("qty") or 0) for d in db.closed) == \
        pytest.approx(0.03, abs=1e-9), (
            u"平掉的量应为 0.03，实际 %r"
            % ([d.get("qty") for d in db.closed],))
