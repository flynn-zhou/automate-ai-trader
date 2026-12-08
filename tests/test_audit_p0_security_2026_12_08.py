# -*- coding: utf-8 -*-
"""P0 安全闭环（2026-12-08 审计）的回归测试。

要守的不变量
------------
1. `/account` 必须持令牌；**正文里不许出现令牌**（A1，生产实测泄露 48 字符）。
2. 空令牌 + 非回环地址 → web **拒绝启动**，不是记五行 warning 照常放行（A2）。
3. `reconcile_live()` 没真跑（返回 False/None）时，**不许**解除账实不符硬停（A3）。
   旧代码把「`fut.result()` 没抛异常」当成了「对账跑过」。
4. 慢端点在单飞锁被占时立刻 429，不再陪着一起阻塞 waitress 的 8 个工作线程（B10）。

★ 为什么这几条必须钉住：「配了令牌等于没配」和「闸被人一键抬起来」都不是
  会报错的缺陷 —— 系统看起来一切正常，代价只在事后才付。
"""
from __future__ import annotations

import asyncio
import os
import threading
from types import SimpleNamespace

import pytest

from ai_trader.web import app as webapp
from ai_trader.web.app import create_app

TK = "0123456789abcdef0123456789abcdef01234567"


def _cfg(token=TK):
    return SimpleNamespace(
        web=SimpleNamespace(auth_token=token, host="0.0.0.0", port=8090),
        store=SimpleNamespace(path="data/x.db"),
        trading=SimpleNamespace(mode="paper", strategy="pending",
                                symbol="BTCUSDT", exec_market="perp",
                                risk_pct=15.0, leverage=83.0,
                                api_key="", api_secret=""),
        strategies={},
        market=SimpleNamespace(http_proxy=""),
    )


class _Feed:
    store = None

    @staticmethod
    def snapshot():
        return {"src": "test", "bars": {}}


class _Guard:
    """替身守卫：只记「有没有被真的放行」。"""

    def __init__(self):
        self.released = False
        self.st = SimpleNamespace(halted_hard=True, halt_kind="mismatch",
                                  halt_ts=12345, halt_reason="对账不一致")

    def release_mismatch(self, why=""):
        self.released = True
        self.st.halted_hard = False
        return True, ""

    def can_open(self):
        return (not self.st.halted_hard), ("" if not self.st.halted_hard else "halted")


class _Engine:
    def __init__(self, ret):
        self.ret = ret
        self.calls = 0

    async def reconcile_live(self):
        self.calls += 1
        return self.ret


class _BgLoop:
    """真事件循环放后台线程：`run_coroutine_threadsafe` 需要一个在跑的 loop。"""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.th = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.th.start()

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.th.join(timeout=5)


@pytest.fixture()
def mk():
    made = []

    def _mk(engine=None, token=TK):
        g = _Guard()
        bg = _BgLoop() if engine is not None else None
        app = create_app(_cfg(token), _Feed(), engine=engine, guard=g,
                         loop=(bg.loop if bg else None))
        app.config["TESTING"] = True
        made.append((bg, app))
        return app.test_client(), g, engine

    yield _mk
    for bg, _a in made:
        if bg is not None:
            bg.close()


# ---------------------------------------------------------------- A1
def test_匿名打开账户页必须401(mk):
    c, _g, _e = mk()
    r = c.get("/account")
    assert r.status_code == 401, "匿名访问 /account 必须被拒（A1）"


def test_带令牌打开账户页200且令牌位留空(mk):
    """★ 本文件最重要的一条：页面能开，但**整页正文里一个令牌字符都不许有**。

    最初只断言 `data-token` 位留空，结果实测整页仍含真令牌 —— 来自
    `dash_base.html` 的导航链接 `/?token=<真令牌>`。那不只是「页面里有个字符串」，
    它会把令牌写进浏览器历史、Referer，以及 Caddy 的**明文访问日志**。
    现在导航链接改用 `url_for`（`/` 本来就是 login_required，靠会话 cookie 即可），
    所以这里可以收紧成「整页不含令牌」——留个「已知残留」的注释只会让它永远留着。
    """
    c, _g, _e = mk()
    r = c.get("/account?token=" + TK)
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    # 令牌位留空，前端靠 location.search 取
    assert 'data-token=""' in body
    assert TK not in body, (
        "整页正文里出现了真令牌（A1 回归）——它在页面里出现过一次，"
        "就已经进了浏览器历史和访问日志")


def test_登录后的浏览器必须能访问api(mk):
    """★ 2026-12-08 回归：审计 A1 关掉令牌泄漏后，人用通道断了。

    现场：点导航进 /account，页面上每个 fetch 都返回 {"error":"unauthorized"}。
    原因：A1 把 `data-token` 清空、导航链接去掉 `?token=`，于是浏览器侧
    唯一的令牌来源只剩 localStorage；新浏览器/清缓存的人整页失联。

    而 `web/auth.py` 的模块注释早就写明分工——
    「登录 session -> 人用：浏览器输一次，之后靠 cookie，
      页面之间跳转不再带 token」。
    所以 /api/* 认已登录 session 是**补回声明的设计**，不是放宽安全。
    """
    c, _g, _e = mk()
    # 未登录 + 不带令牌 → 必须 401
    assert c.get("/api/trade/state").status_code == 401
    # 登录之后，浏览器跳转不再带令牌，但 /api/* 必须能通
    with c.session_transaction() as s:
        s["logged_in"] = True
    r = c.get("/api/trade/state")
    assert r.status_code != 401, (
        "登录后仍被判未授权 → 页面会显示 unauthorized，人用通道又断了：%r"
        % (r.status_code,))


def test_匿名仍然不能碰api(mk):
    """反向锚点：加人用通道**不许**顺带把匿名放进来。"""
    c, _g, _e = mk()
    for path in ("/api/trade/state", "/api/config/sizing"):
        assert c.get(path).status_code == 401, (
            "%s 匿名可访问 → 令牌校验被绕过了" % (path,))


def test_导航链接不再把令牌写进URL(mk):
    """★ 专门盯「令牌进 URL」这条：它比「进 HTML」更隐蔽。

    URL 里的令牌会落到三处持久化位置：浏览器历史、Referer 头、Caddy 访问日志。
    访问日志是按天轮转的明文文件，谁读日志谁就拿到能改本金/风险/清硬停的令牌。
    """
    c, _g, _e = mk()
    body = c.get("/account?token=" + TK).get_data(as_text=True)
    assert "token=" + TK not in body, \
        "页面里还有 `?token=<真令牌>` 形式的链接（会被写进访问日志）"


def test_错误令牌也打不开账户页(mk):
    c, _g, _e = mk()
    assert c.get("/account?token=wrong").status_code == 401


# ---------------------------------------------------------------- A3
#
# ★ 上面几个端点级测试用的是**替身引擎**，所以它们守的是「端点怎么用返回值」，
#   守不住「`reconcile_live` 到底回传什么」。变异闸实测：把 engine.py 里那句
#   `return False` 改回 `return`（旧行为），端点级测试**全绿** —— 锚点存活。
#   所以这里必须再补一条直接打真函数的测试，那条线才算有测试守。
def test_reconcile_live_跳过时必须回传False():
    """`_reconciling` 已置位 = 本轮跳过 → 必须回传 False（不是 None、不是 True）。

    调用方就是靠这个布尔判断「我刚才到底有没有对账」。
    """
    from tests.test_engine_error_ts import _eng
    eng, tdb = _eng()
    try:
        eng._reconciling = True          # 模拟「上一轮还没结束」
        got = asyncio.get_event_loop().run_until_complete(eng.reconcile_live())
        assert got is False, (
            "跳过对账时回传了 %r —— 调用方会把它当成「对账跑过了」"
            % (got,))
    finally:
        tdb.stop()


def test_reconcile_live_跑完必须回传True():
    """真的跑完一轮 → 必须回传 True，否则端点永远不放行（闸成了死锁）。"""
    from tests.test_engine_error_ts import _eng
    eng, tdb = _eng()
    try:
        got = asyncio.get_event_loop().run_until_complete(eng.reconcile_live())
        assert got is True, "对账跑完了却回传 %r，硬停将永远解不开" % (got,)
    finally:
        tdb.stop()


def test_对账被跳过时不许解除硬停(mk):
    """旧代码在「一次对账都没跑」时也会清硬停并回报 reconciled:true。"""
    eng = _Engine(False)
    c, g, e = mk(engine=eng)
    r = c.post("/api/guard/release-mismatch", headers={"X-Auth-Token": TK})
    assert r.status_code == 409
    assert g.released is False, "对账没跑却把硬停放开了（A3 回归）"
    assert g.st.halted_hard is True
    body = r.get_json()
    assert body["reconciled"] is False


def test_老引擎返回None也按没对账处理(mk):
    """返回 None = 旧语义 = 没回传证据，宁可多拦一次。"""
    eng = _Engine(None)
    c, g, _e = mk(engine=eng)
    r = c.post("/api/guard/release-mismatch", headers={"X-Auth-Token": TK})
    assert r.status_code == 409
    assert g.released is False


def test_真对账通过才允许解除(mk):
    eng = _Engine(True)
    c, g, _e = mk(engine=eng)
    r = c.post("/api/guard/release-mismatch", headers={"X-Auth-Token": TK})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert g.released is True
    assert r.get_json()["reconciled"] is True


# ---------------------------------------------------------------- B10
def test_单飞锁被占时立刻429(mk):
    """慢端点抢不到锁要立刻回 429，不许一起阻塞 8 个工作线程。"""
    eng = _Engine(True)
    c, _g, _e = mk(engine=eng)
    lk = getattr(webapp, "_LEDGER_SYNC_LOCK", None)
    if lk is None:
        import threading as _t
        lk = _t.Lock()
        webapp._LEDGER_SYNC_LOCK = lk
    assert lk.acquire(blocking=False)
    try:
        r = c.post("/api/guard/release-mismatch", headers={"X-Auth-Token": TK})
        assert r.status_code == 429
        r2 = c.post("/api/account/sync", headers={"X-Auth-Token": TK})
        assert r2.status_code in (404, 429)
    finally:
        lk.release()


# ---------------------------------------------------------------- A2
def test_host可由env覆盖(monkeypatch):
    """host 原来硬编码 0.0.0.0，代码层面做不到「只在本机监听」。"""
    from ai_trader.config import load
    monkeypatch.setenv("AI_WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("AI_WEB_TOKEN", TK)
    cfg = load()
    assert cfg.web.host == "127.0.0.1"
    assert cfg.web.auth_token == TK


def test_部署产物不许留空令牌():
    """空令牌模板 + 非回环监听是这次事故的源头，产物里必须是必填占位符。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ("deploy/env.server.example", "deploy/install_server.sh"):
        p = os.path.join(root, rel)
        if not os.path.exists(p):
            continue
        txt = open(p, encoding="utf-8").read()
        assert "__REPLACE_ME" in txt, rel + " 里应保留必填占位符"
        for line in txt.splitlines():
            assert line.strip() != "AI_WEB_TOKEN=", rel + " 里还有空令牌行"