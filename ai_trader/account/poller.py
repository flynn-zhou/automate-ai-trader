"""REST 兜底轮询 —— 永不停止，**并且自己会被守住**。

## 它的地位

推流会断。断的时候，这个轮询是唯一的数据来源。所以本仓库的铁律是
「WS 只做加速，REST 永远在跑」。

## 为什么它需要一个守卫（用户 2026-12-01 的质疑）

> 「REST 兜底（永不停止）是不是要守卫，否则断了都不知道！」

对。「永不停止」只是一句愿望，没有任何东西保证它真的在转。
而它静默失效时，系统会拿着一个越来越旧的账户视图继续做决定 ——
比没有兜底更危险，因为人以为还有兜底。

本文件负责**产生可被守卫的事实**：
- `note_poll_ok` / `note_poll_fail`（最后成功时间、连续失败数）
- 三种失效的原料：task 是否活着（外部看）、最后成功时间、数据时间戳

判定与告警在 `watchdog.py`。这里只管「如实记录自己干了什么」。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional

from . import events as EV
from . import policy as P
from .mirror import AccountMirror, _now_ms

logger = logging.getLogger(__name__)


def _num(v, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def make_fetch(executor) -> Callable[[], Any]:
    """用现有执行器的签名 HTTP 层组装一次全量拉取。

    ★ 为什么用 `executor._req` 而不是新写一个 aiohttp 客户端：
      鉴权、签名、代理、错误包装都已经在那一个地方做对了（含
      「撤单必须用 DELETE」这种踩过坑的细节）。再写一份，就是同一件事
      第二个来源 —— 而这个模块存在的理由正是消灭第二个来源。
    """

    async def _fetch() -> Dict[str, Any]:
        acc = await executor._req("GET", "/fapi/v2/account")
        pos = await executor._req("GET", "/fapi/v2/positionRisk")
        try:
            ods = await executor.open_orders()
        except Exception:
            # 挂单拉不到不该让整轮失败：余额和持仓仍然有价值。
            # 但**必须留下痕迹**，否则「0 张挂单」会变成假事实。
            logger.warning("[账户] 拉挂单失败，本轮挂单视图保留上一轮")
            ods = None
        return {"account": acc or {}, "positions": pos or [], "orders": ods}

    return _fetch


class AccountPoller:
    """周期性全量拉取账户状态。

    `fetch` 是一个无参 async 可调用对象，返回
    `{"account": dict, "positions": list, "orders": list|None}`。
    这个形状让它可以被完全假造 —— 实盘逻辑必须能在没有真钱的情况下测。
    """

    def __init__(self, fetch: Callable[[], Any], mirror: AccountMirror,
                 interval_s: float = P.POLL_INTERVAL_S,
                 on_event: Optional[Callable[[EV.AccountEvent], None]] = None,
                 on_poll_ok: Optional[Callable[[], None]] = None,
                 sleep: Optional[Callable[[float], Any]] = None) -> None:
        self._fetch = fetch
        self.mirror = mirror
        self._interval = float(interval_s)
        self._on_event = on_event
        #: 每轮成功后的后置钩子（不变量扫描）。与 `on_event` 分开：
        #: 那个是「这一轮产生了什么事件」，这个是「这一轮之后的全局自检」。
        self._on_poll_ok = on_poll_ok
        self._sleep = sleep or asyncio.sleep
        self.task: Optional[asyncio.Task] = None
        self.rounds = 0
        self._divergence_streak = 0
        self._emitted_poll_stale = False

    # -------------------------------------------------------------- 单轮

    async def poll_once(self) -> bool:
        """拉一轮。返回这一轮是否**真正成功且数据可信**。"""
        now = _now_ms()
        self.rounds += 1
        try:
            data = await self._fetch()
        except Exception as e:
            self.mirror.note_poll_fail()
            logger.warning("[账户] 轮询失败（连续 %d 次）：%s",
                           self.mirror.consecutive_fail, e)
            self._maybe_event_poll_stale("poll_failed", str(e))
            return False

        acc = (data or {}).get("account") or {}
        # ★ 时间戳校验必须在**应用任何字段之前**：
        #   如果这份响应是缓存回放的旧数据，那么它带来的持仓/挂单也是旧的。
        #   先写进镜像再校验，就等于先把错的装进去再报警。
        ok_ts = self.mirror.apply_account(acc, now)
        if not ok_ts:
            self.mirror.note_poll_fail()
            self._maybe_event_poll_stale("data_old", "账户数据时间戳倒退")
            return False

        pos = (data or {}).get("positions")
        if pos is not None:
            self.mirror.apply_positions(pos)
        ods = (data or {}).get("orders")
        if ods is not None:
            self.mirror.apply_orders(ods)

        self.mirror.note_poll_ok(now)
        self._emitted_poll_stale = False
        # 分歧对账放在最后：它比的是「影子（只吃推流）」与「本轮 REST」，
        # 与镜像当前值无关，所以不要求和 apply 的先后顺序抢跑道。
        self._check_divergence(data)
        # 每轮成功都把快照推出去：界面用 `equity` 采样画曲线，只在状态
        # 变化时推会让安静时段完全没有采样点。前端的处理是如实显示
        # 「采样点不足」而不是插值补点 —— 所以采样必须由这里真实地给。
        self.mirror.publish()
        # ★ 每轮成功后做一次「账本 vs 交易所」不变量扫描（2026-12-01）。
        #   放在 publish 之后：扫描要用刚刚生效的挂单视图，否则它比的是
        #   上一轮的现实 —— 那会把「刚刚成交」误报成漂移。
        if self._on_poll_ok is not None:
            try:
                self._on_poll_ok()
            except Exception:
                logger.debug("[账户] 轮询后置钩子失败", exc_info=True)
        return True

    # -------------------------------------------------------------- 分歧

    def _check_divergence(self, data: Dict[str, Any]) -> None:
        """推流增量 vs REST 的对账。

        ★ 为什么不能拿「镜像 vs 本轮 REST」比：
          镜像的余额既被 REST 覆盖、又被推流增量更新，两者写同一个字段。
          `apply_account` 一执行，镜像就等于本轮 REST 了 —— 差值恒为 0，
          这个校验永远不响。所以必须在**应用之前**比。

        ★ 为什么比的是「影子状态」而不是镜像：
          影子只吃推流增量，从不被 REST 覆盖。它和 REST 不一致，
          说明**推流丢了事件或重复应用了** —— 那才是真正的分歧。

        ★ 为什么要求「本轮之前有过推流增量」：
          没有增量时，影子就是上一轮 REST 的值，而两次轮询之间账户本来
          就会变（成交、资金费）。那是正常变化，不是分歧。要求「有增量」
          才能把「状态在动」和「两个来源说的不一样」分开。
        """
        rest_bal = _num(((data or {}).get("account") or {}).get("totalWalletBalance"))
        n = self.mirror.take_stream_increments()
        shadow = self.mirror.shadow_balance()
        if shadow is None:
            # 还没有影子基线：以本轮 REST 为起点
            self.mirror.rebaseline_shadow(rest_bal)
            return
        if n <= 0:
            # 本轮之前没有推流增量 -> 差异只能是正常状态变化，重新对齐
            self.mirror.rebaseline_shadow(rest_bal)
            self._divergence_streak = 0
            return
        diffs: List[str] = []
        if abs(float(shadow) - float(rest_bal)) > P.DIVERGENCE_TOL:
            diffs.append("balance 推流累计=%.6f REST=%.6f" % (shadow, rest_bal))
        self.mirror.rebaseline_shadow(rest_bal)
        if not diffs:
            self._divergence_streak = 0
            return
        self._divergence_streak += 1
        text = ("ACCOUNT_DIVERGENCE 推流与 REST 不一致（连续 %d 轮）：%s"
                % (self._divergence_streak, "；".join(diffs)))
        logger.error("[账户] %s", text)
        self._emit(EV.local_event(EV.ACCOUNT_DIVERGENCE, text,
                                  {"diffs": diffs, "amt": 0.0}, ts=_now_ms()))

    # -------------------------------------------------------------- 事件与循环

    def _emit(self, ev: EV.AccountEvent) -> None:
        if self._on_event is not None:
            try:
                self._on_event(ev)
            except Exception:
                logger.debug("[账户] 发事件失败", exc_info=True)

    def _maybe_event_poll_stale(self, reason: str, detail: str = "") -> None:
        """连续失败到阈值才报一次，恢复后自己复位。"""
        if self.mirror.consecutive_fail < P.POLL_FAIL_ALERT_AFTER:
            return
        if self._emitted_poll_stale:
            return
        self._emitted_poll_stale = True
        text = ("POLL_STALE      轮询连续失败 %d 次（原因 %s）：%s"
                % (self.mirror.consecutive_fail, reason, detail or "-"))
        self._emit(EV.local_event(EV.POLL_STALE, text,
                                  {"reason": reason, "detail": detail,
                                   "fails": self.mirror.consecutive_fail,
                                   "amt": 0.0}, ts=_now_ms()))

    def current_interval(self) -> float:
        """按连续失败次数退避，封顶 `POLL_FAIL_BACKOFF_S[-1]`。"""
        n = int(self.mirror.consecutive_fail)
        if n <= 0:
            return self._interval
        idx = min(n - 1, len(P.POLL_FAIL_BACKOFF_S) - 1)
        return float(P.POLL_FAIL_BACKOFF_S[idx])

    async def run(self) -> None:
        """永不停止（真的永不停止 —— 出任何异常都继续下一轮）。"""
        logger.info("[账户] REST 兜底轮询启动（周期 %.0fs）", self._interval)
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # 单轮里的意外异常不许终止循环：兜底一旦停就等于没有兜底。
                logger.error("[账户] 轮询单轮异常（继续）：%s", e, exc_info=True)
                try:
                    self.mirror.note_poll_fail()
                except Exception:
                    pass
            await self._sleep(self.current_interval())

    def start(self) -> asyncio.Task:
        self.task = asyncio.ensure_future(self.run())
        return self.task
