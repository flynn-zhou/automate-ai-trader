# -*- coding: utf-8 -*-
"""T212：订单事件驱动收敛 —— 用户撤单后下一轮就不再认为那张单存在。

## 缺口

`working_orders` / 内存里的"这张单还在不在"只有一个来源：5 分钟一次的
周期对账。推流里 `ORDER_TRADE_UPDATE` 早就带着最终状态，但引擎只吃成交、
不吃撤单/改单；数据库那张表也没人回写。于是用户随手撤一笔单，
系统最长 5 分钟仍按旧认知决策 —— 用户原话「经不起我随意改单」。

## 改法

1. `trade_db.apply_order_status_event()`：推流状态**回写已存在的行**
   （只 UPDATE 不 INSERT，外来单不入账），读-合并-写以保住成交量等列；
2. `service._writeback_working_order()`：挂在推流路径上，与 order_ledger
   的回写并列；
3. `engine._close_pending_by_exchange_terminal()`：每条计划迭代最前面无条件
   判定，交易所说 CANCELED/EXPIRED/REJECTED → 本计划终结，本轮起不做决策。
"""
from __future__ import annotations

import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import engine as E                     # noqa: E402
from ai_trader.trading import thesis as _T                   # noqa: E402

TID = "15m反包K|down|1796430600000|44622.8800"


class _Store:
    def __init__(self):
        self.saved = []

    def upsert_thesis(self, row):
        self.saved.append(dict(row))


def _eng(status="CANCELED", cum=0.0, age=1000):
    eng = types.SimpleNamespace()
    eng.pending = _Store()
    eng._risks = []
    eng.db = types.SimpleNamespace(
        log_risk=lambda k, d="": eng._risks.append((k, d)))
    eng._warns = []
    eng._pending_warn_once = lambda msg: eng._warns.append(msg)
    eng._order_truth_status = lambda cid: (status, cum, age)
    eng._close_pending_by_exchange_terminal = types.MethodType(
        E.DecisionEngine._close_pending_by_exchange_terminal, eng)
    return eng


def _row(state=None, **kw):
    r = {"thesis_id": TID, "state": state if state is not None else _T.ARMED,
         "order_price": 44622.88, "stop_price": 44000.0, "target_price": 45800.0,
         "filled_ts": 0, "exit_ts": 0}
    r.update(kw)
    return r


# ---------------------------------------------------------------- 验收标准

@pytest.mark.asyncio
async def test_armed_order_cancelled_on_exchange_ends_the_plan():
    """★ 验收：推一条撤单 → 下一轮不再认为那张单存在，也不再为它做决策。"""
    eng = _eng(status="CANCELED", age=2000)
    row = _row()
    term = await eng._close_pending_by_exchange_terminal(row)
    assert term, "交易所已确认撤单，却仍在为这张单做决策"
    assert eng.pending.saved, "计划没有被终结（下一轮还会推进它）"
    saved = eng.pending.saved[0]
    assert str(saved["state"]).upper() == str(_T.CANCELLED).upper()
    assert "推流" in saved["note"], (
        "留痕没写清「我们怎么知道的」：%r" % (saved["note"],))
    assert saved["note"], "note 为空"
    kinds = [k for k, _ in eng._risks]
    assert "pending_closed_by_exchange_terminal" in kinds, (
        "终结了计划却没有落风险事件，回溯时查不到：%r" % (kinds,))


@pytest.mark.asyncio
async def test_expired_and_rejected_also_end_the_plan():
    """EXPIRED / REJECTED 与 CANCELED 同等待遇（都是"交易所说没了"）。"""
    for st in ("EXPIRED", "REJECTED"):
        eng = _eng(status=st)
        term = await eng._close_pending_by_exchange_terminal(_row())
        assert term, "%s 没有终结计划" % st


# ---------------------------------------------------------------- 边界

@pytest.mark.asyncio
async def test_still_resting_order_is_not_terminated():
    """反向控制：交易所说 NEW（还挂着）→ 绝不能终结。"""
    eng = _eng(status="NEW")
    term = await eng._close_pending_by_exchange_terminal(_row())
    assert term == "", "还挂着的单被当成撤了"
    assert eng.pending.saved == []


@pytest.mark.asyncio
async def test_partial_fill_is_left_to_the_state_machine():
    """撤单前已部分成交 → 那部分是真钱，必须由状态机落账，不许终结。"""
    eng = _eng(status="CANCELED", cum=0.001)
    term = await eng._close_pending_by_exchange_terminal(_row())
    assert term == "", "有部分成交却直接终结，那笔成交就再没人落账"
    assert eng._warns, "应当留一条「部分成交→交给状态机」的告警"


@pytest.mark.asyncio
async def test_order_with_fill_fact_is_not_terminated():
    """已有 filled_ts → 还欠着出场，不许终结（与 T210 边界一致）。"""
    eng = _eng(status="CANCELED")
    term = await eng._close_pending_by_exchange_terminal(_row(filled_ts=1796430000000))
    assert term == ""


@pytest.mark.asyncio
async def test_expected_plan_is_not_judged_by_order_status():
    """EXPECTED（还没挂出去）不看订单状态 —— 那是状态机自己的事。"""
    eng = _eng(status="CANCELED")
    term = await eng._close_pending_by_exchange_terminal(_row(state=_T.EXPECTED))
    assert term == ""


@pytest.mark.asyncio
async def test_stale_truth_does_not_terminate():
    """超过 TTL 的事实不可信 → 不据此终结（宁可多跑一轮周期对账）。"""
    eng = _eng(status="CANCELED", age=E.ORDER_TRUTH_TTL_MS + 5000)
    term = await eng._close_pending_by_exchange_terminal(_row())
    assert term == ""


@pytest.mark.asyncio
async def test_unknown_status_does_not_terminate():
    """空状态（查不到）= 不知道，不是"没了"。"""
    eng = _eng(status="", age=-1)
    term = await eng._close_pending_by_exchange_terminal(_row())
    assert term == ""

def test_the_terminal_check_is_actually_wired_into_step_pending():
    """★ 接线测试：判定函数本身对了，还必须真的挂在 _step_pending 里。

    为什么单列一条：上面那些测试都是**直接调** _close_pending_by_exchange_terminal，
    把调用点整段删掉它们全绿 —— 我第一版就是这样：方法完美，但没有任何一轮
    决策会走到它。变异「不判交易所终结」当场暴露了这个洞。

    盯的是一件结构事实：这个调用必须在 `for row in rows:` 那个逐条计划的
    循环里、且在 T210 的作废判定之后（两者都是"必须无条件判"的位置）。
    """
    import inspect
    src = inspect.getsource(E.DecisionEngine._step_pending)
    assert "_close_pending_by_exchange_terminal(row)" in src, (
        "交易所终结判定没有被 _step_pending 调用 —— "
        "判据再对也不会有任何一轮决策走到它")
    i_loop = src.find("for row in rows:")
    i_call = src.find("_close_pending_by_exchange_terminal(row)")
    assert i_loop >= 0 and i_call > i_loop, (
        "调用点不在逐条计划的循环里")
    # 必须在 T210 之后：T210 先判"有人工仓就作废"，两者顺序无关正确性，
    # 但把新判定放在前面会让作废文案被抢走，回溯时看不到"有人工仓"这个原因。
    i_t210 = src.find("_close_pending_by_adopted(row)")
    assert i_t210 >= 0 and i_call > i_t210, "交易所终结判定应在 T210 之后"
