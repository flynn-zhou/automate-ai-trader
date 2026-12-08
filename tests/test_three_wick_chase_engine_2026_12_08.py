# -*- coding: utf-8 -*-
"""T189 接线（引擎侧）：三引线抬价必须真的「撤旧单 + 按新价挂新单」。2026-12-08。

## 为什么这个文件必须存在

`thesis.run()` 早就算出了「这一根该挂的价」（抬价后的价），但它**只用于成交判定**：

    _fill_thesis = replace(thesis, order_price=_chase_px)

而 thesis.py 只产出 Action、不执行任何动作。于是交易所上那张单的价格永远停在
原始价，状态机却按抬后的价判成交 —— 两边说的不是同一件事，而且**不报错**，
只是每一笔都少赚（用户口径：最多 70 点）。

本文件钉住接线之后的六件事（对应任务书的 A / B / D）：

  A1. 未启用抬价时 `want_price` == 计划挂单价（引擎据此判「没变」）；
  A2. 启用时 `want_price` = base ± bump，且封顶 chase_max_pts（上涨/下跌双向）；
  B3. 交易所实际价 == want_price → **不撤不挂**（幂等的唯一来源）；
  B4. 实际价 != want_price → 先 cancel 后 place_order，place 的价 == want_price；
  B5. 撤单失败 → **一张新单都不许挂**（否则同一笔仓两张单 = 双开）；
  B6. 抬价不动 stop_price / target_price，手数也不许变。

★ 为什么全部断言都落在「动作的顺序与参数」上，而不是「最后状态对不对」：
  这条链的失效方式恰恰是「状态看着很对、交易所上什么都没发生」（原实现就是），
  所以只有直接盯动作才抓得住。
"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
_TESTS = os.path.dirname(os.path.abspath(__file__))
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

from ai_trader.trading import engine as E          # noqa: E402
from ai_trader.trading import thesis as T         # noqa: E402
import test_three_wick_chase as W                  # noqa: E402

M5 = W.M5
M15 = W.M15
T0 = W.T0
BASE = W.BASE


# ---------------------------------------------------------------- 工具

def _run(coro):
    """跑协程并把 event loop 还原（同 test_pending_chain 里的说明）。"""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


def _bind(st, *names):
    """把引擎的**真实方法**绑到 SimpleNamespace 桩上（见 test_pending_ownership）。"""
    for n in names:
        raw = E.DecisionEngine.__dict__.get(n)
        if isinstance(raw, staticmethod):
            setattr(st, n, raw.__func__)
        else:
            setattr(st, n, lambda *a, _n=n, **kw:
                    getattr(E.DecisionEngine, _n)(st, *a, **kw))
    return st


class FakeDB(object):
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def kinds(self):
        return [k for k, _ in self.risks]


class FakePending(object):
    """只够跑 `_apply_pending_action` 的幂等动作登记表。

    ★ 幂等键与生产逐字相同：(thesis_id, kind, bar_ts)。这一条是本特性的
      命门 —— 重启后同一根 K 会被重算一次，抬价绝不能因此撤挂两遍。
    """

    def __init__(self):
        self._seen = set()
        self.log = []
        self.applied = []
        self.written = []

    def put_action(self, thesis_id, kind, state_after="", bar_ts=0,
                   price=0.0, payload=None):
        key = (str(thesis_id), str(kind), int(bar_ts))
        if key in self._seen:
            return False                  # 生产语义：这条动作以前算出来过
        self._seen.add(key)
        self.log.append({"thesis_id": str(thesis_id), "kind": str(kind),
                         "bar_ts": int(bar_ts), "price": float(price),
                         "state_after": str(state_after),
                         "applied": 0,
                         "payload": dict(payload or {})})
        return True

    def mark_applied(self, thesis_id, kind, bar_ts):
        self.applied.append((str(thesis_id), str(kind), int(bar_ts)))
        for a in self.log:
            if (a["thesis_id"] == str(thesis_id) and a["kind"] == str(kind)
                    and a["bar_ts"] == int(bar_ts)):
                a["applied"] = 1

    def actions(self, thesis_id=None, applied_only=False):
        """与生产同一个读法（`PendingThesisStore.actions`）—— 幂等前置闸要用。"""
        out = [a for a in self.log
               if thesis_id is None or a["thesis_id"] == str(thesis_id)]
        return [a for a in out if not applied_only or a["applied"]]

    def upsert_thesis(self, row):
        self.written.append(row)

    def live(self, limit=200):
        return []


class FakeEx(object):
    """执行器替身：一张挂着的单 + 可记录成败的撤单。

    ★ 只实现**引擎真的会调**的那几个方法；`open_orders()` 返回的列表必须
      只含未成交单（真执行器就是这样，见 base.PendingOrder.working）。
    """

    def __init__(self, px=1000.0, status="NEW", qty=0.02, cancel_ok=True,
                 order_on_exchange=True):
        self.px = float(px)
        self.status = status
        self.qty = float(qty)
        self.cancel_ok = cancel_ok
        self.order_on_exchange = order_on_exchange
        self.calls = []                 # 有序：(动作, client_id/价格)
        self.open_orders_calls = 0
        self.query_calls = []

    def _order(self, cid):
        return SimpleNamespace(order_id="oid-1", client_id=cid,
                               status=self.status, price=self.px,
                               stop_price=0.0, qty=self.qty,
                               executed_qty=0.0)

    async def open_orders(self, symbol=None):
        self.open_orders_calls += 1
        if not self.order_on_exchange:
            return []
        # client_id 由引擎传入，这里不知道；调用方会用 self.cid 回填。
        return [self._order(getattr(self, "cid", ""))]

    async def cancel_order(self, order_id="", client_id="", symbol=None):
        self.calls.append(("cancel", client_id))
        return bool(self.cancel_ok)

    async def query_order(self, order_id="", client_id="", symbol=None):
        self.query_calls.append(client_id)
        if not self.order_on_exchange:
            return None
        return self._order(client_id)

    async def round_price(self, px):
        """跟实盘同口径：按 tick 取整（BTCUSDT 永续 0.1）。"""
        return round(float(px), 1)


def _engine(ex=None, pending=None, place_ok=True):
    """够跑 `_pending_chase_reprice` 的引擎桩。"""
    st = SimpleNamespace()
    st.ex = ex or FakeEx()
    st.db = FakeDB()
    st.pending = pending or FakePending()
    st.tcfg = SimpleNamespace(symbol="BTCUSDT", strategy="pending",
                              qty_step=0.001)
    st.pos = None
    st.adopted_pos = None
    st.place_ok = place_ok
    st.placed = []                      # (act, thesis_obj)
    _bind(st, "_apply_pending_action", "_pending_cancel",
          "_pending_chase_reprice", "_pending_chase_working_order")

    async def _place(act, thesis_obj):
        st.placed.append((act, thesis_obj))
        st.calls_place = float(getattr(act, "price", 0.0) or 0.0)
        st.ex.calls.append(("place_order", float(getattr(act, "price", 0.0) or 0.0)))
        return bool(st.place_ok)

    st._pending_place = _place
    st._pending_is_dry = lambda: False
    return st


def _chase_thesis(**kw):
    """一条**启用抬价**的三引线预期（下跌做多，挂在下方 BUY LIMIT）。"""
    return W.wick_thesis(**kw)


def _chase_at(st, th, want, bar_ts=T0 + 10 * M5, cache=None):
    return _run(E.DecisionEngine._pending_chase_reprice(
        st, th.thesis_id, th, float(want), int(bar_ts), cache))


def _armed_ex(thesis_id, px, **kw):
    ex = FakeEx(px=px, **kw)
    ex.cid = E.pending_client_id(thesis_id)
    return ex


def _kinds(st):
    return [k for k, _ in st.ex.calls]


# ================================================== 一、A：want_price

def _no_fill_bars(n5=6, px=1080.0):
    """挂单之后价格一路停在 px（做多 BUY LIMIT 挂在 1000，永远够不到）。

    桶内 3 根 5m，桶的时间戳对齐 M15。
    """
    n15 = (int(n5) + 2) // 3
    bars15 = [W.Bar(T0 + k * M15, px, px + 5.0, px - 5.0, px, 1.0)
              for k in range(n15)]
    subs = [W.Bar(T0 + i * M5, px, px + 5.0, px - 5.0, px, 1.0)
            for i in range(int(n5))]
    return bars15, subs


def _run_no_fill(th, n5=6, px=1080.0):
    bars15, subs = _no_fill_bars(n5=n5, px=px)
    return T.run(th, bars15, T.LineBook(), claim=W.claim_at(T0 + M5),
                 entry_bars=subs, claim_on_entry=True)


def test_want_price_equals_the_plan_price_when_chase_is_off():
    """A1：没启用抬价时 want_price 必须**等于**计划挂单价。

    引擎就是靠这个判断「没变」的。它一旦凭空变成别的东西，
    每一根 K 都会触发一次撤旧挂新（而那是真正会亏钱的抖动）。
    """
    th = _chase_thesis(chase_step_pts=0.0, chase_max_pts=0.0,
                       chase_base_price=0.0)
    res = _run_no_fill(th)
    assert res.state == T.ARMED, "这个场景必须停在 ARMED（价格没回来），实际 %s" % (
        res.states(),)
    assert res.want_price == th.order_price == BASE


def test_want_price_follows_base_plus_bump():
    """A2（做多）：每过 1 根 5m 抬 10 点，want_price 逐根跟上。"""
    th = _chase_thesis()                     # step 10 / every 1 / max 70
    # 挂单在 T0+5m（第 2 根 5m）→ 最后判的是第 6 根，即过了 4 根 → +40
    res = _run_no_fill(th, n5=6)
    assert res.state == T.ARMED
    assert res.want_price == BASE + 40.0, (
        "过了 4 根 5m 应当抬 40 点，得到 %r（base=%r）"
        % (res.want_price, BASE))


def test_want_price_is_capped_by_chase_max_pts():
    """A2（封顶）：抬到 chase_max_pts 就不许再抬。"""
    th = _chase_thesis(chase_max_pts=25.0)
    res = _run_no_fill(th, n5=8)
    assert res.want_price == BASE + 25.0, (
        "封顶 25 点，得到 %r（base=%r）" % (res.want_price, BASE))


def test_want_price_mirrors_for_the_short_side():
    """A2（镜像）：挂在**上方**的 SELL LIMIT 抬价是**往下让**。

    ★ 方向反了不会报错，只会「越抬越远、永远不成交」—— 必须钉住。
    """
    th = _chase_thesis(direction=T.DOWN, order_price=1100.0,
                       stop_price=1200.0, target_price=900.0,
                       chase_base_price=1100.0)
    res = _run_no_fill(th, n5=6, px=1020.0)   # 价格在挂单价下方，够不到
    assert res.state == T.ARMED, res.states()
    assert res.want_price == 1100.0 - 40.0, (
        "做空抬价必须往下让（1100-40），得到 %r" % (res.want_price,))


# ================================================== 二、B：撤旧挂新

def test_no_action_when_the_exchange_order_is_already_at_the_wanted_price():
    """B3：交易所实际价 == want_price → **不撤不挂**。

    这是整个改动幂等性的唯一来源：拿「库里的计划价」比会每根 K 都判「变了」，
    原因是抬价后库里的 order_price 按设计**不更新**（它是止损/止盈的几何基准）。
    """
    th = _chase_thesis()
    ex = _armed_ex(th.thesis_id, px=BASE + 40.0)
    st = _engine(ex=ex)
    moved = _chase_at(st, th, BASE + 40.0)

    assert moved is False, "已经挂在目标价上却动了单子（会变成每 5 分钟撤挂一次）"
    assert ex.calls == [], "不许撤、也不许挂：%r" % (ex.calls,)
    assert st.pending.log == [], "更不许登记任何动作：%r" % (st.pending.log,)


def test_cancel_then_place_at_the_wanted_price_never_the_other_way_round():
    """B4：实际价 != want_price → **先 cancel 后 place_order**，价 == want_price。

    ★ 顺序必须是这个顺序。先挂后撤 = 同一时刻两张单，两张都会成交 →
      同一笔仓变两份敞口（双开）。
    """
    th = _chase_thesis()
    ex = _armed_ex(th.thesis_id, px=BASE)          # 交易所上还是原始价
    st = _engine(ex=ex)
    assert _chase_at(st, th, BASE + 40.0) is True

    assert _kinds(st) == ["cancel", "place_order"], (
        "必须是「先撤旧、再挂新」，实际 %r" % (st.ex.calls,))
    assert ex.calls[0] == ("cancel", E.pending_client_id(th.thesis_id)), (
        "撤单必须用与下单同一个 client_id，否则撤不掉自己的单：%r"
        % (ex.calls[0],))
    assert st.calls_place == BASE + 40.0, (
        "新挂单价必须是这一根该挂的价，得到 %r" % (st.calls_place,))
    # 幂等键：两条 kind 不同，所以同一根 K 里两条都能发
    kinds = [a["kind"] for a in st.pending.log]
    assert kinds == ["cancel", "place_order"]
    assert all(a["bar_ts"] == T0 + 10 * M5 for a in st.pending.log)


def test_a_failed_cancel_never_places_a_second_order():
    """B5：撤单失败 → **一张新单都不许挂**。

    撤单没成还去挂新单，交易所上就会有同价位的两张单 —— 两张都成交就是
    双开，而风控（按「每张单一个 R」算）会以两倍敞口出现。
    """
    th = _chase_thesis()
    ex = _armed_ex(th.thesis_id, px=BASE, cancel_ok=False)
    st = _engine(ex=ex)

    assert _chase_at(st, th, BASE + 40.0) is False
    assert _kinds(st) == ["cancel"], "撤单失败之后不许出现任何挂单：%r" % (
        st.ex.calls,)
    assert st.placed == [], "place 被调用了（这正是双开的入口）"
    assert "pending_chase_cancel_failed" in st.db.kinds(), (
        "撤单失败必须留 risk 事件，实际 %r" % (st.db.kinds(),))


def test_nothing_happens_when_the_order_is_not_on_the_exchange():
    """B3 的另一半：查不到那张单（已成交/已撤）→ 什么都不做。

    这里**故意**不去挂新单：成交要落账、幽灵成交要自愈，两件事各有既有路径，
    在这一层插一脚就会变成「同一事实两个处置」。
    """
    th = _chase_thesis()
    ex = _armed_ex(th.thesis_id, px=BASE, order_on_exchange=False)
    st = _engine(ex=ex)

    assert _chase_at(st, th, BASE + 40.0) is False
    assert ex.calls == []
    assert st.pending.log == []


def test_a_filled_order_is_treated_as_gone():
    """状态不是 NEW/PARTIALLY_FILLED 的单**绝不能**当成还挂着的去改价。"""
    th = _chase_thesis()
    ex = _armed_ex(th.thesis_id, px=BASE, status="FILLED")
    st = _engine(ex=ex)

    assert _chase_at(st, th, BASE + 40.0) is False
    assert ex.calls == [], "已成交的单被当成挂单撤挂了一次：%r" % (ex.calls,)


def test_the_same_bar_never_cancels_and_replaces_twice():
    """幂等：同一根 K 重复推进（进程重启重算）不许撤挂两遍。"""
    th = _chase_thesis()
    ex = _armed_ex(th.thesis_id, px=BASE)
    st = _engine(ex=ex)
    bar_ts = T0 + 10 * M5

    assert _chase_at(st, th, BASE + 40.0, bar_ts=bar_ts) is True
    ex.calls[:] = []                       # 只看第二次真的发了什么请求
    assert _chase_at(st, th, BASE + 40.0, bar_ts=bar_ts) is False
    assert ex.calls == [], "同一根 K 重复推进又撤挂了一次：%r" % (ex.calls,)

    # 下一根 K（新的 bar_ts）才允许再动一次
    assert _chase_at(st, th, BASE + 50.0, bar_ts=bar_ts + M5) is True


def test_chase_off_never_touches_the_exchange_at_all():
    """老行（没启用抬价）**一个请求都不许发**。

    want_price 在这种情况下等于计划价，理论上比较结果就是「已对齐」；
    但连查询都不该发 —— 这是 5 分钟一轮的主循环，省一次 HTTP 是有意义的，
    更重要的是「没启用抬价的形态永远不会被这条新路顺手重挂」。
    """
    th = _chase_thesis(chase_step_pts=0.0, chase_max_pts=0.0,
                       chase_base_price=0.0)
    ex = _armed_ex(th.thesis_id, px=BASE)
    st = _engine(ex=ex)

    assert _chase_at(st, th, th.order_price) is False
    assert ex.open_orders_calls == 0, "没启用抬价却去查了交易所挂单"
    assert ex.calls == []


# ================================================== 三、C：不变量

def test_chase_never_touches_stop_or_target():
    """B6：抬价**只改挂单价**。止损/止盈一个字节都不许变（用户两次裁决）。

    ★ 判据用**对象同一性**：只要有任何一处 replace(thesis, ...) 改写了
      stop/target，这里立刻红 —— 比逐个字段比重更能抓住「悄悄换成副本」。
    """
    th = _chase_thesis()
    stop, target = th.stop_price, th.target_price
    ex = _armed_ex(th.thesis_id, px=BASE)
    st = _engine(ex=ex)

    assert _chase_at(st, th, BASE + 40.0) is True
    assert len(st.placed) == 1
    act, thesis_obj = st.placed[0]
    assert thesis_obj is th, "挂单路径拿到的必须是同一条预期，不是它的副本"
    assert thesis_obj.stop_price == stop == 900.0
    assert thesis_obj.target_price == target == 1200.0
    # 动作本身也只有价格是「新」的：side / order_type 原样透传
    assert act.price == BASE + 40.0
    assert act.side == th.side
    assert act.order_type == th.order_type


def _sizing_stub():
    """够跑 `_pending_size` / `_gate_pending_size` 的最小桩（100U / 8% 风险）。"""
    st = SimpleNamespace()
    st.tcfg = SimpleNamespace(symbol="BTCUSDT", strategy="pending",
                              qty_step=0.001)
    st.db = FakeDB()
    st._qty_step = lambda: 0.001
    st._min_notional = lambda: 5.0
    st._sizing_params = lambda: {"sizing.capital": 100.0,
                                 "sizing.risk_pct": 8.0,
                                 "sizing.margin_cap_pct": 40.0}
    st.pushes = []
    st._push = lambda *a, **kw: st.pushes.append((a, kw))
    return st


def test_sizing_really_does_move_when_the_entry_price_is_chased():
    """先证明「不沿用原单手数」会真的改仓 —— 否则下面那条断言毫无意义。

    ★ 这条不是给产品代码辩护，而是**证据**：手数由仓位闸按 (入场价, 止损价)
      现算，挂单价朝成交方向让 70 点之后手数确实会变（100U 本金下
      0.008 → 0.007 张）。所以「抬价只改挂单价」不能靠「反正差不多」。
    """
    st = _sizing_stub()
    _bind(st, "_pending_size")
    moved = 0
    for entry, stop in ((60000.0, 59072.16), (60000.0, 60927.84)):
        q0, _ = st._pending_size(entry, stop, T.ORDER_LIMIT, out={})
        q1, _ = st._pending_size(entry + 70.0, stop, T.ORDER_LIMIT, out={})
        assert q0 > 0
        moved += int(q1 != q0)
    assert moved > 0, (
        "如果现算出来的手数本来就不变，那「沿用原单手数」这条设计就是空的")


def test_the_replacement_order_keeps_the_original_qty():
    """B6 的另一半：重挂必须**沿用交易所那张单的手数**，不许现算。

    ★ 链路：`_pending_chase_reprice` 把原单剩余手数写进 Action.qty →
      `_pending_place` 原样压进 intent.meta["fixed_qty"] →
      `_gate_pending_size` 算完定仓后把 qty 覆盖回原单手数。
      这里把这一条链的**每一段**都断言一次，任何一段断开都会红。
    """
    from ai_trader.trading import events as EV

    th = _chase_thesis()
    ex = _armed_ex(th.thesis_id, px=BASE, qty=0.013)
    st = _engine(ex=ex)
    assert _chase_at(st, th, BASE + 40.0) is True

    act, _ = st.placed[0]
    assert act.qty == 0.013, (
        "重挂动作必须带原单的手数，得到 %r（不带 = 仓位闸现算 = 顺手改仓）"
        % (act.qty,))

    # 仓位闸：固定手数优先于现算结果
    gst = _sizing_stub()
    _bind(gst, "_gate_pending_size", "_pending_size")
    intent = EV.EntryIntent(strategy="pending", side="long", entry=BASE + 40.0,
                            stop=th.stop_price, target=th.target_price,
                            order_type=T.ORDER_LIMIT,
                            client_id=E.pending_client_id(th.thesis_id),
                            reason="chase", thesis_id=th.thesis_id,
                            bar_ts=T0 + 10 * M5,
                            meta={"kind": th.kind, "fixed_qty": 0.013})
    ctx = {"qty": 0.0}
    _run(E.DecisionEngine._gate_pending_size(gst, intent, ctx))
    assert ctx["qty"] == 0.013, (
        "仓位闸没有沿用手数（现算 %r → 实际 %r）" % (ctx.get("qty"), 0.013))

    # 反证：不传 fixed_qty 时必须还是现算（老行为逐字不变）
    intent2 = EV.EntryIntent(strategy="pending", side="long", entry=BASE + 40.0,
                             stop=th.stop_price, target=th.target_price,
                             order_type=T.ORDER_LIMIT,
                             client_id=E.pending_client_id(th.thesis_id),
                             reason="chase", thesis_id=th.thesis_id,
                             bar_ts=T0 + 10 * M5, meta={"kind": th.kind})
    ctx2 = {"qty": 0.0}
    _run(E.DecisionEngine._gate_pending_size(gst, intent2, ctx2))
    assert ctx2["qty"] > 0 and abs(ctx2["qty"] - 0.013) > 1e-12, (
        "不传 fixed_qty 时仓位闸必须照老规矩现算，得到 %r" % (ctx2.get("qty"),))


# ================================================== 四、接线：真的被调用

def test_step_pending_really_calls_the_chase_path(monkeypatch):
    """★ 接线：抬价必须真的从 `_step_pending` 被调起来。

    ★ 为什么这条单独存在：本文件上面那些用例全部直接调
      `_pending_chase_reprice()`，所以**接线没接上也照样全绿**。
      这个仓库为此专门吃过一次亏（「必须有一条测试从 _step_pending 进去」），
      所以这里用真的 `_step_pending` 跑一遍，只把状态机的结果喂成
      「还挂着、但该挂的价往上抬了 40 点」。
    """
    import test_pending_ownership as O
    from ai_trader.trading import pending_thesis_store as PTS

    th = _chase_thesis(thesis_id="三引线抬价接线|up|%d|1000.0" % T0)
    row = PTS.row_of(th, state=T.ARMED, next_index=0, bar_ts=T0,
                     armed_at_sub_ts=T0 + M5, armed_bar_ts=T0,
                     armed_ref_close=1080.0, ambiguous=False, note="armed")
    assert row["state"] == T.ARMED
    assert row["chase_step_pts"] == th.chase_step_pts > 0

    class _Res(object):
        actions = []
        ambiguous = []
        state = T.ARMED
        want_price = BASE + 40.0          # 这一根该挂的价（抬了 40 点）

    newp = {"state": T.ARMED, "next_index": 1,
            "armed_at_bar": 0, "armed_at_sub_ts": T0 + M5,
            "armed_bar_ts": T0, "armed_ref_close": 1080.0}
    monkeypatch.setattr(T, "step", lambda *a, **kw: (_Res(), dict(newp)))

    st = O._st_for_step_pending(rows=[row])
    O._bind(st, "_pending_chase_reprice", "_pending_chase_working_order")
    ex = _armed_ex(th.thesis_id, px=BASE)     # 交易所上还是原始价
    st.ex = ex

    bars = {300000: [SimpleNamespace(open_time=T0 + 3 * M5, open=1080.0,
                                     high=1085.0, low=1075.0, close=1080.0)],
            900000: [SimpleNamespace(ts=T0 + k * M15, o=1080.0, h=1085.0,
                                     l=1075.0, c=1080.0, open_time=T0 + k * M15,
                                     open=1080.0, high=1085.0, low=1075.0,
                                     close=1080.0) for k in range(2)]}
    _run(E.DecisionEngine._step_pending(st, bars, 1080.0, 100.0, T0 + 3 * M5))

    assert st._applied_acts == ["cancel", "place_order"], (
        "抬价没有从 _step_pending 接起来，实际动作 %r" % (st._applied_acts,))
    assert st.pending.written, "thesis 必须照常写回"
    assert st.pending.written[-1]["state"] == T.ARMED, "抬价不改状态：还挂着"
