"""账户服务：把镜像、轮询、推流、守卫拧成一条可启停的生命线。

## 分层

    stream（快，会断） ─┐
                        ├─> mirror ──> hub ──> Web
    poller（永不停止） ─┘        │
                                 ├─> store（落库，seq 由它产生）
    guard（守前两者）  ──────────┘
        ↑
    DecisionEngine（守 guard）

## 两个必须由这里保证的规则

1. **`note_poll_ok` 只能由 poller 调用**。
   如果推流成功也算「同步成功」，那么轮询死掉之后账户看起来仍然新鲜 ——
   守卫就永远抓不到形态 1/2，整个 §6 设计归零。

2. **seq 只由 store 产生，事件必须先落库再广播**。
   反过来（先广播后落库）在广播瞬间崩溃就会产生「界面见过、库里没有」
   的事件 —— 事后复盘时对不上，而且永远查不出是哪一条。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional

from . import events as EV
from . import policy as P
from . import provenance
from .mirror import AccountMirror, _now_ms
from .poller import AccountPoller, make_fetch
from .store import AccountStore
from .stream import UserDataWS
from .watchdog import LoopGuard, supervise

logger = logging.getLogger(__name__)


def default_store_path(cfg) -> str:
    """账户事件库放在行情/记账库旁边（同目录，不同文件）。"""
    try:
        base = os.path.dirname(os.path.abspath(cfg.store.path))
    except Exception:
        base = "data"
    return os.path.join(base, "account.db")


class AccountService:
    """账户视角的总装。`snapshot()` 是决策与界面的唯一入口。"""

    def __init__(self, cfg, executor, hub,
                 store_path: str = "",
                 push: Optional[Callable[..., Any]] = None,
                 poll_interval_s: float = P.POLL_INTERVAL_S,
                 enable_stream: bool = True) -> None:
        self.cfg = cfg
        self.ex = executor
        self.hub = hub
        self.store = AccountStore(store_path or default_store_path(cfg))
        self.mirror = AccountMirror(hub=hub,
                                    ledger_ids_provider=self.store.ledger_ids)
        self._push_fn = push
        self._push_seen: Dict[str, float] = {}
        self._buffer: deque = deque(maxlen=P.EVENT_BUFFER_MAX)
        self._tasks: List[asyncio.Task] = []
        self.enable_stream = bool(enable_stream)
        self._poll_interval_s = float(poll_interval_s)
        self.poller = AccountPoller(make_fetch(executor), self.mirror,
                                    interval_s=poll_interval_s,
                                    on_event=self.dispatch)
        self.stream: Optional[UserDataWS] = None
        self.guard = LoopGuard(self.mirror, self.dispatch, poller=self.poller,
                               restart_poller=self._restart_poller,
                               # ★ 必须把**轮询周期**传进去：守卫的 `interval_s`
                               #   是巡检节拍（10 秒），用它算轮询超时会把每一轮
                               #   正常的 45 秒轮询都判成超时（生产已验证）
                               poll_interval_s=self._poll_interval_s)
        self.started = False

    # ------------------------------------------------------------ 事件

    def dispatch(self, ev: EV.AccountEvent) -> EV.AccountEvent:
        """**唯一**的事件出口：落库 -> 缓冲 -> 广播 -> 必要时推送。"""
        try:
            stored = self.store.append(ev)
        except Exception:
            logger.error("[账户] 事件落库失败，仍然广播（seq=0）", exc_info=True)
            stored = ev
        self._buffer.append(stored)
        try:
            if self.hub is not None:
                self.hub.publish({"type": "account_event",
                                  "event": stored.to_dict()})
        except Exception:
            logger.debug("[账户] 广播事件失败", exc_info=True)
        if stored.kind in EV.RISK_KINDS:
            self._push_risk(stored)
        return stored

    def _push_risk(self, ev: EV.AccountEvent) -> None:
        """风险类事件推给人。**按 kind 节流，但恢复不推 —— 恢复由快照表达。**"""
        if self._push_fn is None:
            return
        now = time.time()
        last = self._push_seen.get(ev.kind, 0.0)
        if now - last < P.PUSH_THROTTLE_S:
            return
        self._push_seen[ev.kind] = now
        try:
            self._push_fn("【账户】%s" % ev.kind, ev.text[:300])
        except Exception:
            logger.debug("[账户] 推送失败", exc_info=True)

    def recent(self, limit: int = P.EVENT_REPLAY_ON_CONNECT) -> List[Dict[str, Any]]:
        """新连接补历史。优先内存缓冲，重启后内存空则由库里补。"""
        if self._buffer:
            items = list(self._buffer)[-int(limit):]
            return [e.to_dict() for e in items]
        try:
            return self.store.recent(limit)
        except Exception:
            return []

    # ------------------------------------------------------------ 推流报文

    def on_stream_message(self, d: Dict[str, Any]) -> None:
        """把一条 exchange 推流报文变成 0~N 条事件。"""
        etype = str((d or {}).get("e") or "")
        if etype == "ACCOUNT_UPDATE":
            # 先取旧值算差，**再**应用 —— 顺序反了差永远是 0
            prev_bal, prev_pos = self.mirror.stream_state()
            for ev in EV.from_account_update(d, prev_bal, prev_pos):
                self._stamp_origin(ev)
                self.dispatch(ev)
            self.mirror.apply_stream_update(d)
            self.mirror._push_snapshot()
        elif etype == "ORDER_TRADE_UPDATE":
            o = d.get("o") or {}
            cid = str(o.get("c") or "")
            try:
                ids = set(self.store.ledger_ids() or set())
            except Exception:
                ids = set()
            origin = provenance.classify(cid, ids)
            ev = EV.from_order_update(d, origin,
                                      provenance.guess_purpose(cid))
            if ev is not None:
                self.dispatch(ev)
            self.mirror.apply_order_event(d)
        elif etype == "ACCOUNT_CONFIG_UPDATE":
            ev = EV.from_config_update(d)
            if ev is not None:
                self.dispatch(ev)
        elif etype == "MARGIN_CALL":
            ev = EV.from_margin_call(d)
            if ev is not None:
                self.dispatch(ev)
        else:
            logger.debug("[账户] 未处理的推流报文类型 %r", etype)

    @staticmethod
    def _stamp_origin(ev: EV.AccountEvent) -> None:
        return None

    # ------------------------------------------------------------ 生命周期

    def _restart_poller(self):
        """守卫重启轮询。返回一个 awaitable（tick 里会 await 它）。"""
        async def _do():
            try:
                if self.poller.task is not None and not self.poller.task.done():
                    return
            except Exception:
                pass
            self.poller.task = asyncio.ensure_future(self.poller.run())
            logger.info("[账户] 轮询已重启")
        return _do()

    async def _key_factory(self) -> str:
        """申请 listenKey。

        ★ 续期（PUT）**没有**走 `executor._req`：那个函数把非 GET/DELETE
          的请求一律发成 POST，而币安要求续期用 PUT。用错方法不会被拒绝得很
          明显（返回体看着像成功），却会让 key 悄悄过期 —— 这是本仓库
          「撤单被发成 POST 于是开了个反向仓」那个坑的同族。所以续期在
          `_key_renewer` 里显式用 PUT，签名复用 `executor._sign`（不重写）。
        """
        d = await self.ex._req("POST", "/fapi/v1/listenKey")
        return str((d or {}).get("listenKey") or "")

    async def _key_renewer(self) -> None:
        if not self.stream or not self.stream.listen_key:
            return
        import aiohttp
        sess = await self.ex._sess()
        p = {"timestamp": int(time.time() * 1000), "recvWindow": 5000}
        body = self.ex._sign(p)
        headers = {"X-MBX-APIKEY": self.ex._key}
        url = self.ex._base + "/fapi/v1/listenKey"
        async with sess.put(url + "?" + body, headers=headers,
                            proxy=self.ex._proxy) as r:
            if r.status != 200:
                raise RuntimeError("HTTP %s %s" % (r.status, (await r.text())[:200]))

    async def start(self) -> None:
        if self.started:
            return
        self.started = True
        # 先拉一轮，避免界面在第一个周期内是空白（never_synced）
        try:
            await self.poller.poll_once()
        except Exception as e:
            logger.warning("[账户] 首轮同步失败：%s", e)

        self._tasks.append(asyncio.ensure_future(
            supervise("poller", lambda: self.poller.run(),
                      on_crash=self._on_loop_crash)))
        self.poller.task = self._tasks[-1]

        if self.enable_stream:
            try:
                self.stream = UserDataWS(self._key_factory, self._key_renewer,
                                         self.mirror, self.on_stream_message,
                                         proxy=getattr(self.cfg.market, "http_proxy", "") or "",
                                         on_event=self.dispatch)
                self._tasks.append(asyncio.ensure_future(
                    supervise("stream", lambda: self.stream.run(),
                              on_crash=self._on_loop_crash)))
            except Exception as e:
                logger.warning("[账户] 推流未能启动（只有轮询）：%s", e)

        self._tasks.append(asyncio.ensure_future(
            supervise("guard", lambda: self.guard.run(),
                      on_crash=self._on_loop_crash)))
        logger.info("[账户] 服务已启动：store=%s 推流=%s",
                    self.store._path, "开" if self.stream else "关")

    def _on_loop_crash(self, name: str, exc: BaseException) -> None:
        try:
            self.mirror.mark_stale("loop_crashed")
            self.dispatch(EV.local_event(
                EV.LOOP_DIED,
                "LOOP_DIED       %s 循环崩溃：%s" % (name, repr(exc)[:200]),
                {"loop": name, "amt": 0.0}, ts=_now_ms()))
        except Exception:
            logger.debug("[账户] 崩溃事件上报失败", exc_info=True)

    async def stop(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
            except Exception:
                pass
        for t in self._tasks:
            try:
                t.cancel()
            except Exception:
                pass
        self._tasks = []
        try:
            self.store.close()
        except Exception:
            pass
        self.started = False

    # ------------------------------------------------------------ 只读接口

    def snapshot(self) -> Dict[str, Any]:
        """**同步**。决策侧与界面都只认它。"""
        return self.mirror.snapshot()

    def loop_beat_ts(self) -> int:
        return self.mirror.loop_beat_ts()

    def is_stale(self) -> bool:
        return self.mirror.is_stale()

    def state(self) -> Dict[str, Any]:
        """给 Flask `/api/account/events` 与诊断用。"""
        snap = self.snapshot()
        return {"snapshot": snap, "stats": self.mirror.stats(),
                "stream_connected": bool(self.stream and self.stream.connected),
                "stream_reconnects": (self.stream.reconnects if self.stream else 0),
                "poller_rounds": self.poller.rounds}
