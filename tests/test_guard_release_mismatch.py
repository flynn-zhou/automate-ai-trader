# -*- coding: utf-8 -*-
"""「账实不符」硬停的**人工解除**（2026-12-02，用户要求）。

要守的不变量
------------
1. `release_mismatch()` 只清硬停四件套，**峰值与基线一概不动** ——
   手工做 T 触发的错配跟回撤无关，用它顺手把历史峰值抹掉是数据损失。
2. 只认 `kind == "mismatch"`：回撤硬停、止损失效硬停**必须拒绝**
   （那些要人真复盘，不能一键开闸）。
3. 解除必须落库，重启后不能又变回"停着"。
4. 没有硬停时调用是幂等的「无事可做」，不是错误。

为什么不能直接用 `reset()`
--------------------------
`reset()` 会 `baseline_ts = now` + `peak_equity = 0`，那是给**回撤硬停**
用的语义（"承认旧回撤结案，从这笔钱重新起算"）。生产实测（12-02 07:37）：
用户手工做 T 触发 mismatch，用 reset 解除会把峰值 124.65 → 抹成当前权益。

★ 一个复位动作被两种语义共用，代价是「用错的那个方向不会报错」，
  只会悄悄丢掉一段历史。所以这里必须有一条测试钉住峰值没动。
"""
import os
import sys
import tempfile
import time as _time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.guard import Guard
from ai_trader.trade_db import TradeDB

DAY = 86400000
T0 = 1600000000000


def _db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    t = TradeDB(path)
    t.start()
    return t, path


def _guard(tdb):
    g = Guard(None, tdb=tdb)
    g.stall_grace_ms = 10 ** 13
    return g


def _mismatch_guard(tdb):
    g = _guard(tdb)
    g.update(100.0, "WS", T0)
    g.position_mismatch(u"实盘对账不一致：数据库 +0.015000，交易所 +0.050000")
    assert g.st.halted_hard is True
    assert g.st.halt_kind == "mismatch"
    return g


def test_解除账实不符硬停不能动峰值与基线():
    """★ 本文件最重要的一条。

    走 `reset()` 也能让 `halted_hard` 变 False —— 一个「用 reset 实现」的
    release_mismatch 会让上面所有断言都通过。所以必须直接钉住
    `peak_equity` 与 `baseline_ts` 没有变化。
    """
    tdb, path = _db()
    try:
        g = _guard(tdb)
        g.update(124.6475, "WS", T0)
        g.update(110.80, "WS", T0 + 60000)      # 峰值停在 124.6475
        peak_before = g.st.peak_equity
        base_before = g.st.baseline_ts
        assert peak_before > 0

        g.position_mismatch(u"对账不一致")
        assert g.st.halted_hard is True and g.st.halt_kind == "mismatch"

        ok, why = g.release_mismatch(u"测试解除")
        assert ok is True, u"账实不符硬停没解除：%r" % (why,)
        assert g.st.halted_hard is False
        assert g.st.halt_kind == ""
        assert g.st.halt_ts == 0
        # ★ 峰值与基线必须原封不动
        assert g.st.peak_equity == peak_before, (
            u"解除把历史峰值改了（%.4f → %.4f）—— 手工做T不该抹掉回撤记录"
            % (peak_before, g.st.peak_equity))
        assert g.st.baseline_ts == base_before, (
            u"解除把基线推到了现在 —— 那是 reset() 的语义，不是本动作的")
        ok2, _ = g.can_open(T0 + 120000)
        assert ok2 is True
    finally:
        tdb.stop()
        try:
            os.unlink(path)
        except OSError:
            pass


def test_拒绝解除回撤硬停():
    """回撤是真亏了钱，必须人复盘后 reset —— 不能一键开闸。"""
    tdb, path = _db()
    try:
        g = _guard(tdb)
        g.update(100.0, "WS", T0)
        g.update(35.0, "WS", T0 + 60000)        # -65% 触发回撤硬停
        assert g.st.halted_hard is True
        assert g.st.halt_kind == "drawdown"

        ok, why = g.release_mismatch(u"测试")
        assert ok is False, u"回撤硬停被 release_mismatch 放行了：%r" % (why,)
        assert g.st.halted_hard is True, u"拒绝时不许改状态"
        assert g.st.halt_kind == "drawdown"
    finally:
        tdb.stop()
        try:
            os.unlink(path)
        except OSError:
            pass


def test_没有硬停时是无事可做而不是报错():
    tdb, path = _db()
    try:
        g = _guard(tdb)
        ok, why = g.release_mismatch(u"测试")
        assert ok is False
        assert u"没有硬停" in (why or "")
        assert g.st.halted_hard is False
    finally:
        tdb.stop()
        try:
            os.unlink(path)
        except OSError:
            pass


def test_解除之后重启不会又停回去():
    """解除不落库的话，下一次部署重启会把硬停读回来（同 reset 的教训）。"""
    tdb, path = _db()
    try:
        g = _mismatch_guard(tdb)
        ok, _ = g.release_mismatch(u"测试")
        assert ok is True
        _time.sleep(0.6)

        g2 = _guard(tdb)
        assert g2.st.halted_hard is False, (
            u"人工解除之后重启，硬停又回来了")
        assert g2.st.halt_kind == ""
        assert g2.can_open(T0 + 120000)[0] is True
    finally:
        tdb.stop()
        try:
            os.unlink(path)
        except OSError:
            pass


def test_回撤硬停的自动解除通道没被这条路径影响():
    """反向守卫：加了人工解除，不许把「回撤满冷却期自动解除」搞坏。"""
    tdb, path = _db()
    try:
        g = _guard(tdb)
        g.update(100.0, "WS", T0)
        g.update(35.0, "WS", T0 + 60000)
        assert g.st.halt_kind == "drawdown"
        # 冷却期未满：不该解除
        g._maybe_release_hard_halt(T0 + 60000 + int(10 * DAY))
        assert g.st.halted_hard is True
        # 满 30 天：自动解除
        g._maybe_release_hard_halt(T0 + 60000 + int(31 * DAY))
        assert g.st.halted_hard is False
        assert g.st.halt_kind == ""
    finally:
        tdb.stop()
        try:
            os.unlink(path)
        except OSError:
            pass
