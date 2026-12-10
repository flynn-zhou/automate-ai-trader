"""T211 立场反转：交易所事实的唯一来源是账户镜像（2026-12-09）。

病根：引擎把「我打算做什么」（self.pos / adopted_pos）当成「账户上是什么」。
用户手工加仓/改单/撤单之后，内存不会自己变，而周期对账要等 5 分钟。

这组测试用**注入**的方式验收：直接改镜像（模拟用户在交易所上的动作），
然后断言下一次判断读到的是镜像事实 —— 而不是内存。
"""
import types

import pytest

from ai_trader.trading.engine import DecisionEngine
from ai_trader.trading.engulf import KIND_ENGULF


def _mirror(qty=0.0, synced=True, stale=False):
    """造一个只关心持仓的镜像替身（真 AccountMirror，行为一致）。"""
    from ai_trader.account.mirror import AccountMirror
    m = AccountMirror()
    m.apply_positions([] if not qty else [{
        "symbol": "BTCUSDT", "positionAmt": str(qty), "entryPrice": "50000",
        "markPrice": "50000", "unRealizedProfit": "0",
        "liquidationPrice": "0", "leverage": "5"}])
    if synced:
        m.note_poll_ok()
    if stale:
        m.mark_stale("forced_for_test")
    return m


class _Acct:
    """最小账户模块替身：只暴露 position_view()。"""

    def __init__(self, mirror):
        self.mirror = mirror

    def position_view(self, symbol=""):
        # ★ 必须收 symbol 并转发（2026-12-10 生产回归）：
        #   镜像存的是全账户所有品种，不加过滤会把别的币算成本引擎的敞口。
        #   替身不收这个参数，就等于把那条契约藏起来了。
        return self.mirror.position_view(symbol)


def _engine(mirror=None, pos=None, adopted=None, ex_name="live"):
    """造一个只读事实的引擎替身（真方法绑定上去，避免假绿）。"""
    from types import SimpleNamespace
    eng = SimpleNamespace()
    eng.account = _Acct(mirror) if mirror is not None else None
    eng.pos = pos
    eng.adopted_pos = adopted
    eng.ex = SimpleNamespace(name=ex_name)
    # 引擎按自己的品种问镜像，替身必须给出这个属性
    eng.tcfg = SimpleNamespace(symbol="BTCUSDT")
    eng._truth_cache_state = None
    # 替身必须满足真实类的契约（类常量也是契约的一部分）
    eng.TRUTH_CACHE_TTL_MS = DecisionEngine.TRUTH_CACHE_TTL_MS
    risks = []
    pushes = []
    eng.db = SimpleNamespace(log_risk=lambda k, d="": risks.append((k, d)))
    eng._push = lambda title, detail, **kw: pushes.append((title, detail))
    eng._risks = risks
    eng._pushes = pushes
    # _norm_side 是 staticmethod：存到实例上按普通函数调用（不能 MethodType，
    # 否则会多传一个 self —— 这个错误本文件第一次跑就撞上了）
    eng._norm_side = DecisionEngine._norm_side
    for name in ("_truth_cache", "_exchange_position", "_exchange_position_cached",
                 "_memory_net_qty", "_position_evidence",
                 "_align_memory_with_mirror"):
        setattr(eng, name, types.MethodType(getattr(DecisionEngine, name), eng))
    return eng


# ------------------------------------------------------------ 读路径

def test_镜像改了_下一次读取立刻看到():
    """注入：用户在交易所加了仓 → 引擎下次读就是新值（不靠对账周期）。"""
    m = _mirror(qty=0.0)
    eng = _engine(m)
    assert eng._exchange_position()["qty"] == 0.0
    m.apply_positions([{
        "symbol": "BTCUSDT", "positionAmt": "0.7", "entryPrice": "50000",
        "markPrice": "50000", "unRealizedProfit": "0",
        "liquidationPrice": "0", "leverage": "5"}])
    v = eng._exchange_position()
    assert v["qty"] == 0.7, "镜像变了但引擎还读旧值 —— 立场没有反转"
    assert v["known"] is True


def test_缓存按版本失效而不是按时间():
    """内容变了立刻失效；内容没变就复用（不重复推导同一版事实）。"""
    m = _mirror(qty=0.5)
    eng = _engine(m)
    v1 = eng._exchange_position_cached()
    v2 = eng._exchange_position_cached()
    assert v2 == v1
    assert eng._truth_cache()["ver"] == v1["version"]
    # 镜像内容变化 → 版本 +1 → 缓存必须立刻失效
    m.apply_positions([{
        "symbol": "BTCUSDT", "positionAmt": "-0.2", "entryPrice": "50000",
        "markPrice": "50000", "unRealizedProfit": "0",
        "liquidationPrice": "0", "leverage": "5"}])
    v3 = eng._exchange_position_cached()
    assert v3["qty"] == -0.2, "版本变了缓存没失效"
    assert v3["version"] > v1["version"]


def test_没有账户模块时是未知而不是空仓():
    """★ 关键区分：known=False 表示不知道，绝不能被读成「没有仓」。"""
    eng = _engine(None)
    v = eng._exchange_position()
    assert v["known"] is False
    assert v["source"] == "none"


# ------------------------------------------------------------ 证据与闸门

def test_内存空仓但交易所有仓_证据揭示分歧():
    """用户手工加仓的典型场景：内存说没有，镜像说有。"""
    eng = _engine(_mirror(qty=0.8), pos=None)
    ev = eng._position_evidence()
    assert ev["known"] is True
    assert ev["qty_ex"] == 0.8
    assert ev["qty_mem"] == 0.0
    assert ev["agreed"] is False, "内存与交易所不一致却没有被识别出来"


def test_单仓门在证据未知时拦住开仓():
    """不对称：拿不到证据时宁可不开新仓（平仓不经过这道门）。"""
    eng = _engine(_mirror(qty=0.0, synced=False))
    eng._gate_pending_single_position = types.MethodType(
        DecisionEngine._gate_pending_single_position, eng)
    intent = types.SimpleNamespace(thesis_id="t1", meta={"kind": KIND_ENGULF})
    import asyncio
    res = asyncio.get_event_loop().run_until_complete(
        eng._gate_pending_single_position(intent, {}))
    assert res is not None and res.ok is False
    assert "未知" in res.detail
    assert any(k == "pending_blocked_position_unknown" for k, _ in eng._risks)


def test_单仓门看得见用户手工加的仓():
    """★ 这一条就是用户说的「我随意加仓，你还照开」的那个洞。"""
    eng = _engine(_mirror(qty=0.6), pos=None)   # 内存空仓，交易所 0.6
    eng._gate_pending_single_position = types.MethodType(
        DecisionEngine._gate_pending_single_position, eng)
    intent = types.SimpleNamespace(thesis_id="t2", meta={"kind": KIND_ENGULF})
    import asyncio
    res = asyncio.get_event_loop().run_until_complete(
        eng._gate_pending_single_position(intent, {}))
    assert res is not None and res.ok is False
    assert "交易所净仓" in res.detail
    # 证据要写进留痕：镜像版本 + 数据年龄
    assert "镜像 v" in res.detail


def test_内存与交易所一致时闸门放行():
    """不能因为加了证据就把正常路径也拦掉。"""
    eng = _engine(_mirror(qty=0.0), pos=None)
    eng._gate_pending_single_position = types.MethodType(
        DecisionEngine._gate_pending_single_position, eng)
    intent = types.SimpleNamespace(thesis_id="t3", meta={"kind": KIND_ENGULF})
    import asyncio
    res = asyncio.get_event_loop().run_until_complete(
        eng._gate_pending_single_position(intent, {}))
    assert res is None, "空仓且证据充分，闸门不该拦"


# ------------------------------------------------------------ 分歧纠正

def test_分歧会留痕并触发立即对账():
    """T211 验收第 3 条：从「只记分歧」升级为「纠正内存 + 留痕」。"""
    eng = _engine(_mirror(qty=0.9), pos=None)
    eng.db = types.SimpleNamespace(
        log_risk=lambda k, d="": eng._risks.append((k, d)))
    eng._align_memory_with_mirror()
    assert any(k == "memory_vs_mirror_diverged" for k, _ in eng._risks)
    assert getattr(eng, "_force_reconcile_now", False) is True, (
        "分歧没有触发立即对账 —— 又要等 5 分钟，那正是 T212/new 的问题")


def test_分歧纠正不直接改内存_不产生重复动作():
    """★ 纠正只允许「触发对账」，不许直接改 self.pos。

    交易所只给净持仓，不给按来源拆分；把净额写进 self.pos 会把人工仓
    算成系统仓，于是策略规则去平用户的仓（§13.2 裁决 C 明令禁止）。
    """
    pos = {"qty": 0.0, "side": "long"}
    eng = _engine(_mirror(qty=0.9), pos=pos)
    eng._align_memory_with_mirror()
    assert pos["qty"] == 0.0, "纠正直接改了内存仓位 —— 会造成重复开平仓"
    assert not hasattr(eng, "orders_to_place")


def test_分歧纠正有节流_不刷屏():
    """每拍都强制对账会打爆接口限频并把日志刷满。"""
    eng = _engine(_mirror(qty=0.9), pos=None)
    eng._align_memory_with_mirror()
    first = [k for k, _ in eng._risks].count("memory_vs_mirror_diverged")
    eng._force_reconcile_now = False
    for _ in range(5):
        eng._align_memory_with_mirror()
    again = [k for k, _ in eng._risks].count("memory_vs_mirror_diverged")
    assert first == again == 1, "分歧被反复留痕（%d → %d）" % (first, again)


def test_陈旧时不纠正_只等自愈():
    """陈旧视图说「仓位不对」可能只是推流断了；照它纠正在断线期会刷屏。"""
    eng = _engine(_mirror(qty=0.9, stale=True))
    eng._align_memory_with_mirror()
    assert eng._risks == [], "陈旧的镜像不该驱动纠正"
    assert getattr(eng, "_force_reconcile_now", False) is False


def test_未知时不纠正也不留痕():
    """known=False 时什么都不做：拿「不知道」纠错只会把好数据改坏。"""
    eng = _engine(_mirror(qty=0.0, synced=False))
    eng._align_memory_with_mirror()
    assert eng._risks == []
    assert getattr(eng, "_force_reconcile_now", False) is False
