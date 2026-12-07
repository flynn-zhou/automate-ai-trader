# -*- coding: utf-8 -*-
"""事故复现门禁：把 2026-11-30 修掉的 bug 一个个「放回」线上的真实形状，
断言至少有一条不变量会响。

★ 这个文件存在的理由，是回答「你的护栏到底有没有用」这个质疑。
  只断言「现在没报警」什么都证明不了 —— 一个永远返回空列表的
  `check()` 也能让所有常规测试变绿。
  所以这里用**线上抓到的真实数值**（58500 / 58622.774 / 0.001 BTC）
  构造快照，逐个重现事故现场。

  如果哪天有人把某条不变量删掉或改弱，这个文件会红，
  并且红的是「哪一类事故重新变成静默的」。
"""
import pytest

import ai_trader.trading.engine as E
from ai_trader.trading import invariants as INV
from ai_trader.trading.position_guard import GuardConfig

ENTRY = 59587.0          # 线上那笔人工仓的入场价
QTY = 0.001              # 实际数量（粉尘仓）
USER_STOP = 58500.0      # 用户在交易所挂的真实止损
DERIVED_STOP = 58622.774  # 旧版系统派生出来的止损（在爆仓外侧）


def _snap(**kw):
    base = dict(price=59600.0, guard_cfg=GuardConfig(), skip_reachability=True)
    base.update(kw)
    return INV.Snapshot(**base)


def _codes(vs):
    return sorted({v.code for v in vs})


# ---------------------------------------------------------------------------
# 事故 A：系统替用户派生止损，且派生值落在爆仓价外侧
#   真相：账户实际 69×、真实爆仓距离约 1.03%，派生止损 1.6182%
#        → 止损位在爆仓价**外面**，永远不会成交，用户以为有保护
# ---------------------------------------------------------------------------
def test_事故A_派生止损在爆仓外侧_I1必须响():
    vs = INV.check(_snap(adopted={
        "side": "long", "qty": QTY, "entry": ENTRY,
        "stop": DERIVED_STOP, "user_stop": 0.0, "liq": 58100.0}))
    assert "I1" in _codes(vs), "系统侧止损被写回却没报警 —— 裁决 C 形同虚设"


# ---------------------------------------------------------------------------
# 事故 B：重启从状态快照恢复旧 stop（日志只有一行「恢复【接管的人工仓】」）
# ---------------------------------------------------------------------------
def test_事故B_重启恢复旧止损_I1必须响():
    vs = INV.check(_snap(adopted={
        "side": "long", "qty": QTY, "entry": ENTRY,
        "stop": DERIVED_STOP, "user_stop": USER_STOP, "liq": 58100.0}))
    assert "I1" in _codes(vs)


# ---------------------------------------------------------------------------
# 事故 C：止损桥接把用户的真实止损写回 `stop`
#   后果：清零→写回→清零 的回路，每 5 分钟一条 `adopted_no_stop`
# ---------------------------------------------------------------------------
def test_事故C_桥接把用户止损写回stop_I1必须响():
    vs = INV.check(_snap(adopted={
        "side": "long", "qty": QTY, "entry": ENTRY,
        "stop": USER_STOP, "user_stop": USER_STOP, "liq": 58100.0}))
    assert "I1" in _codes(vs)


# ---------------------------------------------------------------------------
# 事故 D：用户的止损是「外来单」，不入本地账 → working_orders 恒 0 张
#   → 桥接 `if not orders: return` → 58500 完全不可见 → 1R 退回爆仓预算
# ---------------------------------------------------------------------------
def test_事故D_看不见用户止损_I2必须响():
    vs = INV.check(_snap(adopted={
        "side": "long", "qty": QTY, "entry": ENTRY,
        "stop": 0.0, "user_stop": 0.0, "liq": 58100.0}))
    assert "I2" in _codes(vs)


# ---------------------------------------------------------------------------
# 事故 E：stop=0 时 initial_risk 退化成名义金额
#   59587×0.001 = 59.587 U，真实风险 1.087 U → 差 55 倍
#   → profit_R ≈ 0 → 2R 分批、棘轮全部静默死亡
# ---------------------------------------------------------------------------
def test_事故E_名义金额当1R_I3必须响():
    # ★ T168：连续 3 轮才致命（第 1 轮是提示）。复用同一份快照，否则
    #   「连续」永远停在 1 轮 —— 每轮新建快照 = 每轮都是第 1 轮。
    snap = _snap(adopted={
        "side": "long", "qty": QTY, "entry": ENTRY,
        "stop": 0.0, "user_stop": USER_STOP, "r_dist": 1087.0,
        "initial_risk": ENTRY * QTY, "liq": 58100.0})
    for _ in range(2):
        INV.check(snap)
    vs = INV.check(snap)
    got = [v for v in vs if v.code == "I3"]
    assert got, "1R 被换成名义金额却没报警 —— 按 R 的止盈会一直不触发"
    assert got[0].severity == INV.FATAL, (
        "连续 3 轮仍不是致命：%r" % ([v.line() for v in got],))


# ---------------------------------------------------------------------------
# 事故 F：清零后必 return，几十行「查旧单 + place_order」成死代码
#   → 只要 AI-SL- 单还活着，「零下单」就是运气不是结构
# ---------------------------------------------------------------------------
def test_事故F_交易所还挂着我们的止损单_I4必须响():
    vs = INV.check(_snap(
        adopted={"side": "long", "qty": QTY, "entry": ENTRY,
                 "stop": 0.0, "user_stop": USER_STOP, "liq": 58100.0},
        own_stop_orders=(("AI-SL-1796024235367", DERIVED_STOP),)))
    assert "I4" in _codes(vs)


# ---------------------------------------------------------------------------
# 事故 G：P0 保命每轮命中并 return → P1/P2/P3/棘轮/P4 全在它后面
#   用户的疑问原话：「我早就有这些止盈策略，为啥没生效」
# ---------------------------------------------------------------------------
def test_事故G_P0短路让止盈不可达_I5必须响():
    def short_circuited(pos, price, cfg, kline=None, reduce_used=False):
        return type("D", (), {"action": "REDUCE",
                              "reason": "P0 保命：结构性缓冲 0.64 倍"})()

    vs = INV._check_i5_reachability(short_circuited)
    assert vs, "止盈分支被挡住却没报警 —— 这正是最贵的那次事故"
    assert "PARTIAL_TP" in vs[0].detail


# ---------------------------------------------------------------------------
# 事故 H：轨迹止盈用 0.4%（238 点）启用，抢在用户 600 点之前
#   ★ 这条不归五条不变量管（它是阈值口径，不是不变量），
#     但它证明「一类事故可以有多种守」—— 这里用「配置一致性」守。
# ---------------------------------------------------------------------------
def test_事故H_轨迹门槛必须与尖峰口径同源():
    from ai_trader.trading.position_guard import (
        GuardPosition, SURGE_AMPLITUDE_PTS, trail_tp)
    q = GuardPosition(symbol="BTCUSDT", direction="long", avg_entry=ENTRY,
                      qty=QTY, stop_price=0.0, liq_price=58100.0,
                      initial_risk=1.087)
    # 峰值只到 305 点（线上实况）→ 不许平
    assert trail_tp(q, ENTRY + 305 * 0.6, ENTRY + 305,
                    activate_pts=SURGE_AMPLITUDE_PTS)[0] is False
    # 峰值 650 点、回吐 40% → 该平
    assert trail_tp(q, ENTRY + 650 * 0.6, ENTRY + 650,
                    activate_pts=SURGE_AMPLITUDE_PTS)[0] is True


# ---------------------------------------------------------------------------
# 反向验证：修好之后必须安静
#   如果修好了还报警，护栏就会变成噪声源，然后被忽略 —— 那比没有更糟。
# ---------------------------------------------------------------------------
def test_修好之后的真实状态必须完全安静():
    vs = INV.check(INV.Snapshot(
        adopted={"side": "long", "qty": QTY, "entry": ENTRY,
                 "stop": 0.0, "user_stop": USER_STOP, "r_dist": 1087.0,
                 "initial_risk": 1087.0 * QTY, "liq": 58100.0},
        price=59600.0, guard_cfg=GuardConfig(),
        own_stop_orders=(("aos_mBW4FzigEhHkA3l4OAgn", USER_STOP),)))
    assert vs == [], "线上已修好的状态被误报：%s" % [v.line() for v in vs]


# ---------------------------------------------------------------------------
# 事故覆盖率自检：上面每个事故都要有归属，不许有「没人管」的形状
# ---------------------------------------------------------------------------
def test_每类事故都有不变量负责():
    """把事故清单和守它的编号写在一起 —— 新增一类事故时忘了配守，这里会红。"""
    coverage = {
        "A 系统派生止损在爆仓外侧": "I1",
        "B 重启恢复旧止损": "I1",
        "C 桥接写回用户止损": "I1",
        "D 看不见用户的止损": "I2",
        "E 名义金额当 1R": "I3",
        "F 交易所还挂着我们的单": "I4",
        "G P0 短路让止盈不可达": "I5",
    }
    implemented = {"I1", "I2", "I3", "I4", "I5"}
    assert set(coverage.values()) <= implemented, "有事故挂在不存在的不变量上"
    # 五条都必须至少负责一件事，否则就是一条白占位置的断言
    assert implemented == set(coverage.values())


def test_每条不变量都配了变异体验证():
    """新增一条不变量时必须同时在 `tools/diag_invariant_mutation.py` 里
    登记一个变异体 —— 否则那条断言没有任何东西证明它真的会响。

    ★ 这条测试守的是「护栏自己会不会偷偷失效」：
      不变量是给未来的 bug 用的，而未来的 bug 不会来提醒你
      「你新加的那条断言其实是空转」。
    """
    import importlib.util
    import os

    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(os.path.dirname(here), "tools",
                        "diag_invariant_mutation.py")
    spec = importlib.util.spec_from_file_location("_mut", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    in_module = {n for n in dir(INV) if n.startswith("_check_i")}
    in_mutants = {name for name, _ in mod.MUTANTS}
    missing = in_module - in_mutants
    assert not missing, (
        "这些不变量没有变异体验证（删掉也不会有测试变红）：%s" % sorted(missing))
    stale = in_mutants - in_module
    assert not stale, "变异体指向了不存在的不变量：%s" % sorted(stale)
