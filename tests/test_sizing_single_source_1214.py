# -*- coding: utf-8 -*-
"""仓位口径**唯一真源**的守门测试（2026-12-14）。

## 为什么要有这个文件

用户原话：

    「其实这些值我都改了无数次了，总是发现没清干净，极有可能是配置了一份，
      别的地方又配了一份，又多个来源，你把这个解决下！」

改动前这几个数在**四处**各写一份（config / settings.DEFAULTS /
sizing.SizingConfig / 数据库），最小止损还额外有三份（0.40 / 0.21 / 0.21）。
每一处漏改的症状都一样：**页面显示 A、实际按 B 下单，而且不报错。**

★★ 2026-12-14 用户第二次裁决（本次改动的由来）：

    「DEFAULT_MIN_STOP_PCT 从全系统删除！！！！」
    「20%÷0.8% 是什么鬼？25x 一看就是错的，风险定杠杆去哪儿了？」

  最小止损（0.8%）**不是被改成 0，而是整个概念被删除**：它把 0.21%~0.79%
  的结构止损全部顶平，于是每笔止损恒等于 0.8%、杠杆恒等于 25x —— 杠杆
  退化成常数，「风险定仓」名存实亡。所以本文件现在钉三件事：

  1. 剩下的**三个数**（本金 / 单笔风险% / 杠杆上限）只在
     `ai_trader/trading/constants.py` 定义一次，其余位置全部 import；
  2. `ai_trader/` 下**任何**口径名（capital / paper_balance / risk_pct /
     max_leverage / leverage）都不许再出现正数数字字面量 —— AST 扫，不靠人眼；
  3. ★ **`min_stop_pct` 这个字符串在整个 `ai_trader/` 下必须 0 命中**
     （连注释里都不许写，与 `AI_RISK_PCT` 同级钉死）—— 这样「下一次又被谁
     加回来」会立刻变红，而不是等它又把杠杆顶成常数。

## 为什么不会误报

  · **只认 AST 里的形状，不认文本**：注释和文档里写 `0.8%` / `22x`
    不会被当成默认值（本仓库在 `test_no_hard_leverage_cap.py` 上踩过
    「文本匹配被注释骗到」的坑）。
  · **只查口径位置**：dataclass 字段默认值、函数默认参数、模块/类级赋值。
    函数体里 `entry * 0.8 / 100` 这种计算不会被扫到。
  · **`0.0` 例外**：`0.0` 在本仓库一律是「未设置/不启用」的哨兵
    （例如 `risk.Plan.leverage=0.0` 表示「还没算」），不是一个口径值。
    **正数的口径字面量一个都不许有。**
  · **白名单只有真源自己**。`tests/`、`docs/`、`reports/` 不在扫描范围内 ——
    测试里必须能写死期望值，否则断言就没有基准。
"""
from __future__ import annotations

import ast
import io
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AI_ROOT = os.path.join(ROOT, "ai_trader")
SOURCE = os.path.join(AI_ROOT, "trading", "constants.py")

#: 用户 2026-12-14 裁定的**三个**目标值。
#:
#: ★ `min_stop_pct` 曾经是第四项，它已被**删除**（不是改成 0）——
#:   理由见文件头。它的消失由下面 `test_最小止损下限_已全系统清除` 钉住。
TARGETS = {
    "capital": 100.0,        # 本金 U
    "risk_pct": 20.0,        # 单笔风险 %（不是 U）
    "max_leverage": 90.0,    # 杠杆上限（2026-12-14 定稿 90X，全系统共用）
}

#: 这些名字的默认值就是「口径」，不许以数字字面量出现。
KNOB_NAMES = ("capital", "paper_balance", "risk_pct", "max_leverage", "leverage")

#: 名字里带这些词、且值恰好等于某个目标值的模块级常量 = 又配了一份。
KNOB_NAME_PAT = re.compile(r"(?i)(risk|lever|stop|capital|balance|margin)")

#: ★ 「值恰好等于某个目标值」是**启发式**，会有巧合。这里逐个登记，并写清理由。
#:   DEFAULT_MARGIN_CAP_PCT = 90.0 是「单笔保证金上限占本金 90%」，
#:   与杠杆上限 90X 数值相同纯属巧合（一个是百分比、一个是倍数）。
_VALUE_COLLISION_EXEMPT = {
    "DEFAULT_MARGIN_CAP_PCT": "保证金上限 90%（占本金），与杠杆上限 90X 数值巧合",
}

#: 0.0 = 「未设置/不启用」哨兵，不是口径（见文件头）。
_SENTINEL = 0.0


# --------------------------------------------------------------- 扫描工具
def _py_files(root=AI_ROOT):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                yield os.path.join(dirpath, fn)


def _rel(path):
    return os.path.relpath(path, ROOT).replace("\\", "/")


def _is_number(node):
    return (isinstance(node, ast.Constant)
            and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool))


def _knob_literals(tree):
    """一个文件里所有「口径位置上的正数字面量」。返回 [(行号, 描述)]。"""
    found = []

    def _hit(node, where):
        if _is_number(node) and float(node.value) != _SENTINEL:
            found.append((node.lineno, "%s = %r" % (where, node.value)))

    target_values = set(float(v) for v in TARGETS.values())
    for node in ast.walk(tree):
        # 1) 函数/方法的默认参数（位置参数 + 关键字参数）
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            pos = [a.arg for a in args.args]
            paired = (pos[len(pos) - len(args.defaults):]
                      if args.defaults else [])
            for name, default in zip(paired, args.defaults):
                if name in KNOB_NAMES:
                    _hit(default, "%s(%s=...)" % (node.name, name))
            for name, default in zip([a.arg for a in args.kwonlyargs],
                                     args.kw_defaults):
                if default is not None and name in KNOB_NAMES:
                    _hit(default, "%s(%s=...)" % (node.name, name))
        # 2) dataclass 字段 / 模块级标注赋值： x: float = 1.0
        elif isinstance(node, ast.AnnAssign):
            tgt = node.target
            if (isinstance(tgt, ast.Name) and tgt.id in KNOB_NAMES
                    and node.value is not None):
                _hit(node.value, "%s: ... = ..." % tgt.id)
        # 3) 普通赋值： x = 1.0 / CAP_RISK = 20.0
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if not isinstance(tgt, ast.Name):
                    continue
                if tgt.id in KNOB_NAMES:
                    _hit(node.value, tgt.id)
                elif (KNOB_NAME_PAT.search(tgt.id) and _is_number(node.value)
                      and float(node.value.value) in target_values
                      and tgt.id not in _VALUE_COLLISION_EXEMPT):
                    found.append((node.lineno,
                                  "%s = %r（与目标值重复）"
                                  % (tgt.id, node.value.value)))
    return found


def _scan_knob_literals(skip=(SOURCE,)):
    """扫描 ai_trader/ 下所有口径位置的字面量，返回违规列表。"""
    skip = set(os.path.abspath(p) for p in skip)
    bad = []
    for path in _py_files():
        if os.path.abspath(path) in skip:
            continue
        src = io.open(path, encoding="utf-8").read()
        for lineno, desc in _knob_literals(ast.parse(src, filename=path)):
            bad.append("%s:%d  %s" % (_rel(path), lineno, desc))
    return bad


def _defaults_dict_literals():
    """settings.DEFAULTS 的 dict 值里有没有数字字面量。"""
    path = os.path.join(AI_ROOT, "settings.py")
    tree = ast.parse(io.open(path, encoding="utf-8").read())
    bad = []
    seen = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "DEFAULTS"
                   for t in node.targets):
            continue
        seen = True
        for key, value in zip(node.value.keys, node.value.values):
            if _is_number(value) and float(value.value) != _SENTINEL:
                bad.append("settings.py:%d  DEFAULTS[%s] = %r"
                           % (value.lineno, getattr(key, "id", "?"),
                              value.value))
    assert seen, "settings.py 里找不到 DEFAULTS 的赋值"
    return bad


def _env_names_matching(pattern):
    """os.environ.get(...) / os.getenv(...) 里读到的、匹配 pattern 的变量名。"""

    def _is_env_call(n):
        f = n.func
        if isinstance(f, ast.Attribute):
            if (f.attr == "get" and isinstance(f.value, ast.Attribute)
                    and f.value.attr == "environ"):
                return True
            if f.attr == "getenv":
                return True
        return False

    names = {}
    for path in _py_files():
        src = io.open(path, encoding="utf-8").read()
        for node in ast.walk(ast.parse(src, filename=path)):
            if isinstance(node, ast.Call) and _is_env_call(node) and node.args:
                a0 = node.args[0]
                if (isinstance(a0, ast.Constant) and isinstance(a0.value, str)
                        and pattern.search(a0.value)):
                    names[a0.value] = "%s:%d" % (_rel(path), node.lineno)
    return names


# ------------------------------------------------------------- 1. 目标值
def test_真源常量就是用户裁定的三个值():
    from ai_trader.trading import constants as C

    assert C.DEFAULT_CAPITAL_U == TARGETS["capital"]
    assert C.DEFAULT_RISK_PCT == TARGETS["risk_pct"]
    assert C.DEFAULT_MAX_LEVERAGE == TARGETS["max_leverage"]
    # ★ 最小止损这个常量**必须不存在** —— 不是设为 0、不是设为 None，
    #   而是在真源里连名字都没有（用户 2026-12-14 裁决）。
    assert not hasattr(C, "DEFAULT_MIN_STOP_PCT"), (
        "constants 里又出现了最小止损常量 —— 用户 2026-12-14 裁决已删除该概念")


def test_TradingCfg_默认值引用真源():
    from ai_trader.config import TradingCfg

    c = TradingCfg()
    assert c.paper_balance == TARGETS["capital"]
    assert c.risk_pct == TARGETS["risk_pct"]
    assert c.max_leverage == TARGETS["max_leverage"]
    assert not hasattr(c, "min_stop_pct"), (
        "TradingCfg 上又有 min_stop_pct 了 —— 用户 2026-12-14 裁决已删除该概念")


def test_settings_DEFAULTS_引用真源():
    from ai_trader.settings import DEFAULTS, K_CAPITAL, K_LEVERAGE, K_RISK

    assert DEFAULTS[K_CAPITAL] == TARGETS["capital"]
    assert DEFAULTS[K_RISK] == TARGETS["risk_pct"]
    assert DEFAULTS[K_LEVERAGE] == TARGETS["max_leverage"]


def test_SizingConfig_默认值引用真源():
    from ai_trader.trading.sizing import SizingConfig

    c = SizingConfig()
    assert c.capital == TARGETS["capital"]
    assert c.risk_pct == TARGETS["risk_pct"]
    assert c.leverage == TARGETS["max_leverage"]


def test_三处默认值完全相等_且等于目标值():
    """★ 这条是「唯一真源」的核心断言：一次把三处绑在一起。"""
    from ai_trader.config import TradingCfg
    from ai_trader.settings import DEFAULTS, K_CAPITAL, K_LEVERAGE, K_RISK
    from ai_trader.trading import constants as C
    from ai_trader.trading.sizing import SizingConfig

    t, s, z = TradingCfg(), DEFAULTS, SizingConfig()
    groups = [
        ("capital", t.paper_balance, s[K_CAPITAL], z.capital,
         C.DEFAULT_CAPITAL_U, TARGETS["capital"]),
        ("risk_pct", t.risk_pct, s[K_RISK], z.risk_pct,
         C.DEFAULT_RISK_PCT, TARGETS["risk_pct"]),
        ("max_leverage", t.max_leverage, s[K_LEVERAGE], z.leverage,
         C.DEFAULT_MAX_LEVERAGE, TARGETS["max_leverage"]),
        # ★ min_stop_pct 曾经是这组里的一项；概念删除后它连字段都不存在，
        #   所以这里没有可比的四份副本 —— 它的「不存在」由
        #   test_最小止损下限_已全系统清除 与 test_最小止损概念已从全系统删除 钉。
    ]
    for name, *vals in groups:
        assert len(set(float(v) for v in vals)) == 1, (
            "%s 的来源分叉了：TradingCfg=%r / settings.DEFAULTS=%r / "
            "SizingConfig=%r / constants=%r / 目标=%r" % ((name,) + tuple(vals)))


def test_空库回落值也来自真源(tmp_path):
    """库空 == 首次启动，SettingsStore.sizing() 必须落到同一组数。"""
    from ai_trader.settings import (K_CAPITAL, K_LEVERAGE, K_RISK,
                                    SettingsStore)

    with SettingsStore(str(tmp_path / "s.db")) as st:
        s = st.sizing()
    assert s[K_CAPITAL] == TARGETS["capital"]
    assert s[K_RISK] == TARGETS["risk_pct"]
    assert s[K_LEVERAGE] == TARGETS["max_leverage"]


def test_最小止损概念已从全系统删除():
    """★ 本用例原来叫 `test_最小止损只有一个数`，断言四处下限同源同值。

    用户 2026-12-14 裁决「DEFAULT_MIN_STOP_PCT 从全系统删除！！！！」之后，
    正确的状态不再是「四处取值一致」，而是**四处都不再存在这个字段**。
    留一个「最小值」的旋钮，等于允许它再次把结构止损顶平、让杠杆退化成常数。
    """
    import inspect

    from ai_trader.trading import chan_pb_long
    from ai_trader.trading.multipin import Params as MultipinParams
    from ai_trader.trading.multipin_plan import MpinParams, resolve_stop

    for label, obj in (("multipin.Params", MultipinParams()),
                       ("MpinParams", MpinParams()),
                       ("chan_pb_long.production_params()",
                        chan_pb_long.production_params())):
        assert not hasattr(obj, "min_stop_pct"), (
            "%s 上还有 min_stop_pct 字段 —— 2026-12-14 裁决已删除该概念"
            % label)

    # 受伤最重的是 resolve_stop：它的 min_stop_pct 参数把结构止损顶平了
    params = list(inspect.signature(resolve_stop).parameters)
    assert "min_stop_pct" not in params, (
        "resolve_stop() 又把最小止损参数加回来了：%r" % (params,))


def test_最小止损下限_已全系统清除():
    """★★ 与 `test_AI_RISK_PCT_已全系统清除` 同级钉死：`ai_trader/` 下 0 命中。

    这是本次裁决**最重要的一产出**：不是「现在删干净了」，而是
    「下次谁再把它加回来，这条立刻变红」。扫描连注释一起看 ——
    注释里留一句「这里有个最小止损」就足够让下一个人重新把它接上。
    """
    banned = ("min_stop_pct", "DEFAULT_MIN_STOP_PCT")
    hits = []
    # ★ 不只 .py：页面的 .json/.html 也会把这个参数泄回读者眼前
    #   （strategy_doc_more.json 里就曾有一行「最小止损 min_stop_pct: P-MINSTOP」）。
    for path in _py_files():
        src = io.open(path, encoding="utf-8").read()
        for i, line in enumerate(src.split("\n"), 1):
            for token in banned:
                if token in line:
                    hits.append("%s:%d  %s" % (_rel(path), i, line.strip()))
                    break
    assert not hits, (
        "最小止损又被加回 ai_trader/ 了（本次裁决要求全系统 0 命中）：\n  %s\n"
        "★ 止损距离只由结构决定（近 N 根最大单根振幅 / 上一次买点极值 / "
        "通道位，取最远），杠杆 = 单笔风险 ÷ 止损距离，逐笔算出。"
        % "\n  ".join(hits))

    # 同样的名字在页面模板 / 数据文件里也不许出现
    doc_hits = []
    for dirpath, dirnames, filenames in os.walk(AI_ROOT):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in sorted(filenames):
            if not fn.endswith((".json", ".html", ".js")):
                continue
            path = os.path.join(dirpath, fn)
            src = io.open(path, encoding="utf-8").read()
            for i, line in enumerate(src.split("\n"), 1):
                for token in banned:
                    if token in line:
                        doc_hits.append("%s:%d  %s"
                                        % (_rel(path), i, line.strip()[:120]))
                        break
    assert not doc_hits, (
        "页面/数据文件里还挂着最小止损（用户裁决要求页面不许再显示这个参数）：\n  %s"
        % "\n  ".join(doc_hits))

    # 反证：扫描器不是空转 —— 它必须真的能看见 ai_trader/ 下的文件
    assert any(_rel(p).endswith("trading/constants.py") for p in _py_files())


# --------------------------------------------- 2. 字面量只许出现在真源
def test_ai_trader下没有第二处口径字面量():
    """★ 本次最重要的产出：防「下次又配一份」。

    扫 ai_trader/ 全部 .py（除真源自己），任何口径位置上的正数字面量都算
    违规 —— 不管它写的是 20.0、50.0 还是 22.0，只要是写死的数就拦。
    """
    bad = _scan_knob_literals()
    assert not bad, (
        "仓位口径又出现第二份字面量（唯一真源是 %s）：\n  %s\n"
        "改值只能改真源；其余位置必须 import 常量。"
        % (_rel(SOURCE), "\n  ".join(bad)))


def test_扫描器不是空转_真源自己会被扫出来():
    """反证：不排除真源时，扫描器必须能扫出那四个常量。

    没有这条，上面那条可能因为「扫描器根本没工作」而永远绿。
    """
    hits = _knob_literals(ast.parse(io.open(SOURCE, encoding="utf-8").read()))
    names = " ".join(desc for _ln, desc in hits)
    for wanted in ("DEFAULT_CAPITAL_U", "DEFAULT_RISK_PCT",
                   "DEFAULT_MAX_LEVERAGE"):
        assert wanted in names, (
            "扫描器连真源里的 %s 都没扫到 —— 它是空转的，"
            "「没有第二处字面量」那条等于没有保护" % wanted)


def test_settings_DEFAULTS_里没有数字字面量():
    bad = _defaults_dict_literals()
    assert not bad, (
        "settings.DEFAULTS 又在写字面量了（必须从 constants 组装）：\n  %s"
        % "\n  ".join(bad))


# ------------------------------------------------- 3. 环境变量不许覆盖
def test_AI_RISK_PCT_已全系统清除():
    """旧注释里的 AI_RISK_PCT 从来没被读过，却让人以为它能覆盖风险值。"""
    hits = []
    for path in _py_files():
        src = io.open(path, encoding="utf-8").read()
        for i, line in enumerate(src.split("\n"), 1):
            if "AI_RISK_PCT" in line:
                hits.append("%s:%d  %s" % (_rel(path), i, line.strip()))
    assert not hits, (
        "AI_RISK_PCT 还在 ai_trader/ 里出现：\n  %s\n"
        "风险值只有一个来源：sizing.risk_pct（DB/配置页），"
        "代码不读任何环境变量覆盖它。" % "\n  ".join(hits))


def test_没有环境变量能覆盖风险_杠杆_止损():
    """读 env 的口径名只允许 AI_PAPER_BALANCE（首次播种用，见 config.load）。

    ★ 宽口径：名字里带 risk / lever / stop / margin / capital / balance 的
      任何 os.environ.get 都会被列出来，所以将来有人加一个 AI_RISK_PCT
      或 AI_MAX_LEVERAGE 会立刻变红。
    """
    names = _env_names_matching(
        re.compile(r"(?i)(risk|lever|stop|margin|capital|balance)"))
    assert set(names) == {"AI_PAPER_BALANCE"}, (
        "出现了本不该存在的 env 覆盖：%r\n"
        "★ 唯一允许的是 AI_PAPER_BALANCE（config.load 里的**首次播种**初始值，"
        "之后库是唯一权威）。风险/杠杆/止损一律只从 sizing 配置来。"
        % (names,))


def test_本金env只出现在config的播种路径上():
    names = _env_names_matching(re.compile(r"PAPER_BALANCE"))
    assert list(names) == ["AI_PAPER_BALANCE"], names
    assert names["AI_PAPER_BALANCE"].startswith("ai_trader/config.py:"), (
        "本金 env 覆盖跑到了别处：%r" % (names,))
