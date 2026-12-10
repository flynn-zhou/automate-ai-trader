# -*- coding: utf-8 -*-
"""2026-12-10 生产回归：`position_view()` 必须按**品种**过滤。

## 事故

T211 上线后日志里 12 分钟内出现 223 条

    [事实] 内存与镜像持仓分歧 → 立即对账：内存净仓 +0.00000000
    vs 交易所净仓 +2.40000000（差 +2.40000000 ...）

而同一时刻 `实盘对账通过：持仓 +0.000000 与数据库一致`。
原因：镜像 `_positions` 存的是**全账户所有品种**，`position_view()` 把它们
加总成一个数字。账户里有一笔 2.4 的其它品种，BTC 明明空仓，读出来是 +2.4。
后果不是「日志难看」：每命中一次就 `_force_reconcile_now = True`，
于是每 60 秒跑一次全量对账（交易所多次查询），全天烧配额。

## 为什么原来的测试没抓到

T211 的 12 条测试里，镜像都只放了**一个**品种的持仓 ——
「加总」和「按品种过滤」在单品种下完全等价。
这是「判据写对了，但反例从来没被喂过」的又一例。
"""
from __future__ import annotations

import os
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.account.mirror import AccountMirror          # noqa: E402
from ai_trader.trading.engine import DecisionEngine        # noqa: E402

BTC = "BTCUSDT"
ETH = "ETHUSDT"


def _mirror(rows):
    m = AccountMirror()
    # 先标记「同步成功过」：known 的判据 _last_ok_ts 由 note_poll_ok() 置位
    # （不是 apply_account），只喂持仓的话 known 永远是 False。
    now = int(time.time() * 1000)
    m.apply_account({"updateTime": now, "totalWalletBalance": "100",
                     "availableBalance": "100", "totalInitialMargin": "0",
                     "totalMaintMargin": "0"}, now_ms=now)
    m.note_poll_ok(now)
    m.apply_positions(rows)
    return m


def _row(symbol, amt, px=100.0):
    return {"symbol": symbol, "positionAmt": str(amt),
            "entryPrice": str(px), "markPrice": str(px),
            "unRealizedProfit": "0", "liquidationPrice": "0",
            "leverage": "5"}


def test_only_the_asked_symbol_is_counted():
    """★ 核心：BTC 空仓、ETH 有 2.4 → 问 BTC 必须回 0。

    这就是生产那 223 条假分歧的形状。
    """
    m = _mirror([_row(ETH, 2.4)])
    v = m.position_view(BTC)
    assert v["qty"] == 0.0, (
        "问 BTC 却把别的品种算进来：%r —— 这正是生产 223 条假分歧的成因"
        % (v["qty"],))
    assert v["known"] is True, "同步成功过，known 必须是 True（与空仓区分）"
    assert m.position_view(ETH)["qty"] == pytest.approx(2.4)


def test_same_symbol_long_and_short_net_out():
    """同一个品种出现多空两行时按净额相加（交易所一般只给一行，但不许算错）。"""
    m = _mirror([_row(BTC, 0.5), _row(BTC, -0.2)])
    assert m.position_view(BTC)["qty"] == pytest.approx(0.3)


def test_symbol_matching_is_case_insensitive():
    """`btcusdt` 与 `BTCUSDT` 必须等价 —— 大小写不该决定"有没有仓"。"""
    m = _mirror([_row(BTC, -0.04)])
    assert m.position_view("btcusdt")["qty"] == pytest.approx(-0.04)


def test_empty_symbol_still_sums_the_whole_account():
    """不传 symbol 时保留「全账户合计」语义，但这是展示用途，不是决策用途。"""
    m = _mirror([_row(BTC, 0.5), _row(ETH, 2.4)])
    assert m.position_view("")["qty"] == pytest.approx(2.9)


class _Acct:
    """只记录「引擎问的是哪个品种」。"""

    def __init__(self, qty_for):
        self.qty_for = qty_for
        self.asked = []

    def position_view(self, symbol=""):
        self.asked.append(symbol)
        q = float(self.qty_for.get(str(symbol).upper(), 0.0))
        return {"qty": q, "known": True, "version": 1, "age_ms": 10,
                "stale": False, "stale_reason": ""}


def _engine(acct, symbol=BTC):
    eng = types.SimpleNamespace()
    eng.account = acct
    eng.tcfg = types.SimpleNamespace(symbol=symbol)
    eng.TRUTH_CACHE_TTL_MS = 0          # 不缓存，便于断言每次调用
    eng._truth_cache = types.MethodType(DecisionEngine._truth_cache, eng)
    eng._position_evidence = types.MethodType(
        DecisionEngine._position_evidence, eng)
    eng._exchange_position = types.MethodType(
        DecisionEngine._exchange_position, eng)
    eng._exchange_position_cached = types.MethodType(
        DecisionEngine._exchange_position_cached, eng)
    eng._memory_net_qty = types.MethodType(DecisionEngine._memory_net_qty, eng)
    eng.pos = None
    eng.adopted_pos = None
    return eng


def test_engine_asks_the_mirror_for_its_own_symbol():
    """★ 引擎必须把 `tcfg.symbol` 传下去，不能问「全账户」。"""
    acct = _Acct({BTC: 0.0, ETH: 2.4})
    eng = _engine(acct)
    ev = eng._position_evidence()
    assert acct.asked, "根本没去问镜像"
    assert acct.asked[0] == BTC, (
        "引擎问的是 %r —— 应该问自己交易的品种 %r" % (acct.asked[0], BTC))
    assert ev["qty_ex"] == 0.0, "别的品种的仓被算成本引擎的敞口了：%r" % (ev,)


def test_other_symbol_position_does_not_look_like_divergence():
    """别人（别的品种）的仓不该被判成「内存与镜像分歧」。"""
    acct = _Acct({BTC: 0.0, ETH: 2.4})
    eng = _engine(acct)
    ev = eng._position_evidence()
    assert ev["agreed"] is True, (
        "内存空仓、BTC 也空仓，却报了分歧：%r" % (ev,))


def test_real_divergence_on_own_symbol_is_still_detected():
    """反向控制：本品种真有仓时，分歧必须照样报出来。

    没有这条，一个「永远报一致」的实现也能过上面两个测试。
    """
    acct = _Acct({BTC: -0.04})
    eng = _engine(acct)
    ev = eng._position_evidence()
    assert ev["agreed"] is False, "本品种空仓而交易所有 -0.04，必须报分歧"
    assert ev["qty_ex"] == pytest.approx(-0.04)