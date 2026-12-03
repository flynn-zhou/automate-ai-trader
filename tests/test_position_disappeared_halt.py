# -*- coding: utf-8 -*-
"""仓位消失时的硬停判据必须是**逐槽结局**，不能是「旧 db_qty 算出来的差额」。

2026-12-03 生产事故（用户报「开一单结束之后总是会硬停一次」）
==========================================================

当天三次硬停，日志全是同一句：

    [对账] 仓库消失但来源无法归因（prov=unknown），硬停
    09:26:58 / 09:42:04（UTC）

根因是**自变量用错了**，不是判据口径问题：

1. `_reconcile_positions` 开头把本地仓位累加进局部变量 `db_qty`
   （`for _slot in (self.pos, self.adopted_pos): db_qty += ...`）。
2. 交易所空仓的那个分支把两个槽**都关掉**，`_settle_close` 把
   `trades.exit_ts` 写成**那笔平仓成交的时刻**。
3. 这一段结束时 `db_qty` **一次都没被更新**，仍然带着"平仓前"的量。
4. 于是硬停判据问的是：交易所 0、我们有旧仓 → 差额 = -旧量 →
   「这笔减少是谁造成的？」

也就是**要求一笔成交去解释我们刚刚在第 2 步亲手关掉、亲手记完账的那笔平仓**。
而 `last_booked_fill_ts()` 取 `MAX(exit_ts)`，第 2 步刚把它推成那笔成交的
时刻；`fills_explaining_delta` 的判据是 `ts <= 界就跳过` → 那笔成交不合格
→ 凑不出差额 → `prov=unknown` → **硬停**。

生产实测两处逐秒吻合，不是巧合：

    09:26:58 硬停   floor=09:26:41   该仓平仓成交=09:26:41
    09:42:04 硬停   floor=09:37:36   该仓平仓成交=09:37:36

而同一秒里 `trades.close_reason` 写的是
「交易所已无此仓（交易所成交流水 1 笔）」= 价已还原、**已解释**；
`risk_events` 同时写 `position_disappeared_unexplained` ——
**同一件事被记成「已解释」和「无法归因」。**

自指的根源：那个循环在交易所空仓时无条件关掉所有槽，所以循环之后本地仓位
按定义就是 0；再用旧差额去触发「必须有解释」的保护，必然每次都触发。

本文件钉住三件事
----------------
* 价已还原（系统外成交平掉）→ **不硬停**（原来会停，这正是事故）
* 价未知（只能占位记账）    → **仍然硬停**（保护不许变松）
* 由我们自己的地板单成交    → **仍然硬停**（漏了成交回报）
"""
from __future__ import annotations

import inspect
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import engine as E                      # noqa: E402

# 复用 `test_manual_close_no_halt` 里已经验证过的端到端桩。
# ★ 不另造一套：同一个 `_eng2` 构造出来的引擎，才保证这里测的是生产那条路径，
#   而不是一个"看起来像"的替身。
from test_manual_close_no_halt import PX, _eng2, _ExFill        # noqa: E402


class _ExResolvable(_ExFill):
    """比 `_ExFill` 多一个「按 client_id 找已成交单」的能力。

    ★ 必须有它：`_resolve_closed_slot_price` 在 finder 与 querier **都为 None**
      时直接 `return None`，根本走不到「问成交流水」那条兜底路径。
      「测试替身比生产少一个能力」正是这个仓库反复踩的坑
      （见 test_fill_attribution_window.py 里同一句教训）。
    """

    async def closed_order_by_client_id(self, cid):
        return None

    async def user_trades(self, days_back=7):
        """★ 必须提供，而且**和 `recent_fills` 是两个不同的接口**：

        · `_classify_position_delta`（归因）读 `recent_fills()`
        · `_close_from_user_trades`（还原平仓价）读 `user_trades()`

        第一版桩只给了前者，于是「价还原」永远返回 None、走占位记账，
        测试假红。生产上两个方法都有，桩少一个就等于测了另一条路径。
        """
        return self.fills


def _kinds(db):
    return [k for k, _ in db.risks]


@pytest.mark.asyncio
async def test_仓位消失但价已还原_不硬停():
    """交易所空仓，用户手单把仓平掉，成交流水里有价。

    修之前：`db_qty` 还是平仓前的 0.01 → `_classify_position_delta(-0.01)`
    去要那笔刚被记进 `exit_ts` 的成交 → `ts <= floor` 被排除 → unknown → 硬停。
    """
    # ★ `realized_pnl` 必须给非零值：`_close_from_user_trades` 的 B1 判据
    #   （2026-11-27）靠它区分**开仓成交**与**平仓成交** —— 开仓成交的方向
    #   同样可能与持仓相反，只按方向筛会把开仓价当成平仓价。
    #   第一版我漏了这个字段，成交被判成"开仓"、价还原失败、测试假红。
    fills = [{"client_id": "aos_manual_close", "qty": 0.01, "price": 57000.0,
              "commission": 0.02, "ts": 2000, "side": "SELL",
              "realized_pnl": -30.0}]
    e, db, g = _eng2(_ExResolvable(0.0, fills), db_qty=0.01)
    await e.reconcile_live()

    ok, why = g.can_open()
    assert ok, (
        "仓位消失但平仓成交价已经还原了，不该硬停（actual can_open=%r / %s）"
        % (ok, why))
    assert g.st.halted_hard is False
    assert "position_disappeared_unexplained" not in _kinds(db), (
        "价已还原却记了「无法归因」——同一件事被记成两种结局")
    assert "manual_position_adopted" in _kinds(db), (
        "系统外成交平掉的仓必须留一条可追溯的事件")
    assert e.pos is None and e.adopted_pos is None, "槽必须已清空"


@pytest.mark.asyncio
async def test_仓位消失且价未知_仍然硬停():
    """★ 保护不许变松：说不清怎么消失的，照样硬停。

    价未知意味着这笔仓的盈亏是**编不出来**的（占位记账写 pnl=0），
    这时候继续交易等于在用一个假权益做仓位计算。
    """
    e, db, g = _eng2(_ExResolvable(0.0, []), db_qty=0.01)
    await e.reconcile_live()

    ok, _why = g.can_open()
    assert not ok, "价未知时不许静默对齐，必须硬停"
    assert g.st.halted_hard is True
    assert "position_disappeared_unexplained" in _kinds(db)
    assert "position_closed_unpriced" in _kinds(db), (
        "必须留下「价未知、按入场价占位」这条线索")


@pytest.mark.asyncio
async def test_仓位消失由我们自己的地板单成交_仍然硬停():
    """★ 安全阀的另一半：平仓成交里是**我们自己**的单 → 漏了成交回报 → 硬停。

    这条不能因为「价已还原」就放过去：价还原只说明我们事后查得到，
    不说明我们当时为什么没收到回报。
    """
    e, db, g = _eng2(_ExResolvable(0.0, []), db_qty=0.01)

    async def _fake(slot):
        return 57000.0, 0.1, "策略仓地板单 AI-SLP-1", 2000

    e._resolve_closed_slot_price = _fake
    await e.reconcile_live()

    ok, _why = g.can_open()
    assert not ok, "我们自己的地板单成交却没收到回报，必须硬停"
    assert g.st.halted_hard is True
    assert "position_closed_by_our_stop" in _kinds(db), (
        "硬停了却没留下「是我们自己的单造成的」这条线索，人不知道该查什么")


def test_硬停判据不再用平仓前的db_qty算差额():
    """★ 直接钉根因：`_delta8` 这个「旧差额」不许再出现。

    它存在一天，就说明判据又在问「解释我们刚记完账的那笔平仓」。
    变异门禁式的断言：把判据改回旧差额，这条必须红。
    """
    src = inspect.getsource(E.DecisionEngine._reconcile_positions)
    assert "_delta8" not in src, (
        "硬停判据又回去用 `ex_qty - db_qty` 了 —— 那个 db_qty 是循环**之前**"
        "累加的局部变量，循环关掉所有槽之后从没更新过；用它算出来的差额必然"
        "非零，且必然要求解释一笔刚刚被自己记进 exit_ts 的成交 → 每次仓位结束"
        "都会自指硬停（2026-12-03 事故）")
