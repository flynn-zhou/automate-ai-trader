# -*- coding: utf-8 -*-
"""哨兵值类型化门禁：`stop_price = 0` 不许再被当成一个价格参与运算。

## 修的是什么形状

修复前，`stop_price == 0` 同时表示两件互相矛盾的事：

  · 「没有止损」——裁决 C 之后人工仓的正常状态
  · 「止损价是 0」——几何上不可能，但类型上合法

于是 `d_stop() = sign*(avg_entry - 0) = 入场价`（一个**看起来很正常的正数**），
`remaining_to_stop() = 入场价 − 不利移动` 立刻 <= 0，
「没有止损」被读成「已经跌破止损」。

实测（入场 59587、真实爆仓 1.03%）：`structural_buffer` 0.0103、
减仓比例 99.59%、`decide` 返回 `EXIT_STOP`。系统把没有止损的仓平掉了 99.6%。

## 修法

不是让每个调用方记得判断 `stop_price > 0`（那正是漏掉的地方），
而是让**错误的值根本产生不出来**：没有止损就 `d_stop()` 抛 `NoStopError`。

★ 一处例外是刻意的：**描述性输出**（`_metrics()`）捕获并写 `None`。
  因为「打一行日志」不该被「没有止损」阻止 —— 否则每条决策日志都会炸，
  无止损的人工仓每个 tick 崩一次，止盈链整体失效。
  该大声失败的是**计算**，不是**记录**。
"""
import pytest

from ai_trader.trading.position_guard import (
    EXIT_STOP,
    HOLD,
    PARTIAL_TP,
    GuardConfig,
    GuardPosition,
    NoStopError,
    _metrics,
    check_invariants,
    decide,
)


def _no_stop(stop=0.0, entry=59587.0, qty=0.001, liq=58100.0):
    """线上 11-30 那笔人工仓的真实形状：没有系统侧止损。"""
    return GuardPosition(symbol="BTCUSDT", direction="long", avg_entry=entry,
                         qty=qty, stop_price=stop, liq_price=liq,
                         initial_risk=1.087)


def _with_stop(stop=58500.0, entry=59587.0, qty=0.001, liq=58100.0):
    return GuardPosition(symbol="BTCUSDT", direction="long", avg_entry=entry,
                         qty=qty, stop_price=stop, liq_price=liq,
                         initial_risk=abs(entry - stop) * qty)


# ------------------------------------------------------- has_stop 是唯一判据
def test_has_stop_是唯一判据():
    assert _no_stop().has_stop is False
    assert _with_stop().has_stop is True
    # 负数止损（脏数据）也算「没有」—— 不许被当成有效价位
    assert _no_stop(stop=-1.0).has_stop is False


def test_没有止损时_d_stop_必须抛异常():
    """这是本文件的核心：错误的价值必须**产生不出来**。"""
    with pytest.raises(NoStopError) as exc:
        _no_stop().d_stop()
    assert "stop_price" in str(exc.value)


def test_有止损时_d_stop_照常工作():
    # 59587 - 58500 = 1087
    assert _with_stop().d_stop() == pytest.approx(1087.0)


def test_NoStopError_是ValueError的子类():
    """让只捕获 ValueError 的老调用方仍然能兜住它（兼容性）。"""
    assert issubclass(NoStopError, ValueError)


# --------------------------------------------- 描述必须降级，不许跟着炸
def test_metrics在没有止损时写None而不是抛():
    """`_metrics()` 在每次 decide() 返回时都会被调用（含 HOLD）。

    若它抛异常，无止损的人工仓每个 tick 都会在 `_step_adopted_exit` 里崩一次，
    被引擎的 try 兜住写成 error —— 于是止盈判断整条链失效。
    """
    m = _metrics(_no_stop(), 59600.0)
    assert m["d_stop"] is None
    assert m["remaining_to_stop"] is None
    assert m["risk_consumed_ratio"] is None
    # 与止损无关的量仍然要给（诊断要看得出「为什么没有」）
    assert m["stop_price"] == 0.0
    assert m["d_liq"] > 0
    assert m["profit_u"] is not None


def test_metrics在有止损时字段齐全():
    m = _metrics(_with_stop(), 59600.0)
    assert m["d_stop"] == pytest.approx(1087.0)
    assert m["remaining_to_stop"] is not None
    assert m["risk_consumed_ratio"] is not None


# ------------------------------------------------- 缓冲量的语义必须显式
def test_没有止损时结构性缓冲是无穷():
    """「距爆仓还有几个止损宽度」在没有止损时没有分母 —— 这是**定义**，
    不是兜底。返回 inf 让 P0-b 自然不命中，与裁决 C 一致。"""
    assert _no_stop().structural_buffer() == float("inf")


def test_没有止损时liq_buffer不抛且不会误报危险():
    """返回 inf（不危险）或 0（已越过爆仓），绝不返回一个让 P0-a 误触的值。"""
    got = _no_stop().liq_buffer(59600.0)
    assert got == float("inf"), "距爆仓还有余量时应为 inf，实际 %r" % (got,)
    # 价格已跌破爆仓价 → 0
    assert _no_stop().liq_buffer(50000.0) == 0.0


# ---------------------------------------------------- 旧事故形状不可复现
def test_旧事故_没有止损不再被读成已跌破止损():
    """★ 事故复现：修复前这里返回 EXIT_STOP（平掉 99.6%）。

    用线上真实数字：入场 59587、爆仓 58100（≈1.03% 距离）、stop=0。
    """
    d = decide(_no_stop(), 59600.0, GuardConfig(max_partials=0))
    assert d.action != EXIT_STOP, (
        "「没有止损」又被读成「已跌破止损」→ P1 强平。动作=%s 理由=%s"
        % (d.action, d.reason))
    assert d.action == HOLD
    # 而且理由里不许出现「越过止损」
    assert "越过止损" not in d.reason


def test_旧事故_没有止损时减仓比例不是99percent():
    """修复前 `_reduce_fraction_for_buffer` 算出 99.59% 的减仓比例。"""
    from ai_trader.trading.position_guard import _reduce_fraction_for_buffer

    f = _reduce_fraction_for_buffer(_no_stop(), 2.5)
    assert f == 0.0, "没有止损时不该算出任何减仓比例，实际 %.4f" % f


def test_没有止损时止盈侧照常工作():
    """裁决 C：止损归用户，**止盈系统接管** —— 不能因为关掉 P0/P1 就停了止盈。"""
    # 2R（=2×1.087 U）以上的浮盈 → 派发形态减半（库默认允许分批）
    class _K:
        intent = "distribution"
        evidence = ("probe",)
        panic_flush = False
        atr = 0.0
        low = None

    pos = _no_stop(entry=100.0, qty=1.0, liq=90.0)
    pos = GuardPosition(symbol="P", direction="long", avg_entry=100.0,
                        qty=1.0, stop_price=0.0, liq_price=90.0,
                        initial_risk=2.0)
    d = decide(pos, 104.0, GuardConfig(), kline=_K())
    assert d.action == PARTIAL_TP, (
        "无止损时止盈被一起关掉了（%s） —— 裁决 C 要求止盈照常" % d.action)


def test_没有止损时P4加仓不参与():
    """加仓的整套推导以「入场到止损距离」为基础，没有基准就不该加码。"""
    from ai_trader.trading.position_guard import _maybe_add

    class _K:
        intent = "breakout"
        volume_regime = "放量"
        evidence = ()
        panic_flush = False
        atr = 0.0
        low = None

    pos = GuardPosition(symbol="P", direction="long", avg_entry=100.0,
                        qty=1.0, stop_price=0.0, liq_price=90.0,
                        initial_risk=2.0)
    got = _maybe_add(pos, 110.0, GuardConfig(max_adds=1), _K(),
                     _metrics(pos, 110.0), 5.0)
    assert got is None


def test_没有止损时check_invariants不抛():
    """`check_invariants` 是验收用的：无止损是合法状态，不该让它崩。"""
    got = check_invariants(_no_stop(), GuardConfig(), price=59600.0)
    assert isinstance(got, list)


# ---------------------------------------- 空值的两个方向都要守住
def test_止损价从0改成有效值时行为立刻切换():
    """回归保护：has_stop 必须读**当前**值，不能缓存。"""
    pos = _no_stop()
    assert pos.has_stop is False
    pos.stop_price = 58500.0
    assert pos.has_stop is True
    assert pos.d_stop() == pytest.approx(1087.0)


def test_做空方向同样成立():
    short = GuardPosition(symbol="BTCUSDT", direction="short", avg_entry=100.0,
                          qty=1.0, stop_price=0.0, liq_price=110.0,
                          initial_risk=2.0)
    assert short.has_stop is False
    with pytest.raises(NoStopError):
        short.d_stop()
    assert short.structural_buffer() == float("inf")


# ------------------------------- 下游：inf 不许流进「决策入库」的 JSON
def test_sanitize把非有限浮点换成None():
    """`json.dumps(float('inf'))` 产出 `Infinity` —— **不是合法 JSON**。

    Python 自己读得回来，所以服务端测试看不见这个缺陷；
    但 JS 的 `JSON.parse` 会直接抛，前端看板读到那一行就白屏。
    """
    import json

    from ai_trader.trading.engine import _sanitize_nonfinite

    dirty = {"a": float("inf"), "b": float("-inf"), "c": float("nan"),
             "d": 1.5, "e": {"f": float("inf")},
             "g": [float("inf"), 2]}
    clean = _sanitize_nonfinite(dirty)
    text = json.dumps(clean)
    assert "Infinity" not in text and "NaN" not in text
    assert clean == {"a": None, "b": None, "c": None, "d": 1.5,
                     "e": {"f": None}, "g": [None, 2]}
    # 不许修改调用方的对象（否则调用方看到的是被悄悄洗过的数据）
    assert dirty["a"] == float("inf")


def test_无止损仓的缓冲值确实会被洗干净():
    """★ 真实可达路径：无止损的接管仓用轨迹止盈离场时，
    `risk_info={"buffer": gp.structural_buffer()}` 拿到 inf。"""
    import json

    from ai_trader.trading.engine import _sanitize_nonfinite

    pos = _no_stop()
    payload = {"qty": pos.qty, "entry": pos.avg_entry,
               "stop": pos.stop_price, "liq": pos.liq_price,
               "buffer": pos.structural_buffer()}
    assert payload["buffer"] == float("inf")     # 前提：确实是 inf
    text = json.dumps(_sanitize_nonfinite(payload))
    assert "Infinity" not in text
    assert json.loads(text)["buffer"] is None


def test_sanitize对自引用结构不炸():
    """防御性：脏数据可能有环，宁可不洗也不能把主循环带走。"""
    from ai_trader.trading.engine import _sanitize_nonfinite

    a = {"x": float("inf")}
    a["self"] = a
    got = _sanitize_nonfinite(a)          # 不抛即通过
    assert isinstance(got, dict)


def test_sanitize确实接在决策入库口上():
    """★ 只测「helper 正确」不证明它被调用 —— 那正是本项目的老坑
    （函数写好了、零调用，而测试全绿）。

    所以这里断言的是**接线**：`_log_decision` 里必须真的调用了它。
    变异体 `下游_sanitize_失效` 把这一行改成 pass，本条会红。
    """
    import inspect

    import ai_trader.trading.engine as E

    src = inspect.getsource(E.DecisionEngine._log_decision)
    assert "_sanitize_nonfinite(d)" in src, (
        "决策入库前没有洗非有限浮点 —— inf 会变成非法 JSON 的 Infinity")
