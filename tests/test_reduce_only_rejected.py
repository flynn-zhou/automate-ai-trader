# -*- coding: utf-8 -*-
"""-2022 ReduceOnly 拒绝 = 「仓位已经没了」（T170，2026-12-07 实盘事故）。

## 事故

15:35–15:42，id=106 多 0.058 @48183.78：
  · 地板单 AI-SLP-1796628624461 在 47961.70 触发
  · 价格直接跳到 47794 **穿过**它
  · 地板单成交在 47945.9，亏 -15.75U ← 这是**正常保护**，不是 bug

真正的缺陷在后面：仓位已经被自己地板单平掉之后，引擎仍连续 7 分钟
重试挂止盈单 / 立即平仓，刷了 **142 条 ERROR**，全是
`-2022 ReduceOnly Order is rejected`。

## 为什么这是缺陷而不是「多打了点日志」

  1. `-2022` 的含义只有一种：这个仓位不存在（或正在被平），没有东西可减。
     它不是网络抖动、不是限频、不是参数错 —— **等一等再试永远不会成功**。
  2. 7 分钟里每 3 秒烧一次下单请求。
  3. 行情若反转，这些重试还可能挂出一张本不该存在的单。
  4. 142 条 ERROR 把真 ERROR 淹掉（第 ⑨ 类：告警疲劳）。

## 与前面几个修的关系

T163（数量钳位）、问题 C（判定价）、本条，是同一类病：
**把交易所给出的确定结论，当成了「值得等一等再试」。**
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


# ------------------------------------------------------------------ 判据

def test_认得出2022():
    assert E._is_reduce_only_rejected(
        'HTTP 400 /fapi/v1/order: {"code":-2022,"msg":"ReduceOnly Order is rejected."}')
    assert E._is_reduce_only_rejected('ReduceOnly Order is rejected.')


def test_别的错误不许当成仓位没了():
    """★ 猜错的代价：把「其实还能成交」的单当成仓位已没了而放弃，
    等于让仓位失去出场通道 —— 比多刷几条日志严重得多。
    """
    for err in ('timeout', 'HTTP 429 too many requests', 'HTTP 400 -1013',
                '-2010 insufficient balance', '', None):
        assert not E._is_reduce_only_rejected(err), (
            '%r 被误判成仓位已没了 → 会放弃一张本来能成交的单' % (err,))


# ------------------------------------------------------- 立刻对账并收口

class _Db(object):
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=''):
        self.risks.append((kind, detail))


def _st(pos_qty=0.0, position_fails=False):
    st = types.SimpleNamespace()
    st.db = _Db()
    st.tcfg = types.SimpleNamespace(symbol='BTCUSDT', strategy='pending')
    reconciled = {'n': 0}

    class _Ex(object):
        async def position(self):
            if position_fails:
                raise RuntimeError('网络抖动')
            return {'qty': pos_qty, 'entry': 48183.78, 'side': 'long'}
    st.ex = _Ex()

    async def _rec():
        reconciled['n'] += 1
    st.reconcile_live = _rec
    st._reconciled = reconciled
    def _bound(*a, **kw):
        return E.DecisionEngine._reconcile_after_reduce_only(st, *a, **kw)
    st._reconcile_after_reduce_only = _bound
    return st


def test_仓位已清空时返回True并收口():
    """★★ 事故回归：142 条 ERROR 的根 —— 这时必须放弃重试。"""
    st = _st(pos_qty=0.0)
    gone = _run(st._reconcile_after_reduce_only(
        '止盈单', '-2022 ReduceOnly Order is rejected'))
    assert gone is True, '交易所已无仓位却仍要重试 → 又刷 142 条 ERROR'
    assert st._reconciled['n'] == 1, (
        '没有**立刻**对账（等 3 分钟周期就是这个事故本身）')


def test_还有仓时必须继续重试():
    """-2022 也可能来自「正在被平」，仓位还在就不能放手。"""
    st = _st(pos_qty=0.058)
    gone = _run(st._reconcile_after_reduce_only(
        '止盈单', '-2022 ReduceOnly Order is rejected'))
    assert gone is False, '仓位还在却放弃挂单 → 仓位失去出场通道'
    assert st._reconciled['n'] == 1, '至少要对账一次再下结论'


def test_查不清持仓时保守继续重试():
    """查不清 ≠ 没仓。宁可多刷几条日志，也不许把仓位判死。"""
    st = _st(position_fails=True)
    gone = _run(st._reconcile_after_reduce_only('止盈单', '-2022'))
    assert gone is False


def test_对账抛异常也不影响结论():
    '对账失败时下面还会直接问一次持仓，不能因此判死仓位。'
    st = _st(pos_qty=0.058)

    async def _boom():
        raise RuntimeError('对账炸了')
    st.reconcile_live = _boom
    gone = _run(st._reconcile_after_reduce_only('止盈单', '-2022'))
    assert gone is False


def test_收口要留痕():
    """收口是「放弃重试」这种决定，必须可查 —— 否则事后看不出为什么没挂单。"""
    st = _st(pos_qty=0.0)
    _run(st._reconcile_after_reduce_only('止盈单', '-2022'))
    kinds = [k for k, _ in st.db.risks]
    assert 'reduce_only_rejected_reconciled' in kinds


def test_留痕失败不许影响收口():
    'risk 表写不进去是附加功能失败，不能改变「仓位已清空」的结论。'
    st = _st(pos_qty=0.0)

    def _boom(k, d):
        raise RuntimeError('risk 表挂了')
    st.db.log_risk = _boom
    assert _run(st._reconcile_after_reduce_only('止盈单', '-2022')) is True
