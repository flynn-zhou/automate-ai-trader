# -*- coding: utf-8 -*-
"""订单网关：系统对账户的一切**增删改**都必须经过这里。

## 为什么是包装器，而不是改每一个调用点

用户的授权原话：

> 「系统要增删改查单子必须走账户模块！如果你这做不到，那么我觉得毫无意义。」

引擎里挂单/撤单/降杠杆的调用点有十几处。逐个改成网关调用是**能做**的，
但它属于本仓库反复栽过的那种形状：第 124 轮「防护只包了一半 try」、
第 129 轮「九个端点都没挂令牌检查」—— 漏掉的那一处不会报错，
只会静默地绕过所有纪律。

所以这里用**包装器**：把执行器整个包起来，任何一次
`place_order` / `cancel_order` / `market_order` / `set_leverage` 都必然
穿过 `__getattr__` 之外的那几个显式方法。新加的调用点自动受管，
「记得走网关」这件事从人身上拿掉了。

## 两条不对称（与边界模块同构）

1. **落账本失败不许拦住下单。**
   账本是**观察**，下单是**动作**。观察坏了，动作照做 ——
   否则账本一次磁盘写失败就会让系统开不出仓、也平不掉仓，
   而平不掉仓是无限风险。代价是那条单没有归属记录，
   会落到「来源不明」，这比不让它下单安全得多。

2. **账本要在下单**之前**写。**
   先写后下：进程在 HTTP 请求中间崩掉，账本里也留下一条痕迹。
   先下后写：崩在中间就什么都没有 —— 而那张单**已经挂在交易所上了**，
   正是最需要知道它存在的时候。

## 归属

每个我们自己下的单都写入 `order_ledger`。于是 `provenance.classify()` 的
第一判据（账本里有没有）自动生效，`AI-` 前缀退化成纯展示线索。
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional

from . import events as EV
from . import provenance

logger = __import__("logging").getLogger(__name__)

_BEFORE = 1          # 动作在交易所发生之前
_AFTER = 2           # 动作之后（结果已知）


def _now_ms() -> int:
    return int(time.time() * 1000)


class OrderGateway:
    """把执行器包起来：所有对账户的写操作都要过这一层。

    读操作（`position` / `equity` / `available_margin` / `open_orders` …）
    全部原样委托，**不做任何缓存**：网关只负责「动作 + 留痕」，
    不负责「视图」—— 视图是 mirror 的事。混在一起就会出现两个口径。
    """

    def __init__(self, inner: Any, store: Any, on_event=None,
                 purpose_of=None) -> None:
        # 用 object.__setattr__ 避让 __getattr__ 递归
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_store", store)
        object.__setattr__(self, "_on_event", on_event)
        object.__setattr__(self, "_purpose_of", purpose_of)
        object.__setattr__(self, "stats", {"placed": 0, "cancelled": 0,
                                          "ledger_fail": 0, "unknown": 0})

    # ------------------------------------------------------------ 透传

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_inner"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        """属性写回内层执行器。

        ★ 为什么不是写自己：引擎会把状态写在执行器上
          （`self.ex.pos_side`、`self.ex.halted` 之类）。网关如果截住它们，
          引擎读到的就是网关自己的一份影子副本 —— 两份状态，
          而这个项目已经为「两个来源」付过很多次代价。
        """
        setattr(object.__getattribute__(self, "_inner"), name, value)

    # ------------------------------------------------------------ 留痕

    def _ledger(self, client_id: str, origin: str, purpose: str,
                symbol: str, side: str, otype: str, qty: float,
                price: Optional[float], stop_price: Optional[float],
                reduce_only: bool, status: str, raw: Any = None) -> bool:
        try:
            object.__getattribute__(self, "_store").ledger_upsert(
                client_id=client_id, origin=origin, purpose=purpose,
                thesis_id=str(getattr(self, "_thesis_hint", "") or ""),
                symbol=symbol, side=side, otype=otype, qty=qty,
                price=price or 0.0, stop_price=stop_price or 0.0,
                reduce_only=reduce_only, status=status, ts=_now_ms(),
                raw=raw if isinstance(raw, dict) else {})
            return True
        except Exception as e:
            # 落账本失败绝不拦住动作（见模块 docstring 的不对称 1）
            self.stats["ledger_fail"] = self.stats.get("ledger_fail", 0) + 1
            logger.error("[网关] 写账本失败（不拦动作）：%s", e)
            return False

    def _op(self, intent_id: str, stage: str, action: str, client_id: str,
            detail: str = "", raw: Any = None) -> None:
        try:
            object.__getattribute__(self, "_store").op(
                intent_id=intent_id, stage=stage, action=action,
                client_id=client_id, ts=_now_ms(), detail=detail,
                raw=raw if isinstance(raw, dict) else None)
        except Exception:
            logger.debug("[网关] 写操作流水失败", exc_info=True)

    def _emit(self, ev) -> None:
        fn = object.__getattribute__(self, "_on_event")
        if fn is None:
            return
        try:
            fn(ev)
        except Exception:
            logger.debug("[网关] 发事件失败", exc_info=True)

    def _purpose(self, client_id: str, keyword: str) -> str:
        fn = object.__getattribute__(self, "_purpose_of")
        if fn is not None:
            try:
                got = fn(client_id, keyword)
                if got:
                    return str(got)
            except Exception:
                logger.debug("[网关] 用途判定失败", exc_info=True)
        return provenance.guess_purpose(client_id)

    def _symbol(self) -> str:
        try:
            return str(self._inner.cfg.trading.symbol)
        except Exception:
            return ""

    # ------------------------------------------------------------ 写操作

    async def place_order(self, side: str, qty: float, order_type: str = "LIMIT",
                          price: Optional[float] = None,
                          stop_price: Optional[float] = None,
                          reduce_only: bool = False, client_id: str = "",
                          working_type: str = "CONTRACT_PRICE"):
        """先记账，再下单；下单结果回写账本。"""
        cid = str(client_id or "")
        purpose = self._purpose(cid, "engine")
        sym = self._symbol()
        # ★ 先记（见 docstring 的不对称 2）：崩在 HTTP 中间也留痕
        self._ledger(cid, provenance.SYSTEM, purpose, sym, side, order_type,
                     float(qty or 0), price, stop_price, bool(reduce_only),
                     status="SENDING")
        self._op(cid or purpose, _BEFORE, "place",
                 cid, "side=%s qty=%s type=%s px=%s" % (side, qty, order_type, price))

        order, err = await self._inner.place_order(
            side=side, qty=qty, order_type=order_type, price=price,
            stop_price=stop_price, reduce_only=reduce_only, client_id=client_id,
            working_type=working_type)

        status = str(getattr(order, "status", "") or ("REJECTED" if err else ""))
        real_cid = str(getattr(order, "client_id", "") or cid)
        if real_cid and cid and real_cid != cid:
            # 交易所回填了 clientOrderId：预写那条占位行标为「已被取代」，
            # 否则账本里会永远躺着一行 SENDING —— 一个从不变化的幽灵状态，
            # 过几天就没人知道它是什么了。
            self._ledger(cid, provenance.SYSTEM, purpose, sym, side,
                         order_type, float(qty or 0), price, stop_price,
                         bool(reduce_only), status="SUPERSEDED")
        # 以**交易所认的那个 id** 为账本主键，否则后面按它查/撤都查不到。
        self._ledger(real_cid or cid, provenance.SYSTEM, purpose, sym, side,
                     order_type, float(getattr(order, "qty", qty) or qty),
                     getattr(order, "price", price), stop_price,
                     bool(reduce_only), status=status or "SENT")
        self._op(real_cid or cid or purpose, _AFTER,
                 "place_ok" if not err else "place_fail",
                 real_cid or cid, detail=str(err or status)[:300])
        self.stats["placed"] = self.stats.get("placed", 0) + 1

        if not err:
            self._emit(EV.local_event(
                EV.ORDER_NEW,
                "ORDER_NEW      %s %s %s @%s（%s，来源=系统）"
                % (side, order_type, qty, price, purpose),
                {"client_id": real_cid or cid, "side": side, "qty": qty,
                 "price": price, "origin": provenance.SYSTEM,
                 "purpose": purpose, "status": status, "amt": 0.0}))
        return order, err

    async def market_order(self, side: str, qty: float, reason: str = "",
                           reduce_only: bool = False, client_id: str = ""):
        cid = str(client_id or "")
        purpose = self._purpose(cid, reason)
        sym = self._symbol()
        self._ledger(cid, provenance.SYSTEM, purpose, sym, side, "MARKET",
                     float(qty or 0), None, None, bool(reduce_only),
                     status="SENDING")
        self._op(cid or reason, _BEFORE, "market",
                 cid, "side=%s qty=%s reason=%s" % (side, qty, reason))

        out = await self._inner.market_order(
            side=side, qty=qty, reason=reason, reduce_only=reduce_only,
            client_id=client_id)

        status = str(getattr(out, "status", "") or "")
        if cid and status:
            self._ledger(cid, provenance.SYSTEM, purpose, sym, side, "MARKET",
                         float(qty or 0), None, None, bool(reduce_only),
                         status=status)
        self._op(cid or reason, _AFTER, "market_done", cid, detail=status)
        return out

    async def cancel_order(self, order_id: str = "", client_id: str = "",
                           symbol: Optional[str] = None) -> bool:
        """撤单。**只留痕，不判权限** —— 授权判定在引擎里（凭证 + 红线）。

        ★ 为什么权限不放在网关：网关不知道「为什么要撤」。
          把判定挪进来会让 `_reclaim_margin` 与 `_clear_foreign_orders`
          两条不同纪律的路径共用一套判定，而它们本来就不该一致
          （一条够用即停、一条全清）。分开是刻意的。
        """
        cid = str(client_id or "")
        self._op(cid or order_id, _BEFORE, "cancel", cid,
                 detail="order_id=%s" % order_id)
        ok = await self._inner.cancel_order(order_id=order_id,
                                           client_id=client_id, symbol=symbol)
        self._op(cid or order_id, _AFTER, "cancel_ok" if ok else "cancel_fail",
                 cid)
        if ok:
            self.stats["cancelled"] = self.stats.get("cancelled", 0) + 1
            if cid:
                # 账本状态跟着走：`ledger_ids()` 只认 origin=SYSTEM，
                # 但状态错会让「这张单还在不在」查错
                try:
                    self._ledger(cid, provenance.SYSTEM,
                                 self._purpose(cid, ""), self._symbol(),
                                 "", "", 0.0, None, None, False,
                                 status="CANCELED")
                except Exception:
                    logger.debug("[网关] 撤单后回写账本失败", exc_info=True)
            self._emit(EV.local_event(
                EV.ORDER_CANCELED,
                "ORDER_CANCELED 撤单成功 %s（来源=系统指令）" % (cid or order_id),
                {"client_id": cid, "order_id": order_id, "amt": 0.0}))
        return ok

    async def set_leverage(self, lev: float) -> None:
        self._op("leverage", _BEFORE, "set_leverage", "", detail="lev=%s" % lev)
        out = await self._inner.set_leverage(lev)
        self._op("leverage", _AFTER, "set_leverage_done", "",
                 detail="lev=%s" % lev)
        return out

    # ------------------------------------------------------------ 归属

    def ledger_ids(self):
        """给 `provenance.classify()` 用的「我方单 id 全集」提供者。"""
        try:
            return object.__getattribute__(self, "_store").ledger_ids()
        except Exception:
            return set()
