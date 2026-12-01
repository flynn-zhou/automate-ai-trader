"""看板 WebSocket 服务（aiohttp），把 Feed 的广播推给浏览器。

选 aiohttp 而非 Flask-SocketIO：Flask 在独立线程里跑，跨线程推送需要额外桥接；
aiohttp 与采集同在一个事件循环，push 零延迟、零锁。
"""
from __future__ import annotations

import asyncio
import json
import logging

from aiohttp import WSMsgType, web

from .account import policy as P
from .feed import Feed

logger = logging.getLogger(__name__)


class BoardServer:
    def __init__(self, feed: Feed, host: str, port: int, auth_token: str = "",
                 account=None):
        self.feed = feed
        self.host = host
        self.port = port
        self.auth_token = auth_token
        #: 账户服务（`ai_trader.account.service.AccountService`）。
        #: 为 None 时 `/ws/account` 仍然可用，但只回一条空快照 ——
        #: 界面不该因为「账户模块没开」而白屏或报错。
        self.account = account
        self._runner = None
        self._site = None

    def _check_token(self, request: web.Request) -> None:
        if not self.auth_token:
            return
        tok = request.query.get("token") or request.headers.get("X-Auth-Token")
        if tok != self.auth_token:
            raise web.HTTPUnauthorized()

    async def _handle(self, request: web.Request) -> web.WebSocketResponse:
        if self.auth_token:
            tok = request.query.get("token") or request.headers.get("X-Auth-Token")
            if tok != self.auth_token:
                raise web.HTTPUnauthorized()
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        q = self.feed.hub.subscribe()
        # 连接即刻推一次历史 + 快照，避免"先白屏等下一根 K"
        try:
            await ws.send_json({"type": "hello",
                                "snapshot": self.feed.snapshot(),
                                "history": {}})
            for iv in (180000, 60000, 15000, 3000):
                rows = self.feed.store.query_bars(iv, limit=300)
                if rows:
                    await ws.send_json({"type": "history", "interval_ms": iv, "bars": rows})
            while True:
                try:
                    msg = await asyncio.get_event_loop().run_in_executor(None, q.get, True, 1.0)
                except Exception:
                    # 超时：发个心跳，顺带检测浏览器是否已断开
                    if ws.closed:
                        break
                    await ws.send_json({"type": "ping", "ts": self.feed.snapshot()["server_ts"]})
                    continue
                if ws.closed:
                    break
                await ws.send_str(json.dumps(msg, separators=(",", ":")))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("看板连接结束", exc_info=True)
        finally:
            self.feed.hub.unsubscribe(q)
        return ws

    async def _handle_account(self, request: web.Request) -> web.WebSocketResponse:
        """账户数据流通道。

        ★ 为什么不复用 `/ws`：行情是 3 秒一根 K、账户是「有动作才有事件」，
          两种频率、两类订阅者。混在一个通道里，看板客户端会被每分钟几十条
          用不上的账户事件淹没，而账户页会被无关的行情推文撑爆缓冲区。
          两条通道各自一个 Hub，各自丢各自的旧消息。

        ★ 连接即推「快照 + 最近 50 条」：账户页最怕的是刚打开时空空如也，
          然后只能等下一条事件 —— 而账户可能已经十分钟没动静了。
        """
        self._check_token(request)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        acct = self.account
        if acct is None:
            # 模块没开也要能连上：界面显示「账户模块未启用」比白屏好
            await ws.send_json({"type": "account_hello",
                                "snapshot": {}, "recent": [],
                                # 明确说「不知道」而不是省掉这个字段：
                                # 省掉会让前端停在初始值上，而初始值一旦被写成
                                # 默认"没硬停"，就是拿"没数据"冒充"没事"。
                                "guard": {"known": False},
                                "gateway": {},
                                "disabled": True})
            async for _ in ws:
                pass
            return ws
        hub = getattr(acct, "hub", None)
        q = hub.subscribe() if hub is not None else None
        try:
            await ws.send_json({"type": "account_hello",
                                "snapshot": acct.snapshot(),
                                # ★ 硬停状态要在**首帧**就有（2026-12-01）。
                                #   只放在节拍里的话，一个已经停了很久的系统
                                #   在页面打开后最多要等一拍（1 秒）才显示横幅 ——
                                #   而且节拍只在**队列空闲**时发，开仓动作多的时候
                                #   可能很久不空闲。这条信息不能靠"等一拍"。
                                "guard": acct.guard_status(),
                                "gateway": dict(
                                    getattr(acct, "_gw_stats", None) or {}),
                                "recent": acct.recent(P.EVENT_REPLAY_ON_CONNECT)})
            while True:
                if q is None:
                    await asyncio.sleep(1.0)
                    if ws.closed:
                        break
                    continue
                try:
                    msg = await asyncio.get_event_loop().run_in_executor(
                        None, q.get, True, 1.0)
                except Exception:
                    if ws.closed:
                        break
                    # 空闲也要有节拍：界面靠它更新「距上次同步 N 秒」
                    await ws.send_json({"type": "account_beat",
                                        "ts": int(asyncio.get_event_loop().time() * 1000),
                                        "stats": acct.mirror.stats(),
                                        # ★ 一致性矛盾计数（2026-12-01）。
                                        #   界面「矛盾 N」这一格必须能被后开的
                                        #   页面读到真实累计值 —— 只靠事件累加的话，
                                        #   打开得晚就永远显示 0，而「0 条矛盾」
                                        #   与「你来得太晚」在界面上长得一模一样。
                                        "gateway": dict(
                                            getattr(acct, "_gw_stats", None) or {}),
                                        # ★ 闸状态（硬停/临时限制）跟着节拍下发：
                                        #   用户要求「硬停后的状态放在 web 端显眼
                                        #   的位置」。硬停是**状态**不是事件 ——
                                        #   只在它发生时推一条通知，人错过了就
                                        #   再也看不见了。必须每拍都带当前值。
                                        "guard": acct.guard_status()})
                    continue
                if ws.closed:
                    break
                await ws.send_str(json.dumps(msg, separators=(",", ":"),
                                             ensure_ascii=False))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("账户通道连接结束", exc_info=True)
        finally:
            if q is not None and hub is not None:
                hub.unsubscribe(q)
        return ws

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/ws", self._handle)
        app.router.add_get("/ws/account", self._handle_account)
        # shutdown_timeout=2：这是关闭慢的真正原因。
        # AppRunner.cleanup() 默认会等所有活跃连接"优雅关闭"，而浏览器那条
        # 看板 WebSocket 是长连接、不会主动发关闭帧 —— 于是 cleanup 干等到
        # 默认的 60 秒，表现为「服务停不下来，要等 systemd 90 秒 SIGKILL」。
        # 注意这不是"绕过"：看板是只读推送，掐掉连接不丢任何数据。
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=2.0)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        self._site = site
        await site.start()
        logger.info("看板 WebSocket 已监听 ws://%s:%d/ws 与 /ws/account",
                    self.host, self.port)

    async def stop(self) -> None:
        """关闭分两段：先同步关监听（快、必须等），再把 cleanup 甩到后台。

        为什么不能 await cleanup()：
        aiohttp 的 AppRunner.cleanup() 会**捕获 CancelledError** 并继续等
        内部连接结束，所以 asyncio.wait_for 的超时对它无效——实测
        wait_for(4.0) 仍然卡了 15.7 秒才返回。这是 aiohttp 的已知行为，
        不是超时值设小了。

        而看板只是只读推送：掐断连接不丢任何数据、不影响任何状态，
        浏览器 3 秒后会自己重连。所以它没有任何资格进入关闭的关键路径。
        这里只保证端口释放（下一个实例能立刻绑定），剩下的交给进程退出。
        """
        if self._site is not None:
            try:
                await asyncio.wait_for(self._site.stop(), timeout=3.0)
            except (asyncio.TimeoutError, Exception) as e:
                logger.warning("看板监听关闭异常: %s", str(e)[:100])
            self._site = None
        if self._runner is not None:
            runner = self._runner
            self._runner = None
            # 不 await：甩成后台任务，进程退出时随之消失。
            # 加 done callback 只为吞掉可能的异常，避免 "Task exception
            # was never retrieved" 噪音。
            task = asyncio.create_task(runner.cleanup())
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
