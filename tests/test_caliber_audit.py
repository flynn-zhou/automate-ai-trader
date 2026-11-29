# -*- coding: utf-8 -*-
"""门禁：回测工具的口径一致性（把 `tools/diag_caliber_audit.py` 钉进 CI）。

为什么要有这个文件
------------------
本项目已经因为「回测口径与生产不一致」吃过三次亏，**三次都不报错**，
只是安静地给出好看或难看的数字：

  ① C 批：`bt_wicks_ab` 传裸 `PendingParams()` → `max_stop_pct=0`
     → 止损静默落回振幅规则。三引线 −0.716R vs 修正后 −0.046R，**15 倍**。
     那个错数字还被写进 `test_vol_gate_rule.py` 当权威。

  ② 本轮：`settle` 用 `plan.bar_index` 索引 5m 序列，而倒V/EMA 是 15m
     下标 → 起点提前 2~15 小时 → 前视偏差。倒V +299R（胜率 100%）
     → 修正后 −10.87R。

  ③ 本轮：`settle` 把费种写死 `"LIMIT"`，而紧邻注释已经写明
     「换成 STOP 入场的形态实际是 0.0010，写死会系统性低估成本」
     —— 注释描述了修复，代码没做。

三次的共同形状是**同一判定两个来源**。人会忘，所以要机器每次跑测试时看一眼。

四条检查
--------
  C1 起点定位  不许用 `plan.bar_index` 当序列下标（属 plan.bar_space 那条
               序列，换序列就漂）。必须按 `bar_ts`/`claim_ts` 定位。
  C2 费种      不许把 "LIMIT"/"STOP" 写死进 fee 调用，必须跟 order_type 走。
  C3 参数来源  不许裸建 `PendingParams()`（max_stop_pct=0 会静默落回振幅规则）。
  C4 单一实现  不许自己重写扫描/结算循环，必须复用 bt_wicks_ab.scan/settle。

豁免
----
确实无法避免的地方，在**代码那一行**写：

    # caliber-allow: C3 <必须说明理由>

理由为空视为无效豁免（等于没写）。不设集中的白名单文件 —— 集中的白名单
改代码的人看不见，等于"眼不见为净"。

★ 已经用掉的豁免（全部带实测证据，不是"先免了再说"）：
  · bt_params.py      算不出生产 max_stop_pct 时的显式降级（会打印警告）
  · bt_engulf_ab.py   反包K 止损走 `engulf.tranche_prices`（结构性），
                      `max_stop_pct` 在 engulf.py 里出现 0 次；
                      实测两口径 n=90 / +10.36R / 止损距完全一致
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from diag_caliber_audit import SCOPE, audit      # noqa: E402

TOOLS = os.path.join(ROOT, "tools")


def _violations():
    out = []
    for name in SCOPE:
        path = os.path.join(TOOLS, name)
        if not os.path.exists(path):
            out.append((name, "C0", 0, "文件不存在（SCOPE 过期？）"))
            continue
        hits = audit(path)
        for cid, items in hits.items():
            for lineno, snip in items:
                out.append((name, cid, lineno, snip))
    return out


def test_所有在用的回测工具口径一致():
    """★ 门禁本体。失败信息要直接告诉人「哪一行、什么口径问题」。"""
    bad = _violations()
    if bad:
        lines = ["%s [%s] L%s  %s" % (n, c, ln or "-", s) for n, c, ln, s in bad]
        pytest.fail(
            "回测口径与生产不一致（会导致结论建立在错的数字上）：\n  "
            + "\n  ".join(lines)
            + "\n\n修法见 tools/diag_caliber_audit.py 的 C1~C4 说明；"
              "确实无法避免时在该行写 `# caliber-allow: C<编号> 理由`。")


def test_审计范围覆盖仍在使用的关键工具():
    """防止有人为了让门禁变绿，把工具从 SCOPE 里悄悄删掉。"""
    must = {
        "bt_wicks_ab.py",       # settle/scan 的唯一定义处
        "bt_params.py",         # 参数的唯一来源
        "bt_engulf_ab.py",      # 反包K，ERM 样本的一半
        "bt_erm_study.py",      # ERM 标定
        "rehearse_windowed_shapes.py",   # 窗口类形态演练
        "bt_lev_ab.py",         # 杠杆 A/B
    }
    missing = must - set(SCOPE)
    assert not missing, "自检范围漏了关键工具：%s" % (sorted(missing),)


def test_settle_的起点按时间戳而不是_bar_index():
    """C1 的具体落地：这是本轮真出过事的那一处，单独再钉一遍。"""
    import bt_wicks_ab as W
    src = __import__("inspect").getsource(W.settle)
    assert "_start_index(bars, plan)" in src, "settle 没用时间戳定位起点"
    code = src.replace("不用 `plan.bar_index`", "")
    assert "bar_index" not in code, "settle 又用 bar_index 定位起点了"


def test_贸易工具不得自己重写扫描循环():
    """C4：新工具必须复用 bt_wicks_ab.scan，否则同一判定两个来源。"""
    import re
    offenders = []
    for name in SCOPE:
        if name in ("bt_wicks_ab.py", "bt_erm_study.py",
                    "bt_engulf.py", "bt_engulf4.py", "mut_engulf.py",
                    "rehearse_windowed_shapes.py"):
            # 这些是**定义方**或历史独立工具（各自结算自己的形态），
            # 不在「应复用 scan」的范围内：scan 只覆盖 pending_plan 探测器。
            continue
        path = os.path.join(TOOLS, name)
        if not os.path.exists(path):
            continue
        src = open(path, encoding="utf-8").read()
        if re.search(r"DETECTORS\[", src) and \
                re.search(r"for\s+\w+\s+in\s+range\(1,\s*len\(", src):
            offenders.append(name)
    assert not offenders, (
        "这些工具自己重写了扫描循环，应复用 bt_wicks_ab.scan(kind=..., params=...)：%s"
        % (offenders,))
