# -*- coding: utf-8 -*-
"""回测口径必须与生产同源（C 批，2026-11-29）。

这类缺陷的特征是：**两边各自都自洽**，所以任何测单边的测试都发现不了。

已经发生过的两次（都在 2026-11-29 审计里挖出来）：

1. `tools/bt_wicks_ab.py` 的 `scan()` 传裸 `PendingParams()`
   → `max_stop_pct=0` → 止损静默落回**振幅规则**。
   实测差 15 倍：up −0.716R(n=561) / down −0.767R(n=642) 是错的，
   实际 up −0.046R / down −0.059R。而错数字被写进
   `tests/test_vol_gate_rule.py` 当权威 —— 「回测说不能开」这个结论
   建立在一个错了 15 倍的数上。

2. `tools/bt_erm.py` 自己算 ERM ③ 的边界，方向与
   `expectation.boundary_from_bars` **相反**（多单取前高 vs 前低）。
   同一判据，回测口径命中 5.0%、线上口径命中 94.6% —— 19 倍。

下面这些断言钉的是「同一件事只有一个来源」这条不变量。
"""

import os
import ast
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import pytest


def _src(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ------------------------------------------------- 1. 挂单参数

def test_bt_params_用的是生产公式而不是硬编码():
    """`max_stop_pct` 必须从 `sizing.derive()` 算出来（不是硬编码）。

    ★ 2026-12-14：杠杆上限缺省 22 → 100 → **90**（用户同日定稿的硬上限），
      这一行随之变成
        爆仓距离 (1/90 − 0.005) × 100 = 0.6111%
        上限 0.6111 / 2.5 = **0.2444%**
      它和 `sizing.derive(SizingConfig(leverage=100))` 是同一个来源，所以
      下面钉的是「与 derive() 逐位相等」而不是某个手抄的数字。
    """
    import bt_params as B
    from ai_trader.trading.sizing import SizingConfig, derive

    pct = B.prod_max_stop_pct()
    expected = derive(SizingConfig()).max_stop_distance_pct
    assert pct == pytest.approx(expected), (
        "工具算出来的止损上限 %r 与 sizing.derive() 的 %r 不一致 —— "
        "两边又各算一份了" % (pct, expected))
    assert abs(pct - 0.2444) < 0.01, (
        "生产 max_stop_pct 应为 0.2444%% 一带（90X 缺省硬上限），实际 %r —— "
        "若这里变了，所有回测 R 数字都要重算" % (pct,))


def test_回测参数带上了_max_stop_pct():
    """裸 `PendingParams()` 的 `max_stop_pct=0` 就是那个 15 倍误差的来源。"""
    import bt_params as B

    p = B.prod_pending_params()
    # ★ 2026-12-14：不再写「> 1.0」（那是 22x 时代的 1.618 留下的阈值），
    #   改成**与公式逐位相等** —— 既跟着值走，又比大小比较更严格。
    assert float(p.max_stop_pct) > 0
    assert float(p.max_stop_pct) == pytest.approx(B.prod_max_stop_pct()), (
        "回测用的 PendingParams 必须带 max_stop_pct（= 公式口径），否则止损会"
        "落回振幅规则（max_stop_pct=%r）" % (p.max_stop_pct,))


@pytest.mark.parametrize("rel", [
    "tools/bt_wicks_ab.py",
    "tools/bt_engulf_ab.py",
])
def test_回测工具不再出现裸的_PendingParams(rel):
    """源码级钉死：这两个工具里不许再出现**无参**的 `PendingParams()` 调用。

    ★ 为什么这条必须是源码断言而不是行为断言：
      这个缺陷的表现是「数字偏大 15 倍」，而工具**照样能跑出结果**，
      行为测试只能断言"结果等于某个数"——那正是错数字被当权威的方式。
      真正的不变量是「参数必须来自生产」。

    ★ 用 AST 而不是正则：注释里提到 `PendingParams()` 是**应该**的
      （解释这个坑本身就要写出这个名字），正则会把说明文字判成违规。
      要抓的是**真的调用**。
    """
    tree = ast.parse(_src(rel))
    bad = [n for n in ast.walk(tree)
           if isinstance(n, ast.Call)
           and isinstance(n.func, ast.Name)
           and n.func.id == "PendingParams"
           and not n.args and not n.keywords]
    assert not bad, (
        "%s 里有裸 PendingParams() 调用（第 %s 行）—— 它会让 "
        "max_stop_pct=0、止损落回振幅规则，回测 R 偏大约 15 倍。"
        "请改用 `tools/bt_params.prod_pending_params()`。"
        % (rel, [n.lineno for n in bad]))


# ------------------------------------------------- 2. 手续费

def test_手续费按入场方式区分_maker_taker():
    """限价入场 = maker，止损入场 = taker，出场一律 taker。

    生产口径（`config.py`）：永续 taker 0.0005 / maker 0.0002。
      · 限价入场往返 = 0.0002 + 0.0005 = 0.0007
      · 止损入场往返 = 0.0005 + 0.0005 = 0.0010

    原来两个工具都写死 0.0007：对限价形态碰巧对，对 STOP 入场的形态
    （倒V / EMA拒绝）**系统性低估成本 30%**。
    """
    import bt_params as B

    assert abs(B.fee_rate("LIMIT", "MARKET") - 0.0007) < 1e-9
    assert abs(B.fee_rate("STOP", "MARKET") - 0.0010) < 1e-9
    # 折成 R 时量纲是 费率 × 入场价 / 止损距离
    assert abs(B.fee_r(60000.0, 600.0, "LIMIT") - 0.07) < 1e-9


@pytest.mark.parametrize("rel", [
    "tools/bt_wicks_ab.py",
    "tools/bt_engulf_ab.py",
])
def test_回测工具不再写死费率(rel):
    """费用必须由 `bt_params.fee_r()` 按配置与入场方式算。

    同样用 AST：只抓**代码里**的 0.0007 字面量，注释里写这个数是为了
    解释它从哪来，不该被判成违规。
    """
    tree = ast.parse(_src(rel))
    bad = [n for n in ast.walk(tree)
           if isinstance(n, ast.Constant)
           and isinstance(n.value, float)
           and abs(n.value - 0.0007) < 1e-12]
    assert not bad, (
        "%s 里还有硬编码费率 0.0007（第 %s 行）—— 请改用 "
        "`bt_params.fee_r(entry, risk, entry_type)`，"
        "让费率随配置与入场方式变化。" % (rel, [n.lineno for n in bad]))


# ------------------------------------------------- 3. ERM ③ 边界

def test_erm_边界与生产同一个来源():
    """`bt_erm` 不许自己实现边界，必须调 `expectation.boundary_from_bars`。"""
    src = _src("tools/bt_erm.py")
    assert "boundary_from_bars" in src, (
        "tools/bt_erm.py 必须直接调用生产的 boundary_from_bars —— "
        "自己实现一份就是「同一判定两个来源」，方向写反了也没人发现")


def test_边界在多单侧取前低_空单侧取前高():
    """③ 的边界必须站在**不利侧**（规则本体是 `(close − boundary) * d <= 0`）。

    多单取前 **低**：跌破支撑才算结构失效；
    空单取前 **高**：涨破阻力才算失效。

    原来两边写反了 —— 多单取前高时 `close <= 前高` 几乎恒真，
    ③ 命中率实测 94.6%（回测口径只有 5.0%），
    于是「三条警告齐发才出场」实际退化成两条。
    """
    from ai_trader.trading import expectation as EX

    M15 = 900_000
    bars = [(i * M15, 100.0, 110.0 + i, 90.0 - i, 105.0) for i in range(20)]
    before = 20 * M15                      # 只用第 0..19 根

    long_b = EX.boundary_from_bars(bars, side="long", lookback=5,
                                   before_ts=before)
    short_b = EX.boundary_from_bars(bars, side="short", lookback=5,
                                    before_ts=before)
    # 最后 5 根的高点递增、低点递减
    assert long_b == 90.0 - 19, (
        "多单边界应取之前 N 根的**最低价**（跌破支撑=失效），实际 %r" % (long_b,))
    assert short_b == 110.0 + 19, (
        "空单边界应取之前 N 根的**最高价**（涨破阻力=失效），实际 %r" % (short_b,))


def test_边界排除含入场那一根():
    """未来函数的经典入口：把含入场那根算进"之前的边界"。"""
    from ai_trader.trading import expectation as EX

    M15 = 900_000
    bars = [(0, 100.0, 110.0, 90.0, 105.0),
            (M15, 105.0, 999.0, 1.0, 105.0)]     # 这根含入场时刻之后的极值
    b = EX.boundary_from_bars(bars, side="long", lookback=16,
                              before_ts=M15)     # 第二根还没收完
    assert b == 90.0, (
        "含入场的那根不能算进来（它的极值来自入场之后），实际 %r" % (b,))


