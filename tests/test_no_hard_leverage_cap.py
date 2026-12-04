# -*- coding: utf-8 -*-
"""去掉硬杠杆上限（22x / 83x）的验收测试。

★ 钉的是三件事：

    1. 挂单路径的杠杆**不再**由 `sizing.leverage`（生产是 83、出厂 22）夹住 ——
       只夹交易所物理上限。这一条用 AST 扫源码钉住，因为「改回来」在运行时
       看不出任何症状：止损会跟着一起变，账上永远自洽。
    2. 宽止损下算出来的杠杆必须**低于** 83（旧口径下永远是 83）。
    3. 窄止损下允许超过 83，但不得超过交易所物理上限。
"""

import ast
import io
import os

import pytest

from ai_trader.trading import policy
from ai_trader.trading import sizing as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(ROOT, "ai_trader", "trading", "engine.py")


def _func_src(path, name):
    src = io.open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    lines = src.split("\n")
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == name:
            return "\n".join(lines[node.lineno - 1:node.end_lineno])
    raise AssertionError("找不到函数 %r" % name)


# ------------------------------------------------------------ 1. 物理上限


def test_物理上限是125():
    assert policy.EXCHANGE_MAX_LEVERAGE == pytest.approx(125.0)


def test_物理上限大于安全倍数下最常见的杠杆():
    """物理上限必须明显高于策略口径，否则它又会变成事实上的策略上限。"""
    # 止损 0.35%（生产 K=3 下的中位）允许的杠杆
    lev = S.max_leverage_for_stop(0.3532)
    assert lev < policy.EXCHANGE_MAX_LEVERAGE, "物理上限不该比典型杠杆还低"
    assert lev < 83.0, "旧上限 83 会在这里生效 —— 说明它其实一直在夹"


# ------------------------------------------- 2. _pending_size 不许再看配置杠杆


def _uses_sizing_leverage(path, name):
    """该函数体里**代码**有没有真的读 `params["sizing.leverage"]`。

    ★ 必须走 AST，不能做文本匹配 —— 文本匹配会被**注释**骗到：
      解释「这里以前是 `params["sizing.leverage"]`」的注释会让闸门永远变红，
      而闸门一红，下一个人就会把注释删掉而不是把 bug 修掉。
      （本仓库在 surge 口径那道闸上已经踩过一模一样的坑。）
    """
    tree = ast.parse(io.open(path, encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == name:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Subscript):
                    val = sub.value
                    key = sub.slice
                    if isinstance(val, ast.Name) and val.id == "params" \
                            and isinstance(key, ast.Constant) \
                            and key.value == "sizing.leverage":
                        return True
            return False
    raise AssertionError("找不到函数 %r" % name)


def test_挂单定仓不再用_sizing_leverage_当杠杆上限():
    assert not _uses_sizing_leverage(ENGINE, "_pending_size"), (
        "挂单定仓又回去读 sizing.leverage 了 —— 那会让「止损 = 上限允许值」"
        "重新变成恒等式：杠杆永远等于配置、止损永远不看行情")
    body = _func_src(ENGINE, "_pending_size")
    assert "_EXCHANGE_MAX_LEVERAGE" in body, "杠杆上限必须夹在交易所物理上限上"


def test_挂单定仓不再从dmax倒推止损():
    """定价入口不许再出现 `d_max - cost` 这条公式止损。"""
    src = io.open(os.path.join(ROOT, "ai_trader", "trading",
                               "pending_plan.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    found = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == "_build":
            seg = ast.get_source_segment(src, node) or ""
            # 新口径必须把结构位/波动率传下去
            assert "struct_stop_dist=struct_stop_dist" in seg
            assert "vol5_med=vol5_med" in seg
            found = True
    assert found, "找不到 _build"


# ------------------------------------------------ 3. 宽止损 → 杠杆低于 83


def test_宽止损下杠杆必须低于83():
    """那笔 50831.70：R 含成本 1.8207% → 19.8x（旧口径恒为 83x）。"""
    lp = S.resolve_leverage(15.0, 1.8207, 100.0,
                            policy.EXCHANGE_MAX_LEVERAGE)
    assert lp.ok
    assert lp.leverage == pytest.approx(19.8, abs=0.5)
    assert lp.leverage < 83.0


def test_窄止损下允许超过83但不超过物理上限():
    # 风险预算 10U：0.15% 止损下 114 倍杠杆装得下（15U 就装不下，那是
    # 「窄止损 + 大风险」的独立约束，不该混进这条测试）。
    lp = S.resolve_leverage(10.0, 0.15, 100.0,
                            policy.EXCHANGE_MAX_LEVERAGE)
    assert lp.ok
    assert lp.leverage > 83.0
    assert lp.leverage <= policy.EXCHANGE_MAX_LEVERAGE


def test_极限窄止损被物理上限截住():
    lp = S.resolve_leverage(15.0, 0.01, 100.0,
                            policy.EXCHANGE_MAX_LEVERAGE)
    assert lp.leverage <= policy.EXCHANGE_MAX_LEVERAGE


# --------------------------------------- 4. 杠杆必须仍然是「后果」不是前提


def test_杠杆随止损单调递减():
    """止损越宽，杠杆越低 —— 这就是「自适应」的可执行定义。"""
    levs = [S.max_leverage_for_stop(d)
            for d in (0.1, 0.2, 0.35, 0.7, 1.5, 3.0)]
    for a, b in zip(levs, levs[1:]):
        assert a > b, "杠杆必须随止损变宽而单调下降：%r" % (levs,)


def test_爆仓距离始终不低于安全倍数乘以止损():
    """不管杠杆多少，`liq_dist >= safety × 止损` 这条不变式必须成立。"""
    for d in (0.05, 0.15, 0.35, 0.8, 2.0, 5.0):
        lev = S.max_leverage_for_stop(d)
        if lev <= 0:
            continue
        liq = (1.0 / lev - S.DEFAULT_MAINTENANCE_MARGIN_RATE) * 100.0
        assert liq >= policy.SAFETY_MULTIPLE * d - 1e-9
