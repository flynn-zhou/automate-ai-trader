# -*- coding: utf-8 -*-
"""回测结算的**起点定位**必须按时间戳，不许按 `plan.bar_index`。

为什么要有这个文件
------------------
2026-11-29 实测抓到的真 bug（不是理论风险）：

    `bt_wicks_ab.settle` 用 `start = plan.bar_index + 1` 索引 `bars`，
    而调用方**永远**传 5m 序列。可是三个形态的 `bar_index` 不同源：

        三引线   bar_space="5m"   → 5m 下标，正好对齐
        倒V      bar_space="15m"  → 15m 下标，拿去索引 5m = 起点提前
        EMA拒绝  bar_space="15m"  → 同上

    实测（tools/diag_settle_clock.py）：
        三引线 728 条  0% 错位
        倒V    215 条  100% 错位，起点早 6.8~14.8 小时
        EMA    266 条  100% 错位，起点早 2.0~3.3 小时

    后果是拿**信号之前**的行情判成交和止盈 —— 标准前视偏差。表现：

        倒V     旧 +299.12R（均 +2.82，胜率 100%）→ 新 −10.87R（均 −0.10）
        EMA拒绝 旧 +239.29R（均 +2.57，胜率 100%）→ 新 −4.92R（均 −0.05）

    「100% 胜率」本身就是这个 bug 的签名 —— 真实策略不会有。

项目纪律早就写过
----------------
`pending_plan._b15_index_for_plan` 按 `bar_ts` 换算，注释说
「直接拿 5m 的下标当 15m 用，起点会跑到很后面」；
`plan_source.py` 写着「不要用 `bar_index` —— 它属于某条序列的下标，
序列一改就漂」。**是工具层没遵守**，所以测试要钉在工具层。
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_wicks_ab as W                     # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402

M5 = 300_000
M15 = 900_000
T0 = 1_700_000_000_000


def _bars(n=40, step=M5):
    """连续 5m 序列（执行网格）。"""
    return [W._Bar(T0 + i * step, 100.0, 101.0, 99.0, 100.0) for i in range(n)]


def _plan(idx, ts, space, claim_ts=0, order_type="LIMIT"):
    return P.Plan(kind="测试", direction=P.UP, order_type=order_type,
                  bar_index=idx, bar_ts=ts, order_price=100.0,
                  stop_price=99.0, target_price=104.0,
                  bar_space=space, claim_ts=claim_ts)


def test_5m形态的起点等于下一根():
    """三引线：bar_index 是 5m 下标 → 与原 `bar_index + 1` 等价。"""
    bars = _bars()
    p = _plan(3, bars[3].ts, "5m")
    assert W._start_index(bars, p) == 4
    assert W._start_index(bars, p) == int(p.bar_index) + 1


def test_15m形态的起点按时间算而不是按15m下标():
    """★ 核心断言：15m 形态的下标拿去索引 5m 会**提前三倍**。

    bar_ts 是那根 15m 的**起点**，成交只能在其收盘之后
    （= bar_ts + 15m）。用 bar_index+1 会从 5m 序列的第 idx+1 根开始，
    也就是信号前 2/3 的时长 —— 那正是前视偏差。
    """
    bars = _bars()
    idx15 = 3
    ts15 = bars[idx15 * 3].ts          # 15m 桶的起点
    p = _plan(idx15, ts15, "15m")

    got = W._start_index(bars, p)
    wrong = int(p.bar_index) + 1

    # 正确：bar_ts + 15m 之后的第一根 5m
    assert got == idx15 * 3 + 3, "15m 形态的起点必须是桶收盘之后"
    # 错误解法的确会提前（这就是原 bug）
    assert wrong < got
    assert got - wrong == idx15 * 3 + 3 - (idx15 + 1)


def test_15m形态在15m序列上仍等价于_bar_index_加一():
    """★ 关键等价性：反包K 是 15m 形态，而 `bt_engulf_ab` 传的也是 15m 序列。

    序列与 `bar_space` 一致时，两种算法必须给出同一个下标 ——
    这条保证「修跨时钟错位」没有顺手改动**本来正确**的那条路。
    ERM 标定（1210 笔，三引线 + 反包K）正是走这条路，所以它的结论不受影响。
    """
    bars = [W._Bar(T0 + i * M15, 100.0, 101.0, 99.0, 100.0) for i in range(20)]
    p = _plan(5, bars[5].ts, "15m")
    assert W._start_index(bars, p) == 6
    assert W._start_index(bars, p) == int(p.bar_index) + 1


def test_claim_ts_优先且按5m网格推进():
    """倒V：`claim_ts` 是信号那根 **5m** 的 ts，声明在其收盘。

    ★ 不能用 `bar_ts + 15m`：倒V 的 bar_ts 是包含信号的那根 15m 的起点，
      等它收盘要多等 10 分钟，就是历史上 343/1053 条 already_triggered 的成因。
    """
    bars = _bars()
    ts15 = bars[0].ts
    claim = bars[7].ts                 # 第 7 根 5m
    p = _plan(0, ts15, "15m", claim_ts=claim)
    assert W._start_index(bars, p) == 8, (
        "有 claim_ts 时应从 claim 那根 5m 的下一根开始")


def test_起点不会因为数据缺口而落到信号之前():
    """有缺口时 bisect 也要落在缺口之后，不能退回到信号前。"""
    bars = [W._Bar(T0 + i * M5, 100.0, 101.0, 99.0, 100.0) for i in range(10)]
    # 去掉第 4、5 根，制造缺口
    bars = bars[:4] + bars[6:]
    p = _plan(0, bars[0].ts, "15m")
    got = W._start_index(bars, p)
    assert bars[got].ts >= bars[0].ts + M15


def test_费种跟_order_type_走():
    """STOP 入场的形态必须按 taker 计费。

    原实现写死 "LIMIT"，注释里已经写明「换成 STOP 入场的形态实际是
    0.0010，写死会系统性低估成本」—— 注释描述了修复，代码没做。
    """
    import inspect
    src = inspect.getsource(W.settle)
    assert "_B.fee_r(entry, risk, plan.order_type" in src, (
        "settle 的费种没有跟 plan.order_type 走")
    assert '_B.fee_r(entry, risk, "LIMIT"' not in src, (
        "settle 仍然把费种写死成 LIMIT")


def test_settle_源码不再用_bar_index_定位起点():
    """防回归：settle 里不许再出现 `plan.bar_index`。"""
    import inspect
    src = inspect.getsource(W.settle)
    assert "bar_index" not in src.replace("不用 `plan.bar_index`", ""), (
        "settle 又用 bar_index 定位起点了")
    assert "_start_index(bars, plan)" in src
