# -*- coding: utf-8 -*-
"""挂单成交的四个判据（2026-12-01 生产事故）。

## 事故现场（全部来自生产库/日志，不是构造的）

用户在 17:00 看到「每 10 分钟一条 ERROR」：

    [挂单] 15m反包K|up|1796107500000|60539.6400 状态机推出终态 CLOSED_TP，
    但引擎没有对应的仓位事实 → 拦截（不落终态，退回 ARMED 重新判）

往前追，链条是这样的：

    10:11/10:15  同一个 thesis 把**同一笔** 0.02 成交落了两次账
                 （两份 trade 字段全同）→ 本地 −0.04 / 交易所 −0.02
    10:12        对账判 mismatch → 硬停（永不自动解除）→ 全天开仓被挡
    14:55~16:55  反包K 每根都发 place_order，25 次全被硬停拦下（applied=0）
    15:00        状态机按 K 线判成交（它不知道单没挂出去），
                 落账时 `ex.position()` 为空 → 记一条 pending_fill_unbooked
                 就 return —— **成交信念留在库里**
    15:30~17:00  每轮：`fill_bar_ts` 把「已成交」灌回状态机 → 判 CLOSED_TP
                 → 终态闸拦 → 退回 ARMED → 又判成交 → …
    17:05        硬停解除，积压的 bar 一次性重放 → 同一批里先挂单又撤单
                 （为此撤掉了用户的手工单、改了杠杆）

## 四个判据（本文件钉住的就是它们）

  `_phantom_suspect`           有信念、无事实、无仓 → 该抢救
  `_should_book_fill`          落账的**幂等键**（同一笔成交只落一次）
  `_batch_has_terminal_cancel` 本批已终止 → 不许挂注定要撤的单
  `_trusted_fill_anchor`       `fill_bar_ts` 只在有事实支撑时才落库

外加 `_pending_book_fill` 的三态返回（booked / phantom / unknown）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest                                              # noqa: E402

from ai_trader.trading import engine as E                   # noqa: E402
from ai_trader.trading import thesis as _T                  # noqa: E402
from ai_trader.trading.engine import (                       # noqa: E402
    _batch_has_terminal_cancel, _phantom_suspect, _should_book_fill,
    _trusted_fill_anchor)


def _eng(pos=None, adopted=None):
    eng = E.DecisionEngine.__new__(E.DecisionEngine)
    eng.pos = pos
    eng.adopted_pos = adopted
    return eng


def _row(**over):
    row = {"thesis_id": "15m反包K|up|1796107500000|60539.6400",
           "state": "EXPECTED", "filled_ts": 0, "filled_price": 0.0,
           "fill_bar_ts": 1796108400000}
    row.update(over)
    return row


# ======================================================================
# 一、`_phantom_suspect`：为什么不能只看 state == FILLED
# ======================================================================

def test_状态被failed_place改写成EXPECTED_仍然要救():
    """★ 核心回归：这就是那 2 小时死循环的形状。

    状态是 EXPECTED（被 `failed_place` 改写的），但 `fill_bar_ts` 还在
    —— 旧判据（只认 state == FILLED）在这里返回 False，于是这条预期
    永远进不了自愈通道，每轮把假成交重新判一次。
    """
    assert _phantom_suspect(_row(state="EXPECTED"), None, None) is True, (
        "状态被 failed_place 改写成 EXPECTED 时就不抢救了 —— "
        "这正是生产里空转 2 小时那条")


def test_状态是FILLED_老判据的行为不回归():
    assert _phantom_suspect(
        _row(state="FILLED", fill_bar_ts=0), None, None) is True


def test_没有成交信念的预期不算幽灵():
    """什么都没判过成交 → 不该被这条判据盯上。"""
    assert _phantom_suspect(
        _row(state="ARMED", fill_bar_ts=0), None, None) is False


def test_落过账的预期不算幽灵():
    """`filled_ts` 是「落过账」的持久化证据 —— 真成交绝不能被判成幽灵。"""
    assert _phantom_suspect(
        _row(state="FILLED", filled_ts=1796108400000), None, None) is False


def test_我方还有仓位时不算幽灵():
    """仓还在，说明成交是真的（还没来得及出场）。"""
    pos = {"qty": 0.02, "side": "long", "thesis_id": _row()["thesis_id"]}
    assert _phantom_suspect(_row(), pos, None) is False


def test_有人工接管仓时不算幽灵():
    """人工仓在的时候，空仓不等于「我的成交是假的」——
    那条成交可能已经被记到人工仓名下（11-24 那族缺陷）。"""
    assert _phantom_suspect(_row(), None, {"qty": 0.02, "side": "long"}) is False


# ======================================================================
# 二、`_should_book_fill`：同一笔成交只许落一次账
# ======================================================================

def test_正常成交该落账():
    assert _should_book_fill(_T.FILLED, {"state": "ARMED", "filled_ts": 0}) is True


def test_落过账的不许再落第二次():
    """★ 10:11/10:15 重复记账的根因：状态被回滚后「刚跳变」又成立一次。"""
    assert _should_book_fill(
        _T.FILLED, {"state": "ARMED", "filled_ts": 1796098305000}) is False, (
        "同一个 thesis 落过账之后又落一次 —— 本地账会变成 0.04，"
        "交易所只有 0.02，触发硬停挡住全天开仓")


def test_状态没变也不重复落账():
    assert _should_book_fill(_T.FILLED, {"state": _T.FILLED, "filled_ts": 0}) is False


def test_没成交当然不落账():
    assert _should_book_fill(_T.ARMED, {"state": _T.EXPECTED, "filled_ts": 0}) is False


# ======================================================================
# 三、`_batch_has_terminal_cancel`：不挂注定要撤的单
# ======================================================================

class _Act:
    def __init__(self, kind, state_after=""):
        self.kind = kind
        self.state_after = state_after


def test_同一批里挂单加过期撤单_不该挂():
    """17:05 那次：为了这张立刻要撤的单，撤了用户手工单 + 改了杠杆。"""
    assert _batch_has_terminal_cancel(
        [_Act("place_order", _T.ARMED), _Act("cancel", "EXPIRED")]) is True


def test_重定价的撤单不算终止():
    """重定价 = 撤旧单、按新价重挂 —— 后面的 place_order 正是要做的。"""
    assert _batch_has_terminal_cancel(
        [_Act("cancel", _T.ARMED), _Act("place_order", _T.ARMED)]) is False


def test_终态撤单也算终止():
    assert _batch_has_terminal_cancel(
        [_Act("place_order", _T.ARMED), _Act("cancel", _T.CLOSED_TP)]) is True


def test_只有挂单动作时照常挂():
    assert _batch_has_terminal_cancel([_Act("place_order", _T.ARMED)]) is False


def test_空批次不炸():
    assert _batch_has_terminal_cancel([]) is False
    assert _batch_has_terminal_cancel(None) is False


def test_跳过挂单不能把同批的终止撤单也吞掉():
    """★ 第一版修法写错了，这条钉住它别再回来。

    第一版在跳过错过的 place_order 时用了 `break` —— 于是同批那条
    `cancel(state_after=EXPIRED)` 也被跳过，这条预期**永远终止不了**：
    下一根又产生同样的两个动作，变成「每轮都跳过、每轮都不终止」的新循环。

    正确做法是 `continue`：只跳过 place_order，终止动作照常执行。
    这条是结构断言（不是行为断言）—— 因为要造出「状态机同批吐出
    place_order + 终止 cancel」的完整 `_step_pending` 场景，成本远高于
    它要守的那一行；而这一行的语义恰好是「放行后续动作」，直接钉源码最快。
    """
    import io

    src = io.open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "ai_trader", "trading", "engine.py"),
        encoding="utf-8").read()
    i = src.index("_skipped_place = True")
    seg = src[i:i + 900]
    end = seg.index("# ★ 跳过了挂单")          # 跳过分支的结尾
    branch = seg[:end]
    assert "continue" in branch, (
        "跳过 place_order 之后没有 continue —— 同批的终止撤单会被一起吞掉，"
        "这条预期永远终止不了")
    assert "break" not in branch, (
        "跳过 place_order 用了 break → 同批的 terminate cancel 也被跳过，"
        "预期永远不终止（第一版就是这么错的）")
    # 不能拿 failed_place 记「跳过」：它会把 cancel 写下的终态盖成 EXPECTED
    assert "failed_place = True" not in branch, (
        "用 failed_place 记「跳过挂单」→ 下游把状态重写成 EXPECTED，"
        "等于抹掉 cancel 刚写下的终止状态")


# ======================================================================
# 四、`_trusted_fill_anchor`：推断不许当事实落库
# ======================================================================

def test_本轮刚落账成功_锚点可信():
    assert _trusted_fill_anchor(
        "t-1", 1796108400000, True, {"filled_ts": 0}, None) == 1796108400000


def test_以前落过账_锚点照旧保留():
    """EXIT-1 的精确锚点必须保住，否则出场规则会静默退化一根。"""
    assert _trusted_fill_anchor(
        "t-1", 1796108400000, False,
        {"filled_ts": 1796108400000}, None) == 1796108400000


def test_我方仓位正持有_锚点可信():
    pos = {"qty": 0.02, "side": "long", "thesis_id": "t-1"}
    assert _trusted_fill_anchor(
        "t-1", 1796108400000, False, {"filled_ts": 0}, pos) == 1796108400000


def test_没有任何事实支撑就写0():
    """★ 这就是那 2 小时的燃料：状态机推断出来的锚点被当成事实落库了。"""
    assert _trusted_fill_anchor(
        "t-1", 1796108400000, False, {"filled_ts": 0}, None) == 0


def test_别人的仓位不能当我的锚点():
    pos = {"qty": 0.02, "side": "long", "thesis_id": "别的预期"}
    assert _trusted_fill_anchor(
        "t-1", 1796108400000, False, {"filled_ts": 0}, pos) == 0


# ======================================================================
# 五、`_pending_book_fill` 三态：落不了账时必须给信念一个交代
# ======================================================================

class _DB:
    def __init__(self):
        self.risks = []

    def log_risk(self, k, m=""):
        self.risks.append((k, str(m)))

    def log_trade(self, d):
        pass

    def kinds(self):
        return [k for k, _ in self.risks]


class _Order:
    """交易所订单的替身。

    ★ 字段名必须是 `executed_qty`（`pending_own_filled_qty` 读的就是它）。
      写成 `filled_qty` 会得到 None → 被判成「不是我的成交」——
      测试替身和生产的字段名对不上，是「假绿」的经典来源。
    """

    def __init__(self, status="NEW", executed_qty=0.0, working=False):
        self.status = status
        self.executed_qty = executed_qty
        self.working = working


class _Ex:
    def __init__(self, pos=None, pos_raises=False, order="missing"):
        self._pos = pos or {"qty": 0.0, "entry": 0.0}
        self._raises = pos_raises
        self._order = order

    async def position(self):
        if self._raises:
            raise ConnectionError("REST 抖动")
        return dict(self._pos)

    async def query_order(self, client_id=""):
        return None if self._order == "missing" else self._order


class _Th:
    thesis_id = "15m反包K|up|1796107500000|60539.6400"
    order_price = 60539.64
    stop_price = 60300.7
    target_price = 60662.04
    direction = "up"
    kind = "15m反包K"


def _book_eng(ex):
    eng = _eng()
    eng.ex = ex
    eng.db = _DB()
    eng.tcfg = type("T", (), {"symbol": "BTCUSDT", "strategy": "pending",
                              "is_spot": False, "max_hold_bars": 600})()
    return eng


@pytest.mark.asyncio
async def test_无仓且交易所查不到这张单_判幽灵():
    """★ 生产现场：25 次下单全被硬停拦下，一张单都没挂出去。

    这种情况下必须撤回成交信念（返回 "phantom"），让调用方清掉
    `fill_bar_ts` 并退回 EXPECTED。以前是 `return` —— 什么都不改。
    """
    eng = _book_eng(_Ex(order="missing"))
    out = await eng._pending_book_fill(_Th())
    assert out == "phantom", out
    assert "pending_fill_unbooked" in eng.db.kinds()
    assert "pending_fill_phantom" in eng.db.kinds(), (
        "判定幽灵成交必须留痕，否则人看不到这次判定")


@pytest.mark.asyncio
async def test_读仓位抛异常_不许判幽灵():
    """★ 关键不对称：读不到 ≠ 没成交。

    如果这时判幽灵 → 清锚点 → 下一轮重挂 → **反手开仓**。
    宁可留一轮，也不在这个时候下结论。
    """
    eng = _book_eng(_Ex(pos_raises=True))
    out = await eng._pending_book_fill(_Th())
    assert out == "unknown", out
    assert "pending_fill_phantom" not in eng.db.kinds(), (
        "读仓位失败时判了幽灵 —— 真成交会被重挂一次，变成反手开仓")


@pytest.mark.asyncio
async def test_交易所说已成交但仓不在_不许判幽灵():
    """用户的猜测「单子已经止损了」正是这种情况：真成交、已被打掉。

    判幽灵会把一笔真实盈亏抹掉（11-29 B-3 修过的方向性偏差）。
    """
    eng = _book_eng(_Ex(order=_Order(status="FILLED", executed_qty=0.02)))
    out = await eng._pending_book_fill(_Th())
    assert out == "unknown", out
    assert "pending_fill_phantom" not in eng.db.kinds()


@pytest.mark.asyncio
async def test_订单还挂着_不许判幽灵():
    eng = _book_eng(_Ex(order=_Order(status="NEW", working=True)))
    out = await eng._pending_book_fill(_Th())
    assert out == "unknown", out


@pytest.mark.asyncio
async def test_真成交落账成功_返回booked():
    """正路径不能回归：仓位在、我方单成交量对得上 → 落账并返回 booked。"""
    ex = _Ex(pos={"qty": 0.02, "entry": 60500.0},
             order=_Order(status="FILLED", executed_qty=0.02))

    class _P:
        def set_fill(self, *a, **k):
            pass
    eng = _book_eng(ex)
    eng.pending = _P()
    eng.guard = type("G", (), {"position_mismatch": lambda *a, **k: None})()
    eng._push = lambda *a, **k: None
    eng._push_lot = lambda *a, **k: None
    out = await eng._pending_book_fill(_Th())
    assert out == "booked", out
    assert eng.pos and abs(float(eng.pos["qty"]) - 0.02) < 1e-9, eng.pos
