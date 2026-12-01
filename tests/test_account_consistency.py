# -*- coding: utf-8 -*-
"""一致性判定层的测试。

## 这一批测试在防什么

用户接受方案时补了一句：「这里容易出 bug，导致下单不成交！」

所以这里的测试**一半是防误拦**的。只测「该拦的拦住了」是不够的 ——
那样的测试全绿，生产上照样可能因为一次误拦而让策略永远开不出仓。
每个 `BLOCK` 断言旁边都要有一个「这个不该拦」的对照。
"""
import pytest

from ai_trader.account import consistency as CN


# --------------------------------------------------------------- 构造工具

def F(**kw):
    """默认「一切正常」的事实：空仓、无挂单、视图新鲜。"""
    base = dict(stale=False, stale_reason="", ledger={}, exchange_alive=set(),
                positions=[], open_orders=0)
    base.update(kw)
    return CN.Facts(**base)


def place(**kw):
    base = dict(client_id="AI-pend-t1", thesis_id="t1", side="BUY", qty=1.0,
                order_type="LIMIT", price=100.0, stop_price=None,
                reduce_only=False)
    base.update(kw)
    return base


# --------------------------------------------------------------- 正常放行

def test_全新计划正常放行():
    v = CN.judge_place(place(), F())
    assert v.allowed and v.code == CN.OK


def test_减风险单跳过所有增风险判定():
    """reduce_only / 带止损价的保护单：连视图陈旧都不拦。

    ★ 平不掉仓是无限风险。任何「为了安全而拦平仓」的设计都是反的。
    """
    for req in (place(reduce_only=True),
                place(stop_price=95.0)):
        v = CN.judge_place(req, F(stale=True, stale_reason="轮询超时"))
        assert v.allowed, "减风险单被拦了：%s" % (req,)


def test_视图陈旧时增风险被拦():
    v = CN.judge_place(place(), F(stale=True, stale_reason="轮询超时"))
    assert v.blocked and v.code == CN.STALE_VIEW
    assert "轮询超时" in v.detail


# --------------------------------------------------------------- 参数非法

@pytest.mark.parametrize("bad,field", [
    (dict(side=""), "side"),
    (dict(qty=0), "qty"),
    (dict(qty=-1), "qty"),
    (dict(price=0), "price"),
    (dict(order_type="WHAT"), "order_type"),
])
def test_参数非法一律拦(bad, field):
    v = CN.judge_place(place(**bad), F())
    assert v.blocked and v.code == CN.BAD_ARGS, field


def test_市价单不需要价格():
    v = CN.judge_place(place(order_type="MARKET", price=None), F())
    assert v.allowed


# --------------------------------------------------------------- 重复下单

def test_重复下单必须双源确认才拦():
    """账本 + 交易所都说「这张单还挂着」→ 拦。

    这就是用户举的例子：「已经挂了一单，再挂一单」。
    """
    f = F(ledger={"AI-pend-t1": {"status": "NEW", "thesis_id": "t1"}},
          exchange_alive={"AI-pend-t1"})
    v = CN.judge_place(place(), f)
    assert v.blocked and v.code == CN.DUP_CLIENT_ID


def test_只有账本说活时放行():
    """★ 防误拦的核心用例。

    账本说这张单还活着，但交易所的挂单簿里已经没有它 ——
    这是**账本漂移**（成交了没回写），不是重复下单。
    此时若拦，策略会因为自己的记账缺陷而永远开不出仓。
    """
    f = F(ledger={"AI-pend-t1": {"status": "NEW", "thesis_id": "t1"}},
          exchange_alive=set())
    v = CN.judge_place(place(), f)
    assert v.allowed, "账本漂移把正常下单拦住了 —— 这正是用户担心的误拦"
    assert v.severity == CN.WARN and "放行并记漂移" in v.detail


def test_SENDING状态不构成重复证据():
    """★ 防误拦：写好了账本但不知道交易所收没收到，不许当成重复。

    把它当证据的话，一次网络超时后的重试会被自己永久拦住 ——
    「一次抖动变成永久不成交」。
    """
    f = F(ledger={"AI-pend-t1": {"status": "SENDING", "thesis_id": "t1"}},
          exchange_alive={"AI-pend-t1"})
    v = CN.judge_place(place(), f)
    assert v.allowed, "SENDING 被当成重复了"


def test_同计划已有活单被拦():
    f = F(ledger={"AI-pend-old": {"status": "NEW", "thesis_id": "t1"}},
          exchange_alive={"AI-pend-old"})
    v = CN.judge_place(place(client_id="AI-pend-t1-new"), f)
    assert v.blocked and v.code == CN.DUP_THESIS
    assert "AI-pend-old" in v.detail


def test_不同计划互不影响():
    f = F(ledger={"AI-pend-a": {"status": "NEW", "thesis_id": "a"}},
          exchange_alive={"AI-pend-a"})
    v = CN.judge_place(place(thesis_id="b", client_id="AI-pend-b"), f)
    assert v.allowed


def test_无效计划已成交后允许再挂():
    """同一计划上一张单已经 FILLED → 允许再挂（这不是重复）。"""
    f = F(ledger={"AI-pend-old": {"status": "FILLED", "thesis_id": "t1"}},
          exchange_alive=set())
    v = CN.judge_place(place(client_id="AI-pend-new"), f)
    assert v.allowed


# --------------------------------------------------------------- 反向开仓

def test_反向开仓只警告不拦():
    """★ 防误拦：反手是设计内允许的动作，拦掉它等于让信号不成交。"""
    f = F(positions=[{"side": "long", "qty": 1.0}])
    v = CN.judge_place(place(side="SELL"), f)
    assert v.allowed, "反向开仓被拦了 —— 策略翻向会失去成交"
    assert v.code == CN.REVERSE_OPEN and v.severity == CN.WARN


def test_同向加仓不算反向():
    f = F(positions=[{"side": "long", "qty": 1.0}])
    v = CN.judge_place(place(side="BUY"), f)
    assert v.code == CN.OK


def test_空仓时任何方向都正常():
    for side in ("BUY", "SELL"):
        assert CN.judge_place(place(side=side), F()).code == CN.OK


# --------------------------------------------------------------- 撤单

def test_撤单正常放行():
    f = F(ledger={"AI-pend-t1": {"status": "NEW"}},
          exchange_alive={"AI-pend-t1"})
    v = CN.judge_cancel({"client_id": "AI-pend-t1", "reason": "state"}, f)
    assert v.allowed and v.code == CN.OK


def test_撤人工单没有凭证被拦():
    """SPEC §5.7 红线：撤人工单必须有已授权凭证（09:00 事故的教训）。"""
    v = CN.judge_cancel({"client_id": "MANUAL-1", "is_ours": False,
                         "warrant": None, "reason": "leverage"}, F())
    assert v.blocked and v.code == CN.MANUAL_NO_WARRANT


def test_撤人工单带已授权凭证放行():
    class W:
        granted = True
    v = CN.judge_cancel({"client_id": "MANUAL-1", "is_ours": False,
                         "warrant": W(), "reason": "leverage"}, F())
    assert v.allowed


def test_撤自己的单不需要凭证():
    v = CN.judge_cancel({"client_id": "AI-pend-t1", "is_ours": True,
                         "warrant": None, "reason": "state"}, F())
    assert v.allowed


def test_以保证金理由撤保护单被拦():
    v = CN.judge_cancel({"client_id": "AI-PROT-1", "is_ours": True,
                         "reduce_only": True, "reason": "margin"}, F())
    assert v.blocked and v.code == CN.REDUCE_ONLY_CANCEL


def test_以持仓理由撤保护单放行():
    v = CN.judge_cancel({"client_id": "AI-PROT-1", "is_ours": True,
                         "reduce_only": True, "reason": "state"}, F())
    assert v.allowed


def test_撤一张根本不存在的单是矛盾不是成功():
    """★ 用户举的第一个例子。

    旧行为：执行器查不到单就 `return True`，引擎记「已撤单」——
    系统对现实的认知错了，日志却说正常。现在必须给出矛盾结论。
    """
    v = CN.judge_cancel({"client_id": "AI-ghost", "reason": "state"}, F())
    assert v.code == CN.NO_SUCH_ORDER
    # 照发（幂等），但结论是矛盾 —— 调用方的措辞必须区分这两种事实
    assert v.allowed


def test_账本有而交易所没有是目的已达成():
    f = F(ledger={"AI-pend-t1": {"status": "NEW"}}, exchange_alive=set())
    v = CN.judge_cancel({"client_id": "AI-pend-t1", "reason": "state"}, f)
    assert v.code == CN.ALREADY_GONE


def test_矛盾结论与成功结论的措辞不同():
    """同一句「已撤单」不能同时表达两种事实。"""
    from ai_trader.account.gateway import OrderGateway
    ghost = CN.Verdict(CN.NO_SUCH_ORDER, CN.WARN, "x")
    gone = CN.Verdict(CN.ALREADY_GONE, CN.WARN, "x")
    ok = CN.Verdict()
    a = OrderGateway._cancel_text("CID", "", ghost)
    b = OrderGateway._cancel_text("CID", "", gone)
    c = OrderGateway._cancel_text("CID", "", ok)
    assert len({a, b, c}) == 3, "三种撤单事实必须有三句不同的话"


# --------------------------------------------------------------- 改杠杆

def test_改杠杆有挂单时只警告():
    v = CN.judge_leverage(5, F(open_orders=2))
    assert v.allowed and v.code == CN.LEVERAGE_BUSY


def test_改杠杆视图陈旧时拒绝():
    v = CN.judge_leverage(5, F(stale=True))
    assert v.blocked and v.code == CN.STALE_VIEW


def test_杠杆必须为正():
    assert CN.judge_leverage(0, F()).code == CN.BAD_ARGS


# --------------------------------------------------------------- 请求/拒绝契约

def test_拒绝原因可被引擎识别():
    v = CN.Verdict(CN.DUP_THESIS, CN.BLOCK, "t1 已有活单")
    line = CN.reject_line(v)
    assert CN.is_reject(line)
    assert "DUP_THESIS" in line and "t1 已有活单" in line


def test_交易所的失败不会被误认成一致性拒绝():
    """★ 这个区分是硬的：两类错误的处置完全不同（重试 vs 去查原因）。"""
    for msg in ("insufficient margin", "HTTP 400", "", None, "-2010 拒绝"):
        assert not CN.is_reject(msg), msg


def test_放行判定的line不含拒绝前缀():
    assert not CN.is_reject(CN.Verdict().line())
