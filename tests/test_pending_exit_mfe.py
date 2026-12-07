# -*- coding: utf-8 -*-
"""挂单仓平仓的 MFE/MAE 必须按 1m 行情回算（T166，2026-12-07）。

## 现场

最近 5 笔系统单里 id 92、88 的 mfe/mae 都是 0.0 —— 而它们分别是
-4.38 / -8.05 的亏损单，MAE 不可能是 0。于是「这笔出场是不是太早」
对挂单策略完全无从判断，而这正是用户最初提的那个问题。

## 根因：同一事实，两条路径，两种数据质量（第 ① 类缺陷）

  · 对账路径（engine 约 3008 行）用 _mfe_mae_from_bars 按 1m K 线重算
    → id=80 有真值（mfe 731.05 / mae -1300.15）
  · 正常平仓路径（_book_pending_exit）走 mfe_mae=True，取
    pos['best']/['worst'] —— 而这两个字段**只有接管仓路径在维护**
    （_step_adopted_exit 约 5800 行），挂单仓从不更新，
    所以它们恒等于入场价 → mfe = mae = 0
"""
import asyncio
import types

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
        self.decisions = []

    def log_risk(self, kind, detail=''):
        self.risks.append((kind, detail))


class _Pending(object):
    def __init__(self):
        self.exits = []

    def set_exit(self, *a, **kw):
        self.exits.append((a, kw))


def _engine(bars_mfe_mae=(None, None)):
    """只够跑 _book_pending_exit 的桩；_settle_close 被换成记录器。"""
    got = {}
    st = types.SimpleNamespace()
    st.db = _Db()
    st.pending = _Pending()
    st.tcfg = types.SimpleNamespace(symbol='BTCUSDT', strategy='pending')
    st.pos = None
    st._norm_side = lambda s: (s or '').lower()

    async def _bars(slot, xts):
        return bars_mfe_mae
    st._mfe_mae_from_bars = _bars

    def _settle(pos, qty, exit_price, fill_fee, reason, **kw):
        got['kw'] = kw
        got['reason'] = reason
        return 0.0, 0.0, 0.0
    st._settle_close = _settle

    async def _noop(*a, **kw):
        return None
    st._cancel_system_stop_order = _noop
    st._cancel_system_target_order = _noop
    st._push = lambda *a, **kw: None

    st._book_pending_exit = lambda *a, **kw: E.DecisionEngine._book_pending_exit(
        st, *a, **kw)
    return st, got


def _pos():
    return {'side': 'long', 'qty': 0.02, 'entry': 43000.0, 'stop': 42000.0,
            'entry_ts': 1795000000000, 'fee': 0.1, 'paper': 0,
            # ★ 关键：内存里的 best/worst 就是入场价（挂单仓从不更新它们）
            'best': 43000.0, 'worst': 43000.0}


def test_有1m行情时用回算值不许用内存best_worst():
    """★★ 事故回归：内存值是入场价，回算值是 500/-300，必须用后者。

    若仍取 best/worst，mfe/mae 会记成 0 —— 就是 id 92/88 那两行的样子。
    """
    st, got = _engine((512.5, -318.0))
    _run(st._book_pending_exit('t1', _pos(), 0.02, 43100.0, 0.05,
                               '挂单策略出场（target）'))
    kw = got['kw']
    assert kw.get('mfe_mae') is False, (
        '还在让 _settle_close 去取内存 best/worst → 挂单仓的 mfe/mae 恒为 0')
    assert kw.get('mfe_override') == 512.5
    assert kw.get('mae_override') == -318.0


def test_取不到行情时退回内存值():
    """拿不到 1m K 线时退回 best/worst —— 粗略的数也比留 0 好。"""
    st, got = _engine((None, None))
    _run(st._book_pending_exit('t2', _pos(), 0.02, 43100.0, 0.05, 'x'))
    kw = got['kw']
    assert kw.get('mfe_mae') is True
    assert kw.get('mfe_override') is None
    assert kw.get('mae_override') is None


def test_只有一个值算出来也不许半用():
    """_settle_close 的约定：override 必须成对，只给一个会静默失效。"""
    st, got = _engine((512.5, None))
    _run(st._book_pending_exit('t3', _pos(), 0.02, 43100.0, 0.05, 'x'))
    kw = got['kw']
    assert kw.get('mfe_mae') is True
    assert kw.get('mfe_override') is None


def test_回算抛异常不许把平仓记账搞挂():
    """算 MFE 是附加功能，绝不能让"记账"失败。"""
    st, got = _engine((512.5, -318.0))

    async def _boom(slot, xts):
        raise RuntimeError('行情接口挂了')
    st._mfe_mae_from_bars = _boom
    _run(st._book_pending_exit('t4', _pos(), 0.02, 43100.0, 0.05, 'x'))
    assert got['kw'].get('mfe_mae') is True, '回算抛异常后应当退回内存值继续记账'
