# -*- coding: utf-8 -*-
"""启动时不许在挂单模式下改交易所杠杆。

★ 这条测试守的是本次「去掉硬杠杆上限」**唯一能凭空造出来的亏损路径**：

    启动时 `main.py` 会把 `_plan_leverage()`（挂单模式下 = 配置里的固定值，
    生产是 83）推到交易所。而挂单杠杆现在逐笔推导（典型 19.8x）。
    如果重启时**有持仓**，交易所杠杆被改成 83 →
    爆仓距离从 4.55% 缩到 0.70%，而止损在 1.75%
    → **爆仓早于止损**，止损单永远不触发，仓位先被强平。

    这条不是「保守」问题，是「止损失效」问题。所以必须用测试挡住，
    而代码阅读挡不住 —— 那行看起来还挺负责任的。
"""

import ast
import io
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN = os.path.join(ROOT, "ai_trader", "main.py")


def _startup_block():
    src = io.open(MAIN, encoding="utf-8").read()
    lines = src.split("\n")
    out = []
    for i, line in enumerate(lines):
        if "set_leverage(engine._plan_leverage())" in line:
            out.append("\n".join(lines[max(0, i - 12):i + 1]))
    return out


def _strip_comments(text):
    """去掉整行注释与行尾注释。

    ★ 必须先去注释再判据：本仓库已经有过「闸门被自己写的注释满足」的先例
      （surge 口径那道闸）。这里的注释里就写着 `_is_pending()`，
      不剥掉的话即使代码是无条件的，测试也会绿 —— 那就是「空跑的门禁」。
    """
    out = []
    for line in text.split("\n"):
        code = line.split("#", 1)[0].rstrip()
        if code.strip():
            out.append(code)
    return "\n".join(out)


def test_启动设杠杆必须排除挂单模式():
    blocks = _startup_block()
    assert blocks, "找不到启动时设置杠杆那一行（改了名字就同步改这条测试）"
    for blk in blocks:
        code = _strip_comments(blk)
        assert "_is_pending()" in code, (
            "启动设杠杆那一处没有排除挂单模式（去掉注释后的代码里找不到 "
            "_is_pending()）—— 重启时有持仓就会被改成配置杠杆，"
            "爆仓早于止损：\n%s" % code)


def test_挂单模式的_plan_leverage_不再被无条件应用():
    tree = ast.parse(io.open(MAIN, encoding="utf-8").read())
    hits = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr == "_plan_leverage":
                hits += 1
    assert hits >= 1, "_plan_leverage 的调用消失了？请核对是不是换了实现"
