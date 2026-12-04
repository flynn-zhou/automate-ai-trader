# -*- coding: utf-8 -*-
"""ZERO-9 出场机器零点工具 —— 纯函数用例（不碰数据库）。

重点在**分类口径**：把「失效/观察线」误判成「止盈」，整张表的意义会反转。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                + "/tools")
import bt_exit_zero as E                             # noqa: E402


def _row(why, gross=0.1, fee=0.05):
    return dict(why=why, gross_r=gross, fee_r=fee, net_r=gross - fee,
                base="X", dir="up", ts=1)


# ---------------------------------------------------------------- 归一

def test_norm_strips_reason_tail():
    assert E.norm_exit("观察线拒绝@ema50") == "观察线拒绝"
    assert E.norm_exit("守卫 REDUCE：P0 紧急（距爆仓 0.49）") == "守卫 REDUCE：P0 紧急"


def test_norm_handles_empty():
    assert E.norm_exit(None) == "?"
    assert E.norm_exit("") == "?"


# ---------------------------------------------------------------- 分类

def test_classify_take_profit():
    assert E.classify("止盈") == "止盈"
    assert E.classify("止盈目标 4R") == "止盈"
    assert E.classify("TP hit") == "止盈"


def test_classify_stop():
    assert E.classify("止损") == "止损"
    assert E.classify("爆仓强平") == "止损"


def test_classify_other():
    assert E.classify("观察线拒绝@ema50") == "其它"
    assert E.classify("失效：第3根收盘仍在线上") == "其它"
    assert E.classify("") == "其它"


def test_classify_is_narrow_not_greedy():
    """★ 「止盈」二字只要不出现就必须是「其它」，不许因为含「盈」就算。"""
    assert E.classify("浮盈回撤") == "其它"
    assert E.classify("盈亏平衡") == "其它"


# ---------------------------------------------------------------- 分桶

def test_bucket_stats_rates_sum_to_100():
    rows = [_row("止盈"), _row("止损"), _row("观察线拒绝@ema50"),
            _row("失效：第3根")]
    st = E.bucket_stats(rows)
    assert st["n"] == 4
    assert st["tp_rate"] == 25.0
    assert st["sl_rate"] == 25.0
    assert st["other_rate"] == 50.0
    assert abs(st["tp_rate"] + st["sl_rate"] + st["other_rate"] - 100.0) < 1e-9


def test_bucket_stats_zero_tp_is_expressed_as_zero():
    """★ 止盈 0 笔必须显式变成 0.0，不能变成缺字段（否则报告会漏掉它）。"""
    st = E.bucket_stats([_row("观察线拒绝"), _row("失效")])
    assert st["tp_rate"] == 0.0
    assert st["n"] == 2


def test_bucket_stats_empty():
    assert E.bucket_stats([])["n"] == 0


def test_by_exit_reason_sorted_by_count_desc():
    rows = [_row("失效"), _row("失效"), _row("观察线拒绝")]
    out = list(E.by_exit_reason(rows))
    assert out[0] == "失效"
    assert out[1] == "观察线拒绝"


def test_by_exit_reason_merges_same_norm():
    rows = [_row("观察线拒绝@ema20"), _row("观察线拒绝@ema50")]
    out = E.by_exit_reason(rows)
    assert list(out) == ["观察线拒绝"]
    assert out["观察线拒绝"]["n"] == 2


def test_by_exit_reason_keeps_gross_and_net():
    st = E.by_exit_reason([_row("失效", gross=0.20, fee=0.05)])["失效"]
    assert abs(st["gross_per"] - 0.20) < 1e-9
    assert abs(st["net_per"] - 0.15) < 1e-9


# ---------------------------------------------------------------- RR 重建

class _P:
    """最小可 replace 的 Plan 替身。

    ★ 必须是 **dataclass**：`bt_zero_placebo._rebuild` 用
      `dataclasses.replace()`，普通类会抛
      「replace() should be called on dataclass instances」。
      第一版写成普通类，工具本身没错，是夹具错了。

    ★ `frozen=True` 与真实 `Plan` 一致 —— 顺带证明 `_rebuild` 对冻结
      dataclass 也能工作（真实 Plan 就是 frozen）。
    """
    def __init__(self, order, stop, target, direction="UP", claim=10, bar=5):
        self.order_price = order
        self.stop_price = stop
        self.target_price = target
        self.direction = direction
        self.claim_ts = claim
        self.bar_ts = bar
        self.kind = "下跌三引线假突破限价单"


import dataclasses                                     # noqa: E402


@dataclasses.dataclass(frozen=True)
class _PlanStub:
    order_price: float
    stop_price: float
    target_price: float
    direction: str = "UP"
    claim_ts: int = 10
    bar_ts: int = 5
    kind: str = "下跌三引线假突破限价单"


def stub(order, stop, target, direction="UP", claim=10, bar=5):
    return _PlanStub(order_price=order, stop_price=stop,
                     target_price=target, direction=direction,
                     claim_ts=claim, bar_ts=bar)


def test_rebuild_keeps_entry_and_stop_changes_only_target():
    pl = stub(100.0, 98.0, 108.0)
    out = E.rebuild_with_rr(pl, 1.5)
    assert out.order_price == 100.0
    assert out.stop_price == 98.0
    assert abs(out.target_price - 103.0) < 1e-9   # 100 + 1.5*2
    assert out.claim_ts == 10 and out.bar_ts == 5


def test_rebuild_down_direction_target_below():
    pl = stub(100.0, 102.0, 92.0, direction="DOWN")
    out = E.rebuild_with_rr(pl, 1.0)
    assert abs(out.target_price - 98.0) < 1e-9


def test_rebuild_rejects_zero_risk():
    assert E.rebuild_with_rr(stub(100.0, 100.0, 108.0), 1.0) is None


def test_rebuild_preserves_kind():
    """★ 只许改价位，不许把 kind 抹掉 —— 否则统计分不清是哪个形态。"""
    pl = stub(100.0, 98.0, 108.0)
    assert E.rebuild_with_rr(pl, 2.0).kind == pl.kind
