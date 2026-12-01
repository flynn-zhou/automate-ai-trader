"""账户页与通道的接线冒烟。

守的是「页面能不能真的打开」——这条最容易被忽略，因为单测全绿、
代码全对，但模板里一个 `url_for` 写错就是 500，而没人会去点。

实际踩到的：`create_app` 用了 `static_folder=None`，所以 Flask **没有**
`static` 端点；模板里写 `url_for('static', filename='x.css')` 会抛
`BuildError`。本仓库其它模板一律写死 `/static/xxx`，就是这个原因。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_trader.account import events as EV
from ai_trader.web.app import create_app


def _cfg():
    return SimpleNamespace(
        web=SimpleNamespace(auth_token=""),
        store=SimpleNamespace(path="data/x.db"),
        trading=SimpleNamespace(mode="paper", strategy="pending",
                                symbol="BTCUSDT", exec_market="perp",
                                risk_pct=8.0, leverage=22.0,
                                api_key="", api_secret=""),
        strategies={},
        market=SimpleNamespace(http_proxy=""),
    )


def _feed():
    return SimpleNamespace(store=None, snapshot=lambda: {"src": "test", "bars": {}})


class _Acct:
    def __init__(self):
        self.sent = []
        self.hub = SimpleNamespace(subscribe=lambda: None, unsubscribe=lambda q: None)
        self.mirror = SimpleNamespace(stats=lambda: {"poller_ok": 0})
        self.store = SimpleNamespace(recent=lambda limit=0: [],
                                     since=lambda seq, limit=0: [],
                                     search=lambda q, limit=0: [])

    def snapshot(self):
        return {"ts": 1, "balance": 117.0, "equity": 106.94, "available": 52.72,
                "stale": False, "stale_reason": "", "age_ms": 0,
                "positions": [], "orders": []}

    def recent(self, limit=0):
        return []

    def state(self):
        return {"snapshot": self.snapshot(), "stats": {},
                "stream_connected": False, "stream_reconnects": 0,
                "poller_rounds": 0}


@pytest.fixture()
def client():
    app = create_app(_cfg(), _feed(), account=_Acct())
    app.config["TESTING"] = True
    return app.test_client()


def test_账户页能渲染(client):
    r = client.get("/account")
    assert r.status_code == 200, "账户页 500：模板渲染失败"
    html = r.get_data(as_text=True)
    assert "account.js" in html, "页面没有引入渲染脚本"
    assert "account.css" in html
    assert "/ws/account" in html or "ws/account" in html, (
        "页面里找不到账户通道地址")


def test_账户页引用的静态文件都存在(client):
    for p in ("/static/account.js", "/static/account.css"):
        r = client.get(p)
        assert r.status_code == 200, "%s 取不到（%d）" % (p, r.status_code)


def test_状态接口在账户模块缺失时也不报错():
    app = create_app(_cfg(), _feed(), account=None)
    app.config["TESTING"] = True
    c = app.test_client()
    r = c.get("/api/account/state")
    assert r.status_code == 200
    assert r.get_json()["enabled"] is False, (
        "账户模块没开时应该明确说 enabled=False，而不是 500")


def test_事件接口支持追溯与搜索():
    app = create_app(_cfg(), _feed(), account=_Acct())
    app.config["TESTING"] = True
    c = app.test_client()
    assert c.get("/api/account/events?since=5").status_code == 200
    assert c.get("/api/account/events?q=BALANCE_CHANGED").status_code == 200
    assert c.get("/api/account/events").get_json()["enabled"] is True
