# -*- coding: utf-8 -*-
"""不变量自检的门禁测试。

★ 这个文件的核心不是「断言代码现在的行为」，而是
  **「把 2026-11-30 已经修掉的 bug 一个个往回放，断言不变量必须响」**。

  一条抓不到已知事故的守卫，和没有守卫是一样的 —— 它的价值只能靠
  「重现事故 → 看它报警」来证明，不能靠「现在没报警」来证明。
"""
import pytest

from ai_trader.trading import invariants as INV
from ai_trader.trading.position_guard import (
    EXIT_STOP,
    HOLD,
    PARTIAL_TP,
    GuardConfig,
    GuardPosition,
    decide,
)


def _adopted(**kw):
    """线上 11-30 那笔人工仓的真实形状（0.001 BTC 多单）。"""
    slot = {
        "side": "long", "qty": 0.001, "entry": 59587.0,
        "stop": 0.0, "user_stop": 58500.0, "r_dist": 1087.0,
        "liq": 54000.0,
    }
    slot.update(kw)
    return slot


def _codes(vs):
    return [v.code for v in vs]


# ------------------------------------------------------- I1 止损必须为 0
def test_I1_重启从快照恢复旧止损必须报警():
    """事故①：重启把 stop=58622.774 从状态快照恢复回来，静默推翻裁决 C。

    当时的现象：日志只有一行「恢复【接管的人工仓】」，没有任何异常；
    系统随即又接管回它自己那张止损单，用户以为「止损归我管」的裁决生效了，
    实际上系统一直在管。
    """
    vs = INV.check(INV.Snapshot(adopted=_adopted(stop=58622.774),
                                price=59600.0, guard_cfg=GuardConfig()))
    assert "I1" in _codes(vs)
    v = [x for x in vs if x.code == "I1"][0]
    assert v.severity == INV.FATAL
    assert "58622.774" in v.detail


def test_I1_桥接把用户止损写回stop必须报警():
    """事故②：桥接把用户的真实止损写进 `stop` → 下一秒清零 → 每 5 分钟一条噪声。"""
    vs = INV.check(INV.Snapshot(adopted=_adopted(stop=58500.0, user_stop=58500.0),
                                price=59600.0, guard_cfg=GuardConfig()))
    assert "I1" in _codes(vs)


def test_I1_stop为0时不报警_这是裁决C的正常形态():
    vs = INV.check(INV.Snapshot(adopted=_adopted(), price=59600.0,
                                guard_cfg=GuardConfig()))
    assert _codes(vs) == []


def test_I1_无接管仓时不管策略仓的止损():
    """策略仓**允许**有系统侧止损，I1 只管接管仓 —— 别把对的判成错的。"""
    snap = INV.Snapshot(
        adopted=None, pos={"side": "long", "qty": 0.01, "entry": 100.0,
                           "stop": 98.0, "initial_risk": 0.02},
        price=100.0, guard_cfg=GuardConfig())
    assert "I1" not in _codes(INV.check(snap))


# --------------------------------------------- I2 必须看得见用户的止损
def test_I2_看不到用户止损要提示但不许致命():
    """事故③：用户的止损是「外来单」，不入本地账 → 桥接 `if not orders: return`
    直接退出（线上真实价 58500 完全不可见），1R 只能退回爆仓预算。

    这条是 **warn 不是 fatal**：用户完全有权不挂止损（他自己管理风险），
    系统不该因为「用户在裸奔」就熔断。但要留痕，否则事后无法区分
    「用户没挂」和「我们没看见」。
    """
    vs = INV.check(INV.Snapshot(adopted=_adopted(user_stop=0.0),
                                price=59600.0, guard_cfg=GuardConfig()))
    got = [v for v in vs if v.code == "I2"]
    assert len(got) == 1
    assert got[0].severity == INV.WARN
    assert "59587" in got[0].detail


def test_I2_看得见用户止损时安静():
    vs = INV.check(INV.Snapshot(adopted=_adopted(), price=59600.0,
                                guard_cfg=GuardConfig()))
    assert "I2" not in _codes(vs)


# --------------------------------------------------- I3 1R 口径必须成立
def test_I3_名义金额当1R必须报警():
    """事故④：`stop=0` 时 `initial_risk = |entry-0|*qty` = 名义金额（59.59 U），
    而真实风险只有 1.087 U —— 差 55 倍 → `profit_R` 恒 ≈ 0 →
    所有按 R 的止盈静默死亡，而日志里一切正常（没有除零、没有异常）。

    ★ 光判「1R 是不是有限正数」抓不到它：59.59 也是有限正数。
      必须拿它跟**独立来源**比 —— 用户自己的止损那一档（59587→58500）。
      这条断言的价值就在这里：两个来源对不上就报，而不是各算各的。
    """
    notional = 59587.0 * 0.001          # 59.587 U，真实风险只有 1.087 U
    snap = INV.Snapshot(
        adopted=_adopted(initial_risk=notional, r_dist=0.0),
        price=59600.0, guard_cfg=GuardConfig())
    # ★ T168（2026-12-07 用户裁决）：第 1 轮提示，连续 3 轮才致命。
    #   判据没动，动的是「什么时候算致命」—— 瞬时态撑不过 3 轮桥接。
    first = [v for v in INV.check(snap) if v.code == "I3"]
    assert first and first[0].severity == INV.WARN, (
        "第 1 轮就喊致命 → 合并接管后必刷一条假致命")
    got = []
    for _ in range(3):
        got = [v for v in INV.check(snap) if v.code == "I3"]
    assert got and got[0].severity == INV.FATAL, (
        "名义金额当 1R 连续 3 轮都没升级为致命 —— 按 R 的止盈会静默死亡"
        "（这条闸本来是干这个的）")
    assert "不一致" in got[0].detail
    # 反过来：1R 用的是用户止损（1.087 U）时不许报
    ok = INV.Snapshot(adopted=_adopted(initial_risk=1087.0 * 0.001),
                      price=59600.0, guard_cfg=GuardConfig())
    assert "I3" not in _codes(INV.check(ok))


def test_I3_1R小于两倍手续费要提示():
    cfg = GuardConfig(fee_bps=5.0)
    snap = INV.Snapshot(
        pos={"side": "long", "qty": 1.0, "entry": 100.0, "initial_risk": 0.001},
        price=100.0, guard_cfg=cfg)
    got = [v for v in INV.check(snap) if v.code == "I3"]
    assert got and got[0].severity == INV.WARN


def test_I3_NaN的1R必须报警():
    snap = INV.Snapshot(
        pos={"side": "long", "qty": 1.0, "entry": 100.0,
             "initial_risk": float("nan")},
        price=100.0, guard_cfg=GuardConfig())
    assert "I3" in _codes(INV.check(snap))


def test_I3_空仓不判():
    snap = INV.Snapshot(adopted={"side": "long", "qty": 0.0, "entry": 100.0},
                        price=100.0, guard_cfg=GuardConfig())
    assert INV.check(snap) == []


# ------------------------------------------- I4 交易所不许有我们的止损单
def test_I4_接管仓还在但挂着我们的止损单必须报警():
    """事故⑤：清零后必 `return`，后面几十行「查旧单 + place_order」成死代码；
    「零下单」是运气不是结构。只要有一张 AI-SL- 单活着，就必须喊。"""
    snap = INV.Snapshot(
        adopted=_adopted(), price=59600.0, guard_cfg=GuardConfig(),
        own_stop_orders=(("AI-SL-1796024235367", 58622.774),))
    vs = INV.check(snap)
    got = [v for v in vs if v.code == "I4"]
    assert len(got) == 1 and got[0].severity == INV.FATAL
    assert "AI-SL-1796024235367" in got[0].detail


def test_I4_用户自己的单不算我们的():
    """用户那张 `aos_` 前缀的止损是**他的**，不是违规 —— 别撤也别报。"""
    snap = INV.Snapshot(
        adopted=_adopted(), price=59600.0, guard_cfg=GuardConfig(),
        own_stop_orders=(("aos_mBW4FzigEhHkA3l4OAgn", 58500.0),))
    assert "I4" not in _codes(INV.check(snap))


def test_I4_无接管仓时策略仓地板单合法():
    snap = INV.Snapshot(
        pos={"side": "long", "qty": 1.0, "entry": 100.0, "initial_risk": 2.0},
        price=100.0, guard_cfg=GuardConfig(),
        own_stop_orders=(("AI-FLOOR-123", 98.0),))
    assert "I4" not in _codes(INV.check(snap))


# ---------------------------------------------------- I5 止盈分支必须可达
def test_I5_当前守卫的五个分支全部可达():
    """把现在的 decide() 钉死：任一分支变得不可达就红。"""
    hits = INV.probe_actions()
    for act in (PARTIAL_TP, "EXIT_STRUCTURE", HOLD, EXIT_STOP, "REDUCE"):
        assert hits.get(act, 0) >= 1, (
            "分支 %s 不可达（探针命中 %s）—— 某条高优先级规则把它挡住了"
            % (act, hits))


def test_I5_能抓住P0短路这次历史事故():
    """事故⑥（最贵的一个）：P0-b 每轮命中并 `return`，P1/P2/P3/棘轮/P4 全在
    它后面 —— 用户说「我早就有这些止盈策略，为啥没生效」，答案就是：
    止盈一次都没被执行到。

    这里**故意注入一个坏掉的 decide** 来重现那个形状：
    不管什么输入都返回 REDUCE。I5 必须当场判定止盈不可达。
    """
    def broken_decide(pos, price, cfg, kline=None, reduce_used=False):
        # 模拟「P0 保命：结构性缓冲 0.64 倍 < 2.50 倍」每轮命中
        return type("D", (), {"action": "REDUCE", "reason": "P0 保命"})()

    vs = INV._check_i5_reachability(broken_decide)
    assert vs and vs[0].code == "I5"
    assert "PARTIAL_TP" in vs[0].detail


def test_I5_decide抛异常也算不可达():
    def exploding(pos, price, cfg, kline=None, reduce_used=False):
        raise RuntimeError("boom")

    vs = INV._check_i5_reachability(exploding)
    assert vs and "EXC" in vs[0].detail


def test_I5_可以按场景关闭():
    """回放里 decide 被替换时不希望 I5 用默认探针误报。"""
    snap = INV.Snapshot(skip_reachability=True)
    assert INV.check(snap) == []


# ------------------------------------------------------------- 汇总口径
def test_摘要能区分致命与提示():
    vs = [INV.Violation("I1", INV.FATAL, "x"),
          INV.Violation("I2", INV.WARN, "y")]
    s = INV.summary(vs)
    assert "2 条被打破" in s and "致命 1" in s and "提示 1" in s


def test_全过时摘要说明是五条():
    assert "全部成立" in INV.summary([])


def test_每条违规都能写成一行日志():
    v = INV.Violation("I1", INV.FATAL, "止损被写回", "归用户管")
    line = v.line()
    assert "I1" in line and "致命" in line and "止损被写回" in line


def test_快照字段缺失时不抛异常():
    """自检本身绝不能成为新的故障源：缺字段只该少判，不该崩。"""
    for snap in (INV.Snapshot(),
                 INV.Snapshot(adopted={}),
                 INV.Snapshot(adopted={"qty": None}),
                 INV.Snapshot(pos={})):
        assert isinstance(INV.check(snap), list)


# ----------------------------------------------- 「证据链」：事故 → 报警
@pytest.mark.parametrize("bug,expected", [
    ({"adopted": {"side": "long", "qty": 0.001, "entry": 59587.0,
                  "stop": 58622.774, "user_stop": 58500.0}}, "I1"),
    ({"adopted": {"side": "long", "qty": 0.001, "entry": 59587.0,
                  "stop": 0.0, "user_stop": 0.0}}, "I2"),
    ({"pos": {"side": "long", "qty": 1.0, "entry": 100.0,
              "initial_risk": 0.0}}, "I3"),
    ({"adopted": {"side": "long", "qty": 0.001, "entry": 59587.0,
                  "stop": 0.0, "user_stop": 58500.0},
      "own_stop_orders": (("AI-SL-1", 58622.774),)}, "I4"),
])
def test_四类历史事故各有一条不变量负责(bug, expected):
    """一张表说清「哪个 bug 由哪条守」。缺一条就说明有形状没人管。"""
    snap = INV.Snapshot(price=59600.0, guard_cfg=GuardConfig(),
                        skip_reachability=True, **bug)
    assert expected in _codes(INV.check(snap))
