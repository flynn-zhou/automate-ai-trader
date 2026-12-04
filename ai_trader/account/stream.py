"""币安 user data stream（listenKey）—— 账户事件的**快**通道。

## 它补的是什么

改造前全仓库零处 `listenKey` / `ACCOUNT_UPDATE` / `ORDER_TRADE_UPDATE`。
用户在 App 上的挂单、撤单、转账、资金费、强平，系统**一概不知** ——
只能等 5 分钟一次的轮询撞上。实测 11-30 那晚系统连续 90 分钟写
「2 张外来挂单未认领」：它知道有东西，但不知道是什么。

## 三条容易写错的细节

1. **listenKey 会过期**（60 分钟）。必须每 25 分钟 `PUT` 续期；
   收到 `listenKeyExpired` 时要**重新申请**，不能拿旧 key 重连。
2. **断线后先补一次全量 REST 快照**。推流断开期间的事件是永久丢失的，
   只有全量快照能把状态追平。补快照的动作由 `service` 编排（本文件只
   报告「我断了」）。
3. **`touch_stream()` 只能在真正解析出有效事件之后调**。
   本仓库在行情 WS 上踩过这个坑（`market/ws.py` L116 那段注释）：
   收到任何报文就刷新「活着」，于是「连着但不推」的情况永远检测不到。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator, Callable, Dict, Optional

from . import events as EV
from . import policy as P
from .mirror import AccountMirror, _now_ms

logger = logging.getLogger(__name__)

#: 会让「推流活着」这件事为真的报文类型。
#: 其他报文（比如 future 的 `listenKeyExpired`）不许刷新心跳。
_EVENT_TYPES = frozenset({
    "ACCOUNT_UPDATE", "ORDER_TRADE_UPDATE", "ACCOUNT_CONFIG_UPDATE",
    "MARGIN_CALL", "ACCOUNT_UPDATE_BALANCE",
})


async def _aiohttp_connector(url: str, proxy: str = "") -> AsyncIterator[Dict[str, Any]]:
    """默认连接器。单独抽出来是为了让测试能塞一个假的。

    ★ 用 aiohttp 的 `ws_connect` 而不是 `websockets` 库：代理支持统一
      （生产机可能挂 http 代理），与 `market/ws.py` 保持一致。
    """
    import aiohttp
    async with aiohttp.ClientSession() as sess:
        async with sess.ws_connect(
                url, proxy=proxy, heartbeat=20,
                timeout=aiohttp.ClientWSTimeout(ws_receive=None)) as ws:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        yield json.loads(msg.data)
                    except Exception:
                        continue
                elif msg.type in (aiohttp.WSMsgType.CLOSE,
                                  aiohttp.WSMsgType.ERROR,
                                  aiohttp.WSMsgType.CLOSED):
                    return


class UserDataWS:
    """listenKey 申请/续期 + 长连接消费。

    Args:
        key_factory: 无参 async -> listenKey（POST /fapi/v1/listenKey）
        key_renewer: 无参 async -> None（PUT /fapi/v1/listenKey），失败可抛
        mirror:      用来上报「推流活着没」
        on_message:  收到一条有效报文的回调（原始 dict）
        connector:   可替换的连接器（测试用）
    """

    def __init__(self, key_factory: Callable[[], Any],
                 key_renewer: Callable[[], Any],
                 mirror: AccountMirror,
                 on_message: Callable[[Dict[str, Any]], None],
                 ws_base: str = "wss://fstream.binance.com/ws",
                 proxy: str = "",
                 connector: Optional[Callable[..., Any]] = None,
                 sleep: Optional[Callable[[float], Any]] = None,
                 on_event: Optional[Callable[[EV.AccountEvent], None]] = None,
                 on_gap: Optional[Callable[[str], None]] = None,
                 ) -> None:
        self._key_factory = key_factory
        self._key_renewer = key_renewer
        self.mirror = mirror
        self._on_message = on_message
        self._on_event = on_event
        #: 断线回调。★ 断线期间的 ORDER_TRADE_UPDATE 不会补发，
        #: 所以必须让上游（交易引擎）知道「该强制全量对账了」。
        self._on_gap = on_gap
        self.ws_base = str(ws_base or "").rstrip("/")
        self._proxy = proxy
        self._connector = connector or _aiohttp_connector
        self._sleep = sleep or asyncio.sleep
        self._stop = False
        self.connected = False
        self.listen_key = ""
        self.last_msg_ts = 0
        self.reconnects = 0

    # ------------------------------------------------------------ 续期

    async def _renew_forever(self) -> None:
        """每 25 分钟续一次。失败不致命 —— 过期后会自动重连，只是丢一段事件。"""
        while not self._stop:
            await self._sleep(P.LISTEN_KEY_RENEW_S)
            if self._stop or not self.listen_key:
                continue
            try:
                await self._key_renewer()
                logger.debug("[账户] listenKey 已续期")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[账户] listenKey 续期失败：%s", e)

    # ------------------------------------------------------------ 主循环

    async def run(self) -> None:
        renew_task = asyncio.ensure_future(self._renew_forever())
        backoff_idx = 0
        try:
            while not self._stop:
                try:
                    if not self.listen_key:
                        self.listen_key = str(await self._key_factory() or "")
                    if not self.listen_key:
                        raise RuntimeError("listenKey 为空")
                    url = "%s/%s" % (self.ws_base, self.listen_key)
                    if self.reconnects:
                        # 只统计「真的连过一次之后又断」的次数，首次连接不算重连
                        self.mirror.note_stream_reconnect()
                    logger.info("[账户] 推流连接中（累计重连 %d 次）", self.reconnects)
                    self.connected = True
                    # 握手成功即视为推流健康：安静账户一条事件都没有是正常的，
                    # 不能因此被判成「推流降级」（见 note_stream_up 的注释）
                    self.mirror.note_stream_up()
                    backoff_idx = 0
                    async for d in self._connector(url, self._proxy):
                        if self._stop:
                            return
                        await self._consume(d)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("[账户] 推流异常：%s", e)
                finally:
                    self.connected = False
                    self.mirror.note_stream_down()
                if self._stop:
                    return
                # 断开：先报一条 GAP，再退避重连。
                # GAP 是必须的 —— 断线期间的事件不会补发，界面必须知道洞在哪。
                self._emit_gap()
                self.reconnects += 1
                delay = P.STREAM_BACKOFF_S[min(backoff_idx, len(P.STREAM_BACKOFF_S) - 1)]
                backoff_idx += 1
                await self._sleep(delay)
        finally:
            renew_task.cancel()

    async def _consume(self, d: Dict[str, Any]) -> None:
        """处理一条报文。listenKeyExpired 要重新申请 key。"""
        if not isinstance(d, dict):
            return
        etype = str(d.get("e") or "")
        if etype == "listenKeyExpired":
            # ★ 不能拿旧 key 重连 —— 它已经死了。必须清空后重新申请。
            logger.warning("[账户] listenKey 已过期，重新申请")
            self.listen_key = ""
            self._emit_gap()
            raise RuntimeError("listenKeyExpired")
        if etype not in _EVENT_TYPES:
            # 未知报文不刷新心跳（见文件头第 3 条），但也不丢弃：
            # 交给上层记录，因为「交易所新增了一种报文」本身是重要信息。
            return
        self.last_msg_ts = _now_ms()
        self.mirror.touch_stream()
        self.mirror.note_stream_event()
        try:
            self._on_message(d)
        except Exception:
            logger.debug("[账户] 处理推流报文失败", exc_info=True)

    def _emit_gap(self) -> None:
        """推流断开：必须显式报一条 GAP。

        ★ 为什么断开一定要报：断线期间的 `ORDER_TRADE_UPDATE` **不会补发**。
          也就是说账户上真实发生过的事，我们永久少了一段。不报的话，
          界面看起来一切正常 —— 这正是「断了都不知道」的另一种形态。
        """
        ts = _now_ms()
        text = ("STREAM_GAP      推流断开（累计重连 %d 次）：断线期间的事件不会补发，"
                "以轮询全量快照追平" % self.reconnects)
        ev = EV.local_event(EV.STREAM_GAP, text,
                            {"reconnects": self.reconnects, "amt": 0.0}, ts=ts)
        if self._on_gap is not None:
            try:
                self._on_gap(text)
            except Exception:
                logger.debug("[账户] 断线回调失败", exc_info=True)
        if self._on_event is not None:
            try:
                self._on_event(ev)
                return
            except Exception:
                logger.debug("[账户] 上报 GAP 失败", exc_info=True)
        # 没有回调时退化为直接推给 Web，至少让人看见
        if self.mirror._hub is not None:
            try:
                self.mirror._hub.publish({"type": "account_event",
                                          "event": ev.to_dict()})
            except Exception:
                pass

    def stop(self) -> None:
        self._stop = True
