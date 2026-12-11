# -*- coding: utf-8 -*-
"""ZERO-8：`WINDOW_GATE` 的查询必须归一化，基准版与镜像版必须同答案。

## 为什么需要这组测试

`Plan.kind` 存的是**变体名**（`_variant_name()` 产出，如「上涨三引线假突破
限价单」），而 `WINDOW_GATE` 的键是**基准 kind**（`KIND_WICKS` =
「下跌三引线假突破限价单」）。两者一混，`WINDOW_GATE.get(plan.kind, True)`
对镜像版取到默认 `True` → 同一个形态基准版免闸、镜像版受闸，**不报错**。

本组钉住四件事：
1. 生产检测循环用的是基准 kind → 生产闸对称（回归保护）；
2. `window_gate_enabled()` 对基准名与变体名返回**同一个**答案；
3. 未登记的 kind 保守受闸（新形态不许意外绕过）；
4. 源码里不许再出现「直接索引 WINDOW_GATE」的新写法（只允许入口函数与定义处）。
"""
import ast
import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ai_trader.trading.pending_plan as P        # noqa: E402

BASE_KINDS = (P.KIND_WICKS, P.KIND_INVERSE_V, P.KIND_EMA_REJECT)
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- 表本身

def test_gate_table_only_contains_base_kinds():
    """★ 表里只许放基准 kind。放变体名 = 埋雷。"""
    for k in P.WINDOW_GATE:
        assert k in BASE_KINDS, "WINDOW_GATE 里出现了非基准 kind：%r" % (k,)


def test_wicks_and_ema_are_exempt_and_inverse_v_is_gated():
    """★ 2026-12-11：EMA 拒绝也退出窗口闸。

    理由：它 121 个信号里只有 10 个落在窗口内，等于**整条策略被挡死**；
    它的位置改由 `GAP_GATE_PCT`（1h ema20/ema50 间距双闸）接管。
    倒V 实测免窗口后两个方向都亏（-0.493 / -0.137），所以继续受闸。
    """
    assert P.window_gate_enabled(P.KIND_WICKS) is False
    assert P.window_gate_enabled(P.KIND_INVERSE_V) is True
    assert P.window_gate_enabled(P.KIND_EMA_REJECT) is False


# ---------------------------------------------------------------- 对称性

@pytest.mark.parametrize("base", BASE_KINDS)
def test_base_and_mirror_get_same_answer(base):
    """★ 核心断言：基准名与其镜像变体名，闸的答案必须相同。

    这正是 ZERO-8 的那个不对称 —— 修复前，三引线的镜像名会得到 True。
    """
    mirror = P.mirror_kind(base)
    assert P.window_gate_enabled(base) == P.window_gate_enabled(mirror), \
        "%s 与镜像 %s 的闸判定不一致（按方向豁免＝缺陷）" % (base, mirror)


@pytest.mark.parametrize("base", BASE_KINDS)
@pytest.mark.parametrize("direction", ("up", "down"))
def test_variant_name_goes_through_same_gate(base, direction):
    """用 `_variant_name` 真实产出的名字再查一次，答案必须与基准一致。"""
    name = P._variant_name(base, direction)
    assert P.window_gate_enabled(name) == P.window_gate_enabled(base)


def test_mirror_names_differ_from_base():
    """前提检查：镜像名确实不是基准名（否则上面的对称性是空断言）。"""
    for base in BASE_KINDS:
        assert P.mirror_kind(base) != base, "三条基准 kind 都应以「下跌」开头"


# ---------------------------------------------------------------- 保守默认

def test_unknown_kind_is_gated():
    """未登记的新形态必须受闸，不许意外绕过窗口约束。"""
    assert P.window_gate_enabled("某个将来才有的新形态") is True
    assert P.window_gate_enabled("") is True


# ---------------------------------------------------------------- 源码守卫

def _gate_index_sites(path):
    """用 tokenize 找出**可执行代码里**对 WINDOW_GATE 的直接索引/取属性。

    ★ 不能用文本扫：注释和三引号文档里出现 `WINDOW_GATE.get(变体名)` 是
      **解释这个 bug 的话**，把它当成违规会把守卫变成噪音，最后只能关掉。
    """
    import tokenize
    hits = []
    with io.open(path, "rb") as fh:
        toks = list(tokenize.tokenize(fh.readline))
    for i, tok in enumerate(toks):
        if tok.type != tokenize.NAME or tok.string != "WINDOW_GATE":
            continue
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if nxt is not None and nxt.string in (".", "["):
            hits.append(tok.start[0])
    return hits


def test_no_new_direct_indexing_of_window_gate():
    """可执行代码里不许直接索引 `WINDOW_GATE`，必须走 `window_gate_enabled()`。

    ★ 这是防止地雷复活的守卫：照抄 `WINDOW_GATE.get(plan.kind, True)`
      就是本 bug 的再来一次。`Plan.kind` 是变体名，查不到 → 默认受闸。

    豁免：常量定义处（必然出现）、以及**刻意操作这个常量**的标定脚本。
    """
    allowed = {
        os.path.join("ai_trader", "trading", "pending_plan.py"),   # 定义处
        os.path.join("tools", "calibrate_wicks_gate.py"),          # 刻意改常量做标定
        os.path.join("tools", "bt_zero_context.py"),               # 临时置 True 做集合对比
        os.path.join("tools", "bt_zero_placebo.py"),               # 有兼容回退分支
    }
    hits = []
    for dirpath, dirnames, filenames in os.walk(_ROOT):
        dirnames[:] = [d for d in dirnames
                       if d not in (".git", ".venv", "node_modules",
                                    "__pycache__", "docs")]
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, _ROOT)
            if rel in allowed:
                continue
            try:
                lines = _gate_index_sites(full)
            except (tokenize.TokenError, SyntaxError):
                continue
            for ln in lines:
                hits.append("%s:%d" % (rel, ln))
    assert not hits, ("直接索引 WINDOW_GATE 会丢掉基准/镜像归一化，"
                      "请改用 window_gate_enabled()：\n" + "\n".join(hits))


def test_detect_loop_uses_the_entry_point():
    """检测循环必须走入口函数，不许直接查表。"""
    src = io.open(os.path.join(_ROOT, "ai_trader", "trading",
                              "pending_plan.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.append(node.func.id)
    assert "window_gate_enabled" in calls, \
        "detect_all 没有走 window_gate_enabled()（ZERO-8 的地雷会复活）"
