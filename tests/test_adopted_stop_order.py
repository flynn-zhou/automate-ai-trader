# -*- coding: utf-8 -*-
"""接管仓（人工仓）的交易所侧止损单 —— 裁决 C 之后是**只撤不挂**的回归测试。

★★ 先读这段，否则会把"没有挂单"当成 bug。

【旧行为（2026-11-25 的 A1 设计）】
  22 倍杠杆的持仓，全部保护只有进程内 3 秒一次的轮询；进程挂掉 / 重启 /
  网络断 —— 仓位在交易所侧裸奔。所以 A1 要求：接管人工仓时，在交易所挂
  一张 reduceOnly 的 STOP_MARKET，并且每 tick 维持它（抬高止损改价、
  减仓改量、平仓撤单、重启按 clientOrderId 认回同一张）。

【为什么被推翻（2026-11-30 用户裁决 C）】
  用户原话：「我希望系统对我的手工单，止损不要动我的，我自己管理，
  止盈你来接管。」
  而且 A1 的派生口径本身是错的：按配置杠杆推 1.6182% 的止损，在实测 69×、
  真实爆仓距离 ≈1.03% 的账户上落在**爆仓价外面** —— 那张单永远不会成交，
  看板却显示"保护已设好"，正是本仓库的硬红线「禁止静默伪造状态」。

【现在的生产事实（不要改它，这里只测它）】
  1. `_reconcile_positions()` 接管人工仓时**不再派生止损**：
     `adopted_pos["stop"] = 0.0`，记一条 `risk_events.adopted_no_stop`；
  2. `_step_adopted_exit()` 删掉了"没有止损就补一个"的分支；
  3. `_sync_adopted_stop_order()` **只撤不挂**：开头若见 `pos["stop"] > 0`
     （例如重启从状态快照恢复出旧版本派生的值）→ 清零 + `logger.warning`
     + 记 `adopted_no_stop`；随后必然落到 `stop <= 0 → 撤单 → return`，
     所以它会撤掉系统以前挂过的 `AI-` 前缀单，但**永远不会** `place_order`；
  4. `position_guard.decide()` 在 `stop_price <= 0` 时走 `_no_stop` 分流：
     P0/P1/棘轮不参与，止盈侧（P2/P3/MFE/振幅）照常。

【所以本文件现在守四件事】
  · 零下单    —— 任何一次同步都不许 `place_order`（反复调用 / 重启 /
                 加减仓 / 用户把 stop 改回 >0 都一样）；
  · stop 清零 —— `pos["stop"]` 必须**精确等于** `0.0`（守卫的 `_no_stop`
                 分流靠它，否则系统又会按用户自己的止损线动他的仓）；
  · 只撤      —— 系统以前挂过的那张 `AI-SL-` 单，任何一次同步都要撤掉，
                 且不重复撤；
  · 不静默    —— 清零留 `adopted_no_stop`、撤单留 `adopted_stop_cancelled`、
                 撤单失败留 `adopted_stop_cancel_failed`。

  另有三条与本次裁决无关、仍然有效的检查留在原位（A2 复核价与触发价同源、
  A3 爆仓价不陈旧、纸面执行器不造假保护），它们不该被这次改写动到。

写测试的取舍与 `test_audit_1124_full_chain.py` 一致：能断言「某件事没有
发生」的，就不断言「结果正确」。A1 时代的缺陷形态是"代码看起来做了、
其实没做"；现在要防的是反向的同类错误 ——"看起来撤干净了、其实又挂了一张"。
"""
from __future__ import annotations

import asyncio
import inspect
import re
import types

import pytest

from ai_trader.trading import engine as E


def _run(coro):
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


# ------------------------------------------------------------------ 替身
class _Order(object):
    def __init__(self, oid="", status="NEW", stop_price=0.0, qty=0.0):
        self.order_id = oid
        self.status = status
        self.stop_price = stop_price
        self.qty = qty


class _LiveEx(object):
    """够用的「实盘」执行器替身。只记录请求，不碰网络。

    裁决 C 之后，接管仓这条链上**唯一合法的请求是撤单**，
    所以 `placed` 就是"有没有偷偷下单"的计分板：每条改写过的测试都断言
    `placed == []`。（`place_err` 仍保留，用于证明"即使交易所会报错，
    也根本没有下单请求可失败"。）
    """

    name = "live"

    def __init__(self, price=61250.0, place_err="", existing=None):
        self.placed = []
        self.cancelled = []
        self.queried = []
        self._price = price
        self._place_err = place_err
        self._existing = existing
        self._seq = 0

    async def place_order(self, side, qty, order_type="LIMIT", price=None,
                          stop_price=None, reduce_only=False, client_id="",
                          working_type="CONTRACT_PRICE"):
        self.placed.append({
            "side": side, "qty": qty, "type": order_type,
            "price": price, "stop_price": stop_price,
            "reduce_only": reduce_only, "client_id": client_id,
            "working_type": working_type})
        if self._place_err:
            return _Order(), self._place_err
        self._seq += 1
        return _Order(oid="EX-%d" % self._seq), ""

    async def cancel_order(self, order_id="", client_id="", symbol=None):
        self.cancelled.append(order_id)
        return True

    async def query_order(self, order_id="", client_id="", symbol=None):
        self.queried.append(client_id)
        return self._existing

    async def mark_price(self):
        return self._price

    async def last_trade_price(self):
        return self._price

    async def market_order(self, side, qty, reason="", reduce_only=False,
                           client_id=""):
        # 与真实 `FillResult` 对齐：`_adopted_close` 先看 `ok`，再看 `qty`/`fee`。
        return types.SimpleNamespace(ok=True, price=self._price, fee=0.1,
                                     qty=qty)


class _Db(object):
    def __init__(self):
        self.risks = []
        self.decisions = []
        self.closes = []
        self.trades = []
        # 止损桥接（`_bridge_real_stop`）读的是真实挂单账；
        # 默认空表示"交易所上没有止损单"，测试要摆单就往里 append。
        self.orders = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def log_decision(self, d):
        self.decisions.append(d)

    def close_trade(self, t):
        self.closes.append(t)

    def log_trade(self, t):
        self.trades.append(t)

    def working_orders(self, active_only=True, limit=50):
        return list(self.orders)[:limit]

    def kinds(self):
        return [k for k, _ in self.risks]


def _lot(qty=0.032, entry=60880.0, stop=59894.81):
    return {"side": "long", "qty": qty, "entry": entry, "stop": stop,
            "target": 0.0, "entry_ts": 1795400000000, "bars": 0,
            "best": entry, "worst": entry, "trade_id": None,
            "max_hold_bars": 0, "open_reason": E.ADOPT_REASON,
            "paper": 0, "fee": 0.5}


_METHODS = ("_adopted_slot", "_is_adopted", "_adopted_stop_state",
            "_adopted_stop_cid", "_sync_adopted_stop_order",
            "_cancel_adopted_stop_order", "_adopted_close",
            # INC-1131：重启后按 cid 反查并撤掉遗留的系统止损单
            "_sweep_leftover_adopted_stop",
            # BOOK-1：平仓分笔结算
            "_settle_close", "_lots_of", "_push_lot",
            "_maintain_adopted_protection",
            # 挂失败的**退避记录**（生产实测 1725 条/小时的修法）
            "_stop_fail_once", "_nope",
            # INC-1132：止损桥接（_bridge_real_stop）要用它判平仓方向
            "_norm_side")


def _engine(adopted=None, pos=None, ex=None, step=0.001):
    st = types.SimpleNamespace()
    st.db = _Db()
    st.ex = ex or _LiveEx()
    st.pos = pos
    st.adopted_pos = adopted
    st.tcfg = types.SimpleNamespace(symbol="BTCUSDT", strategy="pending")
    st._liq_cache = None
    st._qty_step = lambda: step
    for name in _METHODS:
        raw = E.DecisionEngine.__dict__.get(name)
        if raw is None:
            continue
        if isinstance(raw, staticmethod):
            # ★ staticmethod 不能 MethodType 绑：那样会自动多收一个 self，
            #   参数整体错位（BOOK-1 的 _lots_of/_push_lot 就是静态方法）。
            setattr(st, name, raw.__func__)
            continue
        fn = getattr(raw, "__func__", raw)
        setattr(st, name, types.MethodType(fn, st))
    return st


def _legacy_exchange_stop(st, oid="EX-OLD", px=59894.81, qty=0.032):
    """摆好"上一版进程挂出的那张 `AI-SL-` 单"的本地记录，返回它的 order id。

    裁决 C 之后系统不再挂单，但**已经挂出去的**必须撤掉；而撤单唯一的
    信息来源就是 `_adopted_stop` 里那个 order id。所以这些测试先把记录
    摆好，再断言同步会把它撤掉 —— 而不是像 A1 时代那样去"改它 / 维持它"。
    """
    st._adopted_stop = {"oid": oid, "px": px, "qty": qty}
    return oid


# --------------------------------------- 1. 持有期间：零下单 + stop 清零
def test_holding_a_lot_places_no_exchange_stop_and_clears_the_stop():
    """★ 裁决 C 的正面判据：持有接管仓期间，系统**零下单**、`stop` 精确清零。

    旧行为（2026-11-25 的 A1 设计）：持有期间交易所侧必须真的有一张
    reduceOnly `STOP_MARKET`。当时断言的是"挂了什么"（side/stop_price/qty/
    working_type 各一个），因为参数错一个就等于没有保护。
    为什么被推翻（2026-11-30 用户裁决 C）：「我希望系统对我的手工单，止损
    不要动我的，我自己管理，止盈你来接管。」——况且 A1 派生的 1.6182%
    止损在高杠杆账户上落在爆仓价**外面**，那张单永远不会成交，
    看板却显示"保护已设好"，是静默伪造状态。

    现在守什么：
      · `pos["stop"] == 0.0`（精确相等）—— 守卫的 `_no_stop` 分流靠它，
        stop 只要 >0，P0/P1/棘轮就会重新按系统口径动用户的仓；
      · `ex.placed == []` —— 一张单都不许挂；
      · 清零必须留 `adopted_no_stop` 痕迹（不许静默改变仓位含义）。
    ★★ 看到这里没有挂单不要当成 bug，那是裁决 C，不是遗漏。
    """
    ex = _LiveEx(price=61250.0)
    st = _engine(adopted=_lot(stop=59894.81), ex=ex)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, st.adopted_pos, 61250.0))

    assert ex.placed == [], (
        "裁决 C 之后系统不许再给接管仓挂交易所侧止损单（placed=%r）"
        % (ex.placed,))
    assert st.adopted_pos["stop"] == 0.0, (
        "接管仓的 stop 没有被清零（%r）：守卫的 `_no_stop` 分流不会触发，"
        "系统会继续按系统的止损线去动用户的仓"
        % (st.adopted_pos["stop"],))
    assert st._adopted_stop_state() == {}, \
        "清零了却还记着一张（不存在的）交易所单"
    assert ex.cancelled == [], "本地没有旧单记录，不该凭空发撤单请求"
    assert "adopted_no_stop" in st.db.kinds(), \
        "清零没有留风险事件（看板看不出这个仓的止损归用户自己管）"


def test_short_lot_gets_no_exchange_stop_either():
    """空头同样不挂单 —— 裁决 C 与方向无关。

    旧行为：空头必须在**上方**挂一张 BUY 的 reduceOnly STOP_MARKET
    （断言 `stop_price > 现价`，防的是"挂反方向/挂在下方"这类致命参数错）。
    为什么被推翻：裁决 C 覆盖所有接管仓，不分多空 —— 止损一律归用户。
    现在守什么：空头的 `stop` 同样被精确清零、同样零下单、同样留痕迹。
    以前"挂在上方"这条参数正确性不再需要断言：既然不挂，就没有挂错的可能。
    ★★ 没有挂单是裁决，不是回归。
    """
    ex = _LiveEx(price=61250.0)
    lot = _lot(stop=62500.0)
    lot["side"] = "short"
    st = _engine(adopted=lot, ex=ex)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, lot, 61250.0))

    assert ex.placed == [], \
        "空头接管仓也不许挂单（placed=%r）" % (ex.placed,)
    assert lot["stop"] == 0.0, "空头接管仓的 stop 没有清零（%r）" % (lot["stop"],)
    assert ex.cancelled == []
    assert "adopted_no_stop" in st.db.kinds()


# ------------------------------------- 2. 幂等：反复调用也只有零张单
def test_repeated_sync_never_places_anything():
    """每 3 秒跑一次：以前防"重复挂"，现在防"任何一次挂"。

    旧行为：参数没变就不许再发下单请求（否则每 3 秒一张单）。
    为什么被推翻：裁决 C —— 不再挂单，所以"重复挂出第二张"这个失效模式
    根本不可达；但它换来了一个新的失效模式：**某一次**调用又走回挂单分支。
    现在守什么：连调三次，`placed` 恒为 0、`stop` 恒为 0.0；而且清零
    风险事件只写**一条**（不能每 tick 刷一条把风险视图淹掉 —— 这是
    11-25 生产实录 1725 条/小时的教训）。
    """
    ex = _LiveEx(price=61250.0)
    st = _engine(adopted=_lot(), ex=ex)
    lot = st.adopted_pos

    _run(E.DecisionEngine._sync_adopted_stop_order(st, lot, 61250.0))
    _run(E.DecisionEngine._sync_adopted_stop_order(st, lot, 61250.0))
    _run(E.DecisionEngine._sync_adopted_stop_order(st, lot, 61250.0))

    assert ex.placed == [], "反复同步挂出了单（placed=%r）" % (ex.placed,)
    assert lot["stop"] == 0.0
    assert ex.cancelled == []
    assert st.db.kinds().count("adopted_no_stop") == 1, \
        "清零事件写了 %d 条（每 tick 一条会把风险视图淹掉）" \
        % st.db.kinds().count("adopted_no_stop")


def test_restart_does_not_adopt_the_existing_exchange_order():
    """重启后**不认回**那张旧单 —— 而是把它**撤掉**（INC-1131 补齐后）。

    旧行为：重启后内存里没有 order id，但 clientOrderId（`AI-SL-<entry_ts>`）
    是稳定的，所以查一次、认回交易所上那一张，避免挂出第二张。

    ★ 为什么"认回"被推翻（裁决 C）：认回来就等于接着替用户管止损。
    ★ 为什么"查一次"必须保留（INC-1131）：不查的话，部署前挂下的那张
      `AI-SL-` 单会一直留在交易所上，并按系统算的旧止损价把用户的仓平掉 ——
      这比"不管"更糟，因为用户以为那单是自己的、系统以为那单不用管。
      所以现在查的目的是**撤销**，不是认领。

    现在守什么：
      · `placed == []` —— 一张都不挂；
      · `cancelled == ["EX-OLD"]` —— 遗留单必须被撤掉，且只撤一次；
      · `_adopted_stop_state() == {}` —— 撤完状态清空，不留下"我们的单"的错觉；
      · `stop` 精确清零 + 留一条 adopted_no_stop（禁止静默）。
    ★★ 没有新挂单、旧单被撤掉，都是裁决，不是 bug。
    """
    ex = _LiveEx(price=61250.0,
                 existing=_Order(oid="EX-OLD", stop_price=59894.81, qty=0.032))
    st = _engine(adopted=_lot(stop=59894.81), ex=ex)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, st.adopted_pos, 61250.0))

    assert ex.placed == [], "重启后挂了一张止损单（placed=%r）" % (ex.placed,)
    assert ex.cancelled == ["EX-OLD"], (
        "遗留的系统止损单没被撤掉（cancelled=%r）—— 它会按旧止损价平掉用户的仓"
        % (ex.cancelled,))
    assert st._adopted_stop_state() == {}, \
        "撤完之后不该还留着状态（%r）—— 留着就等于还认为那张单归系统管" \
        % (st._adopted_stop_state(),)
    assert st.adopted_pos["stop"] == 0.0, \
        "旧版本派生的止损没有被清零（%r）" % (st.adopted_pos["stop"],)
    assert "adopted_no_stop" in st.db.kinds(), "撤掉遗留单必须留痕"



def test_client_order_id_is_stable_and_short_enough():
    """币安要求 clientOrderId < 36 字符，且必须稳定（同一笔仓同一个 id）。"""
    st = _engine(adopted=_lot(), ex=_LiveEx())
    cid1 = E.DecisionEngine._adopted_stop_cid(st, st.adopted_pos)
    cid2 = E.DecisionEngine._adopted_stop_cid(st, dict(st.adopted_pos))
    assert cid1 == cid2, "同一笔仓算出了两个不同的 clientOrderId"
    assert len(cid1) < 36
    assert cid1.startswith(E.ADOPTED_STOP_CID_PREFIX)


# ------------------------- 3. 止损被抬高：清零 + 撤掉旧单，不再"撤旧挂新"
def test_raised_stop_is_cleared_and_the_old_order_is_cancelled():
    """外部把 `pos["stop"]` 改回 >0（旧快照恢复 / MOVE_STOP 残留 / 桥接回来的
    用户止损）时：清零 + 撤掉系统那张旧单，**不挂新的**。

    旧行为：止损棘轮抬高之后，交易所侧那张单必须跟着改成新价 ——
    "撤旧挂新"，断言 `placed == 2`、`cancelled == ["EX-1"]`。
    为什么被推翻（裁决 C）：接管仓的止损归用户，系统抬高自己的止损这件事
    本身就不该发生；而"跟着改交易所单"更是直接动用户的保护单。
    现在守什么：每次看到 `stop > 0` 都清零、并留 `adopted_no_stop`；
    系统以前挂过的那张单被撤掉且只撤一次；整个过程中 `placed` 恒为空。
    ★★ 没有挂出第二张不是 bug，是裁决：一张都不挂。
    """
    ex = _LiveEx(price=61250.0)
    st = _engine(adopted=_lot(stop=59894.81), ex=ex)
    lot = st.adopted_pos
    oid = _legacy_exchange_stop(st, oid="EX-1", px=59894.81, qty=0.032)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, lot, 61250.0))
    # 模拟旧版本留下/桥接回来的高止损（这是裁决会被静默推翻的那条路径）
    lot["stop"] = 60500.0
    _run(E.DecisionEngine._sync_adopted_stop_order(st, lot, 61250.0))

    assert ex.placed == [], "抬高止损之后又挂单了（placed=%r）" % (ex.placed,)
    assert lot["stop"] == 0.0, \
        "第二次看到 stop>0 没有清零（%r）" % (lot["stop"],)
    assert ex.cancelled == [oid], \
        "旧单没撤（cancelled=%r）—— 它会顶着旧止损线一直留在交易所" % (ex.cancelled,)
    assert st._adopted_stop_state() == {}
    assert st.db.kinds().count("adopted_no_stop") == 2, \
        "两次清零应当各留一条痕迹（实际 %d）" \
        % st.db.kinds().count("adopted_no_stop")


# ------------------------------- 4. 减仓 / 全平 / 无仓：只撤，不改量不挂新
def test_partial_close_cancels_the_exchange_order_instead_of_resizing_it():
    """减仓之后：系统那张单被撤掉，**不**重新挂一张小一点的。

    旧行为：减仓后必须"撤旧挂新"，新单的量等于剩余手数
    （断言 `placed == 2`、`placed[-1]["qty"] == 0.020`、`cancelled == ["EX-1"]`），
    理由是"单上的量和真实仓不符会让对账无法解释"。
    为什么被推翻（裁决 C）：不再挂单，"量不符"这个问题随单一起消失；
    继续改量等于继续替用户维护止损单。
    现在守什么：减仓把系统旧单撤掉、零下单、`stop` 仍为 0.0。
    ★★ 撤掉之后没有任何新单，是裁决 C 的预期，不是漏挂。

    ★ 关于"撤单"这条断言的强度：减仓路径上其实有**两道**撤单（`_adopted_close`
      里显式的"减仓后手数变化"，和紧跟其后的 `_sync_adopted_stop_order` 的
      `stop<=0 → 撤单`）。只删掉其中一道，契约仍然成立，这条测试不会红 ——
      这是**冗余保护**，不是空断言；两道都删掉时它会立刻变红（已用变异验证）。
      断言盯的是结果（单被撤了、一张新的都没挂），不盯走的是哪一行代码。
    """
    ex = _LiveEx(price=61250.0)
    st = _engine(adopted=_lot(qty=0.032, stop=59894.81), ex=ex)
    lot = st.adopted_pos
    oid = _legacy_exchange_stop(st, oid="EX-1", px=59894.81, qty=0.032)

    _run(E.DecisionEngine._adopted_close(st, 0.012, "long", 60880.0, "测试"))

    assert ex.placed == [], "减仓后又挂单了（placed=%r）" % (ex.placed,)
    assert ex.cancelled == [oid], \
        "减仓时没有撤掉系统那张单（cancelled=%r）" % (ex.cancelled,)
    assert abs(lot["qty"] - 0.020) < 1e-9, "减仓后本地手数不对（%r）" % (lot["qty"],)
    assert lot["stop"] == 0.0, "减仓后 stop 不是 0.0（%r）" % (lot["stop"],)
    assert st._adopted_stop_state() == {}


def test_full_close_cancels_the_exchange_order():
    """仓没了，系统那张单必须撤 —— 不撤会占挂单数、还可能在下一笔仓上复用
    同一个 clientOrderId。

    旧行为：全平后撤单，并且断言"仓已平、本地不许还记着一张单"。
    为什么改写（裁决 C）：撤单这条语义**完全没变**（仍然必须撤），
    变的只是"撤完不会再挂"。以前这条测试要先挂一张才能撤，现在直接
    摆好旧单记录 —— 同一层保护意图，不再依赖"会挂单"这个前提。
    现在守什么：全平后 `cancelled == ["EX-1"]`、零下单、`adopted_pos is None`、
    本地状态清空（"仓已平但本地还记着一张单"仍是缺陷）。
    """
    ex = _LiveEx(price=61250.0)
    st = _engine(adopted=_lot(qty=0.032, stop=0.0), ex=ex)
    oid = _legacy_exchange_stop(st, oid="EX-1", px=59894.81, qty=0.032)

    _run(E.DecisionEngine._adopted_close(st, 0.032, "long", 60880.0, "测试"))

    assert ex.placed == [], "全平后又挂单了（placed=%r）" % (ex.placed,)
    assert ex.cancelled == [oid], \
        "全平后没有撤掉系统那张单（cancelled=%r）" % (ex.cancelled,)
    assert st.adopted_pos is None
    assert st._adopted_stop_state() == {}, "仓已平但本地还记着一张单"


def test_no_lot_cancels_a_leftover_order():
    """仓位在别处消失（强平/手机平仓）时，_step 的看门狗要能撤掉遗留单。

    旧行为：先挂一张、再撤（"这条验证撤单函数真的会撤单"）。
    为什么改写（裁决 C）：挂单不再是前置条件 —— 遗留单来自**上一版进程**，
    所以直接把本地记录摆好，断言同步/看门狗把它撤掉，且只撤一次
    （重复撤单会把一次正常撤单记成故障）。
    现在守什么：遗留单被撤、本地状态清空、`stop` 被清零、零下单；
    「`_step` 里有没有接上这个看门狗」由下面那条结构性测试钉住。
    """
    ex = _LiveEx(price=61250.0)
    st = _engine(adopted=_lot(stop=59894.81), ex=ex)
    oid = _legacy_exchange_stop(st, oid="EX-1", px=59894.81, qty=0.032)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, st.adopted_pos, 61250.0))
    assert ex.cancelled == [oid]
    assert st.adopted_pos["stop"] == 0.0

    # 再看门狗那条独立的撤单入口：已经没有记录 → 不许再发一次请求
    _run(E.DecisionEngine._cancel_adopted_stop_order(st, "人工仓已不在"))

    assert ex.cancelled == [oid], "同一张单被撤了两次（cancelled=%r）" % (ex.cancelled,)
    assert st._adopted_stop_state() == {}
    assert ex.placed == [], "整条路径上出现了下单请求（placed=%r）" % (ex.placed,)


def test_step_has_a_watchdog_that_cancels_when_the_lot_is_gone():
    """结构性判据：`_step` 里必须有「不是人工仓就撤遗留单」这一支。

    为什么用源码断言：`_step` 依赖十几个协作者，跑起来是集成测试的规模。
    而这里要防的东西极其具体 —— **有人删掉这一支**，遗留单就永远撤不掉。
    """
    src = inspect.getsource(E.DecisionEngine._step)
    body = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    assert "_cancel_adopted_stop_order" in body, \
        "`_step` 里没有撤遗留止损单的看门狗（仓在别处消失时单会一直挂着）"
    # 必须在「不是人工仓」的那一支上，而不是随便哪里
    assert re.search(r"elif\s+self\._adopted_stop_state\(\)", body), \
        "看门狗没有挂在 `if self._is_adopted()` 的 else 支上"


# ------------------------------------------------- 5. 不许制造"假保护"
def test_paper_executor_never_places_an_exchange_stop():
    """纸面执行器上挂单 = 制造"有交易所保护"的错觉，比不挂更危险。"""
    ex = _LiveEx(price=61250.0)
    ex.name = "paper"
    st = _engine(adopted=_lot(), ex=ex)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, st.adopted_pos, 61250.0))

    assert ex.placed == [], "纸面上挂了一张永远不会触发的止损单"


# ------------------- 6. 不再挂单，所以"挂失败"场景消失；但出错仍不许冒泡
def test_no_order_is_ever_sent_and_a_failed_cancel_is_swallowed():
    """「下单失败 → 记录 + 下一 tick 重试」这个场景在裁决 C 之后已经不存在。

    旧行为：配置一个会报错的执行器 → `_sync` 必须记
    `adopted_stop_order_failed`、清空本地记录、下一 tick 重试，然后断言
    `placed == 2`（第一次失败、第二次成功）。
    为什么被推翻（裁决 C）：不再 `place_order`，所以既没有"下单失败"，
    也就没有"重试挂单"。
    现在守什么（保住原来那层"错误不静默、不阻断主流程"的意图）：
      · 即使执行器被配置成会拒绝下单，也**根本没有下单请求**可失败
        （`placed == []`，且不许出现 `adopted_stop_order_failed` 噪声）；
      · 撤单接口报错时，`_sync` **不向上抛**，但必须留
        `adopted_stop_cancel_failed` —— 静默吞掉才是真缺陷；
      · 撤单失败后本地记录清空，不会永远卡在同一个 order id 上重试。
    ★★ 一条下单请求都没有，是裁决 C 的预期，不是"重试丢了"。
    """
    # ① 执行器会拒绝下单 —— 但系统不再下单，所以这个错误永远不会发生
    ex = _LiveEx(price=61250.0, place_err="-2021 Order would immediately trigger")
    st = _engine(adopted=_lot(stop=59894.81), ex=ex)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, st.adopted_pos, 61250.0))

    assert ex.placed == [], "裁决 C 之后还有下单请求（placed=%r）" % (ex.placed,)
    assert st.adopted_pos["stop"] == 0.0
    assert "adopted_stop_order_failed" not in st.db.kinds(), \
        "出现了「挂单失败」记录 —— 说明真的去挂单了"

    # ② 撤单接口抛异常 —— 吞掉，但要留痕（不许静默）
    class _BoomCancel(_LiveEx):
        async def cancel_order(self, order_id="", client_id="", symbol=None):
            raise RuntimeError("撤单接口 500")

    ex2 = _BoomCancel(price=61250.0)
    st2 = _engine(adopted=_lot(stop=59894.81), ex=ex2)
    _legacy_exchange_stop(st2)

    _run(E.DecisionEngine._sync_adopted_stop_order(st2, st2.adopted_pos, 61250.0))

    assert ex2.placed == []
    assert "adopted_stop_cancel_failed" in st2.db.kinds(), \
        "撤单失败被完全静默吞掉了（连风险事件都没有）"
    assert st2._adopted_stop_state() == {}, \
        "撤单失败后还卡在旧 order id 上（下一轮只会重复失败）"


# ------------------------------------------------- 7. 不该挂的时候不挂
#
# ★ 裁决 C 之后这一节的三条检查**仍然有效、但不再是主防线**：既然系统根本
#   不挂单，"价格已在止损外侧 / 手数不足一步 / stop=0"这些"不该挂"的理由
#   都退化成"反正不会挂"。留着它们是因为 `_sync` 里那些分支还在（撤单前
#   仍要判断），而且它们是"零下单"这条总契约的局部证据。
#   注意：**不要**因为它们现在轻易为绿就放宽 —— 它们原本守的是"挂错了单"
#   这类致命参数错。
def test_already_triggered_stop_is_not_placed():
    """价格已经在止损外侧 → 进程内这一 tick 就该平掉它。
    这时候挂一张立刻会触发的单只是多一层滑点。
    """
    ex = _LiveEx(price=59000.0)
    st = _engine(adopted=_lot(stop=59894.81), ex=ex)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, st.adopted_pos, 59000.0))

    assert ex.placed == []


def test_qty_below_one_step_is_not_placed():
    ex = _LiveEx(price=61250.0)
    st = _engine(adopted=_lot(qty=0.0004, stop=59894.81), ex=ex, step=0.001)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, st.adopted_pos, 61250.0))

    assert ex.placed == []


def test_missing_or_zero_stop_is_not_placed_as_price_zero():
    """stop=0 不能被当成"止损在 0 元"去挂单（那是个永远不触发的单）。"""
    ex = _LiveEx(price=61250.0)
    lot = _lot()
    lot["stop"] = 0.0
    st = _engine(adopted=lot, ex=ex)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, lot, 61250.0))

    assert ex.placed == []


# ------------------------------------------------- 8. A2 同源
def test_stop_confirmation_prefers_the_last_trade_price_over_mark_price():
    """★ A2：复核价必须与触发价同源（最新成交价），不能用标记价。

    用标记价复核的后果是可复现的：快跌时 last 先动、mark 慢半拍，
    于是「本地已触发、交易所未触发」→ 判「行情陈旧」→ **拒绝平仓**。
    """
    class _Both(object):
        def __init__(self):
            self.calls = []

        async def last_trade_price(self):
            self.calls.append("last")
            return 61000.0

        async def mark_price(self):
            self.calls.append("mark")
            return 61500.0

    st = types.SimpleNamespace(ex=_Both())
    got = _run(E.DecisionEngine._confirm_stop_price(st, 61500.0))

    assert got == 61000.0, "复核用了标记价而不是最新成交价"
    assert st.ex.calls == ["last"], "同时取两个价格源 = 两套事实"


def test_stop_confirmation_falls_back_to_mark_price_for_old_executors():
    class _OnlyMark(object):
        async def mark_price(self):
            return 61500.0

    st = types.SimpleNamespace(ex=_OnlyMark())
    assert _run(E.DecisionEngine._confirm_stop_price(st, 61500.0)) == 61500.0


def test_last_trade_price_hits_the_ticker_endpoint_unsigned():
    """`/fapi/v1/ticker/price` 是公开端点，不该签名。"""
    from ai_trader.exchange.live import LiveExecutor

    seen = {}

    class _Cfg(object):
        class trading(object):
            symbol = "BTCUSDT"

    ex = object.__new__(LiveExecutor)
    ex.cfg = _Cfg()
    ex.feed = types.SimpleNamespace(last_price=0.0)

    async def _fake_req(method, path, params=None, signed=True):
        seen.update(method=method, path=path, params=params, signed=signed)
        return {"price": "61234.5"}

    ex._req = _fake_req
    assert _run(LiveExecutor.last_trade_price(ex)) == 61234.5
    assert seen["path"] == "/fapi/v1/ticker/price"
    assert seen["signed"] is False
    assert seen["params"] == {"symbol": "BTCUSDT"}


# ------------------------------------------------- 9. A3 爆仓价不陈旧
def test_equity_returns_the_liq_price_from_the_same_position_call():
    """★ A3：`equity()` 已经调过一次 `position()`，爆仓价顺手带回来。

    断言两件事：返回值里有 liq_price，而且**只查了一次**持仓 ——
    两次查询就是"同一事实两个来源"，中间还会变。
    """
    from ai_trader.exchange.live import LiveExecutor

    n = {"position": 0}

    class _Cfg(object):
        class trading(object):
            symbol = "BTCUSDT"

    ex = object.__new__(LiveExecutor)
    ex.cfg = _Cfg()

    async def _fake_req(method, path, params=None, signed=True):
        return {"totalWalletBalance": "100.0", "totalUnrealizedProfit": "2.5"}

    async def _fake_position():
        n["position"] += 1
        return {"qty": 0.032, "entry": 60880.0, "side": "long",
                "liq_price": 58356.2, "unrealized": 2.5}

    ex._req = _fake_req
    ex.position = _fake_position
    d = _run(LiveExecutor.equity(ex))

    assert abs(d["liq_price"] - 58356.2) < 1e-6
    assert d["position_qty"] == 0.032
    assert n["position"] == 1, "equity() 查了 %d 次持仓" % n["position"]


def test_liq_cache_is_refreshed_from_equity_each_tick():
    """★ A3：每个 tick 都要用 equity() 带回的真实爆仓价刷新缓存。

    为什么用行为断言而不是源码断言：这一支最初写在 `_step` 内联里，
    变异验证实测"把它改成 `if False:` 测试仍然全绿" —— 源码断言只能
    证明那行字存在，证明不了它被执行。所以抽成
    `_seed_liq_cache_from_equity` 之后在这里直接调它。
    """
    st = _engine(adopted=_lot(), ex=_LiveEx())
    st._liq_cache = None

    E.DecisionEngine._seed_liq_cache_from_equity(
        st, {"liq_price": 58356.2, "position_qty": 0.032}, 1795400000000)

    cache = st._liq_cache
    assert cache, "equity 带回了真实爆仓价，但缓存没有被刷新（P0 会读 5 分钟前的值）"
    assert cache[0] == 1795400000000
    assert abs(cache[1] - 58356.2) < 1e-9
    assert cache[2] <= 10000, "TTL %d ms 比一个 tick 长太多，等于没刷新" % cache[2]


def test_liq_cache_is_not_clobbered_by_a_missing_liq_value():
    """交易所没给爆仓价（无仓/字段为空）时，不许把缓存清成 0 ——
    那会让 P0 以为"离爆仓距离无穷大"或者退化成不可用。
    """
    st = _engine(adopted=_lot(), ex=_LiveEx())
    st._liq_cache = (1, 58356.2, 60000)

    for eq in (None, {}, {"liq_price": 0.0}, {"liq_price": None},
               {"liq_price": "abc"}):
        E.DecisionEngine._seed_liq_cache_from_equity(st, eq, 2)
        assert st._liq_cache == (1, 58356.2, 60000), "被 %r 清掉了" % (eq,)


def test_maintain_adopted_protection_places_the_order():
    """★ 函数名是历史包袱，断言的内容**已经反过来**：维护入口只清零/撤单。

    为什么保留这个名字：`tools/mut_adoption_timing.py` 的变异②
    （把方法体改成 `pass`）就指着 `::test_maintain_adopted_protection_places_the_order`
    这唯一一条靶子，改名会让那个变异靶静默失效 —— 那比名字难听危险得多。

    旧行为：这个具名入口必须真的挂出那张 reduceOnly STOP_MARKET
    （"否则『提前调用』只是把空调用提前了"）。
    为什么被推翻（2026-11-30 用户裁决 C）：「我希望系统对我的手工单，止损
    不要动我的，我自己管理，止盈你来接管」—— 接管仓不再有系统侧止损单。
    现在守什么：每次调用都必须 (a) 把 `stop` 精确清零、(b) 把系统以前挂的
    那张单撤掉、(c) 一次 `place_order` 都不发。三条都是可观察的行为，
    所以"方法体改成 pass"仍然会让这条测试变红（变异有效性不变）。
    ★★ 看到这里没有挂单不要当成 bug，那是裁决 C。
    """
    st = _engine(adopted=_lot(stop=59894.81))
    oid = _legacy_exchange_stop(st)

    _run(E.DecisionEngine._maintain_adopted_protection(st, 61250.0))

    assert st.ex.placed == [], (
        "维护入口挂出了单（placed=%r）—— 裁决 C 之后它只该撤单"
        % (st.ex.placed,))
    assert st.adopted_pos["stop"] == 0.0, (
        "维护入口没有把接管仓的 stop 清零（%r）" % (st.adopted_pos["stop"],))
    assert st.ex.cancelled == [oid], \
        "维护入口没有撤掉系统以前挂的那张单（cancelled=%r）" % (st.ex.cancelled,)
    assert st._adopted_stop_state() == {}


def test_maintain_adopted_protection_is_a_noop_without_a_position():
    """没有接管仓时什么都不许做（不撤单、不挂单）。"""
    st = _engine(adopted=None, pos=None)
    _run(E.DecisionEngine._maintain_adopted_protection(st, 61250.0))
    assert st.ex.placed == []
    assert st.ex.cancelled == []


def test_maintain_adopted_protection_swallows_errors():
    """清零/撤单过程中抛异常不许把主循环带崩（`_step` 每 3 秒调一次它）。

    旧行为：挂单失败只记日志、状态清空、下一 tick 重试，不抛。
    为什么改写（裁决 C）：不再挂单，"挂单失败"这个入口没了；但"异常不许
    向上冒泡"这条意图必须原样保住 —— 现在能遇到的错是①撤单接口报错、
    ②接管仓里带着脏数据（`stop` 不是数字，例如旧状态快照里塞了字符串）。
    现在守什么：两种情况都不抛；撤单失败要留 `adopted_stop_cancel_failed`
    （不许静默）；而且全程仍然零下单。
    """
    class _BoomCancel(_LiveEx):
        async def cancel_order(self, order_id="", client_id="", symbol=None):
            raise RuntimeError("撤单接口 500")

    # ① 撤单接口抛异常
    ex = _BoomCancel(price=61250.0)
    st = _engine(adopted=_lot(stop=59894.81), ex=ex)
    _legacy_exchange_stop(st)

    _run(E.DecisionEngine._maintain_adopted_protection(st, 61250.0))   # 不许抛

    assert st.adopted_pos["stop"] == 0.0, "清零被撤单失败带崩了（没清成）"
    assert ex.placed == []
    assert "adopted_stop_cancel_failed" in st.db.kinds(), \
        "撤单失败被完全吞掉了（连风险事件都没有）"
    assert st._adopted_stop_state() == {}

    # ② 脏数据：stop 不是数字 —— 只许记日志，不许冒泡
    st2 = _engine(adopted=_lot(), ex=_LiveEx(price=61250.0))
    st2.adopted_pos["stop"] = "坏数据"

    _run(E.DecisionEngine._maintain_adopted_protection(st2, 61250.0))  # 不许抛

    assert st2.ex.placed == []


def test_step_calls_the_liq_cache_seeder():
    """结构性判据：`_step` 必须真的调它（否则抽出来的函数是死代码）。"""
    src = inspect.getsource(E.DecisionEngine._step)
    body = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    assert "_seed_liq_cache_from_equity(eq" in body, \
        "`_step` 没有使用 equity() 带回的真实爆仓价"


# ------------------------------- 维护必须在接管那一刻 + 每 tick，且先于出场判断
#
# ★★ 2026-11-25（用户裁决）的原始结论仍然成立，只是含义变了：
#   接管仓的"止损单状态"必须**无条件、尽早**处理，不能等「接管之后第一根
#   已收盘 15m」。
#
#   当时的理由：`_sync_adopted_stop_order` 原来只挂在 `_step_adopted_exit`
#   的两处，而两处都在「没有接管之后的已收盘 15m 就 return」之后 —— 于是
#   从接管到挂上保护单之间最长一根 15m K 线，交易所侧一张单都没有。
#
#   ★ 2026-11-30 裁决 C 之后这条**更**重要，方向相反：现在要做的是把
#   系统侧止损清零并把旧单撤掉，而 `_step_adopted_exit` 会拿 `pos["stop"]`
#   去跑守卫（`stop_price > 0` 时 P0/P1/棘轮全部参与）。所以清零必须**先于**
#   出场判断 —— 反过来就等于"用系统止损线动用户的仓"，正是裁决要禁的事。
#
#   判据仍用源码顺序：维护调用必须**先于**那个会提前 return 的出场判断。

def test_step_maintains_the_protective_order_before_the_15m_guard():
    """`_step` 里接管仓止损状态的维护必须在「没接管后 15m 就 return」之前。

    旧行为：这里的"维护"是每 tick 确保交易所侧**有**保护单。
    为什么改写（裁决 C）：维护的对象从"那张单"变成"这个仓的止损状态"
    （清零 + 撤旧单），但**时序要求一模一样** —— 而且更硬：清零晚一步，
    紧接着的守卫就会拿用户的止损线去平用户的仓。
    现在守什么：`_maintain_adopted_protection` 的调用点必须在
    `_step_adopted_exit` 之前。

    ★ 名字保留（`tools/mut_adoption_timing.py` 的变异③指着这条），
      盯的仍是具名入口而不是就地写两行 —— 这样意图能被变异直接验证。
    """
    src = inspect.getsource(E.DecisionEngine._step)
    body = "\n".join(l for l in src.splitlines()
                     if not l.strip().startswith("#"))
    i_sync = body.find("_maintain_adopted_protection(")
    i_exit = body.find("_step_adopted_exit(")
    assert i_sync != -1, (
        "`_step` 没有维护接管仓的止损状态 —— 系统侧残留的 stop/旧单"
        "要等一根 15m K 线才会被清零、撤掉")
    assert i_exit != -1, "`_step` 没有调用出场判断"
    assert i_sync < i_exit, (
        "清零/撤单被放在出场判断**之后**：`_step_adopted_exit` 在没有接管后 "
        "15m 时会提前 return（「本轮不判出场」），它后面的代码根本不会执行，"
        "于是守卫会拿着裁决 C 已经作废的系统止损去动用户的仓")


def test_reconcile_clears_the_adopted_stop_at_adoption_time():
    """接管那一瞬就要处理接管仓的止损状态，不能等下一轮 `_step`。

    旧行为（原名 …places_the_protective_order_at_adoption_time）：对账接管
    之后必须立刻挂上交易所侧保护单，否则"接管到第一轮 `_step` 之间是裸奔的"。
    为什么被推翻（裁决 C）：裸奔不再是缺陷 —— 止损归用户自己管理，系统
    要做的是**别插手**。但"接管那一刻就处理"这条时序意图没变，而且理由更
    直接：对账会从库里恢复出旧版本派生的 `stop`（实测 58622.774），
    不在接管时就清零，后面每一轮守卫都会按那个数动用户的仓。
    现在守什么：`_reconcile_positions` 里仍调用 `_maintain_adopted_protection`
    并真的传了当前价（传 0 会让"已经触发过就别挂"这类判断失真）。
    """
    src = inspect.getsource(E.DecisionEngine._reconcile_positions)
    body = "\n".join(l for l in src.splitlines()
                     if not l.strip().startswith("#"))
    assert "_maintain_adopted_protection(" in body, (
        "对账接管之后没有立刻处理接管仓的止损状态 —— 旧版本派生的 stop 会"
        "留到第一轮 `_step`，守卫在这段时间里会按作废的系统止损动仓")
    # 而且必须真的传了价（传 0 会让与现价相关的判断失真）
    assert "_maintain_adopted_protection(_px)" in body, \
        "对账里维护接管仓止损状态没有传当前价"


# ------------------------- 11. INC-1131：遗留单清理只做一次、且不乱撤
def test_leftover_sweep_runs_once_per_process_and_spares_untouched_orders():
    """遗留单清理的边界：①每进程只查一次；②交易所没有我们的单时不许撤任何东西。

    ★ 为什么这两个边界要单独钉住：
      · 每 tick 查一次 = 每 3 秒一次 API 调用（而且 11-25 有过每 tick 写一条
        risk_events 打出 1725 条/小时的先例）。清理只需一次，稳态必须零成本。
      · 如果清理逻辑不看 cid/状态就无脑撤单，会撤掉**用户自己的止损单** ——
        那正是裁决 C 明令禁止的"动我的止损"。这条断言就是那道护栏。
    """
    ex = _LiveEx(price=61250.0)          # existing=None → 交易所没有我们的单
    st = _engine(adopted=_lot(stop=59894.81), ex=ex)

    _run(E.DecisionEngine._sync_adopted_stop_order(st, st.adopted_pos, 61250.0))
    _run(E.DecisionEngine._sync_adopted_stop_order(st, st.adopted_pos, 61250.0))

    assert ex.cancelled == [], (
        "交易所没有我们的 AI-SL- 单，却撤了单（cancelled=%r）—— 会撤到用户自己的止损"
        % (ex.cancelled,))
    assert len(ex.queried) == 1, (
        "反查做了 %d 次（多于 1 次 = 每 tick 一次 API 调用）" % len(ex.queried))
    assert ex.queried[0].startswith(E.ADOPTED_STOP_CID_PREFIX), (
        "反查用的不是我们的 clientOrderId 前缀（%r）" % (ex.queried[0],))


# ------------------------- 12. INC-1132：挂单路径必须"结构上不存在"
def test_stop_order_sync_has_no_place_path_at_all():
    """`_sync_adopted_stop_order` 里**不许出现任何下单调用**（静态检查）。

    ★ 为什么这条要写成静态检查，而不是只靠行为断言：
      上一版的行为确实"没挂单"，但那是**恰好**没走到 —— 清零后 stop 恒为 0，
      函数在前面的分支就 return 了，后面几十行"查旧单 + place_order"是**不可达
      死代码**。把清零那个 `if` 改成 `if False:`，旧挂单路径立刻复活（变异实测）。
      也就是说"裁决 C 生效"只靠一个 if 撑着，没有任何结构保证。

    现在尾段已删。这条测试钉住的是**结构**：
      · 函数体里不许有 `place_order` / `market_order`；
      · 也不许有 `_stop_fail_once("adopted_stop_order_failed", ...)` 这种
        "挂单失败"专用退避（挂单都不存在了，那条事件不该再出现）。
    ★ 将来若有人想恢复"系统替用户挂接管止损"，这条会红 —— 那正是要讨论的时刻。
    """
    import inspect
    body = inspect.getsource(E.DecisionEngine._sync_adopted_stop_order)
    body = "\n".join(l for l in body.splitlines()
                     if not l.strip().startswith("#"))
    assert "place_order" not in body, \
        "接管止损同步里又出现下单调用了 —— 裁决 C 之后系统不许替用户挂止损"
    assert "market_order" not in body, \
        "接管止损同步里出现市价单调用（这不是它该做的事）"
    assert "adopted_stop_order_failed" not in body, \
        "又出现了「挂单失败」专用的退避记录 —— 挂单路径不该存在"


def test_bridge_records_user_stop_without_taking_it_over():
    """桥接只能**登记**用户的真实止损，绝不能把它写回 `stop`（INC-1132）。

    ★ 修的是什么（实测出来的噪声回路）：
      `_bridge_real_stop` 把交易所上用户自己的止损写进 `adopted_pos["stop"]`
      → 下一秒 `_sync_adopted_stop_order` 见 stop>0 又清零 →
      每次清零写一条 `adopted_no_stop`。而桥接由 `_sync_working_orders`
      每 5 分钟触发一次 → **每 5 分钟一条噪声**，且清零路径没有退避。
      11-25 有过 1725 条/小时的先例，不能再踩。

    ★ 但信息本身有价值：用户改过止损之后，看板与风险视图应看到真实触发价。
      所以落在独立的只读字段 `user_stop` 上 —— 不参与任何止损判定
      （`decide` 只看 `stop_price`），不落 `stop`，因此不触发清零/挂单。
    """
    ex = _LiveEx(price=61250.0)
    st = _engine(adopted=_lot(stop=59894.81), ex=ex)
    st.adopted_pos["stop"] = 0.0            # 裁决 C 之后的稳态
    # 交易所侧：用户自己在 61000 挂了一张同向同量的止损
    st.db.orders = [{
        "purpose": "stop", "reduce_only": 1, "side": "SELL",
        "qty": 0.032, "stop_price": 61000.0,
        "client_order_id": "USER-1", "updated_ts": 1}]

    E.DecisionEngine._bridge_real_stop(st)

    assert st.adopted_pos["stop"] == 0.0, (
        "桥接把用户的止损写回了 stop（%r）—— 会被下一秒清零，"
        "每 5 分钟刷一条噪声，且等于系统又「接管」了停止位"
        % (st.adopted_pos["stop"],))
    assert st.adopted_pos["user_stop"] == 61000.0, (
        "用户的真实止损没有被登记（信息该保留，只是不归系统管）")
    assert "adopted_user_stop" in st.db.kinds(), "登记用户止损必须留一条可查的痕迹"
    assert "stop_price_drift" not in st.db.kinds(), (
        "adopted 槽不该再走「止损漂移→已同步」那条事件（那是系统在管止损的口径）")


def test_bridge_does_not_rewrite_the_same_user_stop_every_cycle():
    """同一条用户止损重复桥接**不许反复记事件**（5 分钟一条噪声的来源）。"""
    ex = _LiveEx(price=61250.0)
    st = _engine(adopted=_lot(stop=0.0), ex=ex)
    st.db.orders = [{
        "purpose": "stop", "reduce_only": 1, "side": "SELL",
        "qty": 0.032, "stop_price": 61000.0,
        "client_order_id": "USER-1", "updated_ts": 1}]

    for _ in range(5):                      # 模拟 5 个对账周期
        E.DecisionEngine._bridge_real_stop(st)

    assert st.db.kinds().count("adopted_user_stop") == 1, (
        "同一个止损价记了 %d 条（每周期一条 = 噪声）"
        % st.db.kinds().count("adopted_user_stop"))


# ------------------------- 13. 用户止损当 1R 基准，但仍不当止损
async def _noop_liq(force=False):
    return None


@pytest.mark.asyncio
async def test_user_stop_sets_the_r_basis_but_never_the_guard_stop():
    """用户的真实止损是 1R 的正确口径，但**不许**变成守卫的 `stop_price`。

    ★ 这两件事必须同时成立，否则要么止盈失真、要么系统又管起止损：
      · 1R 用 `|entry - user_stop| × qty`：这是用户真正承担的风险
        （11-27 教训：用旧停止位算 1R，差 2.8 倍，MFE 从 1.08R 变 0.38R，
         所有"该不该出"的判断都失真）；
      · 但传给守卫的 `stop_price` 仍是 0：否则 P0/P1/棘轮 会重新上线，
        那就是"系统又替我管止损"，直接违反裁决 C。
    """
    from ai_trader.trading.position_guard import HOLD, decide
    from ai_trader.trading.position_guard import GuardConfig

    st = _engine(adopted=_lot(qty=0.032, entry=60880.0, stop=0.0),
                 ex=_LiveEx(price=61250.0))
    st.adopted_pos["user_stop"] = 59894.81          # 用户在交易所挂的真实止损
    # 爆仓价：很远（不是这次要验的东西），避免它参与 R 计算
    st._live_liq_price = _noop_liq
    st._resolve_liq = lambda side, entry: (50000.0, "test")
    st._guard_config_for_observe = lambda: GuardConfig()

    gp = await E.DecisionEngine._guard_position_for_adopted(
        st, st.adopted_pos, 61250.0)

    assert gp is not None
    # 1R = |60880 - 59894.81| × 0.032
    assert gp.initial_risk == pytest.approx(
        abs(60880.0 - 59894.81) * 0.032, rel=1e-6), (
        "1R 没有用用户的真实止损（=%r）—— 止盈判定会失真" % (gp.initial_risk,))
    # 但守卫侧仍然"没有止损" → 不会触发 P0/P1/棘轮
    assert gp.stop_price == 0.0, (
        "用户止损被写进了 stop_price（%r）—— 等于系统又开始管止损" % (gp.stop_price,))
    assert decide(gp, 61250.0, GuardConfig()).action == HOLD, (
        "没有系统侧止损时不该有任何强制动作")


# ------------------------- 14. 用户的止损单是"外来单"，仍必须被看见
def test_bridge_sees_the_users_own_stop_which_is_a_foreign_order():
    """用户的止损单不入本地账（非 AI- 前缀），但仍必须能当 1R 被看到。

    ★ 这是 2026-11-30 线上核对发现的**真问题**，比"写好了但没人调用"更隐蔽：

      裁决 C 把接管仓的止损交还用户 → 用户的止损单本身就是**外来单**
      （`aos_` 前缀，非 `AI-`）→ 按归属规则"不入本地账" →
      `working_orders` 永远是 0 张 → `_bridge_real_stop` 的
      `if not orders: return` 直接退出。

      线上实况：用户在 58500 挂了一张 SELL 0.001 的止损，系统完全不知道；
      `user_stop` 一直是空，1R 只能退回"爆仓预算" ——
      11-27 那条"1R 差 2.8 倍、MFE 从 1.08R 变 0.38R"的教训原样复活。

    现在：`_sync_working_orders` 分类外来单时，把**止损型**（有 stop_price
    且 reduce_only）存进只读线索 `_foreign_stop_hints`；
    `_bridge_real_stop` 在本地账里找不到时退到它。
    ★ 归属规则不变：不认领、不入账、不撤、不改 —— 只是"看得见"。
    """
    st = _engine(adopted=_lot(qty=0.001, entry=59587.0, stop=0.0),
                 ex=_LiveEx(price=59587.0))
    st.adopted_pos["stop"] = 0.0
    # 本地账里没有这张单（外来单不入账）—— 这正是线上的真实状态
    st.db.orders = []
    # 只读线索：用户自己在 58500 挂的 SELL 0.001 止损
    st._foreign_stop_hints = [{
        "side": "SELL", "qty": 0.001, "stop_price": 58500.0,
        "cid": "aos_mBW4FzigEhHkA3l4OAgn"}]

    E.DecisionEngine._bridge_real_stop(st)

    assert st.adopted_pos["user_stop"] == pytest.approx(58500.0), (
        "用户的止损没登记到 user_stop（%r）—— 1R 会退回爆仓预算，止盈判定失真"
        % (st.adopted_pos.get("user_stop"),))
    assert st.adopted_pos["r_dist"] == pytest.approx(1087.0), (
        "1R 距离不对（|59587-58500|=1087）")
    assert st.adopted_pos["stop"] == 0.0, (
        "仍然不许写回 stop（裁决 C：止损归用户）")
    assert "adopted_user_stop" in st.db.kinds()


