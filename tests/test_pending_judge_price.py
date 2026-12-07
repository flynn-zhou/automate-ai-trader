# -*- coding: utf-8 -*-
"""止盈类出场的判定价偏差守卫（T167，2026-12-07 用户裁决 C2）。

## 问题 C

thesis 状态机用**整根 K 线**的极值判「target 已触及」
（thesis.py:2084「窗口已开：整根 K 线期间回抽单都挂着，碰到就是成交」），
而 _pending_close 用**当前市价** taker 成交。判定用历史极值、成交用现价，
两者脱节时账上写着「止盈出场」，实际是亏损离场。

而 action 里本来就带着判定价（thesis.py:2005 price=thesis.target_price），
引擎以前**一次都没读过**。

实测（最近 5 笔系统单）：
  id=92 空 @44622.88 → 44800.0  -4.38U  原因「target」
  id=88 空 @50911.63 → 51153.3  -8.05U  原因「closed_below_entry」
空单 target 在下方（pending_plan.py:1470 校验 stop > order > target），
平在 44800 说明价格反而涨上去了。

## 用户裁决

  ① C2：止盈类加判定价偏差守卫（本文件）
  ② 连续 3 轮不复原才升 FATAL（T168）
  ③ 限价止盈单还在挂时，**按当前价重挂目标**，不当场市价平
"""
import asyncio
import types

import pytest

from ai_trader.trading import engine as E


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


class _Db(object):
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=''):
        self.risks.append((kind, detail))


class _Ex(object):
    def __init__(self, cur_px, place_ok=True):
        self.cur_px = cur_px
        self.place_ok = place_ok
        self.market_calls = []
        self.placed = []
        self.cancelled = []

    async def mark_price(self):
        return self.cur_px

    async def round_price(self, p):
        return round(float(p), 1)

    async def place_order(self, side, qty, **kw):
        self.placed.append(dict(kw, side=side, qty=qty))
        if not self.place_ok:
            return None, '交易所拒单'
        return types.SimpleNamespace(order_id='999', status='NEW'), ''

    async def cancel_order(self, oid=''):
        self.cancelled.append(oid)
        return True

    async def market_order(self, side, qty, **kw):
        self.market_calls.append(dict(kw, side=side, qty=qty))
        return types.SimpleNamespace(ok=True, price=self.cur_px, fee=0.05)


def _engine(cur_px=44800.0, stop=44000.0, entry=44622.88, side='short',
            place_ok=True):
    st = types.SimpleNamespace()
    st.ex = _Ex(cur_px, place_ok=place_ok)
    st.db = _Db()
    st.tcfg = types.SimpleNamespace(symbol='BTCUSDT', strategy='pending')
    st._system_target = {}
    st.pos = {'side': side, 'qty': 0.021, 'entry': entry, 'stop': stop,
              'target': 44400.0, 'entry_ts': 1796449815341, 'fee': 0.1,
              'paper': 0, 'open_reason': E.PENDING_FILL_REASON}
    st.pending = types.SimpleNamespace(set_exit=lambda *a, **kw: None)
    st._push = lambda *a, **kw: None
    st._norm_side = lambda s: (s or '').lower()

    async def _not_filled(*a, **kw):
        return False
    st._reap_system_target_fill = _not_filled

    async def _cancel(*a, **kw):
        return None
    st._cancel_system_target_order = _cancel
    st._cancel_system_stop_order = _cancel

    async def _ro_ok(*a, **kw):
        return True
    st._verify_reduce_only = _ro_ok

    booked = {}

    async def _book(*a, **kw):
        booked['called'] = True
        return 0.0, 0.0, 0.0
    st._book_pending_exit = _book
    st._booked = booked

    for name in ('_pending_close', '_replace_system_target_at'):
        setattr(st, name, lambda *a, _n=name, **kw:
                getattr(E.DecisionEngine, _n)(st, *a, **kw))
    return st


def _act(reason, price=44400.0):
    return types.SimpleNamespace(thesis_id='t1', kind='close',
                                 reason=reason, price=price)


def test_止盈判定价被跑远时不许市价平():
    """★★ 事故回归（id=92）：判定价 44400、现价 44800，空单劣化 400 点。

    容差 = 0.3R = 0.3 × |44622.88 − 44000| = 186.86 点，400 > 186.86。
    旧行为：市价平在 44800（亏 4.38U），账上写「止盈出场」。
    """
    st = _engine(cur_px=44800.0)
    _run(st._pending_close(_act('target', 44400.0), None))
    assert st.ex.market_calls == [], (
        '止盈判定价被跑远 400 点，仍然走了 taker 市价平 —— 这就是把止盈做成亏损')
    assert st.ex.placed, '既没市价平也没重挂，仓位没有出场通道'
    lim = st.ex.placed[-1]
    assert lim['order_type'] == 'LIMIT'
    assert lim['price'] == pytest.approx(44800.0), '应当按**当前价**重挂'
    assert lim['reduce_only'] is True


def test_重挂后仓位仍在由限价单出场():
    '重挂成功时**不许**记账 —— 仓位还没平，记账会造出一笔假成交。'
    st = _engine(cur_px=44800.0)
    _run(st._pending_close(_act('target', 44400.0), None))
    assert not st._booked.get('called'), (
        '重挂成功了却还去记账 → 账上会多一笔不存在的平仓')


def test_偏差在容差内照常市价平():
    '容差内是正常滑点（K 线内摸到目标又回抽一点），不许因此拒平。'
    st = _engine(cur_px=44450.0)
    _run(st._pending_close(_act('target', 44400.0), None))
    assert st.ex.market_calls, '容差内应该照常市价平'
    assert st.ex.placed == []


def test_判定价比现价好时不触发守卫():
    '多单：判定价 44400、现价 44500 是**更好**的价，照常市价平。'
    st = _engine(cur_px=44500.0, side='long', entry=44622.88, stop=45200.0)
    _run(st._pending_close(_act('target', 44400.0), None))
    assert st.ex.market_calls


@pytest.mark.parametrize('reason', ['stop', 'closed_below_entry',
                                    'effective_break', 'breakeven_ratchet'])
def test_止损类动作再差也必须市价平(reason):
    """★ 方向不对称：止损要的是**确定性**，不是好价格。

    把止损类也塞进守卫 = 亏损扩大时因为「价格不好」拒绝离场，
    那不是守卫，那是第二个事故。
    """
    st = _engine(cur_px=44800.0)
    _run(st._pending_close(_act(reason, 44400.0), None))
    assert st.ex.market_calls, reason + ' 属于止损类，必须市价平'
    assert st.ex.placed == []


def test_重挂失败必须退回市价平():
    """仓位没有出场是最危险的状态 —— 宁可多付 0.03% 手续费。"""
    st = _engine(cur_px=44800.0, place_ok=False)
    _run(st._pending_close(_act('target', 44400.0), None))
    assert st.ex.market_calls, '重挂失败后没有兜底市价平 → 仓位裸奔'


def test_没有止损时守卫不启用():
    'R 是容差的尺子；没止损就没有尺子，别量，照旧市价平。'
    st = _engine(cur_px=44800.0, stop=0.0)
    _run(st._pending_close(_act('target', 44400.0), None))
    assert st.ex.market_calls


def test_判定价与现价都落库():
    """用户裁决 C2 的 ①：偏差必须可查。以前它不存在于任何表里。"""
    st = _engine(cur_px=44800.0)
    _run(st._pending_close(_act('target', 44400.0), None))
    kinds = [k for k, _ in st.db.risks]
    assert 'pending_close_judge_price' in kinds, (
        '偏差没落库 → 事后仍然只能靠猜（这就是问题 C 一直查不实的原因）')


def test_取不到现价时照常市价平():
    '拿不到现价就没法比，不能因此让仓位没有出场。'
    st = _engine(cur_px=0.0)
    _run(st._pending_close(_act('target', 44400.0), None))
    assert st.ex.market_calls
