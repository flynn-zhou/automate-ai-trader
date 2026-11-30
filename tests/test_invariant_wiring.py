# -*- coding: utf-8 -*-
"""不变量自检在引擎里的接线测试（`_check_invariants` / `_invariant_snapshot`）。

★ 这里要钉住的不是「它能报警」（那在 `test_invariants.py` 里用纯函数钉），
  而是**它不会伤到交易**：

  一条自检如果自己会抛异常、会刷爆日志、会在没配 webhook 时每 5 分钟重试，
  那它就不是护栏，而是新的故障源。护栏必须比它保护的东西更笨、更稳。
"""
import types

import pytest

import ai_trader.trading.engine as E
from ai_trader.trading import invariants as INV


class _Db(object):
    def __init__(self):
        self.risks = []
        self.orders = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def working_orders(self, active_only=True, limit=50):
        return list(self.orders)

    def kinds(self):
        return [k for k, _ in self.risks]


def _adopted(**kw):
    """线上 11-30 的真实形状：0.001 多单、系统侧止损已清零、用户止损 58500。"""
    slot = {"side": "long", "qty": 0.001, "entry": 59587.0, "stop": 0.0,
            "user_stop": 58500.0, "r_dist": 1087.0, "liq": 54000.0,
            "entry_ts": 1796024235367}
    slot.update(kw)
    return slot


_METHODS = ("_adopted_slot", "_guard_config_for_observe",
            "_invariant_snapshot", "_check_invariants")


def _engine(adopted=None, pos=None, orders=()):
    st = types.SimpleNamespace()
    st.db = _Db()
    st.db.orders = list(orders)
    st.pos = pos
    st.adopted_pos = adopted
    st._last_equity = 106.67
    st.tcfg = types.SimpleNamespace(symbol="BTCUSDT")
    for name in _METHODS:
        raw = E.DecisionEngine.__dict__.get(name)
        if raw is None:
            continue
        if isinstance(raw, staticmethod):
            setattr(st, name, raw.__func__)
            continue
        fn = getattr(raw, "__func__", raw)
        setattr(st, name, types.MethodType(fn, st))
    return st


def _slots(st):
    """把 `_adopted_slot()` 接到这个简单命名空间上（它本体的实现要读一堆东西）。"""
    st._adopted_slot = lambda: (st.adopted_pos, None)


# --------------------------------------------------------------- 快照适配
def test_快照能取到接管仓和用户的止损():
    st = _engine(adopted=_adopted())
    _slots(st)
    snap = st._invariant_snapshot(59600.0)
    assert snap.adopted["user_stop"] == pytest.approx(58500.0)
    assert snap.adopted["stop"] == 0.0
    assert snap.adopted_on() is True
    assert snap.price == 59600.0


def test_快照只把purpose为stop的单算进止损单():
    """`own_stop_orders` 必须只有止损单：把限价单算进去会让 I4 误报。"""
    st = _engine(adopted=_adopted(), orders=[
        {"client_order_id": "AI-SL-1796024235367", "purpose": "stop",
         "stop_price": 58622.774},
        {"client_order_id": "AI-pend-take", "purpose": "entry",
         "stop_price": 0.0},
    ])
    _slots(st)
    snap = st._invariant_snapshot(59587.0)
    assert snap.own_stop_orders == (("AI-SL-1796024235367", 58622.774),)


def test_快照读挂单失败时退化成空而不是抛():
    """`working_orders` 抛异常时应该少一条断言，而不是让整个 tick 挂掉。"""
    st = _engine(adopted=_adopted())
    _slots(st)

    def boom(*a, **kw):
        raise RuntimeError("db locked")

    st.db.working_orders = boom
    snap = st._invariant_snapshot(59587.0)
    assert snap.own_stop_orders == ()


def test_没有接管仓时快照里是None():
    st = _engine(adopted=None)
    _slots(st)
    snap = st._invariant_snapshot(59600.0)
    assert snap.adopted is None
    assert snap.adopted_on() is False


# --------------------------------------------------------------- 节流
def test_五分钟内只跑一次():
    st = _engine(adopted=_adopted())
    _slots(st)
    calls = []
    orig = INV.check
    try:
        import ai_trader.trading.invariants as inv_mod
        inv_mod.check = lambda snap: (calls.append(snap), [])[1]
        st._check_invariants(59600.0, 1_000_000)
        st._check_invariants(59600.0, 1_000_100)      # 100ms 后 -> 跳过
        st._check_invariants(59600.0, 1_000_000 + 300_000)  # 到点 -> 再跑
    finally:
        inv_mod.check = orig
    assert len(calls) == 2


# --------------------------------------------------------------- 只报不修
def test_自检不碰仓位和挂单():
    """★ 护栏一旦开始修复，它自己就成了新的决策来源（又多一处真相）。"""
    adopted = _adopted(stop=58622.774)          # 制造一条致命违规
    st = _engine(adopted=adopted)
    _slots(st)
    before = dict(st.adopted_pos)
    st._check_invariants(59600.0, 1_000_000)
    assert st.adopted_pos == before, "自检改了仓位"
    assert st.db.orders == []                      # 没有撤单动作


# --------------------------------------------------------------- 记账与告警
def test_致命违规写进风控表():
    st = _engine(adopted=_adopted(stop=58622.774))
    _slots(st)
    st._check_invariants(59600.0, 1_000_000)
    assert "invariant_violated" in st.db.kinds()


def test_同一条违规不重复记账():
    """5 分钟一条同样的话会把真信号淹掉（11-25 有过 1725 条/小时的先例）。"""
    st = _engine(adopted=_adopted(stop=58622.774))
    _slots(st)
    st._check_invariants(59600.0, 1_000_000)
    n1 = len(st.db.risks)
    st._check_invariants(59600.0, 1_000_000 + 300_000)
    st._check_invariants(59600.0, 1_000_000 + 600_000)
    assert len(st.db.risks) == n1, "同一违规被重复记账"


def test_没有webhook时不反复重建通知器():
    """`feishu_notifier("")` 返回 None。若拿 None 当"没初始化"，
    就会每 5 分钟重建一次（虽然便宜，但这是个错误的状态机）。"""
    st = _engine(adopted=_adopted(stop=58622.774))
    _slots(st)
    tries = []

    import ai_trader.guard as G
    orig = G.feishu_notifier
    try:
        G.feishu_notifier = lambda wh: (tries.append(wh), None)[1]
        st._check_invariants(59600.0, 1_000_000)
        st._check_invariants(59600.0, 1_000_000 + 300_000)
    finally:
        G.feishu_notifier = orig
    assert len(tries) == 1, "没配 webhook 时被反复重建了 %d 次" % len(tries)


def test_飞书推送失败不影响后续():
    st = _engine(adopted=_adopted(stop=58622.774))
    _slots(st)

    def boom(title, body):
        raise RuntimeError("network down")

    st._inv_notify = boom
    st._check_invariants(59600.0, 1_000_000)   # 不许抛
    assert "invariant_violated" in st.db.kinds()


def test_恢复正常时留一条归零日志():
    st = _engine(adopted=_adopted(stop=58622.774))
    _slots(st)
    st._check_invariants(59600.0, 1_000_000)       # 有违规
    assert st._inv_sig
    st.adopted_pos["stop"] = 0.0                    # 修好
    st._check_invariants(59600.0, 1_000_000 + 300_000)
    assert st._inv_sig == ""


def test_一切正常时首轮也要留一行():
    """★ 「自检在跑且五项都过」与「自检根本没被调用」在日志里必须能区分。

    这是本模块要消灭的那类静默：闸没数据 / 闸没触发 / 闸压根没接线，
    三者日志输出一样。所以首轮通过必须留一行，之后才静默。
    """
    st = _engine(adopted=_adopted())
    _slots(st)
    lines = []
    import logging
    h = logging.Handler()
    h.emit = lambda rec: lines.append(rec.getMessage())
    lg = logging.getLogger(E.__name__)
    lg.addHandler(h)
    old = lg.level
    lg.setLevel(logging.INFO)
    try:
        st._check_invariants(59600.0, 1_000_000)
        st._check_invariants(59600.0, 1_000_000 + 300_000)   # 第二轮不重复
    finally:
        lg.removeHandler(h)
        lg.setLevel(old)
    assert any("首轮自检通过" in ln for ln in lines), (
        "一切正常时完全静默，无法区分「没违规」和「没跑」")
    assert sum(1 for ln in lines if "首轮自检通过" in ln) == 1, "重复刷日志"


# --------------------------------------------------------------- 自己崩了
def test_自检抛异常只记一条事件不影响交易():
    st = _engine(adopted=_adopted())
    _slots(st)

    def boom(price):
        raise ValueError("snapshot broken")

    st._invariant_snapshot = boom
    st._check_invariants(59600.0, 1_000_000)       # 不许抛
    assert "invariant_check_error" in st.db.kinds()


def test_log_risk也抛时依然不炸():
    """最坏情况：DB 也坏了。自检必须静默放弃，绝不能把 tick 带走。"""
    st = _engine(adopted=_adopted())
    _slots(st)

    def boom(price):
        raise ValueError("snapshot broken")

    def db_boom(kind, detail=""):
        raise RuntimeError("db gone")

    st._invariant_snapshot = boom
    st.db.log_risk = db_boom
    st._check_invariants(59600.0, 1_000_000)       # 不许抛
