"""兜底的守卫：三类失效必须各自被抓到。

用户 2026-12-01 的质疑：

> 「REST 兜底（永不停止）是不是要守卫，否则断了都不知道！」

这个文件逐条证明那句话被实现了。三类失效的表现完全不同，
所以每一条都要有自己的一枪：

  形态 1  task 崩了          -> `task.done()`
  形态 2  活着但卡住          -> `now - last_ok_ts > 3×周期`
  形态 3  200 但数据是旧的    -> 数据时间戳**倒退**
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from ai_trader.account import events as EV
from ai_trader.account import policy as P
from ai_trader.account.mirror import AccountMirror
from ai_trader.account.poller import AccountPoller
from ai_trader.account.service import AccountService
from ai_trader.account.watchdog import LoopGuard


# --------------------------------------------------------------- 工具

class _Collector:
    def __init__(self):
        self.events = []

    def __call__(self, ev):
        self.events.append(ev)

    def kinds(self):
        return [e.kind for e in self.events]


def _acc(total=117.0, avail=52.72, upd=1_700_000_000_000):
    return {"totalWalletBalance": total, "totalUnrealizedProfit": 0.0,
            "availableBalance": avail, "totalOpenOrderInitialMargin": 0.0,
            "updateTime": upd}


# --------------------------------------------------------------- 形态 1

@pytest.mark.asyncio
async def test_形态1_轮询task崩了要报LOOP_DIED并重启():
    col = _Collector()
    m = AccountMirror()
    loop = asyncio.get_event_loop()
    dead = loop.create_task(asyncio.sleep(0))
    await dead                     # 让它结束
    restarted = []

    async def _restart():
        restarted.append(1)

    guard = LoopGuard(m, col, poller=SimpleNamespace(task=dead),
                      restart_poller=_restart)
    found = await guard.tick(now_ms=1_700_000_000_000)
    assert found["poller_died"] is True
    assert EV.LOOP_DIED in col.kinds(), "轮询崩了却没发事件 → 断了不知道"
    assert found["restarted"] is True
    assert m.snapshot()["stale"] is True


@pytest.mark.asyncio
async def test_形态1_同一次崩溃不重复刷事件():
    col = _Collector()
    m = AccountMirror()
    dead = asyncio.get_event_loop().create_task(asyncio.sleep(0))
    await dead
    guard = LoopGuard(m, col, poller=SimpleNamespace(task=dead),
                      restart_poller=lambda: asyncio.sleep(0))
    await guard.tick(now_ms=1)
    await guard.tick(now_ms=2)
    assert col.kinds().count(EV.LOOP_DIED) == 1, "同一次崩溃刷了多条"


# --------------------------------------------------------------- 形态 2

@pytest.mark.asyncio
async def test_形态2_活着但卡住要报poll_timeout():
    """`task.done()` 永远是 False —— 只有「最后成功时间」抓得到这一形态。"""
    col = _Collector()
    m = AccountMirror()
    now = 1_700_000_000_000
    # 曾经成功过（很久以前），但 task 还活着
    m.note_poll_ok(now - 10 * 60 * 1000)
    alive = asyncio.get_event_loop().create_task(asyncio.sleep(3600))
    try:
        guard = LoopGuard(m, col, poller=SimpleNamespace(task=alive))
        found = await guard.tick(now_ms=now)
        assert found["poll_timeout"] is True
        assert EV.POLL_STALE in col.kinds()
        snap = m.snapshot(now)
        assert snap["stale"] is True and snap["stale_reason"] == "poll_timeout"
    finally:
        alive.cancel()


@pytest.mark.asyncio
async def test_轮询超时按轮询周期算_不按巡检节拍算():
    """★ 2026-12-01 生产真实误报（上线 30 秒）。

    守卫的 `interval_s` 是**巡检节拍**（10 秒），轮询周期是 45 秒。
    拿 10 秒去算 3 倍超时 = 30 秒阈值，而轮询本身 45 秒才成功一次 ——
    于是**每一轮正常轮询都被判成超时**，而且 45 > 30 让 `_stale_announced`
    反复复位，警报一直刷。
    """
    col = _Collector()
    m = AccountMirror()
    now = 1_700_000_000_000
    m.note_poll_ok(now - 60_000)          # 60 秒前成功：正常（< 45×3=135）
    guard = LoopGuard(m, col, poller=SimpleNamespace(task=None),
                      interval_s=10.0, poll_interval_s=45.0)
    found = await guard.tick(now_ms=now)
    assert found["poll_timeout"] is False, (
        "巡检节拍被当成轮询周期了 —— 65 秒内正常的 45 秒轮询会一直误报")
    assert EV.POLL_STALE not in col.kinds()
    # 真的超时（超过 135 秒）仍然要抓
    m.note_poll_ok(now - 200_000)
    found = await guard.tick(now_ms=now)
    assert found["poll_timeout"] is True



    col = _Collector()
    m = AccountMirror()
    now = 1_700_000_000_000
    m.note_poll_ok(now - 10 * 60 * 1000)
    guard = LoopGuard(m, col, poller=SimpleNamespace(task=None))
    await guard.tick(now_ms=now)
    await guard.tick(now_ms=now + 1000)
    assert col.kinds().count(EV.POLL_STALE) == 1, "同一段陈旧刷了多条"
    # 恢复
    m.note_poll_ok(now + 2000)
    m._last_ok_ts = now + 2000
    await guard.tick(now_ms=now + 2500)
    assert m.snapshot(now + 2500)["stale"] is False
    # 再次出问题要能再报
    m.note_poll_ok(now - 10 * 60 * 1000)
    await guard.tick(now_ms=now + 5000)
    assert col.kinds().count(EV.POLL_STALE) == 2


# --------------------------------------------------------------- 心跳

@pytest.mark.asyncio
async def test_心跳每轮都打_决策循环据此判断守卫死活():
    m = AccountMirror()
    guard = LoopGuard(m, lambda ev: None, heartbeat_s=0)
    await guard.tick(now_ms=123456)
    assert guard.last_tick_ts == 123456
    assert m.loop_beat_ts() == 123456, (
        "守卫没打心跳 → 决策循环无法判断它是否装死")


@pytest.mark.asyncio
async def test_心跳按周期落库_不在每轮都写():
    col = _Collector()
    m = AccountMirror()
    now = 1_700_000_000_000
    guard = LoopGuard(m, col, heartbeat_s=60.0)
    await guard.tick(now_ms=now)
    await guard.tick(now_ms=now + 10_000)
    assert col.kinds().count(EV.LOOP_HEARTBEAT) == 1, "心跳写太密会淹掉真事件"
    await guard.tick(now_ms=now + 61_000)
    assert col.kinds().count(EV.LOOP_HEARTBEAT) == 2


# --------------------------------------------------------------- 形态 3

@pytest.mark.asyncio
async def test_形态3_时间戳倒退时整轮都不采纳():
    """★ 这一条最关键：不能先把旧数据装进镜像再报警。

    如果响应是缓存回放的，它带来的持仓/挂单也是旧的。
    先 apply_account 通过、再 apply_positions，就会把旧持仓灌进去。
    """
    m = AccountMirror()
    now = 1_700_000_000_000
    m.apply_account(_acc(upd=now - 100), now)
    m.apply_positions([{"symbol": "BTCUSDT", "positionAmt": "-0.02",
                        "entryPrice": "59000", "markPrice": "59000",
                        "unRealizedProfit": "0", "liquidationPrice": "0",
                        "leverage": "21"}])
    m.note_poll_ok(now)

    calls = {"n": 0}

    async def _fetch():
        calls["n"] += 1
        # 同一份老响应（updateTime 比上一轮还旧）
        return {"account": _acc(upd=now - 9999),
                "positions": [{"symbol": "BTCUSDT", "positionAmt": "0",
                               "entryPrice": "0", "markPrice": "0",
                               "unRealizedProfit": "0",
                               "liquidationPrice": "0", "leverage": "21"}],
                "orders": []}

    p = AccountPoller(_fetch, m)
    ok = await p.poll_once()
    assert ok is False
    assert m.snapshot(now)["positions"], "旧响应把持仓清空了 —— 先应用后校验"
    assert m.consecutive_fail == 1
    assert m.snapshot(now)["stale"] is True


# --------------------------------------------------------------- 轮询

@pytest.mark.asyncio
async def test_轮询成功会刷新最后成功时间():
    m = AccountMirror()
    now = 1_700_000_000_000

    async def _fetch():
        return {"account": _acc(upd=now - 50), "positions": [], "orders": []}

    p = AccountPoller(_fetch, m)
    assert await p.poll_once() is True
    assert m.snapshot()["stale"] is False
    assert m.poller_ok_total == 1


@pytest.mark.asyncio
async def test_推流活着不能替代轮询成功():
    """★ 如果推流成功也算「同步成功」，轮询死掉后账户看起来仍然新鲜 ——
    守卫永远抓不到形态 1/2，整个设计归零。
    """
    m = AccountMirror()
    m.touch_stream()
    m.note_stream_event()
    assert m._last_ok_ts == 0, "推流刷新了轮询的成功时间"
    assert m.snapshot()["stale"] is True
    assert m.snapshot()["stale_reason"] == "never_synced"


@pytest.mark.asyncio
async def test_轮询失败要退避且计数():
    m = AccountMirror()

    async def _boom():
        raise RuntimeError("网络挂了")

    p = AccountPoller(_boom, m)
    for _ in range(3):
        assert await p.poll_once() is False
    assert m.consecutive_fail == 3
    assert p.current_interval() == P.POLL_FAIL_BACKOFF_S[2]
    for _ in range(10):
        await p.poll_once()
    assert p.current_interval() == P.POLL_FAIL_BACKOFF_S[-1], "退避没有封顶"


@pytest.mark.asyncio
async def test_拉不到挂单时不清空挂单视图():
    m = AccountMirror()
    now = 1_700_000_000_000
    m.apply_orders([{"clientOrderId": "AI-pend-1", "side": "SELL",
                     "type": "LIMIT", "origQty": "0.02", "price": "59640"}])

    async def _fetch():
        return {"account": _acc(upd=now), "positions": [], "orders": None}

    p = AccountPoller(_fetch, m)
    await p.poll_once()
    assert m.snapshot(now)["orders"], "拉不到挂单被当成了「没有挂单」"


# --------------------------------------------------------------- 分歧

@pytest.mark.asyncio
async def test_推流与REST不一致要报分歧():
    """★ 这个校验只有在「比的是只吃推流增量的影子状态」时才可能响。

    如果拿镜像比本轮 REST，`apply_account` 一执行两者就相等，永远不响 ——
    那是一个看起来在守、实际守不住的分歧校验。
    """
    col = _Collector()
    m = AccountMirror()
    now = 1_700_000_000_000

    async def _fetch():
        return {"account": _acc(total=117.0, upd=now), "positions": [],
                "orders": []}

    p = AccountPoller(_fetch, m, on_event=col)
    await p.poll_once()                     # 建基线
    assert EV.ACCOUNT_DIVERGENCE not in col.kinds()

    # 推流说余额变成 116.9（资金费扣了），而 REST 仍报 117.0
    m.apply_stream_update({"e": "ACCOUNT_UPDATE", "E": now + 1,
                           "a": {"m": "FUNDING_FEE",
                                 "B": [{"a": "USDT", "wb": "116.9"}], "P": []}})
    await p.poll_once()
    assert EV.ACCOUNT_DIVERGENCE in col.kinds(), (
        "推流说 116.9、REST 说 117.0，两个来源对同一件事说法不同却没报")


@pytest.mark.asyncio
async def test_没有推流增量时状态变化不算分歧():
    """两次轮询之间账户本来就会变（成交、资金费）。那是正常变化。"""
    col = _Collector()
    m = AccountMirror()
    now = 1_700_000_000_000
    state = {"total": 117.0}

    async def _fetch():
        return {"account": _acc(total=state["total"], upd=now),
                "positions": [], "orders": []}

    p = AccountPoller(_fetch, m, on_event=col)
    await p.poll_once()
    state["total"] = 118.0                  # 期间成交赚了 1U
    await p.poll_once()
    assert EV.ACCOUNT_DIVERGENCE not in col.kinds(), (
        "账户自己变了却报成分歧 —— 这是纯误报，会让人不再相信这个校验")


# --------------------------------------------------------------- 采样节拍

@pytest.mark.asyncio
async def test_每轮轮询成功都推一次快照_权益曲线才有采样点():
    """界面的权益曲线只从 `account_snapshot.equity` 采样，且**不许插值**。

    所以采样点必须由后端按节拍真实地给 —— 只在「状态变了」时推，
    安静时段一个点都没有，图就只能显示「采样点不足」。
    """
    m = AccountMirror()
    sent = []
    m._hub = SimpleNamespace(publish=lambda msg: sent.append(msg))
    now = 1_700_000_000_000
    state = {"total": 117.0}

    async def _fetch():
        return {"account": _acc(total=state["total"], upd=now - 50),
                "positions": [], "orders": []}

    p = AccountPoller(_fetch, m)
    await p.poll_once()
    await p.poll_once()          # 状态**没变**，仍然要推
    snaps = [s for s in sent if s.get("type") == "account_snapshot"]
    assert len(snaps) >= 2, (
        "状态没变化就不推快照 —— 安静时段的权益曲线会没有采样点")
    assert all("equity" in s["snapshot"] for s in snaps)


@pytest.mark.asyncio
async def test_守卫巡检也推快照_采样节拍不依赖轮询周期():
    """轮询 45 秒一轮，债权人等不起 45 秒一个点。巡检 10 秒一次。"""
    m = AccountMirror()
    sent = []
    m._hub = SimpleNamespace(publish=lambda msg: sent.append(msg))
    guard = LoopGuard(m, lambda ev: None, heartbeat_s=999.0)
    await guard.tick(now_ms=1_700_000_000_000)
    await guard.tick(now_ms=1_700_000_010_000)
    snaps = [s for s in sent if s.get("type") == "account_snapshot"]
    assert len(snaps) >= 2, "巡检没推快照，采样节拍被轮询周期绑死了"


# --------------------------------------------------------------- 服务

def _service(tmp_path, fetch=None):
    cfg = SimpleNamespace(
        store=SimpleNamespace(path=str(tmp_path / "market.db")),
        market=SimpleNamespace(http_proxy=""))
    ex = SimpleNamespace()
    if fetch is not None:
        ex._req = fetch
    else:
        async def _req(*a, **k):
            raise RuntimeError("no network in test")
        ex._req = _req
    return AccountService(cfg, ex, hub=SimpleNamespace(publish=lambda m: None),
                          store_path=str(tmp_path / "account.db"),
                          enable_stream=False)


def test_事件必须先落库再广播_且seq由库产生(tmp_path):
    svc = _service(tmp_path)
    try:
        published = []
        svc.hub = SimpleNamespace(publish=lambda m: published.append(m))
        e1 = svc.dispatch(EV.local_event(EV.LOOP_HEARTBEAT, "第一条", ts=1))
        e2 = svc.dispatch(EV.local_event(EV.LOOP_HEARTBEAT, "第二条", ts=2))
        assert e1.seq == 1 and e2.seq == 2, "seq 不是库产生的"
        assert [m["event"]["seq"] for m in published] == [1, 2]
        assert len(published) == 2
    finally:
        svc.store.close()


def test_重启后悔seq接着涨_前端不会误判空洞(tmp_path):
    svc = _service(tmp_path)
    try:
        svc.dispatch(EV.local_event(EV.LOOP_HEARTBEAT, "a", ts=1))
        svc.dispatch(EV.local_event(EV.LOOP_HEARTBEAT, "b", ts=2))
        last = svc.store.max_seq()
    finally:
        svc.store.close()
    svc2 = _service(tmp_path)
    try:
        e = svc2.dispatch(EV.local_event(EV.LOOP_HEARTBEAT, "c", ts=3))
        assert e.seq == last + 1, "重启后 seq 跳回 1 → 界面会插一堆假 GAP"
    finally:
        svc2.store.close()


def test_新连接能补历史_仓里有记录(tmp_path):
    svc = _service(tmp_path)
    try:
        for i in range(3):
            svc.dispatch(EV.local_event(EV.LOOP_HEARTBEAT, "e%d" % i, ts=i))
        recent = svc.recent(10)
        assert len(recent) == 3
        assert all("seq" in r and r["seq"] > 0 for r in recent)
    finally:
        svc.store.close()
