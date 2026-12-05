# -*- coding: utf-8 -*-
"""T153：成交后挂 **reduce_only 限价止盈单**（maker），背面是"不许没有出场"。

## 为什么做（docs/REPORT-跌破支撑策略.md 第十/十一节）

    15m n=470   净期望 +0.0509R → +0.1014R
    毛期望与胜率**一字不差**（+0.3257 / 44.3%）
    选参段 +0.1325 / 留出段 +0.0289   ← 本策略第一个两段同正的配置

变的只有那 44% 的 target 出场费率：taker 0.05% → maker 0.02%。
机制很窄，也很容易做错，所以下面每一条都对应一个**已经想过的事故形态**：

1. 这张单必须是 reduceOnly + 反方向 —— 否则止盈单会变成反向开仓。
2. 它是**限价单挂在目标价上**，不是"目标价触发出场"：前者 maker，后者 taker。
3. 挂不上必须喊（日志 + 风险事件 + 推送），不许静默退回 taker。
4. 目标价变了（加仓那段会收紧）必须撤旧挂新，否则止盈挂在过时价位上。
5. 仓位消失必须撤残留单，否则下一笔仓会被它误平。
6. 成交了必须**当场记账**：否则对账会把它判成"我方单成交、回报丢了"
   → guard.position_mismatch → **硬停交易**。止盈是 44% 的出场方式，
   不能每笔止盈都硬停一次。
7. 本地市价平仓那条路**必须还在**：限价单可能挂不上、可能只差一个 tick
   不成交 —— 一张都挂不上时仓位仍要有一个出口。
"""
import asyncio
from types import SimpleNamespace

import pytest

from ai_trader.exchange.base import CANCELED, FILLED, CancelReport
from ai_trader.trading import engine as E


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


class _Order(object):
    """交易所回报的单子形状（与 exchange/base.PendingOrder 字段对齐）。"""

    def __init__(self, oid="888", status="NEW", price=0.0, qty=0.0,
                 avg=0.0, executed=None, cid="", side="SELL", otype="LIMIT",
                 reduce_only=True):
        self.reduce_only = reduce_only
        self.order_id = oid
        self.status = status
        self.price = price
        self.qty = qty
        self.avg_price = avg
        self.executed_qty = qty if executed is None else executed
        self.client_id = cid
        self.side = side
        self.type = otype


class _Ex(object):
    name = "live"

    def __init__(self, existing=None, place_err="", cancel_rep=None):
        self.placed = []
        self.queries = []
        self.cancelled = []
        self._existing = existing
        self._place_err = place_err
        self._cancel_rep = cancel_rep or CancelReport(state=CANCELED)

    async def place_order(self, side, qty, **kw):
        self.placed.append(dict(kw, side=side, qty=qty))
        if self._place_err:
            return None, self._place_err
        o = _Order(price=kw.get("price") or 0.0, qty=qty,
                   cid=kw.get("client_id") or "", side=side,
                   reduce_only=bool(kw.get("reduce_only", False)))
        # 交易所的挂单簿：挂上去就查得到（幂等/认回靠的就是这一步）
        self._existing = o
        return o, ""

    async def query_order(self, order_id="", client_id=""):
        self.queries.append(client_id or order_id)
        return self._existing

    async def open_orders(self, symbol=None):
        """真实执行器有这张表（重启后按前缀认回就靠它），替身必须也给。

        ★ 2026-12-05 生产事故后补：认回改成了「扫未成交单按前缀匹配」，
          替身没有 open_orders 时这条路径会静默返回 None → 判成"没有单"
          → 重挂一张。测试要覆盖的正是这条路径。
        """
        self.opened = getattr(self, "opened", 0) + 1
        cur = self._existing
        if cur is None:
            return []
        if str(getattr(cur, "status", "")).upper() not in ("NEW", "PARTIALLY_FILLED"):
            return []
        return [cur]

    async def round_price(self, px):
        return round(float(px), 1)

    async def cancel_order_report(self, order_id="", client_id=""):
        self.cancelled.append((order_id, client_id))
        rep = self._cancel_rep
        # 撤掉了 → 挂单簿里不再有它；撤单时发现已成交 → 它是 FILLED
        self._existing = (_Order(status="FILLED", price=rep.avg_price,
                                 qty=rep.filled_qty, avg=rep.avg_price,
                                 executed=rep.filled_qty)
                          if rep.filled else None)
        return rep


class _Pending(object):
    def __init__(self):
        self.exits = []

    def get(self, tid):
        return None

    def set_exit(self, tid, ts, price, net_r, note="", priced=None):
        self.exits.append({"tid": tid, "ts": ts, "price": price,
                           "net_r": net_r, "priced": priced})

    def set_fill(self, tid, ts, price):
        pass


class _DB(object):
    def __init__(self):
        self.risks = []
        self.closes = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def close_trade(self, t):
        self.closes.append(t)

    def log_decision(self, *a, **kw):
        pass

    def risk_kinds(self):
        return [k for k, _ in self.risks]


_BIND = ("_system_target_state", "_maintain_system_target", "_is_pending",
         "_query_system_target_order", "_find_system_target_on_exchange",
         "_verify_reduce_only", "_sweep_orphan_exit_orders",
         "_book_system_target_fill",
         "_reap_system_target_fill", "_cancel_system_target_order",
         "_est_target_fee", "_book_pending_exit", "_settle_close",
         "_lots_of", "_push_lot", "_system_stop_state",
         "_cancel_system_stop_order", "_stop_fail_once")


def _st(pos=None, ex=None, strategy="pending"):
    st = SimpleNamespace()
    st.ex = ex or _Ex()
    st.db = _DB()
    st.tcfg = SimpleNamespace(symbol="BTCUSDT", strategy=strategy, paper=False,
                              is_spot=False)
    st.pos = pos
    st.adopted_pos = None
    st.feed = None
    st.pending = _Pending()
    st.pushes = []
    st._system_target = {}
    st._system_stop = {}
    st._qty_step = lambda: 0.001
    st._norm_side = lambda s: (s or "").lower()

    def _push(title, body="", **kw):
        st.pushes.append((title, body, kw))

    st._push = _push
    for n in _BIND:
        raw = E.DecisionEngine.__dict__.get(n)
        if isinstance(raw, staticmethod):
            st.__dict__[n] = raw.__func__
        else:
            st.__dict__[n] = lambda *a, _n=n, **kw: getattr(
                E.DecisionEngine, _n)(st, *a, **kw)
    return st


def _pos(entry=100.0, stop=95.0, target=120.0, qty=0.01, side="long",
         ts=1795000000000):
    return {"side": side, "qty": qty, "entry": entry, "stop": stop,
            "target": target, "entry_ts": ts, "fee": 0.05, "paper": 0,
            "open_reason": E.PENDING_FILL_REASON,
            "lots": [{"qty": qty, "entry": entry, "ts": ts, "fee": 0.05}]}


# ------------------------------------------------- 1. 挂出的单子长什么样

def test_target_order_is_a_reduce_only_limit_at_target_price():
    """成交后必须挂一张 reduceOnly 的**限价**单，价格就是目标价。"""
    st = _st(pos=_pos())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))

    assert len(st.ex.placed) == 1, "没有挂止盈单：%r" % (st.ex.placed,)
    o = st.ex.placed[0]
    assert o["order_type"] == "LIMIT", (
        "不是限价单就不是 maker —— 整个改造的唯一目的就是换掉这笔费率")
    assert o["reduce_only"] is True, (
        "★ 不是 reduceOnly：止盈单有可能变成反向开仓")
    assert o["side"] == "SELL", "多头仓的止盈单必须是 SELL"
    assert o["price"] == pytest.approx(120.0)
    assert o["qty"] == pytest.approx(0.01)
    assert "stop_price" not in o, "限价单不许带触发价（那是 taker 路径）"
    assert o["client_id"].startswith("AI-TPT-"), (
        "止盈单的 client_id 必须以 AI-TPT- 开头（与地板单 AI-SLP- 区分，"
        "否则事后反查'谁平的'会查到另一张单）：%r" % (o["client_id"],))


def test_short_position_target_order_is_a_buy():
    st = _st(pos=_pos(side="short", entry=100.0, stop=105.0, target=80.0))
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    o = st.ex.placed[0]
    assert o["side"] == "BUY", "空头仓的止盈单必须是 BUY（平的唯一方向）"
    assert o["reduce_only"] is True


def test_target_order_is_idempotent_when_already_aligned():
    """已对齐就不许再发请求 —— 每 3 秒一次，重复挂会打爆限频。"""
    st = _st(pos=_pos())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert len(st.ex.placed) == 1, "重复挂了：%r" % (st.ex.placed,)


def test_target_order_is_adopted_after_restart_instead_of_replaced():
    """重启后内存是空的，但交易所上那张单还在 → 认回来，不许重挂。

    重挂会撞币安的 -4116（clientOrderId 重复），而且"多一张单"本身就是
    下一笔仓被误平的风险。
    """
    existing = _Order(oid="777", status="NEW", price=120.0, qty=0.01,
                      cid="AI-TPT-1795000000000")
    st = _st(pos=_pos(), ex=_Ex(existing=existing))
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert st.ex.placed == [], "重启后重挂了：%r" % (st.ex.placed,)
    assert st._system_target.get("oid") == "777"


def test_target_order_is_repriced_when_target_tightens():
    """加仓会收紧目标价 —— 旧单必须撤掉重挂（否则止盈挂在过时价位上）。"""
    st = _st(pos=_pos())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    st.pos["target"] = 115.0
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))

    assert len(st.ex.cancelled) == 1, "目标价变了却没撤旧单：%r" % (st.ex.cancelled,)
    assert len(st.ex.placed) == 2, "目标价变了却没挂新单"
    assert st.ex.placed[-1]["price"] == pytest.approx(115.0)


def test_target_order_is_skipped_when_target_already_passed():
    """目标价已被现价穿过：不挂。

    那一瞬间挂限价单会立刻吃掉对手盘（taker，与本地市价平仓同价），
    却多出一张单要管；而本地市价平仓在同一根 K 上就会执行。
    """
    st = _st(pos=_pos())
    _run(E.DecisionEngine._maintain_system_target(st, 121.0))
    assert st.ex.placed == [], "目标价已穿过还挂了单：%r" % (st.ex.placed,)


# ------------------------------------------------- 2. 失败必须喊

def test_place_failure_is_recorded_and_pushed():
    st = _st(pos=_pos(), ex=_Ex(place_err="-4120 不支持该挂单类型"))
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert st.ex.placed, "没有尝试挂单（那这条测试就没有意义）"
    assert "pending_target_order_failed" in st.db.risk_kinds(), (
        "挂失败没有落风险事件 —— 止盈会静默退回 taker，日志里看不出来")
    assert st.pushes, "挂失败没有推送 —— 净期望的改善悄悄归零"
    assert st._system_target == {}, "挂失败还留着本地记录 → 下一轮不会重挂"


def test_place_failure_keeps_retrying_next_tick():
    """失败必须仍然重试（保护不能没有），只是**记录**退避。"""
    st = _st(pos=_pos(), ex=_Ex(place_err="boom"))
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert len(st.ex.placed) == 2, "失败之后没有重试：%r" % (st.ex.placed,)


# ------------------------------------------------- 3. 仓位消失 → 撤残留单

def test_leftover_target_order_is_cancelled_when_position_is_gone():
    """仓在别处消失（强平/手工平/对账修正）而单子还挂着 → 必须撤掉。"""
    st = _st(pos=_pos())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert st._system_target.get("oid")

    st.pos = None
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert len(st.ex.cancelled) == 1, "仓位没了却没撤止盈单：%r" % (st.ex.cancelled,)
    assert st._system_target == {}


# ------------------------------------------------- 4. 成交了 → 当场记账

def test_filled_target_order_books_the_exit_immediately():
    """限价止盈成交 → 按交易所回报的成交价**立刻**关账。

    ★ 这是本改动最危险的一条：不记账的话，对账会把"止盈正常兑现"判成
      "我方单成交、回报丢了" → guard.position_mismatch → 硬停交易。
      止盈是这套策略 44% 的出场方式 —— 不能每笔止盈都硬停一次。
    """
    st = _st(pos=_pos())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))     # 先把单挂上
    st.ex._existing = _Order(oid="888", status="FILLED", price=120.0,
                             qty=0.01, avg=120.0, executed=0.01,
                             cid="AI-TPT-1795000000000")

    _run(E.DecisionEngine._maintain_system_target(st, 111.0))

    assert st.pos is None, "止盈成交了但仓位还留着 → 下一轮会再市价平一遍"
    assert len(st.db.closes) == 1, "成交了没有关账：%r" % (st.db.closes,)
    row = st.db.closes[0]
    assert row["exit_price"] == pytest.approx(120.0), (
        "关账用的不是交易所的成交价：%r" % (row["exit_price"],))
    assert row["qty"] == pytest.approx(0.01)
    # 毛 (120-100)*0.01 = 0.2U；费 = 开仓费 0.05 + 平仓 maker 0.01*120*0.0002
    assert row["pnl_gross"] == pytest.approx(0.2)
    assert row["fee"] == pytest.approx(0.05 + 0.01 * 120 * 0.0002, abs=1e-9), (
        "平仓费不是按 maker 估的：%r" % (row["fee"],))
    assert row["exit_price_known"] == 1


def test_filled_target_order_writes_net_r():
    """成交后 net_r 必须落库（否则实盘 R 账本又变成死字段）。"""
    st = _st(pos=_pos())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    st.ex._existing = _Order(status="FILLED", price=120.0, qty=0.01,
                             avg=120.0, executed=0.01)
    _run(E.DecisionEngine._maintain_system_target(st, 111.0))
    assert st.pending.exits, "止盈成交后没有落 net_r"
    assert st.pending.exits[0]["net_r"] > 0


def test_partially_filled_target_order_does_not_close_the_books():
    """只成交了一部分：仓位还在，不许拿半仓当整仓关掉。"""
    st = _st(pos=_pos())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    st.ex._existing = _Order(status="FILLED", price=120.0, qty=0.01,
                             avg=120.0, executed=0.004)
    _run(E.DecisionEngine._maintain_system_target(st, 111.0))
    assert st.pos is not None, "部分成交就把整笔仓关了：账与仓位分叉"
    assert st.db.closes == []


# ------------------------------------------------- 5. 撤单时才发现已成交

def test_cancel_that_discovers_a_fill_books_instead_of_clearing():
    """撤单返回 FILLED ≠ 撤单成功：仓已经变了，必须先记账。"""
    st = _st(pos=_pos())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    st.ex._cancel_rep = CancelReport(state=FILLED, filled_qty=0.01,
                                     avg_price=120.0)
    st.pos = dict(st.pos, target=130.0)    # 触发一次重挂 → 先撤旧单
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))

    assert st.pos is None, "撤单时发现已成交，却没关账"
    assert len(st.db.closes) == 1
    assert st.db.closes[0]["exit_price"] == pytest.approx(120.0)
    assert "pending_target_filled_on_cancel" in st.db.risk_kinds()


# ------------------------------------------------- 6. 兜底：市价路径还在

def test_pending_close_prefers_the_target_fill_over_a_market_order():
    """平仓前先问止盈单：成交了就按它的价记账，不再市价砸一遍。"""
    st = _st(pos=_pos())
    calls = {"market": 0}

    async def _market(*a, **kw):
        calls["market"] += 1
        return SimpleNamespace(ok=True, price=119.0, fee=0.001)

    async def _reap(why="", cid=""):
        st.pos = None
        return True

    st.ex.market_order = _market
    st._reap_system_target_fill = _reap
    _run(E.DecisionEngine._pending_close(
        st, SimpleNamespace(thesis_id="甲|up|1|100.0", reason="止盈"), None))
    assert calls["market"] == 0, (
        "止盈单已经成交了还市价平一遍 —— 交易所会按 reduceOnly 直接拒，"
        "而账还开着")


def test_pending_close_still_markets_out_when_target_did_not_fill():
    """★ 兜底必须仍在：止盈单没成交时，市价平仓照旧执行。"""
    st = _st(pos=_pos())
    calls = {"market": 0}

    async def _market(*a, **kw):
        calls["market"] += 1
        return SimpleNamespace(ok=True, price=119.0, fee=0.001)

    async def _reap(why="", cid=""):
        return False

    st.ex.market_order = _market
    st.ex.query_order = None
    st._reap_system_target_fill = _reap
    _run(E.DecisionEngine._pending_close(
        st, SimpleNamespace(thesis_id="甲|up|1|100.0", reason="止盈"), None))
    assert calls["market"] == 1, (
        "止盈单没成交时市价兜底没了 —— 仓位会变成没有出场")
    assert len(st.db.closes) == 1


# ------------------------------------------------- 7. 不该动的别动

def test_paper_and_non_pending_strategies_are_untouched():
    """纸面没有真实撮合；非挂单策略的出场口径没被这次改动碰过。"""
    ex = _Ex()
    ex.name = "paper"
    st = _st(pos=_pos(), ex=ex)
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert st.ex.placed == []

    ex2 = _Ex()
    st2 = _st(pos=_pos(), ex=ex2, strategy="trend")
    _run(E.DecisionEngine._maintain_system_target(st2, 110.0))
    assert ex2.placed == []


def test_target_order_is_cancelled_when_qty_rounds_below_one_step():
    """手数取整后不足一个步长：挂不出去，撤单而不是硬挂。"""
    st = _st(pos=_pos(qty=0.0001))          # step=0.001
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert st.ex.placed == [], "不足一个步长还去挂单：%r" % (st.ex.placed,)

# ------------------------------------------------- 8. 上线后的观测指标

# ------------------------------------------------- 9. 空转事故回归（2026-12-05）

class _ExStaleCid(_Ex):
    """复刻币安的真实行为：**按 clientOrderId 查会返回同 cid 里最早那张**。

    事故现场（2026-12-05 13:50~14:22 生产）：
        仓位 0.026 时挂了一张 0.026 @ 44138.30（cid AI-TPT-…）
        加仓到 0.052 后撤旧挂新（新单 0.052，cid 被复用同一个）
        下一 tick 按 cid 查 → 拿回**已撤的那张 0.026**
        → "已对齐"永远不成立 → 每 3 秒撤一次重挂一次，空转 30 分钟

    替身必须能重现这一点，否则这条 bug 在测试里根本不存在。
    """

    def __init__(self, **kw):
        super().__init__(**kw)
        self._first_by_cid = {}      # cid -> 第一次用这个 cid 挂出去的单（永不更新）

    async def place_order(self, side, qty, **kw):
        o, err = await super().place_order(side, qty, **kw)
        cid = kw.get("client_id") or ""
        if o is not None and cid and cid not in self._first_by_cid:
            self._first_by_cid[cid] = o
        return o, err

    async def query_order(self, order_id="", client_id=""):
        self.queries.append(order_id or client_id)
        if order_id:
            # 按 orderId 查：全局唯一，一定是刚刚那张
            return self._existing if getattr(self._existing, "order_id", "") == order_id else None
        return self._first_by_cid.get(client_id)   # 按 cid 查：最早那张（可能就是已撤的）


def test_query_by_cid_must_not_cause_endless_cancel_replace():
    """事故回归：加仓后**只许换一次**，之后必须稳定。

    这条测试的全部意义在最后两行断言：第二个 tick 不许再撤、不许再挂。
    写坏的表现是生产日志每 3 秒两条（撤一条、挂一条），刷 30 分钟。
    """
    ex = _ExStaleCid()
    st = _st(pos=_pos(qty=0.026), ex=ex)

    # tick 1：挂出 0.026
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert len(ex.placed) == 1
    st.pos["qty"] = 0.052                      # 加仓

    # tick 2：应撤旧挂新（一次）
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert len(ex.placed) == 2, "加仓后没有换上正确手数：%r" % (ex.placed,)
    assert ex.placed[-1]["qty"] == 0.052
    n_cancel = len(ex.cancelled)

    # tick 3/4/5：必须稳定，一次请求都不许再发
    for _ in range(3):
        _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert len(ex.placed) == 2, "还在空转重挂：%r" % (ex.placed[2:],)
    assert len(ex.cancelled) == n_cancel, "还在空转撤单：%r" % (ex.cancelled[n_cancel:],)


def test_each_placement_uses_a_distinct_client_id():
    """每次挂新单都要换 cid：同一个 cid 反复用，按 cid 查就永远串。"""
    ex = _ExStaleCid()
    st = _st(pos=_pos(qty=0.026), ex=ex)
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    st.pos["qty"] = 0.052
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    cids = [p.get("client_id") for p in ex.placed]
    assert len(cids) == 2
    assert cids[0] != cids[1], "复用了同一个 clientOrderId：%r" % (cids,)
    # 前缀不许变：事后按前缀反查"谁平的"靠的就是它
    assert all(str(c).startswith("AI-TPT-") for c in cids), cids


# ------------------------------------------------- 8. 上线后的观测指标

def test_maker_share_counts_only_what_the_ledger_actually_wrote():
    """maker 占比只认 close_reason 里记账写下的串，不按盈亏或价格猜。

    ★ 为什么不能按「价格==目标价」或「盈亏为正」猜：止损单与手工单都会
      满足那类判据，于是指标会凭空好看/难看。这个工具存在的唯一理由是
      回答「净期望的 0.0505R 改善兑现了多少」，猜出来的数等于没测。
    """
    from tools.check_target_maker_share import classify

    rows = [
        ("挂单策略止盈（交易所限价单 AI-TPT-1）", 10.4),   # maker
        ("挂单策略止盈（交易所限价单 AI-TPT-2）", -1.2),   # maker（亏也还是 maker）
        ("挂单策略出场（target）", 9.0),                 # taker
        ("实盘对账：交易所已无此仓（交易所成交流水 1 笔）", 0.0),  # 其它
        ("挂单策略出场（止损 45288.0）", -13.9),          # taker
    ]
    r = classify(rows)
    assert r["maker"] == 2
    assert r["taker"] == 2
    assert r["other"] == 1
    assert r["maker_share"] == pytest.approx(0.5)
    assert r["net_maker"] == pytest.approx(9.2)


def test_maker_share_is_none_when_there_is_no_sample():
    """没有样本时返回 None，不是 0。

    0 会被读成「一笔都没走 maker」，而真相是「还没有 target 出场」——
    这正是本项目反复出现的「把量不了伪装成一个结论」。
    """
    from tools.check_target_maker_share import classify

    r = classify([("实盘对账：交易所已无此仓（价未知，按入场价占位）", 0.0)])
    assert r["maker_share"] is None
    assert r["maker"] == 0 and r["taker"] == 0


# ================================================= 10. 残留出场单清场（2026-12-06）

class _ExOrphan(_Ex):
    """挂单簿里躺着几张**上一笔仓留下的**出场单。"""

    def __init__(self, orders=None, **kw):
        super().__init__(**kw)
        self._open = list(orders or [])

    async def open_orders(self, symbol=None):
        return list(self._open)

    async def cancel_order(self, order_id="", client_id=""):
        self.cancelled.append((order_id, client_id))
        self._open = [o for o in self._open
                      if not (str(getattr(o, "order_id", "")) == order_id
                              or (client_id
                                  and str(getattr(o, "client_id", "")) == client_id))]
        return True


def test_无仓时残留的止盈单必须被撤掉():
    """★★ 2026-12-06 生产事故回归（用户报告）。

    止损把仓位平掉之后，挂在目标价上的 reduceOnly 限价止盈单没有被撤。
    仓位归零，这张单就不再是止盈 —— 成交就是开出一个反向仓。
    用户原话：「本来目的是止盈，现在变成开空」。
    """
    orphan = _Order(oid="501", status="NEW", price=120.0, qty=0.052,
                    cid="AI-TPT-1796449815341", side="BUY")
    st = _st(pos=None, ex=_ExOrphan([orphan]))
    _run(E.DecisionEngine._sweep_orphan_exit_orders(st))
    assert len(st.ex.cancelled) == 1, "残留止盈单没被撤：%r" % (st.ex.cancelled,)
    assert st.ex.cancelled[0][1] == "AI-TPT-1796449815341"
    assert "orphan_exit_orders_cancelled" in st.db.risk_kinds()


def test_无仓时残留的地板单也必须被撤掉():
    orphan = _Order(oid="502", status="NEW", price=0.0, qty=0.052,
                    cid="AI-SLP-1796449815341", side="BUY", otype="STOP_MARKET")
    st = _st(pos=None, ex=_ExOrphan([orphan]))
    _run(E.DecisionEngine._sweep_orphan_exit_orders(st))
    assert len(st.ex.cancelled) == 1


def test_清场不许碰开仓单():
    """AI-pend-（入场单）不归清场管：撤了会改变策略意图。"""
    entry = _Order(oid="503", status="NEW", price=100.0, qty=0.026,
                   cid="AI-pend-6c5d9a5f6f5aaf1c", side="SELL")
    st = _st(pos=None, ex=_ExOrphan([entry]))
    _run(E.DecisionEngine._sweep_orphan_exit_orders(st))
    assert st.ex.cancelled == [], "开仓单被误撤：%r" % (st.ex.cancelled,)


def test_清场不许碰别人的单():
    """人工单（aos_ / stToAg_）与交易所原生单，一张都不许动。"""
    others = [
        _Order(oid="601", cid="aos_coin_Xk0HhRh14AFawBgrjJA2", status="NEW"),
        _Order(oid="602", cid="stToAg_OTO_668721473_2", status="NEW"),
        _Order(oid="603", cid="", status="NEW"),
    ]
    st = _st(pos=None, ex=_ExOrphan(others))
    _run(E.DecisionEngine._sweep_orphan_exit_orders(st))
    assert st.ex.cancelled == [], "碰了不该碰的单：%r" % (st.ex.cancelled,)


def test_有仓时清场什么都不做():
    """有仓时残留单由各自的维护链路处理，清场不许插手。"""
    orphan = _Order(oid="504", cid="AI-TPT-1796449815341", status="NEW")
    st = _st(pos=_pos(), ex=_ExOrphan([orphan]))
    _run(E.DecisionEngine._sweep_orphan_exit_orders(st))
    assert st.ex.cancelled == []


def test_无仓且内存为空时仍然要清场():
    """★★ 这是事故的真正入口。

    原实现：_maintain_system_target 里 if not pos: 只有在
    st.get("oid") or st.get("cid") 成立时才撤单 —— 重启后内存是空的，
    于是「重启 + 已平仓」这个组合下，残留单永远不会被撤。
    """
    orphan = _Order(oid="505", cid="AI-TPT-1796449815341", status="NEW")
    st = _st(pos=None, ex=_ExOrphan([orphan]))
    st._system_target = {}                   # 重启后内存为空
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert len(st.ex.cancelled) == 1, "内存为空时残留单被漏掉了：%r" % (
        st.ex.cancelled,)


def test_挂单后reduceOnly不是true必须立刻撤掉():
    """★ 出场的名义是"减仓"，但只有 reduceOnly 这一位落到交易所才算数。

    替身让交易所回报 reduceOnly=False（模拟参数没生效），
    引擎必须立刻撤单并推一条告警 —— 否则这张单成交就是开仓。
    """
    class _ExNoRO(_Ex):
        async def place_order(self, side, qty, **kw):
            o, err = await super().place_order(side, qty, **kw)
            o.reduce_only = False
            return o, err

    st = _st(pos=_pos(), ex=_ExNoRO())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert len(st.ex.placed) == 1
    assert len(st.ex.cancelled) == 1, "reduceOnly 为假却没撤单：%r" % (
        st.ex.cancelled,)
    assert "target_order_not_reduce_only" in st.db.risk_kinds()
    assert st._system_target == {}, "撤单后还留着本地记录：%r" % (st._system_target,)


def test_retry_after_reduce_only_failure_does_not_leave_orphan():
    """reduceOnly 校验失败撤单之后，下一 tick 不许被判成"已对齐"。"""
    class _ExNoRO(_Ex):
        async def place_order(self, side, qty, **kw):
            o, err = await super().place_order(side, qty, **kw)
            o.reduce_only = False
            return o, err

    st = _st(pos=_pos(), ex=_ExNoRO())
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    # 每个 tick 都会重新挂一次并再撤一次 —— 但我们要求**不许**出现
    # 「以为挂着、其实没有」的静默状态：撤单后记录必须清空。
    assert st._system_target == {}

def test_无仓且交易所上已经没有那张单时_内存记录也必须清掉():
    """★ 只有内存记录、交易所上其实没单 —— 记录也必须清。

    这条用来钉住「清内存」那一步：清扫函数在交易所找不到东西时什么都不会做，
    于是「记录」是唯一需要单独清掉的东西。留着它，下一轮就会按旧 oid
    收敛到一张不存在的单，把真实仓位误判成"止盈单还挂着"。
    """
    st = _st(pos=None, ex=_ExOrphan([]))          # 交易所：一张都没有
    st._system_target = {"oid": "709", "cid": "AI-TPT-1796449815341",
                         "px": 120.0, "qty": 0.026}
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert st._system_target == {}, "内存记录没清：%r" % (st._system_target,)


def test_无仓时内存里的止盈单记录必须清掉():
    """★ 无仓 + 内存里还记着那张单：记录必须清、单必须撤。

    只清记录不撤单 → 交易所上的残留出场单成交即开反向仓；
    只撤单不清记录 → 下一轮又按旧 oid 收敛，同样留着风险。
    """
    orphan = _Order(oid="701", cid="AI-TPT-1796449815341", status="NEW")
    st = _st(pos=None, ex=_ExOrphan([orphan]))
    st._system_target = {"oid": "701", "cid": "AI-TPT-1796449815341",
                         "px": 120.0, "qty": 0.026}
    _run(E.DecisionEngine._maintain_system_target(st, 110.0))
    assert st._system_target == {}, "记录没清：%r" % (st._system_target,)
    assert st.ex.cancelled, "残留单没撤：%r" % (st.ex.cancelled,)


def test_清场撤单时发现已成交必须立刻对账():
    """★★ 最危险的窗口：判定「无仓」之后、撤单之前，那张单成交了。

    这时已经不是"残留单"，而是一笔**真实的新开仓位**。
    当成撤单成功就静默了 —— 账本不知道、守卫不知道、手机也不知道。
    """
    from ai_trader.exchange.base import CancelReport

    class _ExFilled(_ExOrphan):
        async def cancel_order_report(self, order_id="", client_id=""):
            self.cancelled.append((order_id, client_id))
            return CancelReport(state="FILLED", filled_qty=0.052,
                                avg_price=44138.30)

    orphan = _Order(oid="702", cid="AI-TPT-1796449815341", status="NEW")
    st = _st(pos=None, ex=_ExFilled([orphan]))
    _run(E.DecisionEngine._sweep_orphan_exit_orders(st))
    assert getattr(st, "_force_reconcile_now", False) is True, \
        "撤单发现已成交却没人去对账 —— 仓位凭空出现"
    assert "orphan_exit_filled_on_cancel" in st.db.risk_kinds()
