# -*- coding: utf-8 -*-
"""12-11 硬停根因回归（T244）：地板单已成交被读成「查不到 = 撤单成功」。

事故：2026-12-11 07:00:45 硬停（kind=mismatch，永不自动解除），到 19:00 仍停着。
链条：
  1. 三引线 BUY 0.020 @46920 成交，地板单 STOP_MARKET 触发 46695.8（algoId 3000002536129621）
  2. 价格 46675.80 穿过止损 → _cancel_system_stop_order()
  3. 撤单只传 order_id，没传 client_id → query_order 命中
     `if not client_id: return None`，**根本没问交易所**
  4. None → CancelReport(GONE) → rep.ok=True → 日志「已撤掉地板单」
  5. 跳过「已成交 → 立刻对账 + 推送」分支 → 市价平仓被 -2022 拒
  6. 对账发现「仓库消失 + 平仓成交里有我们自己的单（漏回报）」→ 硬停

为什么 12-04/12-06 的修复没拦住：
  · 12-04 修的是「查得到单时按 status 区分 FILLED/CANCELED」—— 这里第 3 步就短路了
  · 12-06 加了 GET /fapi/v1/algoOrder?clientAlgoId=（能返回 algoStatus=FILLED）
    但它要求 clientAlgoId，而引擎恰好没传
  · 就算传了 cid，条件单终态词表是 NEW/TRIGGERED/FINISHED/CANCELLED，
    没有 "FILLED"，FINISHED 会掉进「未知状态 → 按不在处理」→ 又是 GONE
"""
import asyncio
import inspect
from types import SimpleNamespace

import pytest

from ai_trader.exchange import base as B
from ai_trader.exchange import live as L
from ai_trader.exchange.live import LiveExecutor
from ai_trader.trading import engine as E


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


ALGO_ID = "3000002536129621"
CLIENT_ALGO_ID = "AI-SLP-1796943618421"


def _live_stub(algo_status="FINISHED", actual_qty=0.02,
               delete_algo_err="-2013 Order does not exist"):
    """真实 LiveExecutor，只把 _req / open_algo_orders 换成交易所替身。

    复刻 07:00:45 的交易所应答：
      DELETE /fapi/v1/order      → 失败（它本来就不是普通单）
      DELETE /fapi/v1/algoOrder  → -2013（已不在挂单簿：成交或已撤）
      GET    /fapi/v1/order      → 失败
      GET    /fapi/v1/algoOrder  → 真有记录，algoStatus=FINISHED
    """
    ex = LiveExecutor.__new__(LiveExecutor)
    ex.cfg = SimpleNamespace(trading=SimpleNamespace(symbol="BTCUSDT"))
    seen = {"calls": []}

    async def _req(method, path, params=None):
        seen["calls"].append((method, path, dict(params or {})))
        if path == "/fapi/v1/order":
            raise L.LiveError("-2011 Unknown order sent")
        if path == "/fapi/v1/algoOrder":
            if method == "DELETE":
                raise L.LiveError(delete_algo_err)
            # 单查条件单：2026-12-06 实测可用，返回完整记录
            return {"algoId": ALGO_ID, "clientAlgoId": CLIENT_ALGO_ID,
                    "symbol": "BTCUSDT", "side": "SELL", "orderType": "STOP_MARKET",
                    "quantity": 0.02, "actualQty": actual_qty,
                    "triggerPrice": 46695.8, "algoStatus": algo_status,
                    "updateTime": 1796943645000}
        raise L.LiveError("unexpected %s %s" % (method, path))

    async def _open_algo(symbol=None):
        return []          # 成交后已从挂单簿消失

    ex._req = _req
    ex.open_algo_orders = _open_algo
    return ex, seen


# ---------------------------------------------------------------- 条件单终态
def test_algo_finished_with_qty_is_filled_not_gone():
    """★ 本 bug 的核心：地板单已成交必须判 FILLED。

    07:00:45 它在 46670 成交了，引擎却得到 GONE（撤单成功）。
    """
    ex, _ = _live_stub("FINISHED", 0.02)
    rep = _run(ex.cancel_order_report(
        order_id=ALGO_ID, client_id=CLIENT_ALGO_ID))
    assert rep.state == B.FILLED, "已成交的地板单被判成了 %s" % rep.state
    assert rep.filled is True and rep.ok is False
    assert rep.filled_qty == pytest.approx(0.02)


def test_algo_finished_without_qty_is_gone():
    """FINISHED 但 actualQty=0（触发后没成交）→ 仓位没变，只能是 GONE。"""
    ex, _ = _live_stub("FINISHED", 0.0)
    rep = _run(ex.cancel_order_report(
        order_id=ALGO_ID, client_id=CLIENT_ALGO_ID))
    assert rep.state == B.GONE, rep.state


def test_algo_cancelled_double_l_is_gone():
    """条件单撤掉的拼法是 CANCELLED（双 L），不是普通单的 CANCELED。"""
    ex, _ = _live_stub("CANCELLED", 0.0)
    rep = _run(ex.cancel_order_report(
        order_id=ALGO_ID, client_id=CLIENT_ALGO_ID))
    assert rep.state == B.GONE, rep.state


def test_algo_2013_must_not_be_reported_as_cancel_success():
    """★ _cancel_algo 收到 -2013 时**不许**直接说「撤单成功」。

    -2013「Order does not exist」= 已成交 或 已撤销，两者后果相反。
    以前这里 return True → 上层把「已成交」读成「撤掉了」。
    """
    ex, _ = _live_stub("FINISHED", 0.02)
    ok = _run(ex._cancel_algo(ALGO_ID, "", "BTCUSDT"))
    assert ok is False, (
        "-2013 又被当成撤单成功了 —— 这就是 07:00:45 硬停的入口")


def test_query_order_needs_client_id_for_algo():
    """没有 client_id 时 query_order 直接返回 None（引擎必须传 cid 才查得清）。

    这条是「为什么光修 live 层不够」的证据：交易所没有按 algoId 单查
    的接口，只有 clientAlgoId 才查得到。
    """
    ex, seen = _live_stub("FINISHED", 0.02)
    cur = _run(ex.query_order(order_id=ALGO_ID))
    assert cur is None
    assert not [c for c in seen["calls"] if c[1] == "/fapi/v1/algoOrder"], (
        "没有 client_id 却去查了条件单 —— 与 1532 行的短路注释不符")
    cur2 = _run(ex.query_order(order_id=ALGO_ID, client_id=CLIENT_ALGO_ID))
    assert cur2 is not None and cur2.status == "FINISHED"


# ------------------------------------------------------- 引擎侧必须传 client_id
def test_cancel_system_stop_passes_client_id():
    """引擎撤地板单时必须带 client_id，否则上面的三态判定永远走不到。"""
    captured = {}

    class _Ex(object):
        async def cancel_order_report(self, order_id="", client_id="", symbol=None):
            captured["order_id"] = order_id
            captured["client_id"] = client_id
            return B.CancelReport(state=B.FILLED, filled_qty=0.02,
                                  avg_price=46670.0)

    st = SimpleNamespace(
        _system_stop={"oid": ALGO_ID, "px": 46695.8, "qty": 0.02,
                      "cid": CLIENT_ALGO_ID},
        ex=_Ex(), db=_Db(), _force_reconcile_now=False,
        _system_stop_state=lambda: st._system_stop,
        _fallback_system_stop_cid=lambda: "",
        _push=lambda *a, **kw: None,
    )
    _run(E.DecisionEngine._cancel_system_stop_order(st, "止损已被穿过"))
    assert captured["client_id"] == CLIENT_ALGO_ID, (
        "撤地板单没传 client_id → query_order 会短路成 GONE（07:00:45 的 bug）")
    assert captured["order_id"] == ALGO_ID
    assert st._force_reconcile_now is True, "已成交却没立立刻对账旗子"


def test_fallback_cid_derived_from_entry_ts():
    """状态里没有 cid（老版本挂的单 / 重启重建）时，按 entry_ts 反推。

    不兜底就等于「这次修完，重启一次又回到老路」。
    """
    st = SimpleNamespace(pos={"entry_ts": 1796943618421})
    got = E.DecisionEngine._fallback_system_stop_cid(st)
    assert got.endswith("1796943618421"), got
    assert E.DecisionEngine._fallback_system_stop_cid(SimpleNamespace(pos=None)) == ""


def test_floor_state_stores_cid():
    """源码级保证：挂地板单时把 cid 一起存进状态。"""
    src = inspect.getsource(E.DecisionEngine._maintain_system_protection)
    body = "\n".join(l for l in src.splitlines()
                     if not l.strip().startswith("#"))
    assert "\"cid\": cid" in body or "\"cid\":cid" in body or "'cid': cid" in body, (
        "地板单状态里又没存 cid —— 撤单将无法查清是否已成交")


class _Db(object):
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

