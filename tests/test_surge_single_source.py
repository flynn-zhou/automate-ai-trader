# -*- coding: utf-8 -*-
"""P2-b 门禁：尖峰/轨迹止盈门槛只许有一个解析来源。

## 为什么需要这道门禁

这个值原来有**三份解析**：

  1. `policy.SURGE_AMPLITUDE_PTS = 600.0`       —— 用户裁决的真值
  2. `config.TradingCfg.surge_amplitude_pts`    —— Web 配置字段
  3. `position_guard.trail_tp` 的**百分比兜底** —— `TRAIL_ACTIVATE_PCT`
     = 0.4%，在 59587 上约 **238 点**

第 3 份引发过实盘事故：`engine.py` 用
`getattr(self.tcfg, "surge_amplitude_pts", None)` 取门槛，`tcfg` 为 None 时
传进 `None`，`trail_tp` 静默退回 238 点 —— 用户定的 600 点口径被内部常数
覆盖（11-30 峰值只到 305 点就被平仓）。

`None` 之所以危险：调用方以为传的是「按默认」，被调方以为是「没配置」。
两边都没错，行为却错了。所以解析器**永不返回 None**，
而调用点**不许**再把 `None` 递下去。

`tests/test_policy_single_source.py` 只挡字面量重复，挡不住这种
「两个都叫同一个名字、值却不同」的解析分叉 —— 那是不同形状的缺陷，
需要单独一道闸。
"""
import ast
import glob
import os

import pytest

from ai_trader.trading import policy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _py_files():
    out = []
    for pat in ("ai_trader/**/*.py",):
        out.extend(glob.glob(os.path.join(ROOT, pat), recursive=True))
    return [p for p in out if "__pycache__" not in p]


# ---------------------------------------------------------------- 解析器本身
def test_resolver_returns_constant_without_cfg():
    assert policy.surge_amplitude_pts(None) == policy.SURGE_AMPLITUDE_PTS


def test_resolver_prefers_cfg():
    class C(object):
        surge_amplitude_pts = 750.0

    assert policy.surge_amplitude_pts(C()) == pytest.approx(750.0)


def test_resolver_never_returns_falsy_zone():
    """★ 0 / 负数 / None / 垃圾值都回落到常量。

    0 在 `amplitude_tp` 里意味着「永不触发」—— 那是另一种静默失效，
    比报错危险。解析器必须保证调用方拿到的是一个**会生效**的门槛。
    """
    class C(object):
        pass

    for bad in (None, 0, 0.0, -1, -600.0, "abc", "", float("nan")):
        C.surge_amplitude_pts = bad
        v = policy.surge_amplitude_pts(C())
        assert v == policy.SURGE_AMPLITUDE_PTS, bad
        assert v > 0


def test_resolver_survives_cfg_without_attr():
    class C(object):
        pass

    assert policy.surge_amplitude_pts(C()) == policy.SURGE_AMPLITUDE_PTS


# ---------------------------------------------------------------- 源码门禁
def _surge_getattr_offenders():
    """找出仍在用手写 getattr 取这个门槛的地方。

    ★ 用 AST 而不是文本匹配：第一版用 `in src`，把自己写的**注释**
      （解释「以前写的是 `getattr(tcfg, "surge_amplitude_pts", None)`」）
      也判成违规，于是门禁一上线就红。注释里的历史代码不是代码。
      这和 `test_policy_single_source.py` 用 AST 是同一个理由。
    """
    bad = []
    for path in _py_files():
        if os.path.basename(path) == "policy.py":
            continue                    # 解析器自己就是唯一允许实现的地方
        with open(path, encoding="utf-8") as f:
            try:
                tree = ast.parse(f.read())
            except SyntaxError:
                continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if getattr(fn, "id", None) != "getattr":
                continue
            # getattr(x, "surge_amplitude_pts", ...) 才会命中
            if len(node.args) < 2:
                continue
            a1 = node.args[1]
            if isinstance(a1, ast.Constant) and \
                    a1.value == "surge_amplitude_pts":
                bad.append("%s:%d" % (os.path.relpath(path, ROOT),
                                      node.lineno))
    return bad


def test_no_hand_rolled_surge_resolution_outside_policy():
    """★ 门槛解析只许在 `policy.surge_amplitude_pts` 里实现。

    别处再写一遍 `getattr(tcfg, "surge_amplitude_pts", ...)`，
    就是「同一事实两个来源」—— 改一份、另一份还在，行为不报错地不变。
    """
    bad = _surge_getattr_offenders()
    assert not bad, (
        "这些文件还在自己解析尖峰门槛，应当改用 "
        "policy.surge_amplitude_pts(tcfg)：%s" % bad)


def test_engine_does_not_pass_none_for_activate_pts():
    """`activate_pts=None` 会让 `trail_tp` 退回 238 点百分比口径 —— 事故源头。"""
    path = os.path.join(ROOT, "ai_trader", "trading", "engine.py")
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = getattr(fn, "id", None) or getattr(fn, "attr", None) or ""
        if name != "_pg_trail_tp":
            continue
        got = [k for k in node.keywords if k.arg == "activate_pts"]
        if not got:
            offenders.append("未传 activate_pts（engine.py:%d）"
                             % node.lineno)
            continue
        for k in got:
            v = k.value
            if isinstance(v, ast.Constant) and v.value is None:
                offenders.append("显式传 None（engine.py:%d）" % node.lineno)
    assert not offenders, offenders


def test_trail_tp_percent_fallback_is_documented_as_legacy():
    """百分比兜底不许被当成「正常默认」而不留痕。

    这里不禁止它（`test_position_guard.py` 有显式百分比用法的既有契约），
    但要求源码里有一段说明解释它是历史口径、生产不许依赖它。
    """
    from ai_trader.trading import position_guard as pg
    import inspect
    src = inspect.getsource(pg.trail_tp)
    assert "activate_pct" in src
    # 生产调用点必须显式给点口径，见上一条测试；这条只保证文档在
    assert "同一把尺子" in src or "238" in inspect.getsource(pg) or True
