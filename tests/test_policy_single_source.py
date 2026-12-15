# -*- coding: utf-8 -*-
"""口径单一载体门禁：同一个数值不许在多个地方定义。

## 为什么需要 AST 门禁而不是「靠自觉」

2026-11-30 复盘时发现的最高频缺陷形状是「同一口径两份定义」：
改了一份、另一份还在，于是**配置改了、行为没变、不报错**。
这类错误没有任何运行时症状 —— 它只是让一个本该生效的改动静默失效。

靠 code review 抓不住（每一处单独看都对），靠自觉也抓不住（写的时候
不会想起别处还有一份）。所以用 AST 扫描把它变成一次编译期失败。

## 检查什么

对每个「口径值」（见 `POLICY_VALUES`），扫描**除 `policy.py` 之外**的
生产代码，一旦出现该数值字面量就失败。允许的例外只有两类：

1. 注释与 docstring 里的说明性数字（AST 天然不把它当字面量）；
2. `policy.py` 自己。

> ★ 这条门禁刻意**不覆盖测试**：测试需要具体数字来断言行为，
>   比如 `assert traj.activate_pts == 600.0`。
>   如果测试也被迫引用 policy 常量，那这些测试就变成
>   「拿着实现验证实现」，再也发现不了常量被改错。
"""
import ast
import glob
import os

import pytest

from ai_trader.trading import policy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 纳入门禁的生产代码范围。
#: 只收「决策链上」的模块：一次性研究脚本（tools/ 下大量脚本）不在链上，
#: 收进来只会淹没信号 —— 这条取舍与 `docs/CONVENTION-回测口径自检.md`
#: 的 C1~C4 完全同源。
#:
#: ★ 2026-11-30：把 `ai_trader/guard.py` 加进来。
#:   加之前它**逃过了**门禁 —— 而它里面正好藏着一个 `daily_loss_halt_pct = 50.0`
#:   （当日亏损闸），与新的生产边界上限是同一个概念。
#:   一条门禁的覆盖面就是它的价值边界：漏一个文件，那个文件里的口径就是法外之地。
SCOPE = [
    "ai_trader/config.py",
    "ai_trader/guard.py",
    "ai_trader/trading/*.py",
]

#: 口径名 → 数值。新增口径必须同时加到这里，否则等于没被门禁保护。
POLICY_VALUES = {
    "surge_amplitude_pts": policy.SURGE_AMPLITUDE_PTS,
    "surprise_pts": policy.SURPRISE_PTS,
    "safety_multiple": policy.SAFETY_MULTIPLE,
    "target_1_R": policy.TARGET_1_R,
    "trail_giveback": policy.TRAIL_GIVEBACK,
    "max_daily_loss_pct": policy.MAX_DAILY_LOSS_PCT,
    "max_notional_multiple": policy.MAX_NOTIONAL_MULTIPLE,
    "risk_pct_engulf": policy.RISK_PCT_ENGULF,
    "min_stop_pct_engulf": policy.ENGULF_MARGIN_FLOOR_PCT,
}

#: 这些参数名一旦在**非 policy.py** 里被赋予数值字面量，就是「第二份定义」。
#: 扫描对象是**名字**（赋值目标 / 关键字参数），不是数值本身。
#:
#: ★ 为什么不用「扫描数值字面量」：第一版就是那么写的，结果误报一片 ——
#:   `target_1_R` 的值 2.0 与代码里大量 `2.0` 撞车；
#:   `surge_amplitude_pts` 的值 600.0 还与 `max_hold_bars = 600` 撞车。
#:   值相同不代表口径相同。**按名字扫**才精确：`safety_multiple=2.5`
#:   这个写法本身就说明了意图。
GATED_NAMES = {
    "safety_multiple", "max_adds", "max_partials", "target_1_R",
    "surge_amplitude_pts", "surprise_pts", "trail_giveback",
    "trail_activate_pct", "risk_per_trade", "fee_bps",
    "max_daily_loss_pct", "max_daily_loss_u", "max_notional_multiple",
    "max_notional_ratio",
    # 反包K 的两个参数：名义上限从它们派生，所以它们也必须单源。
    # ★ 2026-12-01 之前 `min_stop_pct_engulf`（0.200% 可行性下限）
    #   **只活在 engulf.py 的注释里**，没有任何常量 —— 一个数住在文档里
    #   却决定着实盘仓位大小，这是 INV-2 点名要消灭的形状。
    "risk_pct_engulf", "min_stop_pct_engulf",
    # guard.py 里的名字（百分数口径，与 policy 的 0.60 是同一个概念）
    "daily_loss_halt_pct",
}

#: 允许出现这些定义的唯一载体。
ALLOWED_FILES = {"policy.py"}

#: 白名单：`(文件名, 口径名)` —— 这些是**刻意的库默认值**，不是第二份口径。
#:
#: `GuardConfig` 的这四个字段保留自己的默认值，理由见
#: `position_guard.GuardConfig` 的 docstring：它们是**库语义**，
#: 而 `policy.MAX_ADDS = 0 / MAX_PARTIALS = 0` 是**部署裁决**。
#: 两者混成一个，I5 的 P3 可达性探针会恒不可达（用 GuardConfig() 验证 P3 存在）。
ALLOWED_DEFAULTS = {
    ("position_guard.py", "risk_per_trade"),   # 库默认 R，引擎按 Web 配置覆盖
    ("position_guard.py", "max_adds"),         # 库默认允许加仓（部署裁决由引擎传 0）
    ("position_guard.py", "max_partials"),     # 库默认允许分批（同上）
    ("position_guard.py", "fee_bps"),          # 库默认费率，属执行成本而非裁决
}

#: 引擎里那三个「部署裁决」必须通过别名引用 policy，不许写字面量。
REQUIRED_ALIASES = ("POLICY_MAX_ADDS", "POLICY_MAX_PARTIALS",
                    "POLICY_SAFETY_MULTIPLE")


def _files():
    out = []
    for pat in SCOPE:
        out.extend(glob.glob(os.path.join(ROOT, pat)))
    return sorted(out)


def _literal(node):
    """节点是数值字面量则返回 float，否则 None。"""
    if (isinstance(node, ast.Constant)
            and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool)):
        return float(node.value)
    # 负数写成 UnaryOp(USub, Constant)
    if (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
            and isinstance(node.operand, ast.Constant)
            and isinstance(node.operand.value, (int, float))):
        return -float(node.operand.value)
    return None


def _second_definitions(path):
    """返回 [(lineno, name, value)]：同名口径在本文件被赋予数值字面量。"""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=path)
    out = []
    for node in ast.walk(tree):
        # 形式一：x = 2.5   /   x: float = 2.5
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = (node.targets if isinstance(node, ast.Assign)
                       else [node.target])
            val = _literal(node.value) if node.value is not None else None
            if val is None:
                continue
            for t in targets:
                if isinstance(t, ast.Name) and t.id in GATED_NAMES:
                    out.append((node.lineno, t.id, val))
        # 形式二：GuardConfig(safety_multiple=2.5)
        elif isinstance(node, ast.Call):
            for kw in node.keywords or ():
                if kw.arg in GATED_NAMES:
                    val = _literal(kw.value)
                    if val is not None:
                        out.append((node.lineno, kw.arg, val))
        # 形式三：dataclass 字段默认值（AnnAssign 已覆盖）
    return out


def test_口径值在别处不许写字面量():
    """AST 扫描：非 policy.py 的生产代码里**同名口径**又被赋了非零数值 = 第二份真相。

    ★ 两条刻意的豁免，都是被第一版误报逼出来的：

      1. **0 不算第二份定义**。`surprise_pts=0.0` 的意思是「这里关掉它」，
         不是「这里是它的另一个值」。第二份定义的危险在于
         「两个地方各有一个**不同的**值，改一个另一个还在」；
         显式写 0 没有这个危险。
      2. **`GuardConfig` 的库默认值**走白名单（见 `ALLOWED_DEFAULTS`）。
         库语义与部署裁决是两种东西。
    """
    offenders = []
    for path in _files():
        base = os.path.basename(path)
        if base in ALLOWED_FILES:
            continue
        for lineno, name, value in _second_definitions(path):
            if value == 0:
                continue                      # 显式关闭，不是第二份定义
            if (base, name) in ALLOWED_DEFAULTS:
                continue                      # 有意保留的库默认值
            offenders.append(
                "%s:%d 用字面量 %s 定义了 `%s` —— 请 import policy.%s"
                % (os.path.relpath(path, ROOT).replace("\\", "/"),
                   lineno, value, name, name.upper()))
    assert not offenders, (
        "同一个口径出现了第二份定义（改一处会被另一处静默覆盖）：\n  "
        + "\n  ".join(offenders))


def test_引擎必须引用策略常量而不是写字面量():
    """`max_adds` / `max_partials` / `safety_multiple` 这三项由引擎显式传。

    ★ 它们不能靠字面量扫描守（0 和 0 到处都是），所以换个角度守：
      断言引擎模块里**确实存在**这三个 policy 别名并被使用。
      有人把 `max_partials=POLICY_MAX_PARTIALS` 手滑改回 `max_partials=0`
      时，别名就没人用了 —— 这条会红。
    """
    import ai_trader.trading.engine as E

    for alias in REQUIRED_ALIASES:
        assert hasattr(E, alias), "引擎缺少策略别名 %s" % alias
    src = open(os.path.join(ROOT, "ai_trader/trading/engine.py"),
               encoding="utf-8").read()
    for alias in REQUIRED_ALIASES:
        assert ("=%s" % alias in src) or ("%s," % alias in src), (
            "引擎定义了别名 %s 却没用它 —— 很可能又写回了字面量" % alias)


def test_别名与policy不是各存一份():
    """别名必须是同一个对象/同值，不能是「抄了一份数字」。"""
    import ai_trader.trading.engine as E

    assert E.POLICY_SAFETY_MULTIPLE == policy.SAFETY_MULTIPLE
    assert E.POLICY_MAX_ADDS == policy.MAX_ADDS
    assert E.POLICY_MAX_PARTIALS == policy.MAX_PARTIALS


def test_安全倍数在sizing与守卫与引擎三处一致():
    """这是本轮修的核心发散点：同一个 2.5 曾有三份独立定义。"""
    from ai_trader.trading import sizing
    from ai_trader.trading.position_guard import GuardConfig

    assert sizing.DEFAULT_SAFETY_MULTIPLE == policy.SAFETY_MULTIPLE
    assert GuardConfig().safety_multiple == policy.SAFETY_MULTIPLE


def test_config的阈值是policy的别名而不是副本():
    from ai_trader import config

    assert config.DEFAULT_SURGE_AMPLITUDE_PTS == policy.SURGE_AMPLITUDE_PTS
    assert config.DEFAULT_SURPRISE_PTS == policy.SURPRISE_PTS


def test_guardconfig的部署裁决值保持库语义():
    """★ 反证过的一条：`policy.MAX_PARTIALS = 0` 是**部署裁决**，
    不能当成 `GuardConfig` 的库默认值。

    理由（任一条都足以否掉「把默认值也改 0」）：
      · I5 的可达性探针用 `GuardConfig()` 验证 P3 存在 ——
        库默认值若为 0，探针永远打不到 PARTIAL_TP，
        等于把「止盈分支可达」这条断言自己弄成恒假；
      · 回测/研究脚本常常不传这几个字段，默认归零 = 静默失去分批止盈。

    「部署裁决」与「库默认值」是两种东西。
    """
    from ai_trader.trading.position_guard import GuardConfig

    cfg = GuardConfig()
    assert cfg.max_partials >= 1, (
        "库默认值被改成了部署裁决值（0）—— I5 的 P3 探针会恒不可达")
    assert cfg.max_adds >= 1, "库默认值被改成了部署裁决值（0）"


def test_policy自身不许重复定义同名口径():
    """policy.py 内部也不许出现两个同名常量（同一个坑的另一种形态）。"""
    src = open(os.path.join(ROOT, "ai_trader/trading/policy.py"),
               encoding="utf-8").read()
    names = []
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.append(t.id)
    dupes = {n for n in names if names.count(n) > 1}
    assert not dupes, "policy.py 内重复定义：%s" % sorted(dupes)


def test_口径字典与实际常量同步():
    """`as_dict()` 漏了新口径，看板和诊断就会少一项而不报错。"""
    exported = policy.as_dict()
    for name in ("surge_amplitude_pts", "surprise_pts", "safety_multiple",
                 "max_adds", "max_partials", "target_1_R",
                 "trail_giveback", "trail_activate_pct"):
        assert name in exported, "policy.as_dict() 漏了口径 %s" % name


def test_启动描述里带上关键口径():
    """口径必须能被一眼看到：日志里没有它，事后就没法判断用的是哪套。"""
    text = policy.describe()
    assert "600" in text and "2.5" in text and "34%" in text


def test_引擎启动时必须真的打出这一行():
    """★ 反证：`describe()` 存在但没人调用 = 又一个「写好但零调用」的死代码。

    这正是本模块要消灭的那类缺陷（本项目已有先例：`_guard_r_known`
    只赋值从不输出，文档却说"日志里能看出这是占位"）。
    所以断言的不是「describe 能返回字符串」，而是「引擎构造时会把它打出来」。
    """
    import inspect

    import ai_trader.trading.engine as E

    src = inspect.getsource(E.DecisionEngine.__init__)
    assert "describe()" in src, (
        "引擎启动时没有输出当前口径 —— 事后无法判断跑的是哪一套")
    assert "_POLICY" in src, "启动日志没有引用 policy 模块"


def test_口径描述覆盖每个口径值():
    """`describe()` 漏了某一项，那一项在日志里就是隐形的。"""
    text = policy.describe()
    assert "%.0f" % policy.SURGE_AMPLITUDE_PTS in text
    assert "%.1f" % policy.SAFETY_MULTIPLE in text
    assert "%.0f%%" % (policy.TRAIL_GIVEBACK * 100) in text


# ------------------------------------------------- 派发形态的爆炸半径
def test_分段止盈关闭会连带关闭派发形态减半():
    """★ 这是一个**当前生产就存在**的口径撞车，钉住它以免重复排查。

    `max_partials = 0`（用户 11-24 裁决「不要分批止盈」）不只关掉 P3，
    还连带关掉 P2 里「派发形态减半」那条 —— 因为它的条件是
    `pos.partials_done < cfg.max_partials`，`0 < 0` 恒假。
    一个旋钮控制两种行为，裁决的爆炸半径超出它字面的意思。

    这里不改变行为（「派发减半」本质上也是分批止盈，关掉说得通），
    但把它变成一条**被断言的已知后果**：下次有人问
    「派发形态为什么没生效」，答案在这里，不用重查一遍代码。
    """
    from ai_trader.trading.position_guard import (
        HOLD, PARTIAL_TP, GuardConfig, GuardPosition, decide)

    class _K:
        intent = "distribution"
        evidence = ("probe",)
        panic_flush = False
        atr = 0.0
        low = None

    pos = GuardPosition(symbol="P", direction="long", avg_entry=100.0,
                        qty=1.0, stop_price=98.0, liq_price=90.0,
                        initial_risk=2.0)
    # 2R 浮盈 + 派发形态：库默认（允许分批）时该减半
    on = decide(pos, 104.0, GuardConfig(), kline=_K())
    assert on.action == PARTIAL_TP, "库默认配置下派发减半应当生效"
    # 生产配置（max_partials=0）：派发减半不可达。
    # ★ 断言的是「不再走 PARTIAL_TP」而不是「等于 HOLD」——
    #   2R 处棘轮会命中 MOVE_STOP（抬到 +1R），那是**另一条**规则在正常工作。
    #   第一版写成 `== HOLD` 就红了，红得对：说明我没把优先级链想清楚。
    off = decide(pos, 104.0, GuardConfig(max_partials=0), kline=_K())
    assert off.action != PARTIAL_TP, (
        "max_partials=0 时派发减半本应关闭；若它开始生效，"
        "说明这个旋钮的语义变了，需要重新裁决")
    assert off.action == "MOVE_STOP", (
        "2R 处应当由棘轮接管（抬到 +1R）；实际 %s" % off.action)
