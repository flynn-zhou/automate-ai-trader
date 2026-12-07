# -*- coding: utf-8 -*-
"""break_support（1h 突破/跌破回撤挂单）接入生产的回归测试（T177）。

守四件事：
  1. `PlanSource.plans()` 真的把 break_support 的计划并进来了（接线检查）；
  2. 只保留最近 `wait` 根之内的计划 —— 过期计划不许当成新计划重挂；
  3. 读库/探测失效时**不许把整轮计划打掉**，只记一条 stats 后返回空；
  4. 1h K 线必须带成交量 —— 否则量能判据静默失效（本项目反复出事的坑）。
"""
from __future__ import annotations

import inspect

from ai_trader.trading import break_support as BS
from ai_trader.trading import plan_source as S

HOUR = 3_600_000


def test_生产口径是唯一来源() -> None:
    """PRODUCTION 必须能被 BreakSupportParams 直接吃下去。"""
    p = BS.BreakSupportParams(**BS.PRODUCTION)
    assert p.retr == 0.50
    assert p.tol == 0.20, "tol=0.10 会让计划永远填不上（金标准实测）"
    assert p.target_r == 2.0
    assert p.wait == 3
    assert p.order_type == "LIMIT"


def test_plan_source_真的调用了break_support() -> None:
    """接线检查：plans() 里必须出现这一步，否则策略等于没上线。"""
    src = inspect.getsource(S.PlanSource.plans)
    assert "_break_support_plans" in src
    # 方法本身也要在，且取的是 PRODUCTION 而不是自己另写一份参数
    msrc = inspect.getsource(S.PlanSource._break_support_plans)
    assert "BS.PRODUCTION" in msrc
    assert "BS.detect" in msrc


def test_1h序列必须带成交量() -> None:
    """★ 回归：`_bars_1h()` 的 _Bar 没有 v 属性，直接用会让量能判据静默失效。"""
    msrc = inspect.getsource(S.PlanSource._bars_1h_vol)
    assert "_h1_volumes" in msrc
    assert ".v" in msrc
    # 而且 break_support 的计划生成必须走这个带量的版本
    bsrc = inspect.getsource(S.PlanSource._break_support_plans)
    assert "_bars_1h_vol" in bsrc


def test_过期计划不许重挂() -> None:
    """只保留最近 wait 根之内的计划。"""
    msrc = inspect.getsource(S.PlanSource._break_support_plans)
    assert "keep_from" in msrc
    assert "bar_index" in msrc
    assert "params.wait" in msrc


def test_探测失败只记stats不抛() -> None:
    """读库/探测异常必须被吞掉并留痕，不许把整轮计划打掉。"""
    msrc = inspect.getsource(S.PlanSource._break_support_plans)
    assert "read_failed" in msrc
    assert "detect_failed" in msrc
    assert "except Exception" in msrc


def test_失败路径真的返回空而不是抛() -> None:
    """行为级：把 detect 打挂，方法必须返回 [] 且写上 stats。"""
    src = S.PlanSource.__new__(S.PlanSource)
    src.symbol = "BTCUSDT"
    src.kbar_db = "x"
    src.range_db = "x"
    stats = {}

    # 让读 1h 失败
    def _boom(limit=None):
        raise RuntimeError("db gone")
    src._bars_1h_vol = _boom
    got = S.PlanSource._break_support_plans(src, stats)
    assert got == []
    assert any(k.endswith("read_failed") for k in stats), stats


def test_探测异常时也返回空() -> None:
    """行为级：1h 读到了但 detect 抛错，同样不许冒泡。"""
    src = S.PlanSource.__new__(S.PlanSource)
    src.symbol = "BTCUSDT"
    src.kbar_db = "x"
    src.range_db = "x"
    stats = {}

    class _B(object):
        ts = 0
        o = h = l = c = v = 1.0

    src._bars_1h_vol = lambda limit=None: [_B() for _ in range(60)]
    orig = BS.detect

    def _bad(bars, params):
        raise ValueError("boom")
    BS.detect = _bad
    try:
        got = S.PlanSource._break_support_plans(src, stats)
    finally:
        BS.detect = orig
    assert got == []
    assert any(k.endswith("detect_failed") for k in stats), stats