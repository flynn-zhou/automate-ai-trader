"""账户事件：把交易所报文变成**带精确文本**的事件。

## 为什么「文本」要在后端生成（而不是前端拼）

前端要做一个数据流场，视觉层天然是近似的。而用户的要求是
「发生的所有事情都必须如实地在 web 端做同步展示」。

两件事必须分开：**视觉可以粗略，文本必须精确**。所以每条事件都带一个
`text` 字段，由这里生成 —— 前端原样显示，不许重新格式化。
这样「看到的那一行」和「数据库里那一行」永远是同一句话，
不会因为前端版本升级而悄悄漂移。

## 三种来源，三种映射

- `ORDER_TRADE_UPDATE` → 订单生命周期（最细，逐笔成交都报）
- `ACCOUNT_UPDATE`     → 余额/持仓变化（**必须做差**，否则每次下单都刷一条）
- `ACCOUNT_CONFIG_UPDATE` → 杠杆变更

★ 为什么 `ACCOUNT_UPDATE` 必须 diff：币安在**每一笔订单**动作后都推一条
  `ACCOUNT_UPDATE`（`reason=ORDER`）。如果不过滤，一小时内会产生几百条
  「持仓没变」的噪声，把真正的事件埋掉。所以这里拿上一次的快照比，
  **只有真的变了才发事件**。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# ---- kind 全集（前端按这个集合上色，新增 kind 必须同步改前端）----

BALANCE_CHANGED = "BALANCE_CHANGED"
POSITION_CHANGED = "POSITION_CHANGED"
ORDER_NEW = "ORDER_NEW"
ORDER_PARTIAL = "ORDER_PARTIAL"
ORDER_FILLED = "ORDER_FILLED"
ORDER_CANCELED = "ORDER_CANCELED"
ORDER_EXPIRED = "ORDER_EXPIRED"
LEVERAGE_CHANGED = "LEVERAGE_CHANGED"
MARGIN_CALL = "MARGIN_CALL"
# 本地生成（不是交易所推来的）
LOOP_HEARTBEAT = "LOOP_HEARTBEAT"
STREAM_GAP = "STREAM_GAP"
POLL_STALE = "POLL_STALE"
LOOP_DIED = "LOOP_DIED"
LOOP_SILENT = "LOOP_SILENT"
ACCOUNT_DIVERGENCE = "ACCOUNT_DIVERGENCE"
#: 一致性矛盾：系统请求的操作与账户事实对不上（撤一张不存在的单、
#: 同一计划重复挂单……）。单独一个 kind，不并进上面任何一个 ——
#: 「我们和现实不一致」与「循环死了」是两种病，处置完全不同。
ORDER_CONFLICT = "ORDER_CONFLICT"
#: 账本与交易所的漂移（周期性不变量扫描的结论）
LEDGER_DRIFT = "LEDGER_DRIFT"
#: 未留痕单被纳管：交易所上有、账本里没有的单登记成人工单。
#: ★ 不进 RISK_KINDS：这是「我们看得更清楚了」，不是「出事了」。
#:   用户自己挂单是完全正常的行为，把它染成红色会训练人忽略红色。
ORDER_ADOPTED_MANUAL = "ORDER_ADOPTED_MANUAL"
#: 人工单的账本行被**退休**：账本说它活着、交易所挂单簿里已经没有它了
#: （用户撤了 / 触发成交 / 过期），于是把账本行从 NEW 收敛成 GONE。
#:
#: ★ 为什么必须有这件事（2026-12-09 T213 生产实测）：
#:   纳管只做了一半 —— 手工单被登记成 MANUAL/NEW 之后**没有任何路径
#:   让它退休**，于是用户每撤一张单，账本就永久多一条"幽灵活单"。
#:   实测 3 天里 49 张 aos_* 停在 NEW（只有 3 张 CANCELED），
#:   ghost 集合只增不减，LEDGER_DRIFT 每天 32~62 条 ——
#:   而它占着的"已挂额度"也是错的（用户原话：经不起我随意改单）。
#:
#: ★ 为什么不进 RISK_KINDS：这是「账本自己收敛」，不是新事故。
#:   真正的风险（SYSTEM 单变幽灵 = 可能已成交）仍然走 LEDGER_DRIFT。
MANUAL_ORDER_RETIRED = "MANUAL_ORDER_RETIRED"

#: 会造成真实资金变化、必须在视觉上显著的 kind
RISK_KINDS = frozenset({MARGIN_CALL, STREAM_GAP, POLL_STALE, LOOP_DIED,
                        LOOP_SILENT, ACCOUNT_DIVERGENCE, ORDER_CONFLICT,
                        LEDGER_DRIFT})


@dataclass(frozen=True)
class AccountEvent:
    """一条账户事件。`text` 是**唯一**给人和给库看的格式。"""

    kind: str
    ts: int                                     # 交易所事件时间（ms, UTC）
    client_id: str = ""
    reason: str = ""                            # ACCOUNT_UPDATE.reason 原样
    payload: Dict[str, Any] = field(default_factory=dict)
    text: str = ""
    seq: int = 0                                # 由 AccountService 统一分配

    def to_dict(self) -> Dict[str, Any]:
        return {"seq": self.seq, "ts": self.ts, "kind": self.kind,
                "client_id": self.client_id, "reason": self.reason,
                "payload": self.payload, "text": self.text}


# --------------------------------------------------------------- 小的格式化工具

def _f(v, nd: int = 2, dash: str = "-") -> str:
    """数字转字符串；None/非数一律 dash。**不许把 None 印成 0.0**。"""
    try:
        if v is None:
            return dash
        return ("%." + str(nd) + "f") % float(v)
    except (TypeError, ValueError):
        return dash


def _s(v) -> str:
    return "" if v is None else str(v)


def _num(v, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _origin_tag(origin: str) -> str:
    return "[人工]" if origin == "MANUAL" else "[我方]"


# --------------------------------------------------------------- ORDER_TRADE_UPDATE

def from_order_update(msg: Dict[str, Any], origin: str = "",
                      purpose: str = "") -> Optional[AccountEvent]:
    """`ORDER_TRADE_UPDATE` → 一条订单事件。

    返回 None 表示这条报文**不该变成事件**（例如认识但不关心的执行类型）。
    认识但不关心 ≠ 不认识：未知执行类型要发 ORDER_EXPIRED 之外的通用事件，
    不许静默丢弃（静默丢弃正是这个系统最贵的一类缺陷）。
    """
    o = (msg or {}).get("o") or {}
    if not o:
        return None
    cid = _s(o.get("c"))
    status = _s(o.get("X")).upper()
    etype = _s(o.get("x")).upper()
    ts = int(_num(msg.get("E") or msg.get("T") or 0))
    side = _s(o.get("S")).upper()
    otype = _s(o.get("o") or "").upper()
    qty = _num(o.get("q"))
    price = _num(o.get("p"))
    avg = _num(o.get("ap"))
    fill_qty = _num(o.get("l"))
    fill_px = _num(o.get("L"))
    pnl = _num(o.get("rp"))
    reduce_only = bool(o.get("R"))
    notional = (fill_qty * fill_px) if fill_qty and fill_px else (qty * price)
    tag = _origin_tag(origin) if origin else ""
    pre = ("%s  " % purpose) if purpose else ""

    if etype == "NEW":
        kind = ORDER_NEW
        text = ("ORDER_NEW       %s%s %s %s @ %s  %s  status=%s  %s%s"
                % (pre, side, _f(qty, 4), _s(o.get("s")), _f(price, 2),
                   otype or "-", status or "-", tag, cid))
    elif etype == "TRADE":
        if status == "FILLED":
            kind = ORDER_FILLED
            text = ("ORDER_FILLED    %s%s %s 全成交 %s @ %s  avg=%s  pnl=%s  %s%s"
                    % (pre, side, _f(qty, 4), _f(fill_qty, 4), _f(fill_px, 2),
                       _f(avg, 2), _f(pnl, 4), tag, cid))
        else:
            kind = ORDER_PARTIAL
            text = ("ORDER_PARTIAL   %s%s %s 成交 %s @ %s  (累计 %s / %s)  %s%s"
                    % (pre, side, _f(qty, 4), _f(fill_qty, 4), _f(fill_px, 2),
                       _f(_num(o.get("z")), 4), _f(qty, 4), tag, cid))
    elif etype in ("CANCELED", "EXPIRED"):
        kind = ORDER_CANCELED if etype == "CANCELED" else ORDER_EXPIRED
        text = ("%-14s  %s%s %s @ %s  已成交 %s  %s%s"
                % (kind, pre, side, _f(qty, 4), _f(price, 2),
                   _f(_num(o.get("z")), 4), tag, cid))
    elif etype == "AMENDMENT":
        kind = ORDER_NEW
        text = ("ORDER_AMENDED   %s%s %s @ %s  status=%s  %s%s"
                % (pre, side, _f(qty, 4), _f(price, 2), status or "-", tag, cid))
    elif etype == "CALCULATED":
        # 强平/ADL 产生的成交：**必须是红色的**，它是真实资金损失
        kind = ORDER_FILLED
        text = ("ORDER_LIQUIDATION %s%s %s @ %s  pnl=%s  %s%s"
                % (pre, side, _f(fill_qty, 4), _f(fill_px, 2), _f(pnl, 4),
                   tag, cid))
    else:
        # 未知执行类型：不许丢，但要标出来，否则下次会以为「什么都没发生」
        kind = ORDER_EXPIRED
        text = ("ORDER_??        %s%s %s @ %s  execType=%s status=%s  %s%s"
                % (pre, side, _f(qty, 4), _f(price, 2), etype or "-",
                   status or "-", tag, cid))

    return AccountEvent(
        kind=kind, ts=ts, client_id=cid, reason="",
        payload={"side": side, "otype": otype, "qty": qty, "price": price,
                 "avg": avg, "fill_qty": fill_qty, "fill_px": fill_px,
                 "pnl": pnl, "status": status, "exec_type": etype,
                 "reduce_only": reduce_only, "origin": origin,
                 "purpose": purpose, "amt": abs(notional)},
        text=text)


# --------------------------------------------------------------- ACCOUNT_UPDATE

def from_account_update(msg: Dict[str, Any], prev_balance: float,
                        prev_positions: Dict[str, float],
                        ) -> List[AccountEvent]:
    """`ACCOUNT_UPDATE` → 0~N 条事件（**只发真的变了的**）。

    Args:
        prev_balance:   上一次已知的钱包余额（`totalWalletBalance`）
        prev_positions: 上一次已知的 {symbol: 带符号数量}

    ★ 为什么是 diff 而不是「收到就发」：币安每一笔订单动作后都推这个报文。
      直接发的话，「下单→成交→挂保护单」一条链会刷出十几条持仓不变的事件，
      真正重要的那条（比如资金费扣了 0.04U）就被埋了。
    """
    out: List[AccountEvent] = []
    a = (msg or {}).get("a") or {}
    if not a:
        return out
    ts = int(_num(msg.get("E") or 0))
    reason = _s(a.get("m")).upper()

    # ---- 余额 ----
    for b in (a.get("B") or []):
        wb = _num(b.get("wb"))
        delta = wb - float(prev_balance or 0.0)
        # 1e-9 的容差：浮点噪声不算变化，否则每条报文都发事件
        if abs(delta) < 1e-9:
            continue
        sign = "+" if delta > 0 else ""
        text = ("BALANCE_CHANGED wb %s → %s  (%s%s)  reason=%s"
                % (_f(prev_balance, 4), _f(wb, 4), sign, _f(delta, 4),
                   reason or "-"))
        out.append(AccountEvent(
            kind=BALANCE_CHANGED, ts=ts, client_id="", reason=reason,
            payload={"from": float(prev_balance or 0.0), "to": wb,
                     "delta": delta, "asset": _s(b.get("a")),
                     "amt": abs(delta), "reason": reason},
            text=text))

    # ---- 持仓 ----
    for p in (a.get("P") or []):
        sym = _s(p.get("s"))
        amt = _num(p.get("pa"))
        old = float(prev_positions.get(sym, 0.0) or 0.0)
        if abs(amt - old) < 1e-12:
            continue
        side = "LONG" if amt > 0 else ("SHORT" if amt < 0 else "FLAT")
        entry = _num(p.get("ep"))
        upnl = _num(p.get("up"))
        notional = abs(amt) * entry
        text = ("POSITION_CHANGED %s %s %s → %s  entry=%s  upnl=%s  reason=%s"
                % (sym or "-", side, _f(old, 4), _f(amt, 4), _f(entry, 2),
                   _f(upnl, 4), reason or "-"))
        out.append(AccountEvent(
            kind=POSITION_CHANGED, ts=ts, client_id="", reason=reason,
            payload={"symbol": sym, "side": side, "from": old, "to": amt,
                     "entry": entry, "upnl": upnl, "amt": notional,
                     "reason": reason},
            text=text))
    return out


# --------------------------------------------------------------- 其余报文

def from_config_update(msg: Dict[str, Any]) -> Optional[AccountEvent]:
    """`ACCOUNT_CONFIG_UPDATE` → 杠杆变更事件。"""
    ac = (msg or {}).get("ac") or {}
    lev = ac.get("l")
    if lev is None:
        return None
    ts = int(_num(msg.get("E") or 0))
    sym = _s(ac.get("s"))
    return AccountEvent(
        kind=LEVERAGE_CHANGED, ts=ts, client_id="", reason="",
        payload={"symbol": sym, "leverage": _num(lev)},
        text="LEVERAGE_CHANGED %s 杠杆 → %sx" % (sym or "-", _f(lev, 2)))


def from_margin_call(msg: Dict[str, Any]) -> Optional[AccountEvent]:
    """`MARGIN_CALL` → 保证金预警。**这是真正的红色事件。**"""
    crosses = (msg or {}).get("c") or []
    if not crosses:
        return None
    ts = int(_num(msg.get("E") or 0))
    parts = []
    for c in crosses:
        parts.append("%s %s 钱包 %s 需补至 %s"
                     % (_s(c.get("s")), _s(c.get("ps")),
                        _f(c.get("wb"), 4), _f(c.get("b"), 4)))
    text = "MARGIN_CALL     保证金不足：" + "；".join(parts)
    return AccountEvent(
        kind=MARGIN_CALL, ts=ts, client_id="", reason="MARGIN_CALL",
        payload={"items": crosses, "amt": 0.0}, text=text)


def local_event(kind: str, text: str, payload: Optional[Dict[str, Any]] = None,
                ts: int = 0, client_id: str = "") -> AccountEvent:
    """本地生成的事件（心跳、失联、分歧、守卫触发、一致性矛盾）。

    这些**不在交易所报文里**，但它们是账户视角最重要的信息 ——
    「什么都没发生」和「我们不知道发生了什么」必须能分开。

    ★ `ts` 缺省取**当前时间**，不再是 0（2026-12-01 上线后发现）。
      第一版默认 0，而调用方很容易漏传 —— 于是 `ts=0` 落库，
      界面证据带上显示 1970 年，时间轴对它毫无意义。
      一次漏传就是一种静默的数据损坏，所以把「不传」的语义从
      「1970」改成「现在」：本地事件的时刻**永远是它被生成的那一刻**，
      没有任何合法场景需要它是 0。
      （既有调用方全都显式传 ts，行为不变。）
    """
    import time as _t
    _ts = int(ts or 0) or int(_t.time() * 1000)
    return AccountEvent(kind=kind, ts=_ts, client_id=client_id,
                        reason="", payload=dict(payload or {}), text=text,
                        seq=0)
