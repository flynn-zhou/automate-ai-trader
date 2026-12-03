# -*- coding: utf-8 -*-
"""平仓回写 thesis 终态（B-2，2026-11-29）。

缺陷：挂单仓真正的止损执行者是**交易所地板单 `AI-SLP-<entry_ts>`**。
它成交后代码走 `_settle_close` + `self.pos = None`，**全程不碰
`pending_theses`**，于是：

  · `filled_ts` 恒 0（`set_fill()` 零调用）
  · `exit_ts / exit_price / net_r` 恒 0（只有 `_pending_close` 写，
    而它只在「状态机自己决定平仓」时执行）

生产库实测：33 条 thesis 里 32 条 `filled_ts=0`；19 条已平仓里
**18 条 net_r=0**。缺口恰好落在亏损单上（亏损单才是止损出场的），
所以净R样本是**方向性偏乐观**的 —— 拿它算胜率/期望，得到的是
剔除了亏损的样本。

下面这些测试就是钉住这条回写线：
  1. 止损出局 → net_r = -1.0R、state=CLOSED_SL、顺便补 filled_ts
  2. 止盈出局 → net_r > 0、state=CLOSED_TP
  3. 部分平仓 → **不写**终态（后面还有腿）
  4. 已经写过 exit_ts → 不覆盖（幂等，`_pending_close` 的口径优先）
  5. 平仓价未知 → net_r 记 0、**不编价位**、不瞎设终态
  6. 无 thesis_id（接管仓/人工仓）→ 一个字都不写
"""

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from ai_trader.trading import engine as ENG

PENDING_FILL = ENG.PENDING_FILL_REASON


class _Db:
    def __init__(self):
        self.closed = []
        self.risks = []

    def close_trade(self, d):
        self.closed.append(d)

    def log_trade(self, d):
        pass

    def log_order(self, d):
        pass

    def log_fill(self, d):
        pass

    def log_decision(self, d):
        pass

    def log_risk(self, k, m=""):
        self.risks.append((k, str(m)))

    def risk_kinds(self):
        return [k for k, _ in self.risks]


class _Pending:
    """只实现回写线用到的那几个方法，并记录调用。"""

    def __init__(self, row=None):
        self.row = row
        self.fills = []
        self.exits = []
        self.upserts = []

    def get(self, tid):
        return dict(self.row) if self.row else None

    def set_fill(self, tid, ts, px):
        self.fills.append({"thesis_id": tid, "ts": ts, "price": px})
        if self.row:
            self.row["filled_ts"] = ts
            self.row["filled_price"] = px

    def set_exit(self, tid, ts, px, net_r, note="", priced=None):
        # ★ PRICED-1（2026-12-03）：产品签名多了 `priced`，桩必须跟着走，
        #   否则产品里那个「未定价」的显式标记在这里会被静默吞掉。
        self.exits.append({"thesis_id": tid, "ts": ts, "price": px,
                           "net_r": net_r, "note": note, "priced": priced})

    def upsert_thesis(self, r):
        self.upserts.append(dict(r))


def _row(**over):
    row = {"thesis_id": "t-1", "kind": "下跌三引线假突破限价单",
           "direction": "up", "state": "FILLED", "filled_ts": 0,
           "filled_price": 0.0, "exit_ts": 0, "exit_price": 0.0,
           "net_r": 0.0, "note": "", "priced": 0}
    row.update(over)
    return row


def _pos(**over):
    pos = {"side": "long", "qty": 0.005, "entry": 61689.8,
           "stop": 60735.71, "target": 65682.79,
           "entry_ts": 1795140000000, "thesis_id": "t-1",
           "open_reason": PENDING_FILL, "paper": 0,
           "best": 61700.0, "worst": 60700.0,
           "lots": [{"qty": 0.005, "entry": 61689.8,
                     "ts": 1795140000000, "fee": 0.15}]}
    pos.update(over)
    return pos


def _engine(row=None):
    st = types.SimpleNamespace(db=_Db(), pending=_Pending(row or _row()),
                               tcfg=types.SimpleNamespace(symbol="BTCUSDT"))
    # 用**产品真实现**，不写空壳（写空壳等于测自己写的桩）
    # `_lots_of` 是 staticmethod：直接塞函数本身，不能包成实例方法，
    # 否则 `self._lots_of(pos)` 会多传一个 self。
    st._lots_of = ENG.DecisionEngine._lots_of
    return st


def _settle(st, pos, sold, px, fee=0.0, reason="止损出局", exit_ts=1):
    return ENG.DecisionEngine._settle_close(
        st, pos, sold, px, fee, reason, exit_ts=exit_ts)


# ------------------------------------------------- 1. 止损出局

def test_stop_out_writes_minus_one_r_and_closed_sl():
    st = _engine()
    _settle(st, _pos(), 0.005, 60735.71, 0.12, "止损出局")

    assert len(st.pending.exits) == 1, (
        "整笔被平掉必须回写出场，否则 net_r 永远是 0：%r" % (st.pending.exits,))
    ex = st.pending.exits[0]
    assert ex["thesis_id"] == "t-1"
    # (60735.71 - 61689.8) / (61689.8 - 60735.71) = -1.0R
    assert abs(ex["net_r"] + 1.0) < 1e-6, "止损出局应约等于 -1.0R，实际 %r" % (ex["net_r"],)
    assert ex["price"] == 60735.71
    assert st.pending.upserts[0]["state"] == "CLOSED_SL"
    # 成交时刻缺失时一并补上：否则下一根 5m 会被判成幽灵成交
    assert st.pending.fills, "filled_ts=0 时必须补成交时刻"
    assert st.pending.fills[0]["price"] == 61689.8
    assert "pending_thesis_exit_backfilled" in st.db.risk_kinds()


# ------------------------------------------------- 2. 止盈出局

def test_take_profit_writes_positive_r_and_closed_tp():
    st = _engine()
    _settle(st, _pos(), 0.005, 63500.0, 0.12, "止盈出局")
    ex = st.pending.exits[0]
    assert ex["net_r"] > 0, "止盈必须是正的净R，实际 %r" % (ex["net_r"],)
    assert st.pending.upserts[0]["state"] == "CLOSED_TP"


# ------------------------------------------------- 3. 部分平仓不写终态

def test_partial_close_does_not_write_terminal_state():
    """减仓后还有腿在手上 —— 这时写终态会让剩下的腿失去归属。"""
    st = _engine()
    _settle(st, _pos(), 0.002, 61000.0, 0.05, "减仓")
    assert not st.pending.exits, "部分平仓不该写终态：%r" % (st.pending.exits,)
    assert not st.pending.upserts


# ------------------------------------------------- 4. 幂等：不覆盖已有出场

def test_existing_exit_is_not_overwritten():
    st = _engine(_row(exit_ts=1795143000000, exit_price=61200.0, net_r=-0.5,
                      priced=1))
    _settle(st, _pos(), 0.005, 60735.71, 0.12, "止损出局")
    assert not st.pending.exits, (
        "已经有出场记录就不能覆盖（`_pending_close` 的口径更细）")


def test_未定价的旧终态可以被真实平仓价覆盖():
    """★ PRICED-1：早退条件从「有 exit_ts」改成「**已定价**」。

    原来的形状是一个**永久锁死**：谁先写了一个"平仓价未知"的终态
    （`exit_ts>0`、`exit_price=0`、`priced=0`），之后交易所流水到了、
    这个函数再被叫进来，第一件事就是 return —— 真实平仓价**永远补不上**。

    这不是假想：B-3 的自愈路径（`_phantom_outcome` 确认成交）就会先写
    一个「平仓价未知」的终态，把后面查流水的机会一起关掉。

    方向必须单向：**真价永远比占位权威**。反过来（拿占位覆盖真价）
    绝不允许 —— 那是把已经记对的账改错。
    """
    st = _engine(_row(exit_ts=1795143000000, exit_price=0.0, net_r=0.0,
                      priced=0))
    _settle(st, _pos(), 0.005, 60735.71, 0.12, "止损出局")
    assert st.pending.exits, (
        "原终态未定价时，拿到真价必须覆盖，否则真实亏损永远补不上")
    ex = st.pending.exits[0]
    assert ex["priced"] is True, "覆盖进来的必须是真价标记"
    assert abs(ex["net_r"] + 1.0) < 1e-6, (
        "覆盖后净R应约 -1.0R（止损），实际 %r" % (ex["net_r"],))


def test_已定价的终态仍不许覆盖():
    """方向单向：真价不能被后来的记录改掉。上面那条的对照组。"""
    st = _engine(_row(exit_ts=1795143000000, exit_price=61200.0,
                      net_r=-0.5, priced=1))
    _settle(st, _pos(), 0.005, 60735.71, 0.12, "止损出局")
    assert not st.pending.exits, (
        "已定价的终态不许被覆盖 —— 真价是最高权威")


def test_没有_priced_列的老行按价与净R推断为已定价():
    """★ 迁移兼容：生产里的历史行可能没有 `priced` 键。

    不能因为"读不到 priced"就一律当成未定价 —— 那会让引擎去覆盖
    一堆本来记对了的历史账。判据必须能退回按 (价, 净R) 推断。
    """
    row = _row(exit_ts=1795143000000, exit_price=61200.0, net_r=-0.5)
    row.pop("priced", None)                 # 模拟老行：没有这一列
    st = _engine(row)
    _settle(st, _pos(), 0.005, 60735.71, 0.12, "止损出局")
    assert not st.pending.exits, (
        "有价有净R的老行应判为已定价，不许覆盖")


# ------------------------------------------------- 5. 平仓价未知

def test_unknown_exit_price_records_zero_r_without_inventing_a_price():
    """对账发现交易所已无此仓、又查不到成交价：绝不编一个价出来。

    ★★ PRICED-1（2026-12-03）改了这里的口径，理由是一个真实事故：

       生产库 12-01 10:15 那条 thesis：
           order_price = 59640.00
           exit_price  = 59640.00   ← 一模一样
           net_r       = 0.0
           note        = 「平仓价未知，按入场价占位、净R记0」

       也就是 `exit_price` 这一列里混着两种东西：真平仓价，和
       "看起来像平仓价的入场价"。任何拿它去复盘「先盈后止损」的人
       都会读到一条**假的价格**（看起来平在本价，其实根本没查到价）。

       所以现在：价未知 → `exit_price` 写 **0**，并用 `priced=False`
       显式标记。「未定价」从此是可查询的状态，不是一句中文注释。
    """
    st = _engine()
    _settle(st, _pos(), 0.005, 0.0, 0.0, "交易所已无此仓")
    ex = st.pending.exits[0]
    assert ex["net_r"] == 0.0, "平仓价未知时净R只能记 0，实际 %r" % (ex["net_r"],)
    assert ex["price"] == 0.0, (
        "平仓价未知时 exit_price 必须写 0（不许拿入场价占位，否则"
        "下游分不清'真平在入场价'和'没查到价'），实际 %r" % (ex["price"],))
    assert ex["priced"] is False, "未定价必须以 priced=False 显式落库"
    assert not st.pending.upserts, (
        "平仓价未知时不该硬设终态（不知道是止盈还是止损）")
    assert "未知" in ex["note"], "必须在 note 里写明平仓价未知：%r" % (ex["note"],)


# ------------------------------------------------- 6. 无归属的仓

def test_position_without_thesis_id_writes_nothing():
    """接管仓 / 人工仓没有对应 thesis，一个字都不能写。"""
    st = _engine()
    _settle(st, _pos(thesis_id=""), 0.005, 60735.71, 0.12, "止损出局")
    assert not st.pending.exits
    assert not st.pending.fills
    assert not st.pending.upserts


# ------------------------------------------------- 7. 短仓方向

def test_short_side_r_uses_inverted_direction():
    """空头：价格**下跌**才是盈利，方向取反一次就够，不能取反两次。"""
    st = _engine()
    pos = _pos(side="short", entry=60000.0, stop=60954.09)
    _settle(st, pos, 0.005, 59045.91, 0.12, "止盈出局")
    ex = st.pending.exits[0]
    assert ex["net_r"] > 0, "空头下跌应是正净R，实际 %r" % (ex["net_r"],)
