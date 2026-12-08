# -*- coding: utf-8 -*-
"""复位按钮没有鉴权，而它能把所有风控闸一键清空（第 129 轮）。

要守的不变量
------------
1. 设了 AI_WEB_TOKEN 之后，所有 /api/* 都必须带令牌（不是只有三个只读的）。
2. 写操作（reset）没令牌必须 401，且【不能真的复位】—— 只看状态码不够。
3. 令牌不能出现在页面 HTML 里（那是能被 curl 走的公开资源）。
4. 没设令牌时不改变行为（本地开发、回环访问照旧）。

缺陷的形状
----------
`_check_token()` 存在，也写对了，但只挂在三个端点上：

    /api/bars      ✓ 带令牌检查
    /api/events    ✓
    /api/snapshot  ✓
    /api/guard/reset      ✗ 完全没有
    /api/trade/state      ✗
    /api/journal          ✗
    /api/health           ✗

而 `reset()` 清的是 halted_hard / halt_kind / halt_ts / temp_reasons /
daily_halt_day —— 第 122/123/127 轮做的那些闸，一个匿名 POST 就能全开。

所以【哪怕】把 AI_WEB_TOKEN 填上，那个按钮仍然不需要令牌。
这是这一族缺陷的老形状：**防护写好了，但没接到所有入口上**
（和第 124 轮 _close 只包了一半 try、第 125 轮哨兵只读一个表同类）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.config import AppCfg
from ai_trader.web.app import create_app

TOKEN = "s3cret-tok"


class _Hub:
    subscribers = 0


class _Feed:
    hub = _Hub()

    def snapshot(self):
        return {"type": "state", "symbol": "BTCUSDT", "src": "WS",
                "price": 78000.0, "price_ts": 0, "ws_connected": True,
                "ws_stream": "trade", "ws_silent": False, "ws_dropped": 0,
                "ws_idle_ms": 10, "ws_reconnects": 0, "ws_ticks": 1,
                "rest_latency_ms": 0, "rest_fails": 0, "ticks_total": 10,
                "rest_ticks": 0, "trades_per_sec": 1.0, "uptime_s": 60,
                "bars": {}, "server_ts": 0}


class _Guard:
    """只看「复位/解除有没有被真的调用」。"""

    def __init__(self):
        self.reset_calls = 0
        self.release_calls = 0

    def reset(self, reason=""):
        self.reset_calls += 1

    def release_mismatch(self, reason=""):
        self.release_calls += 1
        return True, "ok"

    def can_open(self, now_ms=None):
        return True, ""

    def snapshot(self):
        return {"halted_hard": False}


class _Engine:
    def state(self):
        return {"equity": 100.0}

    async def reconcile_live(self):
        """★ A3（2026-12-08 审计）：必须**回传 True** 才代表「本轮真的对账了」。

        这个端点现在只认 `reconcile_live() is True` 才肯清「账实不符」硬停 ——
        旧代码把「调用没抛异常」当成对账通过，于是在一次对账都没做
        （上一轮还没结束时是**正常返回**）的情况下也会把闸抬起来。
        替身不给这个方法 / 返回 None，端点就该 409，那是正确行为。
        """
        return True


class _TDb:
    def stats(self, strategy):
        return {}

    def recent_decisions(self, n):
        return []

    def closed_trades(self, n):
        return []

    def equity_curve(self, n):
        return []


class _Journal:
    def recent(self, n):
        return []


def _app(token=TOKEN):
    cfg = AppCfg()
    cfg.web.auth_token = token
    return create_app(cfg, _Feed(), engine=_Engine(), tdb=_TDb(),
                      journal=_Journal(), guard=_Guard())


class _Loop:
    """后台线程里跑一个真事件循环。

    ★ A3（2026-12-08 审计）：解除硬停的端点会用
      `run_coroutine_threadsafe(engine.reconcile_live(), loop)` 强制对账，
      并且**只认返回 True**。不给 loop 就等于「没对账」，端点会正确地 409。
      所以这个测试必须提供一个真的在跑的 loop，否则测的就不是它想测的东西。
    """

    def __init__(self):
        import asyncio as _a
        import threading as _t
        self.loop = _a.new_event_loop()
        self._th = _t.Thread(target=self.loop.run_forever, daemon=True)
        self._th.start()

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._th.join(timeout=5)


def _with_token(token=TOKEN):
    cfg = AppCfg()
    cfg.web.auth_token = token
    g = _Guard()
    lp = _Loop()
    app = create_app(cfg, _Feed(), engine=_Engine(), tdb=_TDb(),
                     journal=_Journal(), guard=g, loop=lp.loop)
    # 让测试结束时能把线程收掉。
    app.config["_TEST_LOOP"] = lp
    return app, g


#: 所有端点都必须受令牌保护（除了拿令牌用的那个）。
PROTECTED = [
    ("get", "/api/health", None),
    ("get", "/api/bars?interval=3m", None),
    ("get", "/api/events", None),
    ("get", "/api/snapshot", None),
    ("get", "/api/intervals", None),
    ("get", "/api/trade/state", None),
    ("get", "/api/trade/decisions", None),
    ("get", "/api/trade/scan_stats", None),
    ("get", "/api/trade/trades", None),
    ("get", "/api/trade/equity", None),
    ("get", "/api/guard", None),
    ("get", "/api/journal", None),
    ("post", "/api/guard/reset", None),
    ("post", "/api/guard/release-mismatch", None),
]


def test_every_endpoint_refuses_a_request_without_the_token():
    """★ 核心：不是只有三个只读端点，是【全部】。"""
    app = _app()
    c = app.test_client()
    leaked = []
    for method, path, _ in PROTECTED:
        r = getattr(c, method)(path)
        if r.status_code != 401:
            leaked.append((method.upper(), path, r.status_code))
    assert not leaked, (
        u"这些端点没带令牌也能访问：%r\n"
        u"_check_token() 存在，但没挂到所有入口上——"
        u"复位按钮一个匿名 POST 就能清空全部风控闸。" % (leaked,))


def test_the_reset_button_does_not_actually_reset_without_a_token():
    """★ 只看状态码不够：401 了但守卫已经被复位过，一样是漏。"""
    app, g = _with_token()
    c = app.test_client()
    c.post("/api/guard/reset")
    assert g.reset_calls == 0, (
        u"没带令牌的 POST /api/guard/reset 真的执行了 reset()（%d 次）"
        % (g.reset_calls,))
    # 带令牌必须能复位（否则闸就废了）
    r = c.post("/api/guard/reset", headers={"X-Auth-Token": TOKEN})
    assert r.status_code == 200
    assert g.reset_calls == 1, u"带着令牌也复位不了"


def test_the_release_button_does_not_actually_release_without_a_token():
    """★ 新端点必须和老端点一样受令牌保护。

    这一族的老形状（第 129 轮记录）：防护写好了，但没接到所有入口上。
    每多一个**能开闸**的端点，就多一个漏口 —— 所以它进 PROTECTED，
    并且和老端点共用同一条「不带令牌不许动真格」的测试。
    """
    app, g = _with_token()
    c = app.test_client()
    c.post("/api/guard/release-mismatch")
    assert g.release_calls == 0, (
        u"没带令牌的 POST /api/guard/release-mismatch 真的执行了解除")
    r = c.post("/api/guard/release-mismatch",
               headers={"X-Auth-Token": TOKEN})
    try:
        assert r.status_code == 200, r.get_data(as_text=True)[:200]
    finally:
        app.config["_TEST_LOOP"].close()
    assert g.release_calls == 1, u"带着令牌也解除不了"


def test_the_token_is_not_shipped_inside_the_page():
    """★ 令牌不能出现在 / 的 HTML 里。

    页面是能被 curl 走的公开资源；令牌写进去就等于没有令牌。
    前端要从别处拿（地址栏 ?token= 或用户输入），不能靠服务端塞。
    """
    app = _app()
    c = app.test_client()
    r = c.get("/")
    if r.status_code == 200:
        body = r.get_data(as_text=True)
        assert TOKEN not in body, (
            u"页面 HTML 里直接印出了访问令牌——它会被未鉴权的 curl 拿走")


def test_no_token_configured_keeps_the_old_behaviour():
    """★ 反向：没设令牌时不能把本地开发也锁死。"""
    app, g = _with_token(token="")
    c = app.test_client()
    for method, path, _ in PROTECTED:
        r = getattr(c, method)(path)
        assert r.status_code != 401, (
            u"没设令牌时 %s %s 被挡了（%d）——本地开发和回环访问会被锁死"
            % (method.upper(), path, r.status_code))
    assert g.reset_calls == 1, u"没设令牌时复位按钮应当照常工作"


def test_a_query_token_works_too():
    """★ 前端在地址栏带 ?token=... 也要能用（否则页面无从携带）。"""
    app = _app()
    c = app.test_client()
    r = c.get("/api/trade/state?token=" + TOKEN)
    assert r.status_code == 200, (
        u"地址栏带令牌也访问不了，前端就没有可行的携带方式")
