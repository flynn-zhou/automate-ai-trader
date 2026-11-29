# -*- coding: utf-8 -*-
"""ERM 价位型保护位（2026-11-29 重定义）的测试。

背景：原来的「三项警惕确认后市价平」被证明是结构问题 ——
②「回到入场价」和 ③「穿过结构边界」成立时价格已在成本或更差，
叠加市价滑点，成交必然在成本下方。1210 笔 / 120 天只触发 6 次、3 好 3 坏。

新口径：浮盈到 `TRAIL_ACTIVATE_R`(1.5R) 后，把出场价定在
「极值 ∓ TRAIL_GIVEBACK_R×R」，碰到就走。激活瞬间 ≈ 入场 +1.0R。

参数来源：tools/bt_erm_redesign.py 在 1210 笔上的公平回放
（止损/止盈都参与），A=1.5/G=0.5 是唯一在「60天前半/后半 ×
120天前半/后半」四格都做到 Δ>0 且改善>恶化的配置。
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import expectation as EX   # noqa: E402


# --------------------------------------------------------------- 参数与口径

def test_重定义后的参数值():
    """参数是回测定下来的，改动必须有新的标定报告。"""
    assert EX.TRAIL_ACTIVATE_R == 1.5
    assert EX.TRAIL_GIVEBACK_R == 0.5
    # 旧的确认型参数保留（evaluate 还在，只是不再用于出场判定）
    assert EX.MFE_ACTIVATE_R == 1.0
    assert EX.STAND_BACK_N == 1
    assert EX.REBOUND_R == 0.5


def test_保护位的原因串与反抽比例同源():
    """原因串里的数字必须来自常量，不能手写 —— 否则改了参数日志会撒谎。"""
    assert EX.PROTECT_REASON == "protect_trail_%gR" % EX.TRAIL_GIVEBACK_R
    assert "0.5" in EX.PROTECT_REASON


# ------------------------------------------------------------- 激活与价位

def test_浮盈不足时不激活():
    """没到 1.5R 不谈保护利润 —— 返回 None，调用方据此不出场。"""
    # 多单：入场 100、止损 90（R=10）。极值 110 = 1.0R < 1.5R
    assert EX.protect_level("long", 100.0, 90.0, 110.0) is None
    # 刚好 1.5R 才激活（边界含等于）
    assert EX.protect_level("long", 100.0, 90.0, 115.0) is not None


def test_多单保护位在极值下方半个R():
    # R=10，极值 120（2.0R）→ 保护位 = 120 - 0.5*10 = 115
    assert EX.protect_level("long", 100.0, 90.0, 120.0) == pytest.approx(115.0)


def test_空单保护位在极值上方半个R():
    # 空单：入场 100、止损 110（R=10），极值 80（2.0R）→ 保护位 = 80 + 5 = 85
    assert EX.protect_level("short", 100.0, 110.0, 80.0) == pytest.approx(85.0)


def test_激活瞬间保护位不低于成本():
    """★★ 这是重定义的**核心保证**：激活当刻保护位 ≈ 入场 +1.0R。

    只要这条成立，「盈利仓被拖成亏损仓」在结构上就不可能发生 ——
    这正是旧口径做不到的事（旧口径要等到价格回到入场价才动）。
    """
    entry, stop = 100.0, 90.0          # R = 10
    for mfe_r in (1.5, 1.6, 2.0, 3.0, 5.0):
        extreme = entry + mfe_r * 10.0
        lvl = EX.protect_level("long", entry, stop, extreme)
        assert lvl is not None
        assert lvl > entry, (
            "激活后保护位必须高于成本：mfe=%.1fR 时 lvl=%.2f ≤ entry=%.2f"
            % (mfe_r, lvl, entry))
        # 激活线上最低也有 +1.0R 的锁利
        assert lvl >= entry + 1.0 * 10.0 - 1e-9


def test_空单激活瞬间也锁住利润():
    entry, stop = 100.0, 110.0
    for mfe_r in (1.5, 2.0, 4.0):
        extreme = entry - mfe_r * 10.0
        lvl = EX.protect_level("short", entry, stop, extreme)
        assert lvl is not None
        assert lvl < entry, "空单保护位必须低于成本"
        assert lvl <= entry - 10.0 + 1e-9


# ----------------------------------------------------------------- 棘轮

def test_保护位只能朝有利方向移动():
    """多单只能抬高、空单只能压低 —— 否则保护位会退回去，等于没有保护。"""
    # 多单：先到 120（lvl 115），之后即使极值回落到 117（lvl 112）也不许退
    first = EX.protect_level("long", 100.0, 90.0, 120.0)
    assert first == pytest.approx(115.0)
    again = EX.protect_level("long", 100.0, 90.0, 117.0, ratchet=first)
    assert again == pytest.approx(115.0), "棘轮失效：保护位从 115 退到 112"
    # 极值更高时继续抬高
    higher = EX.protect_level("long", 100.0, 90.0, 130.0, ratchet=first)
    assert higher == pytest.approx(125.0)

    # 空单：先到 80（lvl 85），回落到 83（lvl 88）不许涨回去
    f2 = EX.protect_level("short", 100.0, 110.0, 80.0)
    assert f2 == pytest.approx(85.0)
    a2 = EX.protect_level("short", 100.0, 110.0, 83.0, ratchet=f2)
    assert a2 == pytest.approx(85.0), "棘轮失效：空单保护位被抬高"


def test_棘轮参数非法时不炸():
    assert EX.protect_level("long", 100.0, 90.0, 120.0, ratchet=None) is not None
    assert EX.protect_level("long", 100.0, 90.0, 120.0, ratchet="") is not None
    assert EX.protect_level("long", 100.0, 90.0, 120.0, ratchet=0) is not None


# ------------------------------------------------------------- 触及判定

def test_触及判定按方向():
    assert EX.protect_hit("long", 115.0, 114.9) is True
    assert EX.protect_hit("long", 115.0, 115.0) is True     # 恰好碰到算触及
    assert EX.protect_hit("long", 115.0, 115.1) is False

    assert EX.protect_hit("short", 85.0, 85.1) is True
    assert EX.protect_hit("short", 85.0, 85.0) is True
    assert EX.protect_hit("short", 85.0, 84.9) is False


def test_未激活时永不触及():
    """level=None 表示没激活，任何价格都不许触发。"""
    for px in (0.0, 1.0, 1e9):
        assert EX.protect_hit("long", None, px) is False
        assert EX.protect_hit("short", None, px) is False


# --------------------------------------------------- ★ R 锚点不变量（关键）

def test_R的锚点必须是原始止损而不是抬高后的止损():
    """★★ 这条是整个改造里最容易出错、后果最严重的不变量。

    引擎里 `p["stop"]` 可能被抬高（移动止损）。如果用 `p["stop"]` 算 R，
    会同时错两件事：

      1. **过早激活**：R 变小 → 同一个极值算出的 mfe_r 变大。
         下列里真实浮盈只有 1.0R（不够 1.5R，不该激活），
         用抬高后的止损却算出 2.5R，于是提前入场保护。
      2. **回撤带宽被压窄**：give-back = GIVEBACK×R。
         R=10 时允许回撤 5 个点；R'=4 时只允许 2 个点 ——
         一根普通影线就能把仓位打出去，保护变成噪音触发器。

    （注意：这两点是"过紧/过早"，不是"由盈转亏"。
      抬高止损只会让 R 变小、保护位变高，不会把价位压到成本下方 ——
      我第一版把这个方向写反了，所以断言应该落在"过早"和"过紧"上。）

    正确做法：R 的锚点固定用 `p["stop0"]`（原始止损），
    保护位单独存 `p["_erm_protect"]`。
    """
    entry = 100.0
    stop0 = 90.0                 # 原始止损 → R = 10
    raised_stop = 104.0          # 抬过的止损 → R' = 4（错用它就出事）

    extreme = 110.0              # 真实浮盈 = (110-100)/10 = 1.0R
    # 用原始止损：1.0R < 1.5R → 不激活（正确）
    assert EX.protect_level("long", entry, stop0, extreme) is None

    # 用抬高后的止损：以为有 (110-100)/4 = 2.5R → 错误地提前激活
    wrong = EX.protect_level("long", entry, raised_stop, extreme)
    assert wrong is not None, "这一幕说明用错锚点会提前激活"

    # 危害 2：回撤带宽被压窄（保护变噪音触发器）
    correct = EX.protect_level("long", entry, stop0, 120.0)
    wrong_wide = EX.protect_level("long", entry, raised_stop, 120.0)
    band_ok = 120.0 - correct
    band_bad = 120.0 - wrong_wide
    assert band_ok == pytest.approx(EX.TRAIL_GIVEBACK_R * 10.0)
    assert band_bad == pytest.approx(EX.TRAIL_GIVEBACK_R * 4.0)
    assert band_bad < band_ok, (
        "用抬高后的止损算 R 会把回撤带宽压窄：%.2f < %.2f" % (band_bad, band_ok))


def test_回测工具的默认参数取自生产常量():
    """源码级断言：`bt_erm_redesign.play()` 不许把激活阈值写死。

    ★ 为什么这条值得单独一个用例：
      生产的 `TRAIL_ACTIVATE_R` 从 1.5 改成别的值之后，如果回测工具
      还按写死的 1.0 跑，它会继续"验证通过" —— 而线上跑的是另一套参数。
      这种「同一事实两个来源」是本项目反复吃亏的主因（C 批的 15× 误差、
      D 批的 1.5 vs 3.0 都是这个形状）。
    """
    import ast

    path = os.path.join(ROOT, "tools", "bt_erm_redesign.py")
    with open(path, encoding="utf-8") as f:
        full = f.read()
    tree = ast.parse(full)

    fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "play":
            fn = node
            break
    assert fn is not None, "找不到 play()（回测工具被重构了？）"

    src = ast.get_source_segment(full, fn) or ""
    assert "EX.TRAIL_ACTIVATE_R" in src, (
        "play() 的 activate 默认值没有取自 EX.TRAIL_ACTIVATE_R —— "
        "回测可能与生产用不同参数")
    assert "EX.TRAIL_GIVEBACK_R" in src, (
        "play() 的 give_back 默认值没有取自 EX.TRAIL_GIVEBACK_R")

    """源码级断言：判定方法里读的是 stop0，且没有就地改 stop。

    ★ 用 AST 而不是正则 —— 注释里合法地会出现 `p["stop"]` 这个词
      （解释为什么不能用它），正则会误报。这个教训在 D 批已经吃过一次。
    """
    import ast

    path = os.path.join(ROOT, "ai_trader", "trading", "engine.py")
    with open(path, encoding="utf-8") as f:
        full = f.read()
    tree = ast.parse(full)

    fn = None
    for node in ast.walk(tree):
        if (isinstance(node, ast.AsyncFunctionDef)
                and node.name == "_erm_protect_should_exit"):
            fn = node
            break
    assert fn is not None, "找不到 _erm_protect_should_exit（被改名了？）"

    src = ast.get_source_segment(full, fn) or ""
    # 必须有 stop0 的读取
    assert 'p.get("stop0")' in src or "p['stop0']" in src, (
        "判定方法没有读 stop0 —— R 的锚点可能被抬高后的 stop 污染")
    # 必须把保护位单独存
    assert "_erm_protect" in src
    # 不许出现「给 p["stop"] 赋值」这种就地改止损的写法
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Subscript):
                    seg = ast.get_source_segment(full, tgt) or ""
                    assert '"stop"' not in seg and "'stop'" not in seg, (
                        "判定方法在给 p['stop'] 赋值 —— 那会污染 R 的锚点，"
                        "保护位必须写到 _erm_protect")
