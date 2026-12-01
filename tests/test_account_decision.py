"""第 2 期：决策读账户镜像 + stale 的不对称策略 + 守卫的守卫。

三条要证明的事：

1. **stale 时拒开仓，并且文案说「过期」而不是「没钱」**
   —— 这两句话混成一个，下次排查会一路追错方向。

2. **stale 时一张人工单都不撤**
   —— 状态都不可信了，凭什么动人家的单。

3. **账户循环静默超过阈值时，决策循环要报出来**
   —— watchdog 自己也会死，它必须被唯一确定在跑的循环看着。
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

import ai_trader.trading.engine as E
from ai_trader.account import policy as P


# --------------------------------------------------------------- 替身

class _DB:
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, detail))

    def kinds(self):
        return [k for k, _ in self.risks]


class _Order:
    def __init__(self, cid, qty=0.04, px=56423.0):
        self.client_id = cid
        self.order_id = "1"
        self.qty = qty
        self.price = px
        self.stop_price = 0.0
        self.reduce_only = False
        self.status = "NEW"
        self.working = True


class _Ex:
    def __init__(self, avail=52.72, orders=None, free_on_cancel=0.0):
        self._avail = avail
        self._orders = list(orders or [])
        self._free_on_cancel = float(free_on_cancel)
        self.cancelled = []
        self.avail_calls = 0

    async def available_margin(self):
        self.avail_calls += 1
        return self._avail

    async def open_orders(self):
        return list(self._orders)

    async def query_order(self, client_id="", order_id=""):
        return None

    async def cancel_order(self, client_id="", order_id=""):
        self.cancelled.append(client_id)
        # 撤单释放保证金：不模拟这个，就测不出「够用即停」到底停没停
        self._avail += self._free_on_cancel
        return True


class _Mirror:
    """只实现决策侧用到的那几个方法。"""

    def __init__(self, available=52.72, stale=False, reason="", age_ms=0,
                 beat=None):
        self._snap = {"available": available, "stale": stale,
                      "stale_reason": reason, "age_ms": age_ms,
                      "balance": 117.0, "equity": 106.94,
                      "positions": [], "orders": []}
        self._beat = int(time.time() * 1000) if beat is None else beat

    def snapshot(self):
        return dict(self._snap)

    def loop_beat_ts(self):
        return self._beat


def _env(ex, mirror):
    st = SimpleNamespace()
    st.ex = ex
    st.db = _DB()
    st.account = mirror
    st.pushes = []
    st._account_silent_reported = False
    st._sizing_params = lambda: {"sizing.leverage": 22.0}
    for name in ("_gate_pending_margin", "_pending_need_margin",
                 "_reclaim_margin", "_watch_account_loop",
                 # 归属判定的唯一口径：两条撤单路径都要经过它
                 "_is_ours"):
        setattr(st, name, getattr(E.DecisionEngine, name).__get__(st))
    return st


def _push(self, title, body="", **kw):
    self.pushes.append((title, body, kw))


def _intent():
    return SimpleNamespace(strategy="pending", side="long", entry=60000.0,
                           stop=59000.0, order_type="LIMIT",
                           client_id="AI-pend-1", thesis_id="tid-1")


async def _gate(st):
    ctx = {"qty": 0.01, "leverage": 22.0, "risk_actual": 8.0, "risk_cap": 8.0}
    res = await st._gate_pending_margin(_intent(), ctx)
    return res, ctx


# --------------------------------------------------------------- 1. stale 拒开仓

@pytest.mark.asyncio
async def test_账户陈旧时拒开仓且文案说过期不说没钱():
    ex = _Ex(avail=52.72)
    st = _env(ex, _Mirror(available=52.72, stale=True,
                          reason="poll_timeout", age_ms=187_000))
    st._push = _push.__get__(st)
    res, _ctx = await _gate(st)

    assert res.ok is False, "账户状态过期却放行开仓"
    assert "过期" in res.detail, "没说清是「过期」：%s" % res.detail
    assert "不足" not in res.detail, (
        "把「不知道」说成了「没钱」—— 这正是要修的那个原罪")
    assert "187" in res.detail, "没写清过期了多少秒，事后无法判断严重程度"
    assert "pending_margin_stale" in st.db.kinds()
    assert ex.avail_calls == 0, "陈旧时还去现查 REST，等于绕过了镜像"
    assert ex.cancelled == [], "账户状态不可信还去撤人工单"


@pytest.mark.asyncio
async def test_陈旧时不撤任何人工单():
    """状态都不可信了，凭什么动人家的单。"""
    ex = _Ex(avail=5.0, orders=[_Order("aos_user_a"), _Order("aos_user_b")])
    st = _env(ex, _Mirror(available=5.0, stale=True,
                          reason="poll_timeout", age_ms=200_000))
    st._push = _push.__get__(st)
    res, _ = await _gate(st)
    assert res.ok is False
    assert ex.cancelled == [], "陈旧状态下撤了 %r" % (ex.cancelled,)


# --------------------------------------------------------------- 2. 正常时读镜像

@pytest.mark.asyncio
async def test_账户正常时用镜像的可用余额_不现查REST():
    ex = _Ex(avail=52.72)
    st = _env(ex, _Mirror(available=1000.0, stale=False))
    st._push = _push.__get__(st)
    res, ctx = await _gate(st)
    assert res.ok is True
    assert ex.avail_calls == 0, "已经镜像了还现查 REST（两个来源）"
    assert ctx["avail_margin"] == pytest.approx(1000.0), (
        "用的是 REST 的 52.72 而不是镜像的 1000 —— 读的还是旧路径")


@pytest.mark.asyncio
async def test_没有账户镜像时行为与改造前逐字一致():
    """回落路径必须完全不变，否则「关掉账户模块」就不是安全回退。"""
    ex = _Ex(avail=52.72)
    st = _env(ex, None)
    st._push = _push.__get__(st)
    res, ctx = await _gate(st)
    assert res.ok is True
    assert ex.avail_calls == 1, "没有镜像时应当回落成现查 REST"
    assert ctx["avail_margin"] == pytest.approx(52.72)


@pytest.mark.asyncio
async def test_镜像说不够时才走撤单流程_且够用即停():
    ex = _Ex(avail=5.0,
             orders=[_Order("aos_user_a", qty=0.04, px=56423.0),
                     _Order("aos_user_b", qty=0.03, px=56823.0)],
             free_on_cancel=2000.0)
    st = _env(ex, _Mirror(available=5.0, stale=False))
    st._push = _push.__get__(st)
    res, _ = await _gate(st)
    # 需要 0.01*60000/22 = 27.3U；撤第一张后 2005U 已足够
    assert res.ok is True
    assert ex.cancelled == ["aos_user_a"], (
        "撤了 %r —— 够用即停，第二张不该动" % (ex.cancelled,))


# --------------------------------------------------------------- 归属唯一口径

def _ours_env(ledger_ids=None, boom=False):
    st = SimpleNamespace()
    st.account = None
    if ledger_ids is not None or boom:
        class _A:
            def ledger_ids(self):
                if boom:
                    raise OSError("账本读不了")
                return set(ledger_ids or ())
        st.account = _A()
    st._is_ours = E.DecisionEngine._is_ours.__get__(st)
    return st


def test_归属_账本优先_名字不带AI也认作我方():
    st = _ours_env({"mybot-7"})
    assert st._is_ours("mybot-7") is True, "账本里有的单必须判为我方"
    assert st._is_ours("aos_user_a") is False


def test_归属_没有账本时退回前缀():
    """第 3 期上线前挂出去的单只能靠前缀，这条保它们不被误撤。"""
    st = _ours_env()
    assert st._is_ours("AI-pend-abc") is True
    assert st._is_ours("aos_mjkqhAO77hwbHd9tiAcN") is False


def test_归属_读账本失败退回前缀而不是抛异常():
    """归属判断在撤单链路上：抛异常会让整条链断掉，比判得保守糟得多。"""
    st = _ours_env(boom=True)
    assert st._is_ours("AI-pend-abc") is True
    assert st._is_ours("aos_user_a") is False


def test_归属_空client_id绝不可能是我方():
    assert _ours_env()._is_ours("") is False


# --------------------------------------------------------------- 3. 守卫的守卫

@pytest.mark.asyncio
async def test_账户循环静默超过阈值要报出来():
    now = int(time.time() * 1000)
    st = _env(_Ex(), _Mirror(beat=now - P.LOOP_SILENT_MS - 5_000))
    st._push = _push.__get__(st)
    st._watch_account_loop()
    assert "account_loop_silent" in st.db.kinds(), (
        "账户循环静默了却没人报 —— watchdog 死了就没人管兜底了")
    assert st.pushes, "静默是 CRITICAL，必须推送"


@pytest.mark.asyncio
async def test_账户循环心跳正常时不报():
    now = int(time.time() * 1000)
    st = _env(_Ex(), _Mirror(beat=now - 1_000))
    st._push = _push.__get__(st)
    st._watch_account_loop()
    assert st.db.kinds() == []
    assert st.pushes == []


@pytest.mark.asyncio
async def test_同一次静默不重复刷():
    now = int(time.time() * 1000)
    st = _env(_Ex(), _Mirror(beat=now - P.LOOP_SILENT_MS - 5_000))
    st._push = _push.__get__(st)
    st._watch_account_loop()
    st._watch_account_loop()
    assert st.db.kinds().count("account_loop_silent") == 1, "同一个故障刷了多条"


@pytest.mark.asyncio
async def test_还没打过心跳时不报_避免启动瞬间误报():
    st = _env(_Ex(), _Mirror(beat=0))
    st._push = _push.__get__(st)
    st._watch_account_loop()
    assert st.db.kinds() == []


@pytest.mark.asyncio
async def test_没有账户镜像时静默检查直接跳过():
    st = _env(_Ex(), None)
    st._push = _push.__get__(st)
    st._watch_account_loop()
    assert st.db.kinds() == []


# --------------------------------------------------------------- 调用点纪律

def test_静默检查必须是同步函数():
    """★ 这条是 2026-12-01 那个生产 bug 的化石。

    第一版写成 `async def`，而 `_step` 里调用它时没有 await ——
    生产里这一整段**从来没跑过**，只留下启动时的一条
    `RuntimeWarning: coroutine ... was never awaited`。

    而当时 5 个单测全绿，因为它们写的是 `await st._watch_account_loop()`：
    测试比生产多做了一件事。让测试变绿的原因与它声称守护的行为无关，
    这就是「假绿测试」。

    所以这里钉死「它不许是协程」：同步函数根本没法被漏 await。
    """
    import inspect
    assert not inspect.iscoroutinefunction(E.DecisionEngine._watch_account_loop), (
        "静默检查又变成协程了 —— 调用点不带 await，那段会静默不执行")


def test_决策循环里确实调用了静默检查():
    """光有函数不算数：得证明 `_step` 里真的调了它。"""
    import ast
    import inspect
    src = inspect.getsource(E.DecisionEngine._step)
    tree = ast.parse(_dedent_src(src))
    calls = [n for n in ast.walk(tree)
             if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute)
             and n.func.attr == "_watch_account_loop"]
    assert calls, "`_step` 里没有调用账户静默检查 —— 守卫死了没人知道"


def test_静默检查在_step最前面_不会被任何提前返回跳过():
    """`_step` 后面有几处会 `return`（拿不到权益、没有价格）。

    「账户循环死了」与有没有价格无关。放在分支之后就会被那些 return
    跳过 —— 那正是本仓库第 124 轮「防护只包了一半 try」的同族形状。
    """
    import ast
    import inspect
    src = inspect.getsource(E.DecisionEngine._step)
    tree = ast.parse(_dedent_src(src))
    seq = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            seq.append((node.lineno, node.func.attr))
    seq.sort()
    idx = [i for i, (_l, a) in enumerate(seq) if a == "_watch_account_loop"][0]
    before = [a for _l, a in seq[:idx]]
    assert set(before) <= {"_watch_executor_halt"}, (
        "静默检查前面已经调用了 %r —— 那些调用一旦提前 return，"
        "静默检查就被跳过了" % (before,))


def _dedent_src(src: str) -> str:
    """把方法的源码去掉一级缩进，才能嗅探出顶层语句顺序。"""
    lines = src.splitlines()
    pad = len(lines[0]) - len(lines[0].lstrip())
    return "\n".join(l[pad:] for l in lines)
