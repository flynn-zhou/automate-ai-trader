# -*- coding: utf-8 -*-
"""2026-12-08：-2022 一天 242 次 —— 按仓位算减仓额度。

事故形状（生产实测）：
  一个 0.02 的空仓，交易所上同时躺着两张满额地板单
    AI-SLP-1796721858766  BUY 0.02 reduceOnly STOP_MARKET
    AI-SLP-1796721859189  BUY 0.02 reduceOnly STOP_MARKET
  两张单各自都「不超过 0.02」，合起来 0.04 > 0.02。
  于是任何止盈单都被 -2022 拒，而收口判据只认「仓位是否为零」，
  仓位明明还在 → 判成「继续重试」→ 每 3 秒重挂一次，一天 242 次。

858766 在 trades / pending_theses 里都查不到，是孤儿身份（相差 423 毫秒）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_trader.trading import engine as E


def _log(*_a, **_k):
    return None


class _Ex:
    def __init__(self, qty=0.0, orders=None, algo=None, pos_err=None,
                 ord_err=None, algo_err=None):
        self._qty = qty
        self._orders = orders or []
        self._algo = algo or []
        self._pos_err = pos_err
        self._ord_err = ord_err
        self._algo_err = algo_err
        self.name = "live"

    async def position(self):
        if self._pos_err:
            raise RuntimeError(self._pos_err)
        return {"qty": self._qty}

    async def open_orders(self):
        if self._ord_err:
            raise RuntimeError(self._ord_err)
        return list(self._orders)

    async def open_algo_orders(self):
        if self._algo_err:
            raise RuntimeError(self._algo_err)
        return list(self._algo)


def _o(**kw):
    return SimpleNamespace(**kw)


# ---------------------------------------------------------------- 额度计算

@pytest.mark.asyncio
async def test_两张满额限价单会把额度占满():
    """12-08 17:56:20 的现场：已有一张止盈单占满额度，再挂第二张必然 -2022。

    注意这里用 LIMIT 单（open_orders），不是 algo 条件单 ——
    见下面 test_条件单不占限价单的额度，那一对才是这次真正的坑。
    """
    ex = _Ex(qty=-0.02,
             orders=[_o(client_id="AI-TPT-1", reduce_only=True, qty=0.02),
                     _o(client_id="AI-TPT-2", reduce_only=True, qty=0.02)])
    room = await E._reduce_only_room(ex, _log, "止盈单")
    assert room == pytest.approx(0.0), (
        "两张 0.02 已占满 0.02 的仓位，额度必须是 0，实际 %r" % (room,))


@pytest.mark.asyncio
async def test_条件单不占限价单的额度():
    """★ 审核反证出来的回归：algo 条件单不许算进 LIMIT 单的额度。

    证据（2026-12-08 17:56 生产日志）：
      17:56:15 挂上地板单 AI-SLP-...（algo STOP_MARKET 0.02 reduceOnly）
      17:56:16 止盈单 AI-TPT-...-625（LIMIT 0.02 reduceOnly）挂成功了
    两张各 0.02 = 0.04 > 持仓 0.02。若 algo 也占额度，这张止盈单当场就该
    被 -2022 拒 —— 它没有。历史 trades 里大量 CLOSED_TP 同样证明：
    地板单与止盈单长期共存、止盈正常成交。

    如果这里把 algo 算进来，额度恒为 0 → 止盈单被永久跳过，
    那不是修 bug，是悄悄砍掉全部止盈。
    """
    ex = _Ex(qty=-0.02,
             algo=[_o(client_id="AI-SLP-1796721858766", algo_id="1",
                      reduce_only=True, qty=0.02)])
    room = await E._reduce_only_room(ex, _log, "止盈单")
    assert room == pytest.approx(0.02), (
        "algo 条件单不该占 LIMIT 单的额度，否则止盈单永远挂不上，实际 %r"
        % (room,))


@pytest.mark.asyncio
async def test_额度是持仓减去已挂的reduceOnly():
    ex = _Ex(qty=-0.02,
             orders=[_o(client_id="AI-TPT-1", reduce_only=True, qty=0.005)])
    room = await E._reduce_only_room(ex, _log, "止盈单")
    assert room == pytest.approx(0.015)


@pytest.mark.asyncio
async def test_能被排除的那张不算占额度():
    """重挂时旧单要么已撤、要么正在撤，不该算进已占用。"""
    ex = _Ex(qty=-0.02,
             orders=[_o(order_id="111", reduce_only=True, qty=0.02)])
    room = await E._reduce_only_room(ex, _log, "止盈单", exclude_oids=("111",))
    assert room == pytest.approx(0.02)


@pytest.mark.asyncio
async def test_非reduceOnly的单不占额度():
    """开仓单（AI-pend-）不占减仓额度，否则会无谓地压小保护单。"""
    ex = _Ex(qty=-0.02,
             orders=[_o(client_id="AI-pend-1", reduce_only=False, qty=0.5)])
    room = await E._reduce_only_room(ex, _log, "止盈单")
    assert room == pytest.approx(0.02)


@pytest.mark.asyncio
async def test_closePosition的限价单不占额度():
    """整仓平的单没有固定手数，不该占额度。"""
    ex = _Ex(qty=-0.02,
             orders=[_o(client_id="AI-TPT-x", reduce_only=True, qty=0.02,
                        close_position=True)])
    room = await E._reduce_only_room(ex, _log, "止盈单")
    assert room == pytest.approx(0.02)


@pytest.mark.asyncio
async def test_查不清时返回None而不是0():
    """★ 关键：查不清绝不能当成「额度是 0」——那会让保护单静默消失。"""
    ex = _Ex(qty=-0.02, ord_err="网络断了")
    room = await E._reduce_only_room(ex, _log, "止盈单")
    assert room is None, (
        "查询失败必须返回 None（调用方按原值处理），返回 0 会让保护单静默消失")


@pytest.mark.asyncio
async def test_无仓返回None交回原分支():
    """无仓是另一件事，必须交回 T170 那条「对账收口」路径，不许在这里吞掉。"""
    ex = _Ex(qty=0.0)
    room = await E._reduce_only_room(ex, _log, "止盈单")
    assert room is None


@pytest.mark.asyncio
async def test_额度永不为负():
    ex = _Ex(qty=-0.02,
             orders=[_o(reduce_only=True, qty=0.05)])
    room = await E._reduce_only_room(ex, _log, "止盈单")
    assert room == pytest.approx(0.0)


# ------------------------------------------------------------ 孤儿地板单清理

class _CancelEx(_Ex):
    def __init__(self, algo):
        super().__init__(qty=-0.02, algo=algo)
        self.cancelled = []

    async def cancel_order(self, client_id="", order_id=""):
        self.cancelled.append(client_id)
        return True


@pytest.mark.asyncio
async def test_别的entry_ts的地板单必须被撤掉():
    """12-08 现场：859189 是真实仓位，858766 是孤儿身份。"""
    ex = _CancelEx([
        _o(client_id="AI-SLP-1796721858766", algo_id="1", qty=0.02),
        _o(client_id="AI-SLP-1796721859189", algo_id="2", qty=0.02),
    ])
    self = SimpleNamespace(ex=ex)
    await E.DecisionEngine._cancel_foreign_system_stops(
        self, "AI-SLP-1796721859189")
    assert ex.cancelled == ["AI-SLP-1796721858766"], (
        "必须只撤孤儿那张，当前身份那张一张都不许动：%r" % (ex.cancelled,))


@pytest.mark.asyncio
async def test_当前身份的地板单绝不允许被撤():
    ex = _CancelEx([_o(client_id="AI-SLP-1796721859189", algo_id="2", qty=0.02)])
    self = SimpleNamespace(ex=ex)
    await E.DecisionEngine._cancel_foreign_system_stops(
        self, "AI-SLP-1796721859189")
    assert ex.cancelled == []


@pytest.mark.asyncio
async def test_拿不到当前身份就一张都不撤():
    """★ 安全边界：宁可多一张，也不许错撤保护单（那是裸露仓位）。"""
    ex = _CancelEx([_o(client_id="AI-SLP-111", algo_id="1", qty=0.02)])
    self = SimpleNamespace(ex=ex)
    await E.DecisionEngine._cancel_foreign_system_stops(self, "")
    assert ex.cancelled == []


@pytest.mark.asyncio
async def test_别人的单不归这里管():
    """归属判定走 provenance：不是 AI-SLP- 的一律不动。"""
    ex = _CancelEx([
        _o(client_id="AI-SL-111", algo_id="1", qty=0.02),
        _o(client_id="other-222", algo_id="2", qty=0.02),
    ])
    self = SimpleNamespace(ex=ex)
    await E.DecisionEngine._cancel_foreign_system_stops(
        self, "AI-SLP-1796721859189")
    assert ex.cancelled == []