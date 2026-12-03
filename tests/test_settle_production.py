# -*- coding: utf-8 -*-
"""回测结算口径：1 小时视野 ≠ 生产期望（2026-12-03）。

## 事故

`tools/bt_wicks_ab.settle()` 的 `horizon=12` 是「**整笔交易**最多 13 根」。
而生产是两件事：

| 环节 | 生产 | `settle()` |
|---|---|---|
| 挂单有效期 | `horizon_min = 90` **分钟**（`pending_plan.py:316`） | 12 根 × 网格周期 |
| 成交后 | **无时间闸**，只认止损/止盈（`max_hold_bars` 已删） | 同一个 12 根 |

于是 12 根 = 5m 路径 60 分钟 / 15m 路径 180 分钟，而生产恒为 90 分钟；
更重的是把「挂单有效期」用到了**成交之后**。

后果不是"少几根"，是**口径错、符号会翻**。实测 117 天，倒V 两向合并：

    settle()  1 小时视野        −0.101 R/笔  CI [−0.158, −0.045]
    生产状态机（bt_zero_decomp）  +0.036 R/笔  CI [−0.116, +0.188]

`bt_zero_decomp` 的并排列自己就写着：「与生产口径差 +0.137 R/笔，
正=生产更好，说明 1h 截断在砍赢家」。

## 这条测试钉什么

1. `settle()` 仍保持 1 小时视野（**不许静默改**，多份报告按它写）
2. `settle_production()` 在 12 根之后**继续持有**
3. 挂单有效期到了**未成交**就作废（这是唯一该用时间约束的地方）
4. 两者对同一笔的结论**符号可以相反** —— 这就是为什么口径必须写清楚
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import bt_wicks_ab as W          # noqa: E402

M5 = 300_000
T0 = 1_700_000_000_000


class B:
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v=0.0):
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


class Plan:
    """最小 Plan 壳：只带 settle 会读的字段。"""

    def __init__(self, entry, stop, target, direction="up",
                 order_type="STOP", bar_ts=T0, claim_ts=T0, bar_space="5m"):
        self.order_price = entry
        self.stop_price = stop
        self.target_price = target
        self.direction = direction
        self.order_type = order_type
        self.bar_ts = bar_ts
        self.claim_ts = claim_ts
        self.bar_space = bar_space


def _flat(n, px=100.0, start=T0):
    """n 根平盘 5m（不触发任何止损/止盈）。"""
    return [B(start + i * M5, px, px + 0.001, px - 0.001, px) for i in range(n)]


def test_旧结算仍然是1小时视野():
    """★ 不许静默改 `settle`：多份报告的数字按它写的。

    构造：12 根平盘之后第 40 根才打止盈。
      · `settle()`            → 12 根处按收盘平掉（≈0）
      · `settle_production()` → 等到止盈（+4R）
    """
    bars = _flat(80)
    # 前进到最后 20 根里把价格抬到止盈
    for i in range(40, 80):
        bars[i] = B(bars[i].ts, 100.0, 200.0, 100.0, 150.0)
    plan = Plan(entry=100.0, stop=99.0, target=104.0)
    r1h = W.settle(bars, plan)
    rprod = W.settle_production(bars, plan)
    assert r1h is not None and abs(r1h) < 0.5, (
        "1 小时视野应当几乎不赚不亏，实际 %r" % (r1h,))
    assert rprod is not None and rprod > 3.0, (
        "生产语义应当等到止盈（≈+4R 减费），实际 %r" % (rprod,))


def test_成交后不再有时间闸():
    """生产只认止损/止盈 —— 持多久都行（用户裁决「不设持仓时间闸」）。"""
    bars = _flat(400)
    for i in range(300, 400):      # 第 300 根才打止盈（远超 12 根）
        bars[i] = B(bars[i].ts, 100.0, 105.0, 100.0, 104.0)
    plan = Plan(entry=100.0, stop=99.0, target=104.0)
    assert W.settle(bars, plan) is not None
    r = W.settle_production(bars, plan)
    assert r is not None and r > 3.0, (
        "第 300 根才到止盈也必须算到 —— 生产没有持仓时间闸；实际 %r" % (r,))


def test_挂单有效期到点就作废():
    """时间约束**只**作用在未成交的挂单上。"""
    # 价格一直离触发价很远，永远不成交
    bars = [B(T0 + i * M5, 90.0, 90.1, 89.9, 90.0) for i in range(400)]
    plan = Plan(entry=100.0, stop=99.0, target=104.0)
    assert W.settle_production(bars, plan, pending_ms=90 * 60_000) is None, (
        "90 分钟没成交就必须作废，不许无限等")
    # 触发价贴脸 → 第一根（下标 1，因为下标 0 是决策那根）就成交并打止盈
    plan2 = Plan(entry=90.05, stop=89.9, target=90.1)
    assert W.settle_production(bars, plan2) is not None, (
        "贴脸的 STOP 单应当能成交，不该被挂单有效期误杀")


def test_同根止损优先是保守假设():
    """一根 K 同时穿过止损和止盈 → 判止损（不许乐观）。

    ★ 下标 0 是「决策那根」，第一个可成交的下标是 1 —— 所以把宽振幅
      那根放在下标 1。放 0 的话这段 K 根本不会参与判定（测试会假通过）。
    """
    bars = _flat(30)
    bars[1] = B(T0 + M5, 100.0, 110.0, 90.0, 100.0)   # 两端都打穿
    plan = Plan(entry=100.0, stop=99.0, target=104.0)
    assert W.settle_production(bars, plan) == -1.0 - W._B.fee_r(
        100.0, 1.0, "STOP", "MARKET"), "同一根必须判止损"


def test_起点与决策时刻同源():
    """`_start_index` 与 `_decision_cut` 不许各算一份。"""
    import inspect
    assert "_decision_cut(plan)" in inspect.getsource(W._start_index), (
        "`_start_index` 自己又算了一遍 cut → 两处判据会漂移")
