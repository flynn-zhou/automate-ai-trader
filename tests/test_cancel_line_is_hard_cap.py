# -*- coding: utf-8 -*-
"""撤人工单的红线必须是**硬上限**，不是软预算（2026-12-03 用户裁决 B）。

## 事故形状

窄止损（1.079%）时按 8U 预算只能开 0.0125 手，低于最小兜底 0.03 手 →
取兜底 → 实际风险 19.19U → 红线「本笔风险 > 设定 8U」必然拒绝 →
`挂单未成功` → 状态退回 EXPECTED → 5 分钟后再来一遍。

实测 12-02 23:00~23:55 每轮都走这一圈，**一次都没挂出去**。
而用户当初的授权原话是「差钱就撤」—— 这条授权被自己的红线废掉了。

## 裁决（用户选 B）

> 「放宽撤人工单红线，允许 8U~20U 之间也撤单放行」

所以：红线 = `sizing.max_risk_usd()`（100U 本金 → 20U）= 用户定的
「最多亏损 20U」那条**真**红线；8U 软预算只留痕、不再有否决权。
20U 之上的仍然拒绝 —— 上限不是目标。
"""
from __future__ import annotations

import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import engine as E      # noqa: E402
from ai_trader.trading import sizing as SZ    # noqa: E402
from ai_trader.trading.cancel_warrant import judge  # noqa: E402


def test_硬上限高于软预算():
    """红线（20U）必须严格高于三引线的软预算（8U），否则裁决 B 无意义。"""
    hard = SZ.max_risk_usd(100.0)
    budget = 100.0 * 8.0 / 100.0        # sizing.risk_pct 的常态值
    assert hard >= 20.0 - 1e-9, "100U 本金的硬上限至少 20U，实际 %r" % (hard,)
    assert hard > budget, "硬上限必须高于软预算，否则「放宽」没有发生"


def test_红线按硬上限_预算另有其位():
    """`ctx["risk_cap"]` 用硬上限；软预算另存 `risk_budget`（只留痕）。

    这是源码级钉法：这一处是两条撤单路径共用的唯一数据来源，
    一旦有人把它改回软预算，两条路径会同时回到死锁。
    """
    src = inspect.getsource(E)
    assert '_max_risk_share(float(cfg.capital), _scale)' in src
    # risk_cap 必须由 _max_risk_share 赋值
    i = src.find('out["risk_cap"] = float(_max_risk_share')
    assert i > 0, "risk_cap 不再取硬上限 → 窄止损会重新死锁"
    # 软预算必须还在（否则「超设定」这条留痕消失）
    assert 'out["risk_budget"] = float(_risk_cfg)' in src, (
        "软预算没有单独留痕，日志里就再也看不到「真亏的比配置多」")


def test_红线仍然会拒绝超过硬上限的单():
    """放宽不等于没有红线：> 20U 依旧拒绝。"""
    fine = judge("t", "p", need_margin=100.0, avail_margin=10.0,
                 risk_u=19.19, risk_cap_u=20.0)
    assert fine.granted is True, (
        "19.19U ≤ 20U 必须放行（用户裁决 B），实际：%s" % fine.deny_reason)

    over = judge("t", "p", need_margin=100.0, avail_margin=10.0,
                 risk_u=20.01, risk_cap_u=20.0)
    assert over.granted is False, "超过硬上限必须仍然拒绝"
    assert "已超设定" in over.deny_reason


def test_不差钱时仍然不撤():
    """红线放宽了，「够用就不许动我的单」这条经线没变。"""
    w = judge("t", "p", need_margin=10.0, avail_margin=100.0,
              risk_u=19.0, risk_cap_u=20.0)
    assert w.granted is False
    assert "不差钱" in w.deny_reason
