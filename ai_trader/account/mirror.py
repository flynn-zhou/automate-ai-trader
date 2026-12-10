"""账户镜像：决策与界面读的**唯一**账户视图。

## 它存在的理由

改造前，账户的每一面都是「现查一个标量」：

    await ex.available_margin()   -> -1.0 表示读不到，调用方按"没钱"处理
    await ex.equity()             -> 抛异常
    await ex.open_orders()        -> 抛异常

于是「账户现在是什么样」这个问题，每次回答都要付一次 HTTP、都可能失败、
失败后只能靠一个哨兵值表达。而 `-1.0` 这个哨兵把「查不到」说成了「没钱」。

镜像把它变成：**一份持续同步的结构化快照，`snapshot()` 同步读、零 await。**

## 两个不能混的状态

- `stale`：**不知道现在是什么样**（读不到 / 太旧）
- `available == 0`：**知道，就是没钱**

把这两件事混成一个数字，就是这个模块要修的第一个毛病。
所以 `stale` 是快照上的一个独立字段，不是某个数值的特殊取值。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, List, Optional, Set

from . import policy as P
from . import provenance

logger = logging.getLogger(__name__)


def _num(v, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _now_ms() -> int:
    return int(time.time() * 1000)


# --------------------------------------------------------------- 纯函数（可单测）

def check_data_ts(new_ts: int, last_ts: int, now_ms: int,
                  skew_ms: int = P.DATA_TS_FUTURE_SKEW_MS) -> tuple:
    """校验交易所给的时间戳是否可信。

    Returns: (ok, reason)

    ★ 为什么不能用「updateTime 旧了就判陈旧」：
      `/fapi/v2/account` 的 `updateTime` 是**最后一次账户变动**的时间。
      账户一整天没动，它就是 24 小时前 —— 而数据完全新鲜。
      用这个数判陈旧，会把「安静」误报成「失联」，一天报几十次，人就不看了。

    ★ 那什么才是有意义的判据：**倒退**。
      如果这一轮的 `updateTime` 比上一轮已经见过的还旧，说明拿到的响应
      比我们手里的还老 —— 那才是缓存回放/代理缓存的真实特征。
      这个判据不会因为账户安静而误报，只会因为「回到过去」而报警。
    """
    try:
        n = int(new_ts or 0)
        l = int(last_ts or 0)
        now = int(now_ms or 0)
    except (TypeError, ValueError):
        return True, ""
    if n <= 0:
        # 该端点不带时间戳 -> 不假装能判断。沉默比编一个结论好。
        return True, ""
    if now > 0 and n > now + int(skew_ms):
        return False, "data_future"
    if l > 0 and n < l:
        return False, "data_old"
    return True, ""


def evaluate_fresh(now_ms: int, last_ok_ts: int, interval_s: float,
                   stream_ok: bool, stream_last_ts: int) -> tuple:
    """综合判定账户视图是否可信。

    Returns: (stale, reason, stream_degraded)

    ★ `stream_degraded` **不是** stale：轮询还在，数据仍然新鲜，
      只是延迟从毫秒级退到 45 秒级。这两件事必须分开报，
      否则「推流抖一下」和「账户真的失联」看起来一样。
    """
    if int(last_ok_ts or 0) <= 0:
        return True, "never_synced", not stream_ok
    if now_ms - int(last_ok_ts) > int(interval_s * 1000 * P.POLL_TIMEOUT_MULTIPLE):
        return True, "poll_timeout", not stream_ok
    if not stream_ok and now_ms - int(stream_last_ts or 0) > P.STREAM_STALE_MS:
        return False, "stream_degraded", True
    return False, "", False


# --------------------------------------------------------------- 镜像本体

class AccountMirror:
    """持有账户快照。**所有读都是同步的，不发 HTTP。**

    `hub` 用它给 Web 推事件；它自己没有线程，全靠外部循环驱动。
    """

    def __init__(self, hub=None,
                 ledger_ids_provider: Optional[Callable[[], Set[str]]] = None,
                 interval_s: float = P.POLL_INTERVAL_S) -> None:
        self._hub = hub
        self._ledger_ids = ledger_ids_provider or (lambda: set())
        self._interval_s = float(interval_s)

        # ---- 原始账户事实 ----
        self._balance = 0.0
        self._unrealized = 0.0
        self._available = 0.0
        self._open_order_margin = 0.0
        self._positions: List[Dict[str, Any]] = []
        self._orders: List[Dict[str, Any]] = []

        # ---- 新鲜度 ----
        self._last_ok_ts = 0
        self._data_ts = 0
        self._last_update_ts = 0          # 上一轮见过的 updateTime（判倒退）
        self._stale = True
        self._stale_reason = "never_synced"
        self._forced_reason = ""          # 守卫打的「强制陈旧」，只有成功同步能清
        self._stream_ok = False
        self._stream_last_ts = 0
        self._beat_ts = 0

        # ---- 影子状态：只由推流的增量维护，用来和 REST 对账 ----
        #
        # ★ 为什么要单独一份：镜像的余额/持仓既被 REST 覆盖、又被推流增量更新，
        #   两者写同一个字段 —— 于是「它们是否一致」这个问题永远无法回答，
        #   因为后写的一方总会把前一方覆盖掉。
        #   影子状态只吃推流增量，每一轮和 REST 比一次：
        #   不一致就说明**推流丢了事件**（或重复应用了），那才是真正的分歧。
        self._shadow_balance: Optional[float] = None
        self._stream_increments = 0

        # ---- 版本号：交易所事实的「读到达第几版」（2026-12-09 T211）----
        #
        # ★ 为什么需要它：决策要能回答「我这次判断用的是哪一版事实」。
        #   没有版本号时，缓存只好按时间推断新鲜度，而「时间新」不等于
        #   「内容新」：45 秒轮询里跑 15 次决策，15 次都读同一份数据，
        #   但缓存 TTL 一过就重新推导，看不出这中间根本没有新事实。
        #   更要紧的是反向情形：用户刚改完单，镜像已经更新，而调用方
        #   因为缓存 TTL 没到还在用旧的 —— 版本号能让缓存按**内容**失效，
        #   而不是按时间猜。
        #
        #   每次 apply_* 真的改了事实就 +1。只读属性 `version` 对外。
        self._version = 0

        # ---- 连续失败（退避与告警用）----
        self.consecutive_fail = 0
        self.poller_ok_total = 0
        self.poller_fail_total = 0
        self.stream_events_total = 0
        self.stream_reconnects = 0

    # -------------------------------------------------- 版本与证据

    @property
    def version(self) -> int:
        """交易所事实的版本号：每次 apply_* 真的改动事实就 +1。

        ★ 调用方用法：把 `version` 连同派生结果一起缓存，
          `version` 变了就重算 —— 这比「按毫秒过期」更准：
          轮询之间的 15 次决策看到的是同一版事实，
          而用户改单之后**第一次**决策就该用上新事实。
        """
        return int(self._version)

    def _bump(self) -> None:
        self._version = int(getattr(self, "_version", 0)) + 1

    def position_view(self, symbol: str = "") -> Dict[str, Any]:
        """交易所**净持仓**的统一读法：值 + 它的证据（版本/新鲜度）。

        ★ `symbol` 是**必给的**（2026-12-10 生产回归）：镜像里存的是
          **全账户所有品种**的持仓，把它们加总成一个数字没有任何意义。
          上线后立刻炸出来：账户里有一笔 2.4 的其它品种，BTC 其实是空仓，
          而这里返回 +2.4 —— 引擎每 60 秒判一次「内存与镜像分歧」，
          一天 223 条告警 + 223 次强制全量对账。
          所以按品种过滤，默认空串只用于「我确实想看全账户合计」的场合，
          决策侧一律显式传 symbol。

        ★ 为什么单开一个方法（T211 立场反转的第一块砖）：
          引擎过去各自读 `self.pos` / `self.adopted_pos`（内存），
          而内存是「我打算做什么」的记录，不是「账户上是什么」。
          交易所只有**净持仓**，镜像是最接近它的那份事实；
          这个方法是它唯一的读出口，返回值必须自带证据，
          否则调用方又会把「读不到」当成「没有仓」。

        返回：
            qty      : 带符号净持仓（多正空负）。交易所只给净额 ——
                       按来源（系统仓/人工仓）拆分是做不到的，这是极限。
            known    : 是否**曾经**成功同步过（age_ms >= 0）。
                       False 表示「不知道」，与「确实是空仓」严格区分。
            version  : 这份事实的版本号（缓存失效用）。
            age_ms   : 距最近一次成功同步的毫秒数；-1 = 从未成功。
            stale    : 镜像自己是否认为陈旧（含守卫强制的陈旧）。
            stale_reason: 陈旧原因，写日志/风险事件用。
        """
        now = _now_ms()
        self._evaluate(now)
        qty = 0.0
        _want = str(symbol or "").strip().upper()
        for p in (self._positions or ()):
            if _want and str(p.get("symbol") or "").strip().upper() != _want:
                continue
            q = _num(p.get("qty"))
            if str(p.get("side") or "").upper() == "SHORT":
                q = -q
            qty += q
        age = (now - self._last_ok_ts) if self._last_ok_ts else -1
        return {
            "qty": round(qty, 12),
            "known": age >= 0,
            "version": int(self._version),
            "age_ms": int(age),
            "stale": bool(self._stale),
            "stale_reason": str(self._stale_reason or ""),
        }

    # -------------------------------------------------- 写入（由 poller/stream 调用）

    def apply_account(self, d: Dict[str, Any], now_ms: int = 0) -> bool:
        """应用 `/fapi/v2/account` 的结果。返回 **数据时间戳是否可信**。"""
        now = int(now_ms or _now_ms())
        d = d or {}
        ok, why = check_data_ts(int(_num(d.get("updateTime"))),
                               self._last_update_ts, now)
        if not ok:
            # 时间戳倒退：这不是数据更新，是**回到了过去**。拒收。
            logger.warning("[账户] 账户数据时间戳异常（%s），本轮不采纳", why)
            self.mark_stale(why)
            return False
        ut = int(_num(d.get("updateTime")))
        if ut > 0:
            self._last_update_ts = ut
            self._data_ts = ut
        _before = (self._balance, self._available, self._open_order_margin)
        self._balance = _num(d.get("totalWalletBalance"))
        self._unrealized = _num(d.get("totalUnrealizedProfit"))
        self._available = _num(d.get("availableBalance"))
        self._open_order_margin = _num(d.get("totalOpenOrderInitialMargin"))
        if (self._balance, self._available, self._open_order_margin) != _before:
            self._bump()          # 只有真的变了才进版（见 version 的注释）
        return True

    def apply_positions(self, rows: List[Dict[str, Any]]) -> None:
        out = []
        for r in (rows or []):
            amt = _num(r.get("positionAmt"))
            if abs(amt) < 1e-12:
                continue
            out.append({
                "symbol": str(r.get("symbol") or ""),
                "side": "LONG" if amt > 0 else "SHORT",
                "qty": abs(amt),
                "entry": _num(r.get("entryPrice")),
                "mark": _num(r.get("markPrice")),
                "upnl": _num(r.get("unRealizedProfit")),
                "liq_price": _num(r.get("liquidationPrice")),
                "leverage": _num(r.get("leverage")),
            })
        if out != self._positions:
            self._positions = out
            self._bump()

    def apply_orders(self, rows: List[Any]) -> None:
        """应用交易所全量挂单。`origin` 在这里判定（唯一口径见 provenance）。"""
        try:
            ids = set(self._ledger_ids() or set())
        except Exception:
            ids = set()
        out = []
        for r in (rows or []):
            if isinstance(r, dict):
                cid = str(r.get("clientOrderId") or r.get("client_id") or "")
                oid = str(r.get("orderId") or r.get("order_id") or "")
                side = str(r.get("side") or "").upper()
                otype = str(r.get("type") or r.get("otype") or "").upper()
                qty = _num(r.get("origQty", r.get("qty")))
                price = _num(r.get("price"))
                ro = bool(r.get("reduceOnly", r.get("reduce_only")))
                status = str(r.get("status") or "")
            else:
                cid = str(getattr(r, "client_id", "") or "")
                oid = str(getattr(r, "order_id", "") or "")
                side = str(getattr(r, "side", "") or "").upper()
                otype = str(getattr(r, "otype", "") or "").upper()
                qty = _num(getattr(r, "qty", 0.0))
                price = _num(getattr(r, "price", 0.0))
                ro = bool(getattr(r, "reduce_only", False))
                status = str(getattr(r, "status", "") or "")
            origin = provenance.classify(cid, ids)
            out.append({
                "client_id": cid, "order_id": oid, "origin": origin,
                "purpose": provenance.guess_purpose(cid),
                "side": side, "otype": otype, "qty": qty, "price": price,
                "reduce_only": ro, "status": status, "thesis_id": "",
                "notional": abs(qty * price),
            })
        if out != self._orders:
            self._orders = out
            self._bump()

    def note_poll_ok(self, now_ms: int = 0) -> None:
        self._last_ok_ts = int(now_ms or _now_ms())
        self.consecutive_fail = 0
        self.poller_ok_total += 1
        # 一次真正成功的同步解除所有「强制陈旧」（崩溃/时间戳异常/失联）
        self._forced_reason = ""
        self._evaluate(self._last_ok_ts)

    # -------------------------------------------------- 推流来的增量（快通道）

    def stream_state(self) -> tuple:
        """推流**改动之前**的余额与持仓，用来做差生成事件。

        ★ 必须在下笔 `apply_stream_update` 之前取，否则差永远是 0。
          这个顺序错误会让所有 BALANCE_CHANGED 静默消失 —— 界面上看不出来
          任何异常，只是「余额变了」这类事件永远不出现。
        """
        pos = {}
        for p in self._positions:
            amt = _num(p.get("qty"))
            pos[str(p.get("symbol") or "")] = (amt if p.get("side") == "LONG" else -amt)
        return self._balance, pos

    def apply_stream_update(self, msg: Dict[str, Any]) -> None:
        """把 `ACCOUNT_UPDATE` 应用到镜像（不走 REST 形状）。"""
        a = (msg or {}).get("a") or {}
        for b in (a.get("B") or []):
            self._balance = _num(b.get("wb"), self._balance)
            self._shadow_balance = self._balance
            self._stream_increments += 1
        for p in (a.get("P") or []):
            self._stream_increments += 1
            sym = str(p.get("s") or "")
            if not sym:
                continue
            amt = _num(p.get("pa"))
            found = None
            for cur in self._positions:
                if str(cur.get("symbol") or "") == sym:
                    found = cur
                    break
            if abs(amt) < 1e-12:
                if found is not None:
                    self._positions = [x for x in self._positions if x is not found]
                continue
            entry = _num(p.get("ep"))
            upnl = _num(p.get("up"))
            if found is None:
                self._positions.append({
                    "symbol": sym, "side": "LONG" if amt > 0 else "SHORT",
                    "qty": abs(amt), "entry": entry,
                    "mark": _num(p.get("mp"), entry), "upnl": upnl,
                    "liq_price": 0.0, "leverage": 0.0,
                })
            else:
                found["side"] = "LONG" if amt > 0 else "SHORT"
                found["qty"] = abs(amt)
                found["entry"] = entry
                found["upnl"] = upnl

    def apply_order_event(self, msg: Dict[str, Any]) -> None:
        """用 `ORDER_TRADE_UPDATE` 维护镜像里的挂单列表。

        ★ 这里维护的只是**界面视图**；权威登记簿是 `order_ledger`。
          两者在同一个对象上并存会造成「两张单」的假象，所以：
          `_orders` 只用于展示当前挂单集合，不做任何判定。
        """
        o = (msg or {}).get("o") or {}
        cid = str(o.get("c") or "")
        if not cid:
            return
        status = str(o.get("X") or "").upper()
        if status in ("FILLED", "CANCELED", "EXPIRED", "REJECTED"):
            self._orders = [x for x in self._orders
                            if str(x.get("client_id") or "") != cid]
            self._push_snapshot()
            return
        try:
            ids = set(self._ledger_ids() or set())
        except Exception:
            ids = set()
        row = {
            "client_id": cid, "order_id": str(o.get("i") or ""),
            "origin": provenance.classify(cid, ids),
            "purpose": provenance.guess_purpose(cid),
            "side": str(o.get("S") or "").upper(),
            "otype": str(o.get("o") or "").upper(),
            "qty": _num(o.get("q")), "price": _num(o.get("p")),
            "reduce_only": bool(o.get("R")), "status": status,
            "thesis_id": "", "notional": abs(_num(o.get("q")) * _num(o.get("p"))),
        }
        self._orders = [x for x in self._orders
                        if str(x.get("client_id") or "") != cid] + [row]
        self._push_snapshot()

    def note_poll_fail(self) -> None:
        self.consecutive_fail += 1
        self.poller_fail_total += 1

    def touch_stream(self) -> None:
        self._stream_last_ts = _now_ms()
        self._stream_ok = True

    def note_stream_up(self) -> None:
        """推流**握手成功**（不代表收到过事件）。

        ★ 为什么必须和 `touch_stream()` 分开（2026-12-01 生产暴露）：

          `touch_stream()` 只在**解析出有效事件**之后调。而一个安静的账户
          （没有成交、没有资金费、没有挂单变化）本来就一条事件都没有 ——
          于是「连着但没话说」被算成「推流故障」，界面常年挂着
          「推流降级」，`stale_reason` 里也写着 `stream_degraded` 而
          `stale` 是 false。

          这跟 `POLL_STALE` 那次误报是同一个错误：「安静」不等于「坏了」。
          连接本身是活的，就应该算健康；「多久没事件」只在**连接已断**时
          才有意义。
        """
        self._stream_ok = True

    def note_stream_down(self) -> None:
        self._stream_ok = False

    def stream_ok(self) -> bool:
        """推流是否健康。**连接状态**，不是「最近有没有收到事件」。"""
        return bool(self._stream_ok)

    def stream_last_ts(self) -> int:
        return int(self._stream_last_ts)

    def note_stream_event(self) -> None:
        self.stream_events_total += 1
        self.touch_stream()

    def note_stream_reconnect(self) -> None:
        self.stream_reconnects += 1

    def mark_stale(self, reason: str) -> None:
        """强制置陈旧。**守卫打这一枪，界面立刻变成去饱和状态。**

        ★ 为什么「强制」需要一个单独的字段：`_evaluate()` 每次读快照都会
          重新按时间算一遍新鲜度。如果只把 `_stale` 置真，下一次 `snapshot()`
          就会因为「10 秒前刚同步成功」把它算回正常 ——
          于是「轮询循环崩了」这条警告只活了一瞬间，人根本看不到。

          正确语义：强制陈旧**粘住**，只有一次真正成功的同步才能解除它
          （见 `note_poll_ok`）。
        """
        changed = (not self._stale) or (self._stale_reason != reason)
        self._forced_reason = str(reason or "unknown")
        self._stale = True
        self._stale_reason = self._forced_reason
        if changed:
            self._push_snapshot()

    def set_beat(self, now_ms: int = 0) -> None:
        """账户循环心跳。决策循环读它判断「账户循环是不是装死」。"""
        self._beat_ts = int(now_ms or _now_ms())

    def loop_beat_ts(self) -> int:
        return int(self._beat_ts)

    # -------------------------------------------------- 影子对账（分歧校验）

    def take_stream_increments(self) -> int:
        """取走「自上次对账以来推流应用了几次增量」，并归零。"""
        n = self._stream_increments
        self._stream_increments = 0
        return n

    def shadow_balance(self) -> Optional[float]:
        """只由推流增量维护的余额。None = 还没有基线。"""
        return self._shadow_balance

    def rebaseline_shadow(self, balance: float) -> None:
        """以 REST 为基准重置影子。分歧报过一次就重新对齐，避免重复刷。"""
        self._shadow_balance = float(balance or 0.0)

    # -------------------------------------------------- 读（同步、零 await）

    def _evaluate(self, now_ms: int) -> None:
        if self._forced_reason:
            # 强制陈旧粘住，直到下一次成功同步把它清掉
            if not self._stale or self._stale_reason != self._forced_reason:
                self._stale = True
                self._stale_reason = self._forced_reason
                self._push_snapshot()
            return
        stale, reason, _degraded = evaluate_fresh(
            now_ms, self._last_ok_ts, self._interval_s,
            self._stream_ok, self._stream_last_ts)
        if stale != self._stale or reason != self._stale_reason:
            self._push_snapshot()
        self._stale = stale
        self._stale_reason = reason

    def is_stale(self) -> bool:
        self._evaluate(_now_ms())
        return self._stale

    def snapshot(self, now_ms: int = 0) -> Dict[str, Any]:
        """**同步**返回账户快照。这是「账户现在是什么样」的唯一答案。"""
        now = int(now_ms or _now_ms())
        self._evaluate(now)
        age = (now - self._last_ok_ts) if self._last_ok_ts else -1
        return {
            "ts": now,
            "balance": round(self._balance, 6),
            "unrealized": round(self._unrealized, 6),
            "equity": round(self._balance + self._unrealized, 6),
            "available": round(self._available, 6),
            "open_order_margin": round(self._open_order_margin, 6),
            "stale": bool(self._stale),
            "stale_reason": self._stale_reason if (self._stale or
                                                   self._stale_reason) else "",
            "age_ms": int(age),
            "data_ts": int(self._data_ts),
            "positions": list(self._positions),
            "orders": list(self._orders),
        }

    def stats(self) -> Dict[str, Any]:
        now = _now_ms()
        return {"poller_ok": self.poller_ok_total,
                "poller_fail": self.poller_fail_total,
                "stream_events": self.stream_events_total,
                "stream_reconnects": self.stream_reconnects,
                "consecutive_fail": self.consecutive_fail,
                "last_ok_age_ms": max(0, now - self._last_ok_ts) if self._last_ok_ts else -1,
                "stale_s": self._stale_age_s(now)}

    def _stale_age_s(self, now: int) -> int:
        if not self._stale:
            return 0
        return max(0, (now - self._last_ok_ts) // 1000) if self._last_ok_ts else -1

    # -------------------------------------------------- 推送

    def publish(self) -> None:
        """**主动**推一次快照。

        ★ 为什么需要它：`_push_snapshot()` 只在「状态变了 / stale 变了」时
          被调用。安静时段（没有成交、没有资金费）就一条快照都不推 ——
          而界面要用快照里的 `equity` 采样画权益曲线，没有采样点就只能
          显示「采样点不足」。

          ★ 界面**不许插值**：宁可显示「点不够」，也不许编一段看起来平滑、
            实际不存在的曲线。所以采样点必须由后端按节拍真实地给出来 ——
            节拍由守卫的巡检（10 秒）驱动，推的是内存里已有的快照，
            不额外发 HTTP。

          这同时是「如实」这条要求的一部分：曲线的每个点都对应一次
          真实的账户状态读取，没有一个点是画出来的。
        """
        self._push_snapshot()

    def _push_snapshot(self) -> None:
        if self._hub is None:
            return
        try:
            self._hub.publish({"type": "account_snapshot",
                               "snapshot": {
                                   "ts": _now_ms(),
                                   "balance": round(self._balance, 6),
                                   "unrealized": round(self._unrealized, 6),
                                   "equity": round(self._balance + self._unrealized, 6),
                                   "available": round(self._available, 6),
                                   "open_order_margin": round(self._open_order_margin, 6),
                                   "stale": bool(self._stale),
                                   "stale_reason": self._stale_reason,
                                   "age_ms": (max(0, _now_ms() - self._last_ok_ts)
                                              if self._last_ok_ts else -1),
                                   "data_ts": int(self._data_ts),
                                   "positions": list(self._positions),
                                   "orders": list(self._orders),
                               }})
        except Exception:
            logger.debug("[账户] 推快照失败", exc_info=True)
