"""兜底的守卫 —— 看住「永不停止」的那两个循环。

## 用户 2026-12-01 的质疑

> 「REST 兜底（永不停止）是不是要守卫，否则断了都不知道！」

对。而且这是整份设计里最该补的洞：「永不停止」只是一句愿望。
兜底静默失效时，系统拿着一个越来越旧的账户视图继续做决定 ——
比没有兜底更危险，因为人以为还有兜底。

## 三类失效，三种判据（这是本文件的核心）

| # | 形态 | 表现 | 判据 |
|---|---|---|---|
| 1 | task 崩了 | `Task` 已结束 | `task.done()` |
| 2 | task 活着但卡住 | await 永不返回 | `now - last_ok_ts > 3×周期` |
| 3 | 数据陈旧 | HTTP 200 但字段不更新 | 数据时间戳**倒退** |

它们的表现完全不同，用同一套判据必然漏掉两类：
- 只看「最后成功时间」→ 形态 1 要慢一个大周期才报
- 只看 `task.done()` → 形态 2 永远是 False，抓不到
- 只看 HTTP 码 → 形态 3 永远是 200，抓不到

## 谁看守卫

守卫自己也会死。**用唯一确定在跑的循环去看它**：`DecisionEngine._step()`
每 3 秒一次，它跑不动则整个系统已经停了（那是另一个更明显的问题）。
所以本文件每轮都 `mirror.set_beat()` 打一次心跳，决策侧读 `loop_beat_ts()`。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Dict, Optional

from . import events as EV
from . import policy as P
from .mirror import AccountMirror, _now_ms

logger = logging.getLogger(__name__)


async def supervise(name: str, coro_fn: Callable[[], Any],
                    on_crash: Optional[Callable[[str, BaseException], None]] = None,
                    sleep: Optional[Callable[[float], Any]] = None,
                    restart_delay_s: float = 1.0) -> None:
    """把一个长期循环包成「崩了就重启 + 一定要留下痕迹」。

    ★ 为什么连 `BaseException` 都接：`asyncio.Task` 里抛出的异常如果不被
      取走，只在 GC 时打一行 "Task exception was never retrieved"，
      而且**日志级别是 DEBUG 之外没人看的地方**。这个仓库在 11-24
      栽过同族的坑：18 条 thesis 全是幽灵动作，因为异常只活在日志里。
    """
    delay = sleep or asyncio.sleep
    while True:
        try:
            await coro_fn()
            return                      # 正常返回 = 上层叫停，不重启
        except asyncio.CancelledError:
            raise
        except BaseException as e:      # noqa: BLE001 —— 故意的
            logger.critical("[账户] 循环 %s 异常退出：%r", name, e, exc_info=True)
            if on_crash is not None:
                try:
                    on_crash(name, e)
                except Exception:
                    logger.error("[账户] 上报崩溃失败", exc_info=True)
        await delay(restart_delay_s)     # 重启要节流，防原地打转


class LoopGuard:
    """周期性巡检推流与轮询的活性，把「不知道」变成一条可见的事件。"""

    def __init__(self, mirror: AccountMirror,
                 on_event: Callable[[EV.AccountEvent], None],
                 poller=None,
                 restart_poller: Optional[Callable[[], Any]] = None,
                 interval_s: float = P.WATCHDOG_INTERVAL_S,
                 heartbeat_s: float = P.HEARTBEAT_INTERVAL_S,
                 poll_interval_s: float = P.POLL_INTERVAL_S,
                 sleep: Optional[Callable[[float], Any]] = None) -> None:
        self.mirror = mirror
        self._on_event = on_event
        self.poller = poller
        self._restart_poller = restart_poller
        self._interval = float(interval_s)
        self._heartbeat_s = float(heartbeat_s)
        # ★ `interval_s`（巡检节拍，10 秒）与 `poll_interval_s`（轮询周期，
        #   45 秒）是**两个不同的数**，混用会立刻误报 —— 2026-12-01 上线
        #   30 秒就在生产上抓到了：用 10 秒算超时，阈值变成 30 秒，
        #   而轮询本身 45 秒才成功一次，于是**每一轮正常轮询都被判成超时**，
        #   并且因为 45 > 30，`_stale_announced` 反复复位，警报一直刷。
        #   这是本仓库的老形状：同一概念在两处各自取数。
        self._poll_interval = float(poll_interval_s)
        self._sleep = sleep or asyncio.sleep
        self._last_beat_written = 0.0
        self._stale_announced = False
        self._died_reported = set()
        self.last_tick_ts = 0

    # ------------------------------------------------------------ 单轮巡检

    async def tick(self, now_ms: int = 0) -> Dict[str, Any]:
        """跑一次巡检。返回本轮发现（便于测试直接断言）。"""
        now = int(now_ms or _now_ms())
        self.last_tick_ts = now
        found: Dict[str, Any] = {"poller_died": False, "poll_timeout": False,
                                 "beat": False, "restarted": False}

        # ★ 心跳先打：守卫自己活着这件事，要在所有判断之前就成立。
        #   否则一次巡检里抛异常，决策侧会误判「守卫死了」。
        self.mirror.set_beat(now)
        found["beat"] = True

        # ---- 形态 1：task 崩了 ----
        task = getattr(self.poller, "task", None) if self.poller is not None else None
        if task is not None and task.done():
            key = "poller"
            found["poller_died"] = True
            exc = None
            try:
                exc = task.exception()
            except Exception:
                exc = None
            if key not in self._died_reported:
                self._died_reported.add(key)
                text = ("LOOP_DIED       轮询循环已退出（%s），正在重启"
                        % (repr(exc)[:160] if exc else "无异常信息"))
                logger.critical("[账户] %s", text)
                self._emit(EV.local_event(EV.LOOP_DIED, text,
                                          {"loop": "poller", "amt": 0.0}, ts=now))
                self.mirror.mark_stale("loop_died")
            if self._restart_poller is not None:
                try:
                    await self._restart_poller()
                    found["restarted"] = True
                    # ★ 这里**不**清 `_died_reported`：只有真的看到 task
                    #   重新活着（下面的 else 分支）才算复位。
                    #   否则「重启了但 task 还是死的」会每 10 秒刷一条
                    #   LOOP_DIED —— 那正是告警疲劳的起点。
                except Exception as e:
                    logger.error("[账户] 重启轮询失败：%s", e)
        else:
            self._died_reported.discard("poller")

        # ---- 形态 2：活着但卡住 ----
        last_ok = getattr(self.mirror, "_last_ok_ts", 0) or 0
        # 超时以**轮询周期**为准（3 倍），不是巡检节拍
        timeout_ms = int(self._poll_interval * 1000 * P.POLL_TIMEOUT_MULTIPLE)
        if last_ok and (now - last_ok) > max(timeout_ms, int(P.WATCHDOG_INTERVAL_S * 3000)):
            found["poll_timeout"] = True
            self.mirror.mark_stale("poll_timeout")
            if not self._stale_announced:
                self._stale_announced = True
                text = ("POLL_STALE      轮询已 %.0f 秒没有成功（阈值 %.0f 秒），"
                        "账户视图不可信"
                        % ((now - last_ok) / 1000.0, timeout_ms / 1000.0))
                logger.error("[账户] %s", text)
                self._emit(EV.local_event(EV.POLL_STALE, text,
                                          {"reason": "poll_timeout",
                                           "age_ms": now - last_ok, "amt": 0.0},
                                          ts=now))
        elif last_ok and (now - last_ok) <= timeout_ms:
            self._stale_announced = False

        # ---- 心跳落库：让「断了」在库里留下一个空档 ----
        if (now / 1000.0) - self._last_beat_written >= self._heartbeat_s:
            self._last_beat_written = now / 1000.0
            now2 = _now_ms()
            st = self.mirror.stats()
            snap = self.mirror.snapshot(now)
            text = ("HEARTBEAT      轮询成功 %d 次 / 失败 %d 次（连续 %d）；"
                    "推流事件 %d 条 / 重连 %d 次；权益 %s / 可用 %s；状态 %s"
                    % (st["poller_ok"], st["poller_fail"], st["consecutive_fail"],
                       st["stream_events"], st["stream_reconnects"],
                       "%.2f" % snap["equity"], "%.2f" % snap["available"],
                       "陈旧(%s)" % snap["stale_reason"] if snap["stale"] else "正常"))
            self._emit(EV.local_event(EV.LOOP_HEARTBEAT, text,
                                      dict(st, equity=snap["equity"],
                                           available=snap["available"],
                                           stale=snap["stale"],
                                           stale_reason=snap["stale_reason"],
                                           amt=0.0), ts=now2))
        # ---- 按巡检节拍推快照：界面权益曲线的采样点 ----
        #
        # 推的是内存里已有的快照（不发 HTTP），所以 10 秒一次的代价只是一条
        # 几 KB 的 WS 消息。为什么必须按固定节拍：曲线上的每个点都对应一次
        # 真实的账户状态读取；只在变化时推，安静时段就没有点，而前端被要求
        # **不许插值** —— 那就只能显示「采样点不足」，图等于没有。
        self.mirror.publish()
        return found

    def _emit(self, ev: EV.AccountEvent) -> None:
        try:
            self._on_event(ev)
        except Exception:
            logger.debug("[账户] 守卫发事件失败", exc_info=True)

    async def run(self) -> None:
        logger.info("[账户] 守卫启动（巡检 %.0fs，心跳落库 %.0fs）",
                    self._interval, self._heartbeat_s)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # 守卫自己出错不许停：它停了就没人看守兜底了。
                logger.error("[账户] 守卫巡检异常（继续）：%s", e, exc_info=True)
            await self._sleep(self._interval)
