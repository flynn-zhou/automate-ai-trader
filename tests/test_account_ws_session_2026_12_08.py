# -*- coding: utf-8 -*-
"""登录 session 下 /ws/account 必须能连通（2026-12-08）。

现象（用户实测）
----------------
打开 /account，账户流场一直显示「断开，重连中…」，看不到账户数据。

根因（读代码确认，不是猜）
--------------------------
1. 「断开，重连中…」全仓库**只有一处**来源：static/account.js 的
   ws.onclose。它监测的就是 /ws/account 这条 WebSocket（不是 /api/* 轮询）。
2. 这条通道由 ai_trader/ws_server.py 的 aiohttp 服务提供
   （app.router.add_get("/ws/account", ...)，端口 = web 端口 + 1），
   鉴权在 BoardServer._check_token：**只认令牌**，且只在 ?token= 或
   X-Auth-Token 里找，没有 session 通道。
3. A1（2026-12-08）把 /account 模板里的 data-token 清空了 —— 这一步是对的
   （匿名都能抓到真令牌），但人这一头就只剩两条令牌来源：
   地址栏 ?token= 与 localStorage。
4. 用户是**点导航、用登录 session 进来的**：地址栏没有 ?token=，
   新浏览器/清过缓存时 localStorage 也是空的 →
   account.js 拼出的 ws 地址**不带令牌** → 服务端 401 →
   onclose → 「断开，重连中…」，每 1/2/4/8 秒重来一次，永远连不上。
   而 /api/* 因为补了 session 通道是好用的，所以页面不是全白，
   只有数据流场这一条连接一直挂在"断开"。

修法（与 _check_token 的双通道口径完全一致，不新开鉴权体系）
----------------------------------------------------------
GET /api/ws-token：走同一个 _check_token（令牌 或 session），
把连接凭证回给**已通过鉴权的**调用方；前端在没有令牌时先用登录态换一次，
拿到再建连（并重建 ws 地址）。

本文件钉住三件事
----------------
* 已登录 session 能拿到凭证，且**这个凭证能在真实的 ws 服务上建连**；
* 匿名拿不到凭证，且**裸连真实 ws 服务被拒**（401）；
* 令牌通道（脚本/看板用）行为不变。
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from ai_trader.web.app import create_app

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNT_JS = os.path.join(ROOT, "ai_trader", "web", "static", "account.js")
AUTH_HARNESS = os.path.join(ROOT, "tests", "account_ws_auth_2026_12_08.js")
TOKEN = "tok-2026-12-08-regression"


def _cfg(token=TOKEN):
    return SimpleNamespace(
        web=SimpleNamespace(auth_token=token, host="127.0.0.1", port=8090),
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


def _app(token=TOKEN):
    app = create_app(_cfg(token), _feed(), account=None)
    app.config["TESTING"] = True
    return app


def _logged_in_client(token=TOKEN):
    c = _app(token).test_client()
    with c.session_transaction() as sess:
        sess["logged_in"] = True
    return c


def _anon_client(token=TOKEN):
    return _app(token).test_client()


# --------------------------------------------------------------- 凭证端点

def test_已登录session能拿到ws连接凭证():
    """登录态是"人用"那条通道：它必须能换到 ws 的连接凭证。

    这条断言就是用户症状的直接回归：拿到凭证 → ws 地址带令牌 → 能连上。
    """
    r = _logged_in_client().get("/api/ws-token")
    assert r.status_code == 200, "已登录 session 拿不到 ws 凭证：%d" % r.status_code
    d = r.get_json()
    assert d["token"] == TOKEN
    assert d["empty"] is False
    # 令牌不许进中间缓存（否则等于把它写到磁盘/代理里）
    assert "no-store" in (r.headers.get("Cache-Control") or "")


def test_匿名拿不到ws连接凭证():
    r = _anon_client().get("/api/ws-token")
    assert r.status_code == 401, (
        "匿名请求拿到了 ws 凭证（%d）—— 那等于把 A1 关掉的口子重新打开"
        % r.status_code)


def test_令牌通道行为不变_机器用():
    """脚本/看板那条通道（X-Auth-Token）必须照旧可用。"""
    r = _anon_client().get("/api/ws-token", headers={"X-Auth-Token": TOKEN})
    assert r.status_code == 200
    assert r.get_json()["token"] == TOKEN
    r2 = _anon_client().get("/api/ws-token?token=" + TOKEN)
    assert r2.status_code == 200


def test_没有配令牌时返回空串而不是500():
    """全裸部署（AI_WEB_TOKEN 为空）不该因为这条端点 500。"""
    r = _anon_client(token="").get("/api/ws-token")
    assert r.status_code == 200
    assert r.get_json() == {"token": "", "empty": True}


# ------------------------------------------------- 真实 ws 服务上的连通性

def _run_async(coro):
    """在自己的 loop 里跑完，然后把线程原有的 loop **原样还回去**。

    ★ 为什么不能用 asyncio.run()（全量跑时实测踩到）：它结束时会
      set_event_loop(None)，而本仓库不少既有测试用 asyncio.get_event_loop()
      取 loop —— 于是它们会因为"上一条测试把 loop 清空了"而
      RuntimeError: There is no current event loop in thread 'MainThread'，
      表现成一堆与本改动完全无关的红（test_adopt_risk_1r 就是这么被带红的）。
      测试之间不该互相踩，所以这里自己建 loop、跑完恢复。
    """
    try:
        prev = asyncio.get_event_loop_policy().get_event_loop()
    except Exception:                      # noqa: BLE001
        prev = None
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:                  # noqa: BLE001
            pass
        loop.close()
        asyncio.set_event_loop(
            prev if (prev is not None and not prev.is_closed()) else None)


def _probe(url_token):
    """在临时端口起真实的 BoardServer，用给定的令牌连一次 /ws/account。

    返回 ("ok", 首帧消息类型) 或 ("http", 状态码)。
    """
    import aiohttp

    from ai_trader.ws_server import BoardServer

    async def _run():
        board = BoardServer(_feed(), "127.0.0.1", 0, TOKEN, account=None)
        await board.start()
        try:
            port = board._site._server.sockets[0].getsockname()[1]
            url = "ws://127.0.0.1:%d/ws/account" % port
            if url_token:
                url += "?token=" + url_token
            async with aiohttp.ClientSession() as s:
                try:
                    async with s.ws_connect(url, timeout=5) as ws:
                        msg = await ws.receive_json(timeout=5)
                        return ("ok", msg.get("type"))
                except aiohttp.WSServerHandshakeError as e:
                    return ("http", e.status)
        finally:
            await board.stop()
            await asyncio.sleep(0.05)   # 让 cleanup 收尾，别留悬挂任务

    return _run_async(_run())


def test_session换来的凭证能在真实ws服务上建连():
    """**已登录 session 能建连** —— 端到端，不是只查端点返回 200。

    模拟浏览器的动作：先用 session 换凭证，再拿这个凭证连 /ws/account。
    """
    tok = _logged_in_client().get("/api/ws-token").get_json()["token"]
    assert tok, "session 换到的凭证是空串，前端仍然只能裸连"
    kind, val = _probe(tok)
    assert kind == "ok", "拿 session 换来的凭证连 ws 失败（%s: %s）" % (kind, val)
    # 账户模块没接线时后端回 account_hello(disabled)，通道本身是通的
    assert val == "account_hello"


def test_匿名裸连真实ws服务被拒():
    """**匿名不能建连** —— 不带令牌直接连，服务端必须 401。

    这条同时证明前端"没有凭证就去换"是必要的：裸连真的连不上。
    """
    kind, val = _probe("")
    assert kind == "http", "不带令牌居然连上了（%s: %s）" % (kind, val)
    assert val == 401


def test_错误令牌被拒():
    kind, val = _probe("wrong-token")
    assert kind == "http" and val == 401


# ------------------------------------------------------------ 前端接线

def test_account_js在没有令牌时先换凭证再建连():
    """前端必须真的有这一步，否则后端加端点也没用。

    ★ 这里只钉"存在"与"顺序"，不钉具体写法：这条链路的错法在前端是
      **静默**的（少一个 fetch，页面就永远停在「断开，重连中…」，
      而控制台一声不响），所以必须有一条测试盯着它。
    """
    src = open(ACCOUNT_JS, encoding="utf-8").read()
    assert "/api/ws-token" in src, "account.js 没有去换连接凭证，session 用户仍然连不上"
    assert 'credentials: "same-origin"' in src, (
        "换凭证的请求必须 same-origin（默认值也是，但显式写出来才不会被 "
        "credentials:'omit' 之类的改动静默破坏）")
    assert "function buildWsUrl" in src, (
        "ws 地址必须能重建：令牌是启动之后才换到的，"
        "只改 TOKEN 不重算地址就会继续裸连")
    m = re.search(r"function connect\(\) \{[\s\S]*?new WebSocket\(WS_URL\)", src)
    assert m, "connect() 里找不到建连逻辑"
    body = m.group(0)
    assert "fetchWsToken" in body, "connect() 在令牌为空时没有先换凭证就建连了"
    assert body.index("fetchWsToken") < body.index("new WebSocket"), (
        "顺序错了：必须先换凭证再建连")


def test_account_js不再依赖HTML里的令牌():
    """A1 之后 HTML 里没有令牌了 —— 前端不能把它当唯一来源。

    读 #acct-root 的 data-token 仍然保留（令牌通道的页面会注入），
    但**必须有登录态这条兜底**，否则新浏览器一进来就是死循环。
    """
    src = open(ACCOUNT_JS, encoding="utf-8").read()
    assert "localStorage" in src
    assert "/api/ws-token" in src


# ------------------------------------------------ 真跑一遍前端（node 闸）

@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")
def test_ws鉴权接线闸全绿():
    """把 account.js 真跑一遍，断言它到底往哪个地址上开 WebSocket。

    上面那条只查"源码里有没有"，而"有没有"不等于"走不走得到"：
    把换凭证那段用 if(false) 包起来，静态检查照样全绿，
    用户却还是永远「断开，重连中…」。所以这里必须跑一遍。
    """
    r = subprocess.run(["node", AUTH_HARNESS], capture_output=True, cwd=ROOT,
                       timeout=180)
    out = r.stdout.decode("utf-8", "replace")
    assert r.returncode == 0, out[-2500:]
    assert "✅ WS 鉴权接线全部成立" in out
