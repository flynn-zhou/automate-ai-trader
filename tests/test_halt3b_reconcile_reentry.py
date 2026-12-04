# -*- coding: utf-8 -*-
"""HALT3-B：对账不可重入 —— 同一笔差额不许被接管两次。

生产证据（market_trade.db，2026-12-04）
-------------------------------------
两组重复行的形状完全一致：

    id=76/77  long 0.113 @ 56070.8 → 56070.8  pnl=-1.2672  exit_ts 相同
              entry_ts 1796286597435 / 1796286612097（差 14.6 秒）
    id=59/60  short 0.02 @ 59640.0 → 59640.0  pnl=-0.23856  exit_ts 相同
              entry_ts 1796091100000 / 1796091305000（差 197 秒）

side / qty / entry / exit / pnl **全同**，只有 entry_ts 不同，exit_ts 相同。
两条 reason 都是「实盘对账：交易所已无此仓（价未知，按入场价占位）」。

成因链
------
1. `reconcile_live()` 有两个调用方，且都在**同一个事件循环**上：
   `_step` 每 5 分钟一次；网页「解除账实不符硬停」用
   `run_coroutine_threadsafe` 投进来。
2. `db_qty` 是从**内存**（self.pos / self.adopted_pos）算的，不是查库；
   那之后到 `log_trade` 之间还有 `_classify_position_delta()` 等 await。
3. 两个协程都在这个窗口里读到 db_qty=0 → 同一笔差额被接管两次，各写一行。
4. 第二个走到 `if self.adopted_pos:` 时已为真 → `_push_lot` 合并 →
   内存 qty 翻倍，而交易所只有一份。
5. 仓后来消失，整槽结算 → 两个 lot 用**同一个 exit_ts** 各关一行。

这就是「同一事实两个来源」：内存认一次、库认一次，两边都以为自己是全的。
"""
from __future__ import annotations

import asyncio
import inspect

import pytest

from ai_trader.trading import engine as E


class _DB:
    def __init__(self):
        self.trades = []
        self.risks = []
        self.ledger_syncs = 0

    def log_trade(self, row):
        self.trades.append(dict(row))
        return len(self.trades)

    def log_risk(self, kind, text=""):
        self.risks.append((kind, text))

    def open_trades(self, limit=50):
        return []

    def open_trade(self):
        return None


def _stub(**kw):
    """只装 reconcile_live 需要的那几个部件，不碰真实引擎。"""
    st = E.DecisionEngine.__new__(E.DecisionEngine)
    db = _DB()
    st.db = db
    st._reconciling = False
    st._sync_live_ledger = _counter(st, "ledger")
    st._sync_working_orders = _counter(st, "orders")
    st._bridge_real_stop = lambda: None
    for k, v in kw.items():
        setattr(st, k, v)
    return st, db


def _counter(st, name):
    async def _f():
        st.__dict__.setdefault("_counts", {})
        st._counts[name] = st._counts.get(name, 0) + 1
    return _f


def test_reconcile_is_not_reentrant(caplog):
    """第二轮在上一轮未结束时必须跳过，且**留痕**（不是静默）。"""
    st, db = _stub()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def slow():
        calls.append(1)
        started.set()
        await release.wait()

    st._reconcile_positions = slow

    async def main():
        a = asyncio.ensure_future(st.reconcile_live())
        await started.wait()                  # 第一轮已进入慢路径
        # ★ 第二轮必须**立刻**返回。若守卫失效它会进入 slow() 并卡在
        #   release 上 —— 那是死锁，不是失败。挂住的测试和通过的测试
        #   一样骗人（反证时真的挂了 10 分钟），所以这里限时。
        #   用 asyncio.wait 而不是 wait_for：前者不会取消任务，
        #   超时后还能干净收尾（wait_for 会 cancel，CancelledError 会漏出去）。
        b = asyncio.ensure_future(st.reconcile_live())
        done, _pending = await asyncio.wait({b}, timeout=1.0)
        if not done:
            release.set()
            await asyncio.sleep(0)
            a.cancel()
            b.cancel()
            raise AssertionError(
                "第二轮没有立即返回，而是进入了 _reconcile_positions "
                "→ 重入守卫失效，同一笔差额会被接管两次")
        release.set()
        await a

    with caplog.at_level("WARNING"):
        asyncio.get_event_loop().run_until_complete(main())

    assert calls == [1], "第二轮也跑进了 _reconcile_positions → 会重复接管"
    assert any("跳过本轮" in r.message for r in caplog.records), \
        "重入守卫静默跳过 —— 不打日志会让人以为对账一直在跑"
    assert st._counts.get("ledger") == 1, "被跳过的那轮不该再同步真账"


def test_flag_released_after_exception():
    """对账抛异常也必须放锁 —— 否则之后**永远**不再对账（比重复更糟）。"""
    st, db = _stub()

    async def boom():
        raise RuntimeError("交易所超时")

    st._reconcile_positions = boom

    with pytest.raises(RuntimeError):
        asyncio.get_event_loop().run_until_complete(st.reconcile_live())

    assert st._reconciling is False, "异常路径没放锁 → 从此再也不对账"


def test_flag_released_on_success():
    st, db = _stub()

    async def ok():
        return None

    st._reconcile_positions = ok
    asyncio.get_event_loop().run_until_complete(st.reconcile_live())
    assert st._reconciling is False
    assert st._counts.get("ledger") == 1 and st._counts.get("orders") == 1


def test_source_has_guard():
    """源码级锚点：防止有人把守卫删了而上面三条测试恰好没覆盖到。"""
    src = inspect.getsource(E.DecisionEngine.reconcile_live)
    assert "_reconciling" in src, "reconcile_live 丢了重入守卫"
    assert "跳过本轮" in src, "重入守卫没有留痕（静默跳过会让人以为一直在对账）"
    # 守卫必须在 try/finally 之外先占用，否则第一轮自己就把自己锁在外面
    assert src.index("_reconciling = True") < src.index("await self._reconcile_positions()")
