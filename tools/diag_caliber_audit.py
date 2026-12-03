# -*- coding: utf-8 -*-
"""口径自检：回测工具的输出，到底跟生产是不是同一个口径？

为什么要有这个工具
------------------
本项目已经因为「回测口径与生产不一致」吃过三次亏，三次都**不报错**，
只是安静地给出好看或难看的数字：

  ① C 批：`bt_wicks_ab` 传裸 `PendingParams()` → `max_stop_pct=0`
     → 止损静默落回振幅规则 → 仓位被放大 10 倍以上。
     三引线 −0.716R vs 修正后 −0.046R，**差 15 倍**。
     而那个错数字还被写进测试当权威。

  ② 本轮：`settle` 用 `plan.bar_index` 索引 5m 序列，而倒V/EMA 的
     bar_index 是 15m 下标 → 起点提前 2~15 小时 → 拿**信号之前**的行情
     判成交/止盈。倒V +299R（均 +2.82、胜率 100%）→ 修正后 −10.87R。

  ③ 本轮：`settle` 把费种写死 `"LIMIT"`，而紧邻注释已经写明
     「换成 STOP 入场的形态实际是 0.0010，写死会系统性低估成本」
     —— 注释描述了修复，代码没做。

三次的共同形状：**同一判定两个来源**。所以自检不查"策略对不对"，
只查这四条**可机械判定**的口径一致性。

四条检查
--------
  C1 起点定位  不许用 `plan.bar_index` 当序列下标（它属于 plan.bar_space
              那条序列，换序列就漂）。必须按 `bar_ts`/`claim_ts` 定位。
  C2 费种      不许把 "LIMIT"/"STOP" 写死进 fee 调用；必须跟 order_type 走。
  C3 参数来源  不许裸建 `PendingParams()`（max_stop_pct=0 会静默落回振幅
              规则）；必须走 `bt_params.prod_pending_params()`。
  C4 单一实现  不许自己重写扫描/结算循环；必须复用 `bt_wicks_ab.scan/settle`。

用法
----
    python tools/diag_caliber_audit.py            # 全部范围内工具
    python tools/diag_caliber_audit.py -v         # 连通过项的证据也打出来
    python tools/diag_caliber_audit.py --file tools/bt_engulf_ab.py

退出码：有违规 = 1（方便当门禁用）。
"""
from __future__ import annotations

import argparse
import ast
import io
import os
import re
import sys
import tokenize

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, "tools")

#: 自检范围：仍在使用（11-26 之后有改动）且引用生产挂单口径的工具。
#: 不是全目录 300 个脚本 —— 一次性研究脚本不在决策链上，纳入只会淹没信号。
SCOPE = [
    "bt_params.py",            # 参数的唯一来源本身
    "bt_wicks_ab.py",          # 三引线回测 + settle/scan 的唯一定义处
    "bt_engulf_ab.py",         # 反包K A/B
    "bt_engulf.py",
    "bt_engulf4.py",
    "bt_erm_study.py",         # ERM 标定（三引线 + 反包K 大样本）
    "bt_erm_redesign.py",      # ERM 规则族对照
    "bt_erm.py",
    "bt_lev_ab.py",            # 杠杆 A/B
    "bt_48h.py",
    "calibrate_vol_gate.py",
    "calibrate_vol_gate2.py",
    "calibrate_wicks_gate.py",
    "rehearse_windowed_shapes.py",
    "erm_barrier_probe.py",
    "erm_mfe_probe.py",
    "bt_snr.py",               # SnR 吞没位 S1 频次（漏斗必须与 scan() 对账）
    "bt_zero_decomp.py",       # 三形态毛/费/净（起点必须 bisect，禁 .get(,0) 退化）
    "bt_zero_context.py",      # 背景闸 A/B（复用 decomp 的结算与统计，不自带一套）
    "bt_zero_placebo.py",      # 三形态安慰剂与消融（四组必须同一套结算，禁旁路）
    "bt_gline_ab.py",          # 守卫线口径 A/B（同数据只换常量，必须转调生产函数）
    "bt_three_push.py",        # 带量三推（先到先算的屏障结算，禁单边最大值）
    "bt_push_reversal.py",     # 区间突破口径三推（必须转调取数与结算）
    "mut_engulf.py",
]

#: 允许的解释性文件（诊断工具本来就要复现错误行为来做对照）。
#: 每条都必须写理由 —— 白名单不能是"眼不见为净"。
ALLOW = {
    "diag_settle_ab.py": "A/B 里故意保留 bar_index+1 作为旧版对照",
    "diag_settle_clock.py": "诊断工具，就是要遍历并报告 bar_index 的错位",
}


def code_only_lines(src: str):
    """返回**逐行**的纯代码文本（去掉注释与字符串，保留行号）。

    ★ 必须逐行，不能整篇拼成一行再匹配：那样拿到的是错误行号，
      而且 docstring 里的说明会被当成违规代码。
      第一版就是这么错的 —— `bt_params.py` 的 `fee_rate(...="LIMIT")`
      是**函数默认值**、`PendingParams()` 出现在**解释性 docstring** 里，
      都被报成违规。假阳性会让这个工具失去可信度，比不做还糟。

    修好之后的 `settle` docstring 里**必须**提到 `bar_index`
    （解释为什么不用它），所以剥字符串是硬性要求。
    """
    lines = src.splitlines()
    out = [""] * len(lines)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING,
                            tokenize.NL, tokenize.NEWLINE,
                            tokenize.INDENT, tokenize.DEDENT):
                continue
            (srow, _scol), (erow, _ecol) = tok.start, tok.end
            if srow != erow:
                continue                      # 跨行 token（多行字符串）直接跳过
            if 1 <= srow <= len(out):
                out[srow - 1] += tok.string
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return lines
    return out


CHECKS = {
    "C1": ("起点定位不用 bar_index", [
        re.compile(r"\[[^\]\n]{0,60}bar_index[^\]\n]{0,60}\]"),
        re.compile(r"=\s*int\([^)\n]{0,40}bar_index[^)\n]{0,40}\)\s*\)?\s*\+"),
        re.compile(r"range\([^)\n]{0,40}bar_index"),
    ]),
    "C2": ("费种跟 order_type", [
        re.compile(r"fee_r\([^)\n]{0,80}[\"'](LIMIT|STOP)[\"']"),
        re.compile(r"fee_rate\([^)\n]{0,80}[\"'](LIMIT|STOP)[\"']"),
    ]),
    "C3": ("参数来自生产来源", [
        re.compile(r"PendingParams\(\s*\)"),
    ]),
    "C4": ("不重写扫描/结算", [
        re.compile(r"DETECTORS\["),
        re.compile(r"for\s+\w+\s+in\s+range\(1,\s*len\("),
        re.compile(r"<=\s*stop\b"),
    ]),
}


def audit(path: str):
    """返回 {check_id: [(lineno, snippet), ...]}

    ★ 用 AST 判定 C1/C2/C3，不用正则。
      正则分不清「把 LIMIT 写死进调用」和「函数默认值就是 LIMIT」——
      `bt_params.fee_rate(entry_type="LIMIT")` 是**定义**，不是违规；
      AST 只看 Call 的实参，天然区分开。
    """
    src = io.open(path, encoding="utf-8", errors="replace").read()
    hits = {k: [] for k in CHECKS}
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        hits["C1"].append((exc.lineno or 0, "无法解析：%s" % exc.msg))
        return hits

    def seg(node):
        return (ast.get_source_segment(src, node) or "").replace("\n", " ")[:96]

    def add(cid, node, note=""):
        hits[cid].append((getattr(node, "lineno", 0), (note or seg(node)).strip()))

    for node in ast.walk(tree):
        # ---------------- C1：起点定位不许用 bar_index -------------
        if isinstance(node, ast.Subscript):
            if "bar_index" in (ast.get_source_segment(src, node.slice) or ""):
                add("C1", node)
        elif isinstance(node, ast.Call):
            fn = getattr(node.func, "id", "") or getattr(node.func, "attr", "")
            if fn == "range" and "bar_index" in seg(node):
                add("C1", node)
            # ---------------- C2：费种不许写死 ----------------
            if fn in ("fee_r", "fee_rate"):
                bad = None
                for kw in node.keywords:
                    if kw.arg in ("entry_type", "entry") and \
                            isinstance(kw.value, ast.Constant) and \
                            isinstance(kw.value.value, str):
                        bad = kw.value.value
                if len(node.args) >= 3 and isinstance(node.args[2], ast.Constant) \
                        and isinstance(node.args[2].value, str):
                    bad = node.args[2].value
                if bad:
                    add("C2", node, "%s —— 费种写死成 %r" % (seg(node), bad))
            # ---------------- C3：不许裸建 PendingParams ----------------
            if fn == "PendingParams" and not node.args and not node.keywords:
                add("C3", node)
        # ---------------- C1：start = int(plan.bar_index) + 1 -------------
        elif isinstance(node, ast.Assign):
            rhs = ast.get_source_segment(src, node.value) or ""
            if "bar_index" in rhs and ("int(" in rhs or "+" in rhs):
                add("C1", node)

    # ---------------- C4：不许重写扫描/结算循环 ----------------
    code_all = "\n".join(code_only_lines(src))
    has_det = bool(re.search(r"DETECTORS\[", code_all))
    has_loop = bool(re.search(r"for\s+\w+\s+in\s+range\(1,\s*len\(", code_all))
    has_stop = bool(re.search(r"<=\s*stop\b", code_all))
    if has_det and has_loop:
        hits["C4"].append((0, "自建扫描循环（应复用 bt_wicks_ab.scan）"))
    if has_stop and has_loop:
        hits["C4"].append((0, "自建结算逻辑（应复用 bt_wicks_ab.settle）"))

    # ---------------- 行内豁免：`# caliber-allow: C3 理由 ----------------
    # ★ 豁免必须写在**代码旁边并带理由**，不设全局白名单文件：
    #   白名单集中在一处，改代码的人看不到，等于"眼不见为净"。
    #   语法：`# caliber-allow: C3 算不出生产参数时的显式降级`
    for lineno, line in enumerate(src.splitlines(), 1):
        m = re.search(r"#\s*caliber-allow:\s*([A-Z0-9, ]+?)\s+(.+)$", line)
        if not m:
            continue
        ids = [x.strip() for x in m.group(1).split(",") if x.strip()]
        reason = m.group(2).strip()
        if not reason:
            continue
        for cid in ids:
            if cid in hits:
                hits[cid] = [(ln, s) for (ln, s) in hits[cid] if ln != lineno]
    return hits


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--file", default="")
    args = ap.parse_args(argv)

    files = [args.file] if args.file else SCOPE
    bad_total = 0
    clean = []
    print("口径自检 —— %d 个仍在使用的回测工具" % len(files))
    print("=" * 96)
    for name in files:
        path = name if os.path.isabs(name) else os.path.join(TOOLS, os.path.basename(name))
        if not os.path.exists(path):
            print("  %-32s  [缺失]" % os.path.basename(name))
            continue
        hits = audit(path)
        short = os.path.basename(path)
        problems = {k: v for k, v in hits.items() if v}
        if short in ALLOW and problems:
            print("  %-32s  白名单：%s" % (short, ALLOW[short]))
            continue
        if not problems:
            clean.append(short)
            if args.verbose:
                print("  %-32s  ✅ 四项全过" % short)
            continue
        bad_total += len(problems)
        print("  %-32s  ❌" % short)
        for cid in sorted(problems):
            label = CHECKS[cid][0]
            print("      [%s %s]" % (cid, label))
            for lineno, snip in problems[cid][:4]:
                loc = ("L%d" % lineno) if lineno else "  -"
                print("        %-6s %s" % (loc, snip))
    print("=" * 96)
    print("通过 %d 个 / 有违规 %d 项" % (len(clean), bad_total))
    return 1 if bad_total else 0


if __name__ == "__main__":
    raise SystemExit(main())
