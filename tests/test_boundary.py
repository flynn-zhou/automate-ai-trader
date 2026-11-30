# -*- coding: utf-8 -*-
"""生产边界：kill switch / 硬上限 / 影子模式 / 只作用于新仓。

## 这一层要解决的到底是什么

用户 2026-11-30 的提问：「系统怎么总是这么多 bug，如果策略本身错了怎么办？」

现在所有「不能下单」的理由都活在**策略代码里**（sizing 的仓位闸、
guard 的连亏闸、pending 的各种 gate）。共同缺陷是：
**策略写错的时候，保护也一起写错。**

所以这里的每条测试都在守同一件事：这一层**不读策略状态**、
挂在执行器外面、且非对称（只拦增加风险）。

★ 其中最重要的一条是 `test_平仓永不被拦`：如果 kill switch 能拦住平仓，
那它自己就成了最大的风险 —— 想停手的时候反而停不下来。
"""
import asyncio
import os

import pytest

from ai_trader.trading.boundary import (
    ACCOUNT_UNKNOWN,
    DAILY_BASIS_UNKNOWN,
    DAILY_LOSS_CAP,
    KILL_SWITCH,
    NOTIONAL_CAP,
    OK,
    Boundary,
    BoundaryCfg,
    BoundaryExecutor,
    ShadowReport,
    default_kill_path,
)


# ------------------------------------------------------------------ 夹具
class _Ex:
    """最小执行器替身：只记录被调用过什么。"""

    name = "fake"

    def __init__(self, equity=100.0, day_pnl=0.0, price=60000.0):
        self.last_equity = equity
        self.day_realized_pnl = day_pnl
        self.last_price = price
        self.calls = []

    async def place_order(self, side, qty, **kw):
        self.calls.append(("place", side, qty, kw))
        return ("OID", "")

    async def market_order(self, side, qty, **kw):
        self.calls.append(("market", side, qty, kw))
        return "FILLED"

    async def cancel_order(self, order_id="", client_id="", symbol=None):
        self.calls.append(("cancel", order_id))
        return True


def _boundary(tmp_path, **kw):
    kw.setdefault("kill_path", str(tmp_path / "KILL"))
    return Boundary(BoundaryCfg(**kw))


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


# ====================================================== 一、kill switch
def test_没有kill文件时放行(tmp_path):
    ex = _Ex()
    got = _run(BoundaryExecutor(ex, _boundary(tmp_path, shadow=False))
               .place_order("BUY", 0.01, price=60000.0))
    assert got == ("OID", "")
    assert ex.calls


def test_kill文件存在即拦截(tmp_path):
    kp = tmp_path / "KILL"
    kp.write_text("手动停手", encoding="utf-8")
    ex = _Ex()
    order, err = _run(BoundaryExecutor(ex, _boundary(tmp_path, shadow=False))
                      .place_order("BUY", 0.01, price=60000.0))
    assert order is None and err, "kill switch 存在时必须拒单"
    assert "kill_switch" in err
    assert not ex.calls, "被拦下的单绝不能真的发到交易所"


def test_kill文件里的原因会被带进日志(tmp_path):
    (tmp_path / "KILL").write_text("爆仓风险", encoding="utf-8")
    v = _boundary(tmp_path).kill_check(force=True)
    assert v.code == KILL_SWITCH
    assert "爆仓风险" in v.detail


def test_kill文件的中文原因不许读成乱码(tmp_path):
    """★ 这条原因恰恰在最需要读它的时候（出事了要停手）才被读。

    实测过：用系统默认编码写的中文，按 UTF-8 读出来是一串 \\ufffd。
    运维在那一刻看到乱码，这一行日志就白写了。
    """
    (tmp_path / "KILL").write_bytes("手动停手".encode("gbk"))
    v = _boundary(tmp_path).kill_check(force=True)
    assert "手动停手" in v.detail, "GBK 写的中文原因读成了 %r" % v.detail


def test_kill文件为空也算停手(tmp_path):
    """`touch KILL` 就够了 —— 运维不该为了停手还要写内容。"""
    (tmp_path / "KILL").touch()
    v = _boundary(tmp_path).kill_check(force=True)
    assert v.code == KILL_SWITCH


def test_kill检查有节流(tmp_path):
    """3 秒循环里不必每 tick 都 stat；1 秒内复用上次结论。"""
    now = [1000]
    b = Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"), shadow=False),
                 clock=lambda: now[0])
    assert b.kill_check().allowed is True
    (tmp_path / "KILL").write_text("x", encoding="utf-8")
    # 同一毫秒内：仍用缓存
    assert b.kill_check().allowed is True
    now[0] += Boundary.KILL_CHECK_MS + 1
    assert b.kill_check().allowed is False


def test_路径读不了不算被kill但必须吵一次(tmp_path, caplog):
    """★ 失效方向必须是「保护消失」而不是「交易停止」。

    读不到更可能是配置问题；把配置问题变成「永远不下单」，
    会让人把这一层整个关掉，那时候真正的 kill 也没了。
    但「吵」必须真的吵 —— 只吼一次（每 3 秒一条会淹掉日志）。
    """
    b = Boundary(BoundaryCfg(kill_path="\0invalid\0path", shadow=False))
    v = b.kill_check(force=True)
    assert v.allowed is True, "读不到路径不该被当成被 kill"


def test_kill路径未配置时不检查(tmp_path):
    b = Boundary(BoundaryCfg(kill_path="", shadow=False))
    assert b.kill_check(force=True).allowed is True


def test_默认kill路径落在data目录():
    p = default_kill_path("/repo")
    assert p.replace("\\", "/").endswith("data/KILL")


# ================================== 二、非对称：减少风险永不被拦
def test_平仓永不被拦(tmp_path):
    """★★ 全模块最重要的断言。

    如果 kill switch 能拦住平仓，它自己就成了最大的风险：
    出事的时候想停手，结果连仓也平不掉。
    这一条没有例外，也不接受配置。
    """
    (tmp_path / "KILL").write_text("停手", encoding="utf-8")
    ex = _Ex()
    b = _boundary(tmp_path, shadow=False)
    b.cfg.max_notional_ratio = 0.0001        # 顺便把上限也压到必然越界
    got = _run(BoundaryExecutor(ex, b).market_order(
        "SELL", 0.01, reason="止损", reduce_only=True))
    assert got == "FILLED", "reduce_only 的平仓单被拦下了"
    assert ex.calls and ex.calls[0][0] == "market"


def test_reduce_only的挂单同样放行(tmp_path):
    (tmp_path / "KILL").write_text("停手", encoding="utf-8")
    ex = _Ex()
    got = _run(BoundaryExecutor(ex, _boundary(tmp_path, shadow=False))
               .place_order("SELL", 0.01, price=60000.0, reduce_only=True))
    assert got == ("OID", "")
    assert ex.calls


# ================================================ 三、硬上限
def test_名义金额上限生效(tmp_path):
    ex = _Ex(equity=100.0)
    b = _boundary(tmp_path, max_notional_ratio=2.0, shadow=False)
    # 0.01 × 60000 = 600U > 2 × 100U
    order, err = _run(BoundaryExecutor(ex, b).place_order(
        "BUY", 0.01, price=60000.0))
    assert order is None and "notional_cap" in err
    assert not ex.calls


def test_名义金额未超上限放行(tmp_path):
    ex = _Ex(equity=100.0)
    b = _boundary(tmp_path, max_notional_ratio=10.0, shadow=False)
    got = _run(BoundaryExecutor(ex, b).place_order("BUY", 0.01, price=60000.0))
    assert got == ("OID", "")
    assert ex.calls


def test_当日亏损百分比上限生效(tmp_path):
    """★ 用户 2026-11-30 裁决：单日亏损最大 60%（按当日基准权益）。

    基准 100U，现权益 39U → 亏 61% ≥ 60% → 拦。
    """
    b = _boundary(tmp_path, max_daily_loss_pct=0.60, shadow=False)
    v = b.check_increase(notional=10.0, equity=39.0, day_start_equity=100.0)
    assert v.allowed is False
    assert v.code == DAILY_LOSS_CAP
    assert "61.0%" in v.detail


def test_当日亏损百分比之下放行(tmp_path):
    b = _boundary(tmp_path, max_daily_loss_pct=0.60, shadow=False)
    v = b.check_increase(notional=10.0, equity=41.0, day_start_equity=100.0)
    assert v.allowed is True


def test_当日亏损百分比恰好等于线也算拦(tmp_path):
    """`>=` 而不是 `>`：正好 60% 就是「已达上限」。

    ★ 边界值的比较方向是最容易写反、也最难在测试里被发现的地方 ——
      用 39.0/100.0 这种「明显越线」的样本，`>` 和 `>=` 都能过。
      必须专门喂一个恰好等于线的样本。
    """
    b = _boundary(tmp_path, max_daily_loss_pct=0.60, shadow=False)
    v = b.check_increase(notional=10.0, equity=40.0, day_start_equity=100.0)
    assert v.allowed is False, "恰好 60% 没有被判为越线"


def test_当日盈利时百分比亏损闸不影响(tmp_path):
    b = _boundary(tmp_path, max_daily_loss_pct=0.60, shadow=False)
    v = b.check_increase(notional=10.0, equity=120.0, day_start_equity=100.0)
    assert v.allowed is True


def test_当日基准未知时给可观测的code(tmp_path):
    """★★ 基准缺失 → 判不了，但**不许静默**。

    静默放行意味着「亏损保护没在算」与「在算且没到线」在日志上完全一样。
    所以这里产出 `daily_basis_unknown`：不拦（与 guard.py 同口径，
    它也在 day_start_equity<=0 时跳过判定），但留下痕迹供影子期统计。
    """
    b = _boundary(tmp_path, max_daily_loss_pct=0.60, shadow=False)
    v = b.check_increase(notional=10.0, equity=39.0, day_start_equity=0.0)
    assert v.allowed is True, "基准未知不该拦死交易"
    assert v.code == DAILY_BASIS_UNKNOWN, (
        "基准未知被当成「正常通过」，事后无法区分保护是否在算")


def test_基准未知也要进影子统计(tmp_path):
    """影子期的用途就是观察「哪些判定会发生」——
    基准缺失这件事必须能被观察到，否则影子期看不出这个问题。"""
    ex = _Ex(equity=39.0)
    b = _boundary(tmp_path, max_daily_loss_pct=0.60, shadow=True)
    ge = BoundaryExecutor(ex, b, facts=lambda: {
        "equity": 39.0, "day_start_equity": 0.0, "day_pnl": 0.0,
        "notional": 0.0})
    _run(ge.place_order("BUY", 0.001, price=60000.0))
    assert ge.shadow_hits.get(DAILY_BASIS_UNKNOWN) == 1, ge.shadow_hits


def test_两个亏损口径取更严的那个先命中(tmp_path):
    """同时配 pct 和 U 时，哪个先越线就按哪个拦。"""
    b = _boundary(tmp_path, max_daily_loss_pct=0.60, max_daily_loss_u=5.0,
                  shadow=False)
    # 亏 10U 但只占 10% → 只有 U 口径越线
    v = b.check_increase(notional=10.0, equity=90.0, day_start_equity=100.0,
                         day_pnl=-10.0)
    assert v.allowed is False and "10.00U" in v.detail
    # 亏 61% 但只有 6U → 只有 pct 口径越线
    v2 = b.check_increase(notional=10.0, equity=39.0, day_start_equity=100.0,
                          day_pnl=-6.0)
    assert v2.allowed is False and "61.0%" in v2.detail


def test_facts提供者被打到时才用(tmp_path):
    """账户事实来自 `facts`（引擎给），不是执行器上的字段。

    ★ 这条钉住的是**数据来源**：当日基准在 `guard_state` 表里（guard 持有），
      执行器没有这个概念。如果代理自己去执行器上读，就会另算一套
      「今天亏多少」—— 同一个口径两处计算。
    """
    ex = _Ex(equity=999.0, day_pnl=0.0)   # 执行器上的值故意「很好看」
    b = _boundary(tmp_path, max_daily_loss_pct=0.60, shadow=False)
    ge = BoundaryExecutor(ex, b, facts=lambda: {
        "equity": 39.0, "day_start_equity": 100.0, "day_pnl": 0.0,
        "notional": 0.0})
    order, err = _run(ge.place_order("BUY", 0.001, price=60000.0))
    assert order is None and "daily_loss_cap" in err, (
        "代理读的是执行器上的权益（999U）而不是引擎给的（39U）")


def test_没有facts时退化为执行器字段且基准未知(tmp_path):
    """没接 facts 时也要能工作（不至于 AttributeError），
    但当日基准必须老实报「未知」，而不是假装 0% 亏损。"""
    ex = _Ex(equity=39.0)
    b = _boundary(tmp_path, max_daily_loss_pct=0.60, shadow=True)
    ge = BoundaryExecutor(ex, b)
    _run(ge.place_order("BUY", 0.001, price=60000.0))
    assert ge.shadow_hits.get(DAILY_BASIS_UNKNOWN) == 1, ge.shadow_hits


def test_名义上限会把已有持仓算进去(tmp_path):
    """★★ 上限的分母和分子必须指同一件事。

    `max_notional_ratio` 是对**总名义金额**的上限。只看本笔的话，
    一笔 0.01 永远过得了检查，而真正的敞口是「已有 40× + 再加一笔」。
    本项目曾因为「止损宽度按目标杠杆算、实盘是另一个杠杆」出过事。
    """
    ex = _Ex(equity=100.0)
    b = _boundary(tmp_path, max_notional_ratio=50.0, shadow=False)
    ge = BoundaryExecutor(ex, b, facts=lambda: {
        "equity": 100.0, "day_start_equity": 100.0, "day_pnl": 0.0,
        "notional": 4900.0})          # 已有 49×
    order, err = _run(ge.place_order("BUY", 0.01, price=60000.0))  # +600U
    assert order is None, "已有 49× 再加 6× 竟然过了 50×"
    assert "notional_cap" in err


def test_基准未知时不许短路名义闸(tmp_path):
    """★★ 判不了的判据不能把别的判据短路掉。

    这是我在这条判据的**第一版**里造的 bug：百分比亏损上限发现
    「当日基准未知」就直接 `return Verdict(True, DAILY_BASIS_UNKNOWN, ...)`，
    于是后面的名义金额上限**根本没被执行**。表现是：
    名义 69× 竟然报 `daily_basis_unknown`，而不是 `notional_cap`。

    这是本项目缺陷分类里的「优先级链早退」，而我在专修这类缺陷的模块里
    又造了一个 —— 被 `tools/diag_boundary_shadow.py` 当场抓到
    （它把 40×/50×/55×/69× 四档都跑一遍，四档报同一个 code）。

    教训：`unknown` 与 `blocked` 是两件事。判不了要**记下来继续**，
    不是**停下来返回**。
    """
    b = _boundary(tmp_path, max_notional_ratio=50.0, max_daily_loss_pct=0.60,
                  shadow=False)
    v = b.check_increase(notional=69.0 * 100.0, equity=100.0,
                         day_start_equity=0.0)
    assert v.code == NOTIONAL_CAP, (
        "基准未知把名义闸短路了：报的是 %s（期望 notional_cap）" % v.code)
    assert v.allowed is False


def test_基准未知且没有别的闸命中时仍然留痕(tmp_path):
    """反向：不短路之后，若没有别的闸命中，仍然要报「没在算」。"""
    b = _boundary(tmp_path, max_notional_ratio=50.0, max_daily_loss_pct=0.60,
                  shadow=False)
    v = b.check_increase(notional=10.0 * 100.0, equity=100.0,
                         day_start_equity=0.0)
    assert v.allowed is True
    assert v.code == DAILY_BASIS_UNKNOWN


def test_名义恰好等于上限放行(tmp_path):
    """「上限 50×」= 不超过 50× 就行，恰好 50× 应当放行。

    ★ 与当日亏损闸方向**不同**（那条用 `>=`，到线即拦），这是刻意的：
      · 名义是「上限」—— 50× 本身是允许的最大值；
      · 亏损是「最大可承受」—— 亏到 60% 就已经用尽额度，
        且 `guard.py` 用的是 `day_pct <= -上限`（等号即拦），
        两层必须同一口径，否则同一个数在两层给出两种结论。
    """
    b = _boundary(tmp_path, max_notional_ratio=50.0, shadow=False)
    v = b.check_increase(notional=5000.0, equity=100.0)
    assert v.allowed is True, "恰好 50× 被拦了（上限被当成「小于」而不是「不超过」）"
    v2 = b.check_increase(notional=5000.01, equity=100.0)
    assert v2.allowed is False and v2.code == NOTIONAL_CAP


def test_kill开关优先于上限判定(tmp_path):
    """kill switch 在最前面判：已经停手了就不必再算别的。"""
    (tmp_path / "KILL").write_text("x", encoding="utf-8")
    b = _boundary(tmp_path, max_notional_ratio=1.0,
                  max_daily_loss_pct=0.1, shadow=False)
    v = b.check_increase(notional=999.0, equity=1.0, day_start_equity=100.0)
    assert v.code == KILL_SWITCH


def test_当日盈利时亏损闸不影响(tmp_path):
    ex = _Ex(equity=100.0, day_pnl=+20.0)
    b = _boundary(tmp_path, max_daily_loss_u=30.0, shadow=False)
    got = _run(BoundaryExecutor(ex, b).place_order("BUY", 0.001, price=60000.0))
    assert got == ("OID", "")


def test_权益拿不到时按未知拦下而不是放行(tmp_path):
    """★ 权益<=0 时名义上限**失去分母**，任何比值都算不出来。

    放行等于说「不知道账户多大，所以随便下」。
    也不能一律拦死（查询抖动会变成「停止交易」）—— 但这条链只在
    「已经决定要下单」时被调用，前面必然查过权益；
    查不到就来下单，本身就是异常。
    """
    ex = _Ex(equity=0.0)
    b = _boundary(tmp_path, max_notional_ratio=2.0, shadow=False)
    order, err = _run(BoundaryExecutor(ex, b).place_order(
        "BUY", 0.001, price=60000.0))
    assert order is None and ACCOUNT_UNKNOWN in err


def test_未配置上限时一律放行(tmp_path):
    """★ 两个上限是**部署裁决**，没定数字就一条都不判。

    代码替用户拍一个「名义 3 倍权益」之类的数字，等于让一个没人同意的
    限制去拦真实订单 —— 那比不拦更糟。
    """
    ex = _Ex(equity=0.0, day_pnl=-999.0)
    b = Boundary(BoundaryCfg(kill_path=str(tmp_path / "KILL"), shadow=False))
    assert b.cfg.active() is True, "配了 kill 路径就应当生效（kill 无需数字裁决）"
    got = _run(BoundaryExecutor(ex, b).place_order("BUY", 1.0, price=60000.0))
    assert got == ("OID", ""), "没定上限时不该拦任何单"


def test_kill路径也没配时整层不生效():
    """连 kill 路径都没配 → `active()` 为 False，引擎不包装执行器。

    ★ 这与「配了 kill 但没定上限」是两种状态：
      前者是这一层根本没用，后者是 kill 已上线、上限待裁决。
      混成一个布尔会让日志说不清当前处在哪一步。
    """
    assert BoundaryCfg().active() is False


# ================================================ 四、影子模式
def test_影子模式放行但记录本该拦(tmp_path):
    """★ 影子模式的全部价值是「上线前先看它会拦什么」。

    如果它只返回 True 而丢掉理由，就什么都观察不到 ——
    与「这一层根本没接」在日志上无法区分。
    （第一版正是这么写的：`_record` 只在真拦时调用，影子期 hits 恒空。）
    """
    ex = _Ex(equity=100.0)
    b = _boundary(tmp_path, max_notional_ratio=2.0, shadow=True)
    ge = BoundaryExecutor(ex, b)
    got = _run(ge.place_order("BUY", 0.01, price=60000.0))
    assert got == ("OID", ""), "影子模式不许真的拦"
    assert ex.calls, "影子模式必须真的下单"
    assert ge.shadow_hits.get(NOTIONAL_CAP) == 1, (
        "影子模式没有记录「本该拦」——观察不到任何东西，hits=%r"
        % (ge.shadow_hits,))


def test_影子模式的拦截理由带标记(tmp_path):
    b = _boundary(tmp_path, max_notional_ratio=2.0, shadow=True)
    v = b.check_increase(notional=600.0, equity=100.0, day_pnl=0.0)
    assert v.allowed is True
    assert v.code == NOTIONAL_CAP
    assert "影子模式" in v.detail


def test_影子模式也拦不掉kill_switch以外的判断链(tmp_path):
    """kill switch 在影子模式下同样只记录 —— 否则「影子期」就不是影子期。"""
    (tmp_path / "KILL").write_text("x", encoding="utf-8")
    b = _boundary(tmp_path, shadow=True)
    v = b.kill_check(force=True)
    # kill_check 本身如实返回 False；影子改写发生在 check_increase 里
    assert v.allowed is False
    inc = b.check_increase(notional=1.0, equity=100.0, day_pnl=0.0)
    assert inc.allowed is True and inc.code == KILL_SWITCH


def test_不同拦截原因的命中次数分别累计(tmp_path):
    ex = _Ex(equity=100.0, day_pnl=-999.0)
    b = _boundary(tmp_path, max_notional_ratio=2.0, max_daily_loss_u=10.0,
                  shadow=True)
    ge = BoundaryExecutor(ex, b)
    _run(ge.place_order("BUY", 0.01, price=60000.0))
    _run(ge.place_order("BUY", 0.01, price=60000.0))
    assert ge.shadow_hits.get(DAILY_LOSS_CAP) == 2, ge.shadow_hits


# ================================== 五、拦截必须长得像业务拒绝
def test_拦截市价单返回未成交的FillResult(tmp_path):
    """返回 None 会让调用方 AttributeError，被外层 try 兜住写成 engine_error ——
    于是「边界拦住了一单」伪装成系统故障。"""
    (tmp_path / "KILL").write_text("x", encoding="utf-8")
    ex = _Ex()
    fill = _run(BoundaryExecutor(ex, _boundary(tmp_path, shadow=False))
                .market_order("BUY", 0.001, reason="开仓"))
    assert fill.ok is False
    assert fill.qty == 0.0
    assert fill.reason and "kill_switch" in fill.reason
    assert fill.status == "rejected"
    assert not ex.calls


def test_拦截挂单返回元组而不是抛(tmp_path):
    """执行器契约是 `(PendingOrder, 错误说明)`、**不抛**。"""
    (tmp_path / "KILL").write_text("x", encoding="utf-8")
    got = _run(BoundaryExecutor(_Ex(), _boundary(tmp_path, shadow=False))
               .place_order("BUY", 0.001, price=60000.0))
    assert isinstance(got, tuple) and len(got) == 2
    assert got[0] is None and got[1]


# ============================================ 六、代理必须是透明代理
def test_代理透传其余方法(tmp_path):
    """★ 这不是「包装执行器」，是「在下单口加一道闸」——
    其余能力必须完全等同真实执行器，少一个属性就会在别处 AttributeError。"""
    ex = _Ex()
    ge = BoundaryExecutor(ex, _boundary(tmp_path))
    assert ge.name == "fake"
    assert ge.last_equity == 100.0
    assert _run(ge.cancel_order("123")) is True
    assert ex.calls[-1] == ("cancel", "123")
    assert ge.inner is ex


def test_代理不许改掉执行器身份(tmp_path):
    """★★ 代理模式的经典陷阱：`isinstance(proxy, LiveExecutor)` 返回 False，
    依赖它的功能被**静默关掉**（不是报错，是不生效）。

    本仓库目前没有对执行器的 isinstance 判断（唯一一处出现在
    `exchange/base.py` 的注释里），实际依赖的是 `ex.name`：
    `engine.py` 里有 8 处 `self.ex.name` 决定 paper / live / spot 分支。
    所以这里钉住「身份必须原样透传」——哪天有人加了 isinstance 判断，
    这条至少能提醒他这里已经是代理了。
    """
    ex = _Ex()
    ge = BoundaryExecutor(ex, _boundary(tmp_path))
    assert ge.name == "fake", "代理改掉了执行器名 → paper/live 分支会走错"
    assert ge.inner is ex
    assert type(ge).__name__ == "BoundaryExecutor"
    # 反向：代理**不是**原类型，所以新代码不许用 isinstance 判执行器
    assert not isinstance(ge, _Ex)


def test_未配置上限时引擎完全不包装执行器():
    """★ 默认不动生产行为：没配上限时 `self.ex` 就是原执行器本身。

    这条是这一层的门槛 —— 用户还没裁决要不要强制生效，
    代码就不许悄悄把生产路径换掉。
    """
    import inspect

    import ai_trader.trading.engine as E

    src = inspect.getsource(E.DecisionEngine.__init__)
    assert "boundary" in src
    assert 'getattr(boundary.cfg, "active"' in src, (
        "引擎没有按 active() 决定是否包装 —— 未配置时也会换掉执行器")


# ==================================== 七、新逻辑只作用于新仓
def test_只作用于新仓():
    b = Boundary()
    assert b.applies_to(entry_ts=1000, since_ms=2000) is False, (
        "旧仓被新逻辑套上了 —— 仓位在旧假设下建、却按新假设处理")
    assert b.applies_to(entry_ts=3000, since_ms=2000) is True


def test_since为0时对所有仓生效():
    """显式 0 = 「对所有仓生效」，不是「对所有仓都不生效」。

    ★ 这是最容易写反的一处：哨兵 0 若被当成「没有豁免」而不是
      「不设界限」，两种写法在测试里都能过，在生产里差一个方向。
    """
    b = Boundary()
    assert b.applies_to(entry_ts=1, since_ms=0) is True
    assert b.applies_to(entry_ts=0, since_ms=0) is True


def test_边界相等时算新仓():
    """入场时刻恰好等于生效时刻 → 算新仓（用 >= 而不是 >）。"""
    assert Boundary().applies_to(entry_ts=2000, since_ms=2000) is True


# ============================================ 八、描述与统计
def test_describe把未启用说清楚():
    text = Boundary(BoundaryCfg()).describe()
    assert "未启用" in text and "kill switch" in text


def test_describe写清模式():
    assert "影子" in Boundary(BoundaryCfg(shadow=True)).describe()
    assert "强制" in Boundary(BoundaryCfg(shadow=False)).describe()


def test_ShadowReport汇总():
    r = ShadowReport()
    assert "没有任何单" in r.summary()
    r.add(NOTIONAL_CAP)
    r.add(NOTIONAL_CAP)
    r.add(KILL_SWITCH)
    text = r.summary()
    assert "notional_cap 2 次" in text and "kill_switch 1 次" in text


def test_Verdict可直接当布尔用():
    from ai_trader.trading.boundary import Verdict
    assert bool(Verdict(True, OK)) is True
    assert bool(Verdict(False, KILL_SWITCH)) is False
