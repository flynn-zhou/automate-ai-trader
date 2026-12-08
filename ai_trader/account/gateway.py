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

## 三件事，顺序不可换

每个动作都是：**判一致性 → 写意图流水 → 调执行器 → 写结果流水 → 更新账本**。

判定放在最前面（2026-12-01，用户要求）：

> 「账户模块对系统请求过来的操作要有清晰的认知，比如你当前没有单子挂着，
>   系统请求撤单之类的……你要有矛盾的判断结果出来。」

在那之前网关是个不问事实的转发器。于是「撤一张根本不存在的单」会被
执行器报成**成功**（查不到就当目的已达成），引擎随即记一条「已撤单」——
系统对现实的认知错了，日志却说一切正常。判据在 `consistency.py`。

## 三条不对称

1. **落账本失败不许拦住下单。**
   账本是**观察**，下单是**动作**。观察坏了，动作照做 ——
   否则账本一次磁盘写失败就会让系统开不出仓、也平不掉仓，
   而平不掉仓是无限风险。

2. **账本要在下单**之前**写。**
   先写后下：进程在 HTTP 请求中间崩掉，账本里也留下一条痕迹。

3. **判定器自己坏了，一律放行。**
   用户接受方案时补了一句「这里容易出 bug，导致下单不成交」。
   漏拦的代价是多挂一张单（还有名义额上限、单仓门、保证金闸兜着），
   误拦的代价是策略**失去它的成交**且没有任何告警能说清「本该成交却被人拦了」。
   所以 `judge_*` 抛异常时：放行 + 大声记一条，绝不拦。

## 归属

每个我们自己下的单都写入 `order_ledger`。于是 `provenance.classify()` 的
第一判据（账本里有没有）自动生效，`AI-` 前缀退化成纯展示线索。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional

from . import consistency as CN
from . import events as EV
from . import provenance

logger = __import__("logging").getLogger(__name__)

_BEFORE = 1          # 动作在交易所发生之前
_AFTER = 2           # 动作之后（结果已知）


def _now_ms() -> int:
    return int(time.time() * 1000)


def _rejected_fill(why: str):
    """构造一个「未成交」的 FillResult，字段与真实执行器逐字对齐。

    ★ 为什么不能直接返回字符串：`market_order` 的契约是一个带 `.ok` /
      `.reason` 的对象，调用方到处写 `getattr(fill, "ok", False)`。
      返回字符串会让每一次被拦都变成「平仓失败：未知原因」——
      既丢掉了真实原因，又让它看起来像交易所故障。
      `boundary.py` 里有一份同样的构造，这里是第二个消费者；
      两份都只有六个字段，但**语义必须一致**，所以字段名逐字对齐。
    """
    try:
        from ..exchange.base import FillResult
        return FillResult(ok=False, status="rejected", reason=why)
    except Exception:                        # pragma: no cover
        from types import SimpleNamespace
        return SimpleNamespace(ok=False, price=0.0, qty=0.0, fee=0.0,
                               order_id="", status="rejected", reason=why)


class OrderGateway:
    """把执行器包起来：所有对账户的写操作都要过这一层。

    读操作（`position` / `equity` / `available_margin` / `open_orders` …）
    全部原样委托，**不做任何缓存**：网关只负责「动作 + 留痕 + 判一致性」，
    不负责「视图」—— 视图是 mirror 的事。混在一起就会出现两个口径。
    """

    def __init__(self, inner: Any, store: Any, on_event=None,
                 purpose_of=None, facts_provider=None) -> None:
        # 用 object.__setattr__ 避让 __getattr__ 递归
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_store", store)
        object.__setattr__(self, "_on_event", on_event)
        object.__setattr__(self, "_purpose_of", purpose_of)
        #: `() -> consistency.Facts`。没有它就不做一致性判定
        #: （纸面/测试场景），行为退回到「只留痕」。
        object.__setattr__(self, "_facts_provider", facts_provider)
        object.__setattr__(self, "stats", {"placed": 0, "cancelled": 0,
                                           "ledger_fail": 0, "unknown": 0,
                                           "conflicts": 0,
                                           "judge_fail": 0})

    # ------------------------------------------------------------ 透传

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_inner"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        """属性写回**最内层**执行器。

        ★ 为什么不是写自己：引擎会把状态写在执行器上
          （`self.ex.pos_side`、`self.ex.halted` 之类）。网关如果截住它们，
          引擎读到的就是网关自己的一份影子副本 —— 两份状态，
          而这个项目已经为「两个来源」付过很多次代价。

        ★ 为什么要一路写穿到最内层（2026-12-01 审查发现）：
          网关挂在 `BoundaryExecutor` 外面时，`setattr(boundary, k, v)`
          只会落在**代理对象**上 —— 真实执行器永远收不到。而代理类
          只有 `__getattr__`、没有 `__setattr__`，这个坑不会有任何报错，
          只会在某个读 `executor.<attr>` 的地方拿到缺省值。
          所以这里沿 `_inner` 一路走到最后的真实对象。
        """
        target = object.__getattribute__(self, "_inner")
        seen = set()
        while True:
            inner = getattr(target, "_inner", None)
            if inner is None or id(target) in seen:
                break
            seen.add(id(target))
            target = inner
        setattr(target, name, value)

    def _facts(self) -> Optional[CN.Facts]:
        fn = object.__getattribute__(self, "_facts_provider")
        if fn is None:
            return None
        try:
            return fn()
        except Exception:
            logger.debug("[网关] 取账户事实失败", exc_info=True)
            return None

    def _judge(self, kind: str, req: Dict[str, Any],
               facts: Optional[CN.Facts]) -> CN.Verdict:
        """跑一次判定。**判定器自身出错必须放行**（见模块 docstring 不对称 3）。"""
        if facts is None:
            return CN.Verdict()
        try:
            if kind == "place":
                return CN.judge_place(req, facts)
            if kind == "cancel":
                return CN.judge_cancel(req, facts)
            if kind == "leverage":
                return CN.judge_leverage(float(req.get("lev") or 0), facts)
        except Exception:
            self.stats["judge_fail"] = int(self.stats.get("judge_fail", 0)) + 1
            logger.error("[网关] 一致性判定自身出错 —— 放行（误拦比漏拦更糟）",
                         exc_info=True)
            return CN.Verdict()
        return CN.Verdict()

    def _on_verdict(self, kind: str, v: CN.Verdict, req: Dict[str, Any],
                    cid: str = "") -> None:
        """矛盾的落库与广播。**不静默**：这是用户要求「判断结果出来」的兑现。"""
        if v.code == CN.OK:
            if v.severity == CN.WARN:
                # 通过但有话要说（例如账本漂移、反向开仓）
                logger.warning("[网关] %s 请求有疑点（放行）：%s ｜ %s",
                               kind, v.line(), v.detail)
                self._emit_conflict(kind, v, req, cid, blocked=False)
            return
        self.stats["conflicts"] = int(self.stats.get("conflicts", 0)) + 1
        if v.blocked:
            logger.error("[网关] %s 请求被一致性校验拦下：%s", kind, v.line())
        else:
            logger.warning("[网关] %s 请求有矛盾（放行）：%s", kind, v.line())
        self._emit_conflict(kind, v, req, cid, blocked=v.blocked)

    def _emit_conflict(self, kind: str, v: CN.Verdict, req: Dict[str, Any],
                       cid: str, blocked: bool) -> None:
        payload = {"code": v.code, "severity": v.severity, "kind": kind,
                   "blocked": bool(blocked), "client_id": cid or "",
                   "detail": (v.detail or "")[:400], "amt": 0.0}
        self._emit(EV.local_event(
            EV.ORDER_CONFLICT,
            "ORDER_CONFLICT %s %s ｜ %s ｜ %s"
            % ("已拦下" if blocked else "放行",
               v.code, kind, (v.detail or "")[:200]),
            payload))

    # ------------------------------------------------------------ 留痕

    def _ledger(self, client_id: str, origin: str, purpose: str,
                symbol: str, side: str, otype: str, qty: float,
                price: Optional[float], stop_price: Optional[float],
                reduce_only: bool, status: str, thesis_id: str = "",
                raw: Any = None) -> bool:
        try:
            object.__getattribute__(self, "_store").ledger_upsert(
                client_id=client_id, origin=origin, purpose=purpose,
                thesis_id=str(thesis_id or ""),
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
                          working_type: str = "CONTRACT_PRICE",
                          thesis_id: str = ""):
        """判一致性 → 先记账 → 再下单 → 结果回写账本。

        `thesis_id` 是 2026-12-01 新加的显式参数：一致性判定要判
        「同一条计划是否已有活单」，而这件事只有调用方知道。
        旧实现读 `self._thesis_hint`，但**全仓没有任何写入点** ——
        于是账本的 `thesis_id` 列永远是空，判定也就无从判起。
        """
        cid = str(client_id or "")
        tid = str(thesis_id or "")
        purpose = self._purpose(cid, "engine")
        sym = self._symbol()

        req = {"client_id": cid, "thesis_id": tid, "side": side,
               "qty": qty, "order_type": order_type, "price": price,
               "stop_price": stop_price, "reduce_only": reduce_only}
        v = self._judge("place", req, self._facts())
        self._on_verdict("place", v, req, cid)
        if v.blocked:
            self.stats["unknown"] = int(self.stats.get("unknown", 0)) + 1
            return None, CN.reject_line(v)

        # ★ 先记（见 docstring 的不对称 2）：崩在 HTTP 中间也留痕
        self._ledger(cid, provenance.SYSTEM, purpose, sym, side, order_type,
                     float(qty or 0), price, stop_price, bool(reduce_only),
                     status="SENDING", thesis_id=tid)
        self._op(cid or purpose, _BEFORE, "place",
                 cid, "side=%s qty=%s type=%s px=%s tid=%s"
                 % (side, qty, order_type, price, tid))

        order, err = await self._inner.place_order(
            side=side, qty=qty, order_type=order_type, price=price,
            stop_price=stop_price, reduce_only=reduce_only, client_id=client_id,
            working_type=working_type)
        # ★ `thesis_id` 不往下转发：它是**账户层**的元数据（计划关联、
        #   重复挂单判定），交易所和执行器都没有这个概念。
        #   它的归属地是账本，不是订单参数 —— 混进订单参数会让
        #   `LiveExecutor` 多一个没人读的形参，将来必被误用。

        status = str(getattr(order, "status", "") or ("REJECTED" if err else ""))
        real_cid = str(getattr(order, "client_id", "") or cid)
        if real_cid and cid and real_cid != cid:
            # 交易所回填了 clientOrderId：预写那条占位行标为「已被取代」，
            # 否则账本里会永远躺着一行 SENDING —— 一个从不变化的幽灵状态。
            self._ledger(cid, provenance.SYSTEM, purpose, sym, side,
                         order_type, float(qty or 0), price, stop_price,
                         bool(reduce_only), status="SUPERSEDED", thesis_id=tid)
        # 以**交易所认的那个 id** 为账本主键，否则后面按它查/撤都查不到。
        self._ledger(real_cid or cid, provenance.SYSTEM, purpose, sym, side,
                     order_type, float(getattr(order, "qty", qty) or qty),
                     getattr(order, "price", price), stop_price,
                     bool(reduce_only), status=status or "SENT", thesis_id=tid)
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
                 "purpose": purpose, "status": status, "thesis_id": tid,
                 "amt": 0.0}))
        return order, err

    async def market_order(self, side: str, qty: float, reason: str = "",
                           reduce_only: bool = False, client_id: str = "",
                           thesis_id: str = ""):
        cid = str(client_id or "")
        tid = str(thesis_id or "")
        purpose = self._purpose(cid, reason)
        sym = self._symbol()

        req = {"client_id": cid, "thesis_id": tid, "side": side,
               "qty": qty, "order_type": "MARKET", "price": None,
               "stop_price": None, "reduce_only": reduce_only}
        v = self._judge("place", req, self._facts())
        self._on_verdict("place", v, req, cid)
        if v.blocked:
            logger.error("[网关] 市价单被一致性校验拦下：%s（reason=%s）",
                         v.line(), reason)
            return _rejected_fill(CN.reject_line(v))

        self._ledger(cid, provenance.SYSTEM, purpose, sym, side, "MARKET",
                     float(qty or 0), None, None, bool(reduce_only),
                     status="SENDING", thesis_id=tid)
        self._op(cid or reason, _BEFORE, "market",
                 cid, "side=%s qty=%s reason=%s tid=%s"
                 % (side, qty, reason, tid))

        out = await self._inner.market_order(
            side=side, qty=qty, reason=reason, reduce_only=reduce_only,
            client_id=client_id)

        status = str(getattr(out, "status", "") or "")
        if cid and status:
            self._ledger(cid, provenance.SYSTEM, purpose, sym, side, "MARKET",
                         float(qty or 0), None, None, bool(reduce_only),
                         status=status, thesis_id=tid)
        self._op(cid or reason, _AFTER, "market_done", cid, detail=status)
        return out

    async def cancel_order(self, order_id: str = "", client_id: str = "",
                           symbol: Optional[str] = None,
                           warrant=None, reason: str = "") -> bool:
        """撤单：判一致性 → 留痕 → 撤 → 把**真实结论**写进账本。

        ★ 授权判定的主战场仍在引擎（两条撤单纪律本来就不同：一条够用即停、
          一条全清）。但这里补了 SPEC §5.7 要求的那道**红线闸**：
          撤人工单而没有已授权凭证 → 拦。理由是纵深防御 ——
          引擎那两个调用点今天都带凭证，但第三个调用点会静默绕过。

        ★ `reason` 必须由调用方声明（`margin` / `leverage` / `state`…）：
          判「以保证金理由撤保护单」需要知道意图，而这只有调用方知道。
        """
        cid = str(client_id or "")
        facts = self._facts()
        req = {"client_id": cid, "order_id": order_id, "warrant": warrant,
               "reason": reason, "reduce_only": False, "is_ours": None}
        if facts is not None and cid:
            # 归属与「是不是保护单」从账本/镜像读，而不是猜
            row = facts.ledger_row(cid)
            if row:
                orig = str(row.get("origin") or "").upper()
                # ★ 三态，不是布尔：只有**明确**是我方的才算我方，
                #   只有**明确**标注为外来/人工的才算非我方。
                #    origin 为空（老数据、测试替身）时留 None = 不知道 ——
                #   判据那边 `is_ours is False` 才会触发凭证红线，
                #   所以「不知道」不会误拦撤自己的单。
                req["is_ours"] = (True if orig == provenance.SYSTEM
                                  else (False if orig else None))
                req["reduce_only"] = bool(row.get("reduce_only"))
            elif cid in (facts.exchange_alive or set()):
                req["is_ours"] = False        # 交易所上有、账本没有 = 外来单
        v = self._judge("cancel", req, facts)
        self._on_verdict("cancel", v, req, cid)
        if v.blocked:
            return False

        self._op(cid or order_id, _BEFORE, "cancel", cid,
                 detail="order_id=%s reason=%s verdict=%s"
                 % (order_id, reason, v.code))
        ok = await self._inner.cancel_order(order_id=order_id,
                                           client_id=client_id, symbol=symbol)
        self._op(cid or order_id, _AFTER, "cancel_ok" if ok else "cancel_fail",
                 cid, detail="verdict=%s" % v.code)
        if ok:
            self.stats["cancelled"] = self.stats.get("cancelled", 0) + 1
            if cid:
                # ★ 这里只改状态，不动别的字段；且只对账本里已有的行生效。
                #
                # ★★ 2026-12-09：**不许无条件补成 CANCELED**。
                #
                #   旧实现把「本来就不在挂单簿」一律当成"撤掉了"，账本补成
                #   CANCELED —— 而挂单簿只回答「现在还挂着吗」，不回答
                #   「为什么不在」。已成交与已撤在挂单簿里长得一模一样，
                #   猜错的方向恰好是危险的那一边：真实成交被本地抹成"撤销"，
                #   之后对账看到交易所有平、本地没记，只能硬停。
                #
                #   现在由判据按**持仓**给结论（consistency.judge_cancel）：
                #     FILLED  → 已成交，账本必须说实话
                #     CANCELED→ 有证据说明确实撤了/过期了
                #     ""     → 证据不足，**保持原状**（不推进终态）+ 大声留痕
                _st = (v.ledger_status if v.ledger_status is not None
                       else "CANCELED")
                if _st:
                    try:
                        self._store_ledger_status(cid, _st)
                    except Exception:
                        logger.debug("[网关] 撤单后回写账本失败", exc_info=True)
                else:
                    logger.warning(
                        "[网关] 撤单 %s：%s —— 证据不足，账本状态保持原状"
                        "（不推进终态，下一轮据持仓再判）", cid, v.code)
                    self._op(cid, _AFTER, "cancel_undecided", cid,
                             detail="verdict=%s 不写账本" % v.code)
            self._emit(EV.local_event(
                EV.ORDER_CANCELED,
                self._cancel_text(cid, order_id, v),
                {"client_id": cid, "order_id": order_id,
                 "verdict": v.code, "amt": 0.0}))
        return ok

    @staticmethod
    def _cancel_text(cid: str, order_id: str, v: CN.Verdict) -> str:
        """撤单结论的措辞必须区分「真撤掉」与「本来就不在」。

        ★ 这是 2026-12-01 审查发现的那条：旧实现在「单本来就不在」时
          也记「已撤单」，于是同一句话表达了两种完全不同的事实 ——
          事后没人能分清「我们撤掉了」还是「它早就不在了」。
        """
        what = cid or order_id
        if v.code == CN.NO_SUCH_ORDER:
            return "ORDER_CANCELED 要撤的 %s 账本与交易所都没有（矛盾，非撤销）" % what
        if v.code == CN.ALREADY_GONE:
            return "ORDER_CANCELED %s 已不在挂单簿（目的达成，非本次撤销）" % what
        return "ORDER_CANCELED 撤单成功 %s（来源=系统指令）" % what

    def _store_ledger_status(self, cid: str, status: str) -> bool:
        store = object.__getattribute__(self, "_store")
        fn = getattr(store, "ledger_set_status", None)
        if fn is None:                       # 老 store / 测试替身
            return False
        return bool(fn(cid, status))

    async def set_leverage(self, lev: float) -> None:
        req = {"lev": lev}
        v = self._judge("leverage", req, self._facts())
        self._on_verdict("leverage", v, req, "")
        self._op("leverage", _BEFORE, "set_leverage", "",
                 detail="lev=%s verdict=%s" % (lev, v.code))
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
