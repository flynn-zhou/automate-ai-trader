# -*- coding: utf-8 -*-
"""T202 / R2 / R3 / R4（2026-12-09）：认领窗口、镜像 stale、胜率分母、撤单转落账。

## 事故现场（生产，已核实）

  2026-12-09 02:11，一条**早已平掉**的预期

      15m反包K|down|1796748300000|46287.7900     （计划价 46287.79）

  又被认领了一次，把**用户手工空单**的成交价 47763.20 记成了它的出场：

      02:11:45  重复记账被拦下：fill_key=P|15m反包K|down|…（同一笔真实成交已有账目）
      02:11:46  原终态未定价（exit_price=0.0），现在拿到真实平仓价 47763.20 → 覆盖
      → thesis 现记 CLOSED_SL @47763.20 / 净 -5.3185R

  -5.3185R 只能由入场≈46290 算出（1R≈276.7 点），与用户手工仓入场 47723 不符。

根因：_pending_book_fill 判的是「这张单**曾经**成交过」（query_order 的
status），而不是「这笔成交**还没被认领**」。于是只要报过一次 FILLED，这条
thesis 就**永久**具备再认领资格。

本文件钉住的就是修好之后的那两条判据，以及三个尾巴：
  R2  镜像 stale 时 exit_order_fill_evidence 不许下结论
  R3  sentinel 胜率分母排除盈亏未知的行，并如实报出排除了多少
  R4  撤单认定已成交后，必须先落账才允许推进终态（且有收敛上限）
"""
import os
import sqlite3
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest                                              # noqa: E402

from ai_trader.account import consistency as C             # noqa: E402
from ai_trader.sentinel import Sentinel                    # noqa: E402
from ai_trader.trade_db import TradeDB                     # noqa: E402
from ai_trader.trading import engine as E                  # noqa: E402
from ai_trader.trading.engine import (                     # noqa: E402
    pending_claim_already_booked, pending_claim_out_of_window,
    pending_claim_window, pending_fill_key)

TID = "15m反包K|down|1796748300000|46287.7900"
#: 计划那根 15m 的 open_time（thesis_id 里那个时间戳）
BAR_TS = 1796748300000
#: arming 那一刻的 5m 子 K：比计划那根晚一根
ARMED_TS = BAR_TS + 300000

_HOUR = 3600 * 1000


def _run(coro):
    import asyncio
    return asyncio.new_event_loop().run_until_complete(coro)


# ======================================================================
# 一、条件 a：这笔成交**已经被认领过**了吗
# ======================================================================

def test_fill_key_write_and_read_use_the_same_function():
    """写端和读端必须是**同一个** key，否则认领判据静默失效。"""
    assert pending_fill_key(TID) == "P|%s" % TID
    # 超长 id 与落账时一样的截断口径（120 字符）
    assert pending_fill_key("x" * 200) == ("P|" + "x" * 200)[:120]


def test_账本量已覆盖交易所成交量才算已认领():
    """账本 0.01 / 交易所 0.01 → 没有新的量可认领。"""
    assert pending_claim_already_booked(0.01, 0.01) is True
    assert pending_claim_already_booked(0.02, 0.02) is True
    # 浮点噪声不能把"已经认领"判成"还没认领"
    assert pending_claim_already_booked(0.02, 0.02 - 1e-12) is True


def test_部分成交还差一半时不许判已认领():
    """★ 反过来错也危险：交易所 0.02 / 账本 0.01 → 还有 0.01 没落账，
    这一笔必须放行，否则那半边仓位永远没有账。"""
    assert pending_claim_already_booked(0.02, 0.01) is False


def test_账本没有这笔成交时不算已认领():
    assert pending_claim_already_booked(0.02, 0.0) is False
    assert pending_claim_already_booked(0.02, None) is False


# ======================================================================
# 二、条件 b：成交时刻落在 thesis 存活窗口内吗
# ======================================================================

def _row(**over):
    row = {"thesis_id": TID, "bar_ts": BAR_TS, "armed_at_sub_ts": ARMED_TS,
           "armed_bar_ts": None, "horizon_min": 90, "horizon_bars": 0,
           "state": "ARMED", "filled_ts": 0}
    row.update(over)
    return row


def test_窗口由arming锚点和存活时长决定():
    lo, hi = pending_claim_window(_row())
    # 起点 = 最早的锚点 - 宽限（bar_ts 比 arming 早一根 5m）
    assert lo == BAR_TS - E.PENDING_CLAIM_GRACE_MS
    # 终点 = 最晚的锚点 + 90 分钟 + 宽限
    assert hi == ARMED_TS + 90 * 60000 + E.PENDING_CLAIM_GRACE_MS


def test_窗口内的成交不许拦():
    """正路径：arming 之后几分钟成交，完全正常。"""
    assert pending_claim_out_of_window(ARMED_TS + 60000, _row()) is False


def test_几小时前就过期的旧成交必须拦():
    """★ 02:11 那一类：过期 thesis 拿旧成交再认领。"""
    assert pending_claim_out_of_window(ARMED_TS + 6 * _HOUR, _row()) is True
    # 反向：成交比 arming 还早（拿不到同一条 thesis 的单）
    assert pending_claim_out_of_window(BAR_TS - 2 * _HOUR, _row()) is True


def test_窗口判不出来的老行不许拦():
    """老行（2026-12-02 之前）没有存活时长、甚至没有锚点 → 不拦。

    ★ 方向不能反：拦错的代价是一笔真实成交不落账（仓位失去保护）。
    """
    assert pending_claim_out_of_window(
        ARMED_TS + 10 * _HOUR, _row(bar_ts=0, armed_at_sub_ts=None)) is False
    # 没有锚点 → 窗口未知 → 不拦
    assert pending_claim_window({"thesis_id": TID}) == (0, 0)


def test_老行窗口退回假定存活时长():
    """老行没有 horizon_min → 用假定上限（180 分钟），方向偏宽。

    ★ 不用 horizon_bars 换算：同一个数字在 5m 路径是 60 分钟、在 15m 路径
      是 180 分钟（HORIZON-1 换单位的原因），拿它算窗口会在某条路径上
      悄悄算窄，把真实成交拦在门外。
    """
    lo, hi = pending_claim_window(_row(horizon_min=0, horizon_bars=12))
    assert hi - ARMED_TS == (E.PENDING_CLAIM_ASSUMED_HORIZON_MIN * 60000
                             + E.PENDING_CLAIM_GRACE_MS)


def test_成交时刻未知时不拦():
    assert pending_claim_out_of_window(0, _row()) is False


# ======================================================================
# 三、_pending_book_fill 上真正生效的认领闸
# ======================================================================

class _DB:
    def __init__(self, claim_row=None):
        self.risks = []
        self.trades = []
        self._claim_row = claim_row
        self.claim_queries = []

    def log_risk(self, k, m=""):
        self.risks.append((k, str(m)))

    def log_trade(self, d):
        self.trades.append(dict(d))

    def claim_row_for_fill_key(self, key):
        self.claim_queries.append(key)
        assert key == pending_fill_key(TID), (
            "读端用了和写端不一样的 fill_key —— 认领判据会永远查不到账本")
        return self._claim_row

    def kinds(self):
        return [k for k, _ in self.risks]


class _P:
    """pending_thesis_store 的替身（只实现本路径用到的方法）。"""

    def __init__(self, row=None):
        self.row = dict(row if row is not None else _row())
        self.fills = []
        self.exits = []
        self.upserts = []
        self._actions = []

    def get(self, tid):
        return dict(self.row) if self.row else None

    def set_fill(self, tid, ts, price):
        self.fills.append((tid, int(ts), float(price)))
        self.row["filled_ts"] = int(ts)

    def set_exit(self, tid, ts, price, net_r, note="", priced=False):
        self.exits.append({"tid": tid, "ts": int(ts), "price": float(price),
                           "net_r": float(net_r), "note": note,
                           "priced": bool(priced)})
        self.row.update({"exit_ts": int(ts), "exit_price": float(price),
                         "net_r": float(net_r), "priced": bool(priced)})

    def upsert_thesis(self, row):
        self.upserts.append(dict(row))

    def actions(self, tid=""):
        return list(self._actions)

    def live(self, limit=200):
        return [dict(self.row)]


class _Order:
    def __init__(self, status="FILLED", executed_qty=0.02, update_time=0):
        self.status = status
        self.executed_qty = executed_qty
        self.update_time = update_time


class _Ex:
    def __init__(self, order=None, pos=None):
        self._order = order
        self._pos = pos if pos is not None else {"qty": 0.02, "entry": 46290.0}
        self.order_queries = 0

    async def position(self):
        return dict(self._pos)

    async def query_order(self, client_id=""):
        self.order_queries += 1
        return self._order


class _Th:
    thesis_id = TID
    order_price = 46287.79
    stop_price = 46565.2
    target_price = 45200.0
    direction = "down"
    kind = "15m反包K"


def _book_eng(ex, db=None, pending=None):
    eng = E.DecisionEngine.__new__(E.DecisionEngine)
    eng.pos = None
    eng.adopted_pos = None
    eng.ex = ex
    eng.db = db or _DB()
    eng.pending = pending or _P()
    eng.tcfg = types.SimpleNamespace(symbol="BTCUSDT", strategy="pending",
                                     is_spot=False, max_hold_bars=600)
    eng.guard = types.SimpleNamespace(position_mismatch=lambda *a, **k: None)
    eng._push = lambda *a, **k: None
    eng._push_lot = lambda *a, **k: None
    return eng


def _claim(qty=0.02, **over):
    row = {"id": 101, "qty": qty, "entry_ts": ARMED_TS + 60000,
           "entry_price": 46290.0, "exit_ts": 0, "exit_price": 0.0,
           "exit_price_known": 0, "side": "short", "pnl_net": None}
    row.update(over)
    return row


def test_账本里已有这笔成交时拒绝重新认领():
    """★★ 主回归：02:11 那个姿势 —— 交易所说 FILLED，但账本里早就记过了。"""
    db = _DB(claim_row=_claim())
    eng = _book_eng(_Ex(order=_Order(update_time=ARMED_TS + 120000)), db=db)

    out = _run(E.DecisionEngine._pending_book_fill(eng, _Th()))

    assert out == "already", out
    assert db.trades == [], (
        "重复认领被拦下了，却还是写了一笔账 —— 这就是重复记账")
    assert eng.pos is None, (
        "★ 拒绝认领之后不许把仓位塞进 self.pos：那会把用户手工仓"
        "洗成策略仓，接着被本 thesis 的止损平掉")
    assert "pending_claim_already_booked" in db.kinds(), (
        "拒绝重复认领必须留痕（事后要能查到是哪一笔被拦下的）")


def test_拒绝重复认领后按账本补成交事实():
    """账本那笔还没平仓 → 至少要补上 filled_ts，否则它永远留在 live() 里。"""
    p = _P()
    eng = _book_eng(_Ex(order=_Order(update_time=ARMED_TS + 120000)),
                    db=_DB(claim_row=_claim()), pending=p)

    out = _run(E.DecisionEngine._pending_book_fill(eng, _Th()))

    assert out == "already"
    assert p.fills and p.fills[0][0] == TID, (
        "没有按账本补成交时刻 → 这条预期会每 12 秒重问一次交易所")


def test_拒绝重复认领后按账本的真实出场收敛():
    """★★ 02:11 的另一半：那条 thesis 的出场必须来自**它自己的账目**。

    事故里被写进 thesis 的是用户手工仓的 47763.20（计划价只有 46287.79，
    差 1475 点）。收敛时用的只能是账本那一行的出场价 —— 它有确定来源，
    而且当账本行已平仓时必须把 thesis 收进终态，否则它每 12 秒被重问一次。
    """
    claim = _claim(qty=0.02, exit_ts=ARMED_TS + 300000, exit_price=46400.0,
                   exit_price_known=1, pnl_net=-2.0)
    p = _P(row=_row(state="FILLED", filled_ts=ARMED_TS + 60000,
                    filled_price=46290.0))
    eng = _book_eng(_Ex(order=_Order(update_time=ARMED_TS + 120000)),
                    db=_DB(claim_row=claim), pending=p)

    out = _run(E.DecisionEngine._pending_book_fill(eng, _Th()))

    assert out == "already"
    assert p.exits, "账本已平仓，但 thesis 没有收敛到终态（会一直空转）"
    got = p.exits[0]
    assert abs(got["price"] - 46400.0) < 1e-9, (
        "写进 thesis 的出场价不是账本那一笔的价 —— 那就是 02:11 的错账")
    assert got["price"] != 47763.20
    assert got["priced"] is True


def test_成交时刻在存活窗口之外时拒绝认领():
    """条件 b：账本里没账目，但这条单"成交"在 6 小时之后 —— 过期 thesis。"""
    db = _DB(claim_row=None)
    eng = _book_eng(
        _Ex(order=_Order(update_time=ARMED_TS + 6 * _HOUR)), db=db)

    out = _run(E.DecisionEngine._pending_book_fill(eng, _Th()))

    assert out == "stale", out
    assert db.trades == [], "窗口外的旧成交被落账了"
    assert "pending_claim_out_of_window" in db.kinds()


def test_正常成交仍然落账():
    """★ 正路径不能回归：账本没账目 + 成交在窗口内 → 必须照旧落账。"""
    db = _DB(claim_row=None)
    eng = _book_eng(_Ex(order=_Order(update_time=ARMED_TS + 120000)), db=db)

    out = _run(E.DecisionEngine._pending_book_fill(eng, _Th()))

    assert out == "booked", out
    assert len(db.trades) == 1
    assert db.trades[0]["fill_key"] == pending_fill_key(TID)
    assert eng.pos and abs(float(eng.pos["qty"]) - 0.02) < 1e-9


def test_部分成交的增量照旧落账():
    """★ 条件 a 不能误杀增量成交：账本 0.01，交易所 0.02 → 还有一半没落账。"""
    db = _DB(claim_row=_claim(qty=0.01))
    eng = _book_eng(_Ex(order=_Order(executed_qty=0.02,
                                     update_time=ARMED_TS + 120000)), db=db)

    out = _run(E.DecisionEngine._pending_book_fill(eng, _Th()))

    assert out == "booked", out
    assert len(db.trades) == 1


def test_窗口未知时不发多余的查单请求():
    """老行没有锚点 → 窗口未知 → 连那次查"成交时刻"的 REST 都不该发。

    ★ 这不是行为判据（窗口未知本来就不拦），而是**成本判据**：
      _attribute_own_fills 每 12 秒遍历一次活着的预期，防守性地多打一轮
      REST 会在网络抖动时把对账链拖成雪崩。钉住它，别让它悄悄回潮。
    """
    p = _P(row={"thesis_id": TID, "state": "ARMED"})   # 一个锚点都没有
    ex = _Ex(order=_Order(update_time=ARMED_TS + 6 * _HOUR))
    eng = _book_eng(ex, db=_DB(claim_row=None), pending=p)

    out = _run(E.DecisionEngine._pending_book_fill(eng, _Th()))

    assert out == "booked", out
    # 正常的两次：①成交量探针（pending_own_filled_qty）
    #             ②开仓手续费探针（pending_own_fill_fee）
    # 若窗口未知时还去取"成交时刻"，会是第 3 次 —— 那一次必须没发。
    assert ex.order_queries == 2, (
        "窗口未知却多发了一次查单（老行每 12 秒都要多打一轮 REST）：%d 次"
        % ex.order_queries)


def test_查不到成交时刻时不拦():
    """交易所/执行器不给 update_time → 条件 b 不成立，不拦。"""
    db = _DB(claim_row=None)
    eng = _book_eng(_Ex(order=_Order(update_time=0)), db=db)

    out = _run(E.DecisionEngine._pending_book_fill(eng, _Th()))

    assert out == "booked", out


#: 库里一行的完整形态（thesis_of 要原样重建 Thesis，少一个键就 KeyError）。
def _full_row(**over):
    row = {"thesis_id": TID, "kind": "15m反包K", "direction": "down",
           "family": "engulf", "order_price": 46287.79,
           "stop_price": 46565.2, "target_price": 45200.0,
           "order_type": "LIMIT", "horizon_min": 90, "horizon_bars": 0,
           "stale_distance": 0.0, "surprise_pts": 0.0,
           "chase_step_pts": 0.0, "chase_max_pts": 0.0,
           "chase_base_price": 0.0, "chase_every_bars": 1,
           "bar_ts": BAR_TS, "armed_at_sub_ts": ARMED_TS,
           "armed_bar_ts": None, "state": "ARMED", "next_index": 0,
           "next_bar_ts": 0, "filled_ts": 0, "filled_price": 0.0,
           "exit_ts": 0, "exit_price": 0.0, "net_r": 0.0, "priced": 0,
           "note": "", "updated_ts": 0}
    row.update(over)
    return row


def test_对账链不为被拒的成交扣人工仓():
    """★ 同一族风险：被拒的认领不许从人工仓里扣量（那扣的是用户的仓）。

    ★ 这条测试必须真的走到落账那一步 —— 第一次写的时候伪造的行缺
      thesis_of 要的键，_attribute_own_fills 直接 continue 了，
      测试"通过"却什么都没验证（本仓库吃过这种假绿的亏）。
      所以下面用 calls 断言落账**被调用过**。
    """
    p = _P(row=_full_row())
    eng = _book_eng(_Ex(order=_Order(update_time=ARMED_TS + 120000)), pending=p)
    eng.pos = None
    eng.adopted_pos = {"side": "short", "qty": 0.028, "entry": 47723.0,
                       "stop": 48000.0}
    eng._thesis_in_pos = lambda tid: False

    calls = []

    async def _fake_book(th):
        calls.append(th.thesis_id)
        return "already"
    eng._pending_book_fill = _fake_book

    def _boom(q, tid):
        raise AssertionError("被拒的认领扣了人工仓 —— 那是用户 0.028 的持仓")
    eng._claim_back_from_adopted = _boom

    moved = _run(E.DecisionEngine._attribute_own_fills(eng))

    assert calls == [TID], (
        "落账链根本没被走到 —— 这条测试什么都没验证（假绿）")
    assert moved == 0, moved
    assert eng.adopted_pos and abs(float(eng.adopted_pos["qty"]) - 0.028) < 1e-9


# ======================================================================
# 三·五、账本那一句 SQL（真实 TradeDB，不用替身）
# ======================================================================

def test_账本按fill_key查得到已经认得的那一笔():
    """★ 判据问的库要真的能被问到 —— 替身测不出 SQL 写错。"""
    tmp = tempfile.mkdtemp()
    tdb = TradeDB(os.path.join(tmp, "market_trade.db"))
    tdb.start()
    try:
        tdb.log_trade({
            "symbol": "BTCUSDT", "side": "short", "qty": 0.02,
            "entry_ts": ARMED_TS + 60000, "entry_price": 46290.0,
            "stop_price": 46565.2, "target_price": 45200.0,
            "fee": 0.05, "pnl_gross": -3.4, "pnl_net": -3.45,
            "open_reason": E.PENDING_FILL_REASON, "close_reason": "止损",
            "paper": 0, "strategy": "pending", "origin": "system",
            "fill_key": pending_fill_key(TID), "thesis_id": TID,
            "exit_ts": ARMED_TS + 300000, "exit_price": 46400.0,
        })
    finally:
        tdb.stop()

    row = tdb.claim_row_for_fill_key(pending_fill_key(TID))
    assert row is not None, (
        "账本里明明有这笔成交，按 fill_key 却查不到 —— 认领闸会静默失效")
    assert abs(float(row["qty"]) - 0.02) < 1e-12
    assert row["thesis_id"] == TID
    assert int(row["exit_ts"]) == ARMED_TS + 300000
    assert abs(float(row["exit_price"]) - 46400.0) < 1e-9
    assert int(row["exit_price_known"]) == 1, (
        "有真出场价却没被标成 known —— 收敛时会被当成未定价")

    # 没落过账的成交必须查不到（否则第一次落账就被自己的闸挡住）
    assert tdb.claim_row_for_fill_key("P|从没落过账的预期") is None
    assert tdb.claim_row_for_fill_key("") is None


# ======================================================================
# 四、R2：镜像 stale 时不许下结论
# ======================================================================

def _facts(**over):
    base = dict(ledger={"AI-SLP-1": {"thesis_id": TID, "status": "NEW",
                                     "reduce_only": True, "side": "SELL"}},
                exchange_alive=set(), positions=[],
                positions_known=True, stale=False, stale_reason="")
    base.update(over)
    return C.Facts(**base)


def test_镜像陈旧时出场单成交证据不下结论():
    """★★ stale 的快照不许拿来给一张出场单定性。

    快照过期 → 空仓可能只是 10 分钟前的空仓；据此判「成交了」或「撤了」
    都是在编事实。返回 None = 不下结论（ALREADY_GONE 不写 ledger_status）。
    """
    row = {"reduce_only": True, "stop_price": 0.0}
    assert C.exit_order_fill_evidence(_facts(), row) is True
    got = C.exit_order_fill_evidence(
        _facts(stale=True, stale_reason="快照 12 分钟未更新"), row)
    assert got is None, (
        "镜像陈旧时仍然给了结论 —— 一条基于过期快照的错账")


def test_镜像陈旧时撤单判据停在不下结论():
    """端到端：judge_cancel 在 stale 时不许把账本补成 CANCELED / FILLED。"""
    v = C.judge_cancel(
        {"client_id": "AI-SLP-1", "is_ours": True},
        _facts(stale=True, stale_reason="12 分钟未更新", exchange_alive=set()))
    assert v.ledger_status == "", (
        "stale 快照下给出了 ledger_status=%r —— 账本会被改成一个猜出来的终态"
        % (v.ledger_status,))


def test_镜像新鲜时照旧下结论():
    """对照组：stale=False 时判据必须保持原样（别把修复做成功能缺失）。"""
    v = C.judge_cancel({"client_id": "AI-SLP-1", "is_ours": True},
                       _facts(exchange_alive=set()))
    assert v.ledger_status == "FILLED", v


# ======================================================================
# 五、R3：sentinel 胜率分母排除盈亏未知的行
# ======================================================================

def _sentinel_env(tmp):
    tdb_path = os.path.join(tmp, "market_trade.db")
    mdb_path = os.path.join(tmp, "market.db")
    c = sqlite3.connect(mdb_path)
    c.execute("CREATE TABLE IF NOT EXISTS bars (open_time INTEGER, interval_ms INTEGER)")
    c.execute("INSERT INTO bars VALUES (?, 3000)", (int(time.time() * 1000),))
    c.commit()
    c.close()
    return tdb_path, mdb_path


def _trade(tdb, *, known, pnl, i):
    base = 1796700000000 + i * 60000
    d = {"symbol": "BTCUSDT", "side": "long", "qty": 0.01,
         "entry_ts": base, "entry_price": 46290.0,
         "exit_ts": base + 300000, "stop_price": 46565.2,
         "target_price": 45200.0, "fee": 0.05, "pnl_gross": pnl,
         "pnl_net": pnl, "open_reason": "挂单成交", "close_reason": "止损",
         "paper": 0, "strategy": "pending", "origin": "system",
         "fill_key": "P|r3-%d" % i, "thesis_id": "r3-%d" % i}
    if known:
        d["exit_price"] = 46500.0
    # known=False：有 exit_ts、没有 exit_price → 盈亏未知（占位行）
    tdb.log_trade(d)


def test_胜率分母排除盈亏未知的行():
    """★ 旧口径 COUNT(*)：占位行进分母，胜率被稀释成 1/3 而不是 1/2。"""
    tmp = tempfile.mkdtemp()
    tdb_path, mdb_path = _sentinel_env(tmp)
    tdb = TradeDB(tdb_path)
    tdb.start()
    try:
        _trade(tdb, known=True, pnl=+1.0, i=0)     # 赢
        _trade(tdb, known=True, pnl=-1.0, i=1)     # 亏
        _trade(tdb, known=False, pnl=None, i=2)    # 盈亏未知（占位行）
    finally:
        tdb.stop()
    s = Sentinel(trade_db=tdb_path, market_db=mdb_path)
    r = s.check()
    closed = r["facts"]["closed"]
    assert closed["n"] == 2, ("占位行进了分母：n=%r（应当是 2）" % (closed["n"],))
    assert closed["wins"] == 1
    # 被排除的行必须如实报出来（不静默过滤）
    assert closed["n_excluded_unknown"] == 1, closed


def test_值班报告如实写出被排除的行数():
    tmp = tempfile.mkdtemp()
    tdb_path, mdb_path = _sentinel_env(tmp)
    tdb = TradeDB(tdb_path)
    tdb.start()
    try:
        _trade(tdb, known=True, pnl=+1.0, i=0)
        _trade(tdb, known=False, pnl=None, i=1)
    finally:
        tdb.stop()
    s = Sentinel(trade_db=tdb_path, market_db=mdb_path)
    body = []

    class _J:
        def add(self, kind, title, text, data):
            body.append(text)

    s.journal = _J()
    s.daily_report()
    assert body, "值班报告没发出来"
    assert "盈亏未知" in body[0] and "1 笔" in body[0], body[0]


# ======================================================================
# 六、R4：撤单认定已成交 → 必须先落账才允许推进终态
# ======================================================================

class _CancelAct:
    def __init__(self, reason="幽灵成交"):
        self.kind = "cancel"
        self.thesis_id = TID
        self.reason = reason
        self.state_after = ""
        self.price = 0.0


class _ExCancel(_Ex):
    """交易所替身：撤单被拒（单已不在簿），点查说这张单已成交。

    ★ 这里**真的跑** _pending_book_fill（不是桩）：R4 要钉住的正是
      「撤单认定已成交」与「成交落账」是不是同一个结果，
      用桩替换落账就测不到那条链了。
    """

    def __init__(self, pos=None, order=None):
        super().__init__(order=order or _Order(update_time=ARMED_TS + 120000),
                         pos=pos)

    async def cancel_order(self, client_id="", **kw):
        return False


def _cancel_eng(pos=None, order=None, tries=0):
    eng = _book_eng(_ExCancel(pos=pos, order=order))
    eng._push = lambda *a, **k: None

    async def _says_filled(tid):                     # 交易所说这张单已成交
        return True
    eng._cancel_says_filled = _says_filled
    eng.pending._actions = [{"kind": "cancel", "applied": 0}] * tries
    return eng


def test_撤单认定已成交且落账成功才允许推进终态():
    """交易所说已成交 + 仓位在 + 成交在窗口内 → 当场落账 → 允许推进终态。"""
    eng = _cancel_eng()
    ok = _run(E.DecisionEngine._pending_cancel(eng, _CancelAct(), _Th()))
    assert ok is True, (
        "成交落账成功却不让推进终态 —— 状态机会卡在「尝试」里")
    assert len(eng.db.trades) == 1, (
        "撤单认定已成交，但成交没有落账 —— 这就是 R4 那个尾巴")


def test_撤单认定已成交但落账未成不许推进终态():
    """★★ 主回归：旧实现这里 return True → mark_applied → thesis 进终态，
    而成交落账是另一条链，它可能根本不跑（"进了终态、成交没落账"）。

    这里构造的是"交易所说已成交、但查不到仓位"（落账必然 return unknown）。
    """
    eng = _cancel_eng(pos={"qty": 0.0, "entry": 0.0})
    ok = _run(E.DecisionEngine._pending_cancel(eng, _CancelAct(), _Th()))
    assert ok is False, (
        "成交没落账却允许推进终态 —— 账面上就此少了一笔成交")
    assert eng.db.trades == [], "没有仓位却写出了账目"


def test_撤单转落账会收敛不再无限重试():
    """★ 落账一直"证明不了"时必须放手，并留下一条看得见的记录。"""
    eng = _cancel_eng(pos={"qty": 0.0, "entry": 0.0},
                      tries=E.DecisionEngine.MAX_CANCEL_FILL_BOOK_TRIES)
    ok = _run(E.DecisionEngine._pending_cancel(eng, _CancelAct(), _Th()))
    assert ok is True, "达到上限后仍然不放行 —— 状态机会永远转圈"
    assert "pending_cancel_fill_unbooked" in eng.db.kinds(), (
        "放行（成交可能未落账）必须留痕，否则没人会去核对")


def test_抬价撤单发现已成交仍然拒绝挂新单():
    """对照组：thesis_chase 路径的纪律不许被这次改动碰坏。"""
    eng = _cancel_eng()
    ok = _run(E.DecisionEngine._pending_cancel(
        eng, _CancelAct(reason="thesis_chase"), _Th()))
    assert ok is False
