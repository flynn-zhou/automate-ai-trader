# -*- coding: utf-8 -*-
"""一致性判定：系统请求的**意图**与账户**事实**矛盾时，必须有个明确的结论。

## 这一层解决什么

用户的原话（2026-12-01）：

> 「账户模块对系统请求过来的操作要有清晰的认知，比如你当前没有单子挂着，
>   系统请求撤单之类的……你要有矛盾的判断结果出来，已经挂了一单，
>   再审挂一单之类的。」

在那之前，网关是个**不问事实的转发器**：谁让它下单它就把参数传给交易所，
谁让它撤单它就去撤。于是两种错误都变得不可观测：

  · 撤一张**从来不存在**的单 —— 旧代码里 `LiveExecutor.cancel_order`
    查不到单就 `return True`（「目的已达成」），引擎随即记一条
    「已撤单」。**账本说撤了，其实什么也没发生**。
    这就是「认知错位」：系统的自我描述与现实不一致，而且它自己不知道。
  · 同一条计划**重复挂单** —— 交易所上多出一张，保证金被多占一份，
    而两张单迟早会各自成交/各自触发。

## 设计上的硬规则（比判据本身重要）

### 1. 拦的前提是「事实明确地说不行」，不是「说不清」

用户接受方案时补了一句：「这里容易出 bug，导致下单不成交！」

那句话是对的，而且它指向这一层最危险的失效模式：**误拦**。
漏拦的后果是多挂一张单（可由名义额上限、单仓门、保证金闸兜住），
误拦的后果是该开仓不开仓 —— **策略直接失去它的成交**，而且没有任何告警
能告诉你「本该成交却被人拦了」。

所以每条判据都要求**正向确认**才拦：

  · `DUP_THESIS` 必须**交易所侧确认**那张旧单还活着才拦。
    只有账本说活、交易所没列出来 → **放行**（记一条漂移，那是账本的问题，
    不该让策略承担后果）。
  · `DUP_CLIENT_ID` 只在账本状态是「交易所已受理」时才拦。
    `SENDING`（写好了但不知道结果）**放行** —— 否则一次网络超时后的重试
    会被自己永久拦住，那是典型的「一次抖动变成永久不成交」。

### 2. 减风险的请求永远可达

撤单、`reduce_only=True`、带 `stop_price` 的保护单：**不问**、**不拦**
（除了两条必须拦的：撤人工单无凭证、以保证金理由撤保护单）。
平不掉仓是无限风险，任何「为了安全而拦平仓」的设计都是反的。

### 3. 说不清时方向不对称

判不了 ≠ 通过，也 ≠ 拒绝，取决于这笔请求是**增风险**还是**减风险**：

  · 增风险 + 视图陈旧 → 拦（陈旧是**已知的坏状态**，不是「说不清」）
  · 增风险 + 判据自己抛异常 → **放行**（判据坏了不该让策略停摆）

第 3 条的这两种情况必须分开：陈旧是我们**知道**自己不知道；
判据抛异常是我们**不知道**自己不知道。前者该拦，后者只能放。

## 与既有模块的关系

  · `provenance`（归属）：判「这张单是谁发的」
  · `boundary`（出站闸）：判「这笔风险能不能加」
  · **`consistency`（本模块）**：判「这个请求和事实对不对得上」

三层各管一件事，判据来源不同，所以不能合并 —— 合并就又是一处「两个口径」。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set

# --------------------------------------------------------------- 判定码
#
# 命名规则：`<类别>_<原因>`。类别决定它的处置方向，不靠调用方记。

OK = "ok"

#: 增风险相关的矛盾
BAD_ARGS = "BAD_ARGS"
STALE_VIEW = "STALE_VIEW"
DUP_CLIENT_ID = "DUP_CLIENT_ID"
DUP_THESIS = "DUP_THESIS"
REVERSE_OPEN = "REVERSE_OPEN"

#: 减风险相关的矛盾
NO_SUCH_ORDER = "NO_SUCH_ORDER"
ALREADY_GONE = "ALREADY_GONE"
#: ★★ 2026-12-09：挂单已不在簿，且**回读持仓**证明确实成交了。
#
#   ALREADY_GONE 的旧措辞是「多为已成交/已撤」—— 那是猜。而猜错的方向很糟：
#   把「已成交」当「已撤」，本地账本被补成 CANCELED，真实成交就此消失，
#   引擎还会一遍遍重试同一件事（生产事件流里反复出现
#   ORDER_CONFLICT 放行 ALREADY_GONE | cancel | AI-pend-... 这一条）。
#   所以这条判据要有一个**有证据的**版本：先看持仓，再看结论。
GONE_FILLED = "GONE_FILLED"
MANUAL_NO_WARRANT = "MANUAL_NO_WARRANT"
REDUCE_ONLY_CANCEL = "REDUCE_ONLY_CANCEL"

#: 其它
LEVERAGE_BUSY = "LEVERAGE_BUSY"

#: 严重级。`block` = 不发给交易所；`warn` = 记录但照发。
BLOCK = "block"
WARN = "warn"
ALLOW = "allow"

#: 账本里「交易所已受理」的状态。只有这些能作为**重复下单**的证据。
#:
#: ★ `SENDING` 刻意不在里面：它表示「写好了账本，但不知道交易所收没收到」。
#:   把 SENDING 当证据，一次超时后的重试就被永久拦住 —— 那是
#:   「一次抖动变成永久不成交」，比多挂一张单糟得多。
ALIVE_CONFIRMED = frozenset({"NEW", "PARTIALLY_FILLED", "SENT"})

#: 账本里表示「不活了」的状态。
DEAD_STATUS = frozenset({"CANCELED", "CANCELLED", "FILLED", "EXPIRED",
                         "REJECTED", "SUPERSEDED", "FAILED"})

#: 交易所侧算「还挂着」的状态。
WORKING_STATUS = frozenset({"NEW", "PARTIALLY_FILLED", "PENDING_NEW",
                            "SENT", "WORKING"})


@dataclass(frozen=True)
class Verdict:
    """一条一致性结论。

    `allowed=False` 时**不发给交易所**，调用方必须把它当成一次明确的拒绝，
    而不是可重试的失败 —— 重试同一个矛盾只会得到同一个矛盾。
    """
    code: str = OK
    severity: str = ALLOW
    detail: str = ""
    #: ★★ 2026-12-09：这个结论要求账本写什么状态。
    #
    #   `None` = 没意见（调用方按自己的成功语义写 CANCELED）；
    #   `""`   = **明确不写** —— 证据不足，绝不许把本地状态推进成终态
    #            （"在拿到交易所定论前不许结案"这条纪律的落地点）。
    ledger_status: Optional[str] = None

    @property
    def allowed(self) -> bool:
        return self.severity != BLOCK

    @property
    def blocked(self) -> bool:
        return self.severity == BLOCK

    def line(self) -> str:
        if self.code == OK:
            return "一致性校验通过"
        return "%s：%s" % (self.code, self.detail or "（无详情）")


#: 拒绝时写进 `err` 的前缀。引擎靠它把「被自己拦下」与
#: 「交易所拒绝/网络失败」分开记 —— 两者处置完全不同：
#: 前者别重试、去看为什么；后者退避重试。
REJECT_PREFIX = "账户一致性拒绝："


def is_reject(err: Any) -> bool:
    """这句话是不是本模块发出来的拒绝（而不是交易所的失败）。"""
    return str(err or "").startswith(REJECT_PREFIX)


def reject_line(v: Verdict) -> str:
    return REJECT_PREFIX + v.line()


def _num(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v


def _norm_side(x: Any) -> str:
    s = str(x or "").strip().lower()
    if s in ("buy", "long", "多"):
        return "long"
    if s in ("sell", "short", "空"):
        return "short"
    return s


def _raw_side(x: Any) -> str:
    """交易所口径的 BUY / SELL。"""
    s = str(x or "").strip().upper()
    if s in ("BUY", "SELL"):
        return s
    return {"long": "BUY", "short": "SELL"}.get(_norm_side(x), s)


# --------------------------------------------------------------- 入参

@dataclass(frozen=True)
class Facts:
    """账户事实快照。**调用方负责取数，本模块只做判定（纯函数）。**

    Attributes:
        stale:          镜像是否陈旧（`AccountMirror.snapshot()["stale"]`）。
        stale_reason:   陈旧原因，写进详情用。
        ledger:         账本：`client_id -> {thesis_id, status, reduce_only, side}`
                        （只放活跃/终态都行，判定看 status）。
        exchange_alive: 交易所侧**确认还挂着**的 client_id 集合。
        positions:      当前持仓列表（每项含 `side` / `qty`）。
        open_orders:    挂单张数（无限额判定用）。
    """
    stale: bool = False
    stale_reason: str = ""
    ledger: Dict[str, Dict[str, Any]] = None       # type: ignore[assignment]
    exchange_alive: Set[str] = None                # type: ignore[assignment]
    positions: List[Dict[str, Any]] = None         # type: ignore[assignment]
    open_orders: int = 0
    #: ★★ 2026-12-09：`positions` 是**真的空仓**，还是**没取到**？
    #
    #   两者在旧结构里长得一模一样（都是空列表），而它们要推出的结论正好相反：
    #   真空仓 + 出场单不在簿 → 那张单成交了（仓位被它平掉了）；
    #   没取到 → 什么都不能推，绝不许拿"不知道"去把账本补成终态。
    #   所以"我取过持仓了"必须是一份**显式的**事实，而不是由空列表去暗示。
    positions_known: bool = False
    #: ★★ 2026-12-09（T213）：交易所**挂单簿**这份视图是不是新鲜的？
    #
    #   用途只有一个：决定能不能据"交易所挂单簿里没有它"去**退休**账本行。
    #   旧代码没有这个概念，于是"没拉到挂单"与"确实没有挂单"长得一样 ——
    #   拿前者去退休，会把用户**还挂着**的单全判成已撤（比不修更糟）。
    #   所以它必须和 positions_known 一样是显式事实，不能靠空列表暗示。
    orders_fresh: bool = False

    def __post_init__(self) -> None:
        # frozen dataclass 不能直接赋值，用 object.__setattr__ 归一默认值
        if self.ledger is None:
            object.__setattr__(self, "ledger", {})
        if self.exchange_alive is None:
            object.__setattr__(self, "exchange_alive", set())
        if self.positions is None:
            object.__setattr__(self, "positions", [])

    # -- 便捷查询 ----------------------------------------------------
    def ledger_row(self, client_id: str) -> Dict[str, Any]:
        return dict((self.ledger or {}).get(str(client_id or ""), {}) or {})

    def ledger_confirmed_alive(self, client_id: str) -> bool:
        st = str(self.ledger_row(client_id).get("status") or "").upper()
        return st in ALIVE_CONFIRMED

    def thesis_alive_in_ledger(self, thesis_id: str) -> List[str]:
        tid = str(thesis_id or "")
        if not tid:
            return []
        out = []
        for cid, row in (self.ledger or {}).items():
            if str(row.get("thesis_id") or "") != tid:
                continue
            if str(row.get("status") or "").upper() not in ALIVE_CONFIRMED:
                continue
            out.append(str(cid))
        return out

    def net_position(self) -> str:
        """净持仓方向：long / short / ""（空仓）。"""
        long_q = short_q = 0.0
        for p in (self.positions or []):
            q = abs(_num(p.get("qty")))
            s = _norm_side(p.get("side"))
            if s == "long":
                long_q += q
            elif s == "short":
                short_q += q
        if long_q > short_q + 1e-12:
            return "long"
        if short_q > long_q + 1e-12:
            return "short"
        if long_q > 0 and abs(long_q - short_q) <= 1e-12:
            # 对冲相等 = 净敞口 0，但**两边都有仓**：不能当成空仓
            return "flat_hedged"
        return ""


# --------------------------------------------------------------- 下单

def judge_place(req: Dict[str, Any], facts: Facts) -> Verdict:
    """判一笔**挂单/市价单**请求。

    `req` 字段：`client_id` / `thesis_id` / `side` / `qty` /
    `order_type` / `price` / `stop_price` / `reduce_only`。

    ★ 顺序即优先级。参数非法先拦（后面的判据都依赖它），
      然后是「减风险一律放行」，再判重复，最后才判陈旧与反向。
      把「减风险放行」放在重复判定**之前**是刻意的：
      保护单（reduce_only / 带 stop_price）可能与被保护的那笔开仓单
      共享一部分命名空间，但那不影响它必须能挂出去。
    """
    side = _raw_side(req.get("side"))
    qty = _num(req.get("qty"))
    otype = str(req.get("order_type") or "LIMIT").upper()
    price = _num(req.get("price"))
    stop_price = _num(req.get("stop_price"))
    reduce_only = bool(req.get("reduce_only"))
    cid = str(req.get("client_id") or "")
    tid = str(req.get("thesis_id") or "")

    # ---- 1. 参数非法：无论如何都拦（这种请求发给交易所也是白费一次往返）
    if side not in ("BUY", "SELL"):
        return Verdict(BAD_ARGS, BLOCK, "side=%r 不是 BUY/SELL" % (side,))
    if qty <= 0:
        return Verdict(BAD_ARGS, BLOCK, "qty=%r 必须为正" % (req.get("qty"),))
    if otype == "LIMIT" and price <= 0:
        return Verdict(BAD_ARGS, BLOCK, "LIMIT 单没有价格（price=%r）"
                       % (req.get("price"),))
    if otype not in ("LIMIT", "MARKET", "STOP", "STOP_MARKET",
                     "TAKE_PROFIT", "TAKE_PROFIT_MARKET"):
        return Verdict(BAD_ARGS, BLOCK, "未知 order_type=%r" % (otype,))

    # ---- 2. 减风险：永远可达（保护单 / 平仓单）
    if reduce_only or stop_price > 0:
        return Verdict(OK, ALLOW, "减风险单，跳过重复判定")

    # ---- 3. 重复下单：**必须双源确认**才拦（用户点名的风险点）
    #
    #   账本说「已受理」+ 交易所确认「还挂着」→ 才能确定是重复。
    #   只有账本说活、交易所没列出来 → 那是账本漂移，**放行**并让上层记漂移。
    #   这个顺序正是为了不误拦：误拦让策略失去成交，比多挂一张单糟得多。
    if cid and facts.ledger_confirmed_alive(cid) and cid in (facts.exchange_alive or set()):
        return Verdict(DUP_CLIENT_ID, BLOCK,
                       "client_id=%s 已存在且交易所确认仍在挂单簿" % cid)
    if tid:
        alive = facts.thesis_alive_in_ledger(tid)
        confirmed = [c for c in alive if c in (facts.exchange_alive or set())]
        if confirmed:
            return Verdict(DUP_THESIS, BLOCK,
                           "计划 %s 已有活单 %s（交易所确认）"
                           % (tid, ",".join(sorted(confirmed)[:3])))
        # ledger-only 的活单：记 warn 但放行
        if alive:
            return Verdict(OK, WARN,
                           "账本称 %s 有活单 %s，但交易所未确认 —— 放行并记漂移"
                           % (tid, ",".join(sorted(alive)[:3])))

    # ---- 4. 视图陈旧：**已知的坏状态**，增风险一律拦
    if facts.stale:
        return Verdict(STALE_VIEW, BLOCK,
                       "账户视图陈旧（%s），不允许增加风险"
                       % (facts.stale_reason or "未知原因"))

    # ---- 5. 反向开新仓：净持仓下会有「先平后开」的语义歧义。
    #
    #   ★ 这里只 warn 不拦：反手是设计内允许的动作（策略翻向），
    #     拦掉它等于把一个正常信号变成不成交。矛盾照样记录。
    net = facts.net_position()
    want = _norm_side(side)
    if net in ("long", "short") and want and want != net:
        return Verdict(REVERSE_OPEN, WARN,
                       "当前净持仓 %s，请求反向开 %s（将先平后开）"
                       % (net, side))
    return Verdict(OK, ALLOW, "")


# --------------------------------------------------------------- 撤单

def exit_order_fill_evidence(facts: Facts, row: Dict[str, Any]) -> Optional[bool]:
    """★★ 2026-12-09：这张**出场单**到底成交了没有？只看持仓，不看挂单簿。

    返回 True = 有证据说明它成交了（它守护的仓位已经不在了）；
         False = 仓位还在 → 那张单是撤了/过期了，不是成交；
         None  = 证明不了（没取到持仓、或这张不是减风险单）。

    ★ 为什么必须有这条：挂单簿只回答「现在还挂着吗」，它**不回答**
      「为什么不在」—— 已成交和已撤在挂单簿里长得完全一样。
      把两者混为一谈，方向恰好是危险的那一边：已成交被记成已撤，
      账本补成 CANCELED，真实成交从此没有痕迹，引擎还会反复重试。

    ★ 为什么只对 reduce_only / 带止损的**减风险单**下结论：
      开仓单不在簿时，"账户里有净持仓"分不清是我这一单成交了、
      还是别人的手工仓（2026-11-24 事故的教训：账户级净持仓不证明归属）。
      减风险单没有这个歧义 —— 它的成交结果就是仓位变小或消失。
    """
    if not getattr(facts, "positions_known", False):
        return None                    # 没取到持仓 ≠ 空仓，什么都不能推
    # ★★ 2026-12-09（R2）：**镜像陈旧时不下结论**。
    #
    #   `positions_known` 只回答「这次取到 positions 这个键了吗」，它回答不了
    #   「这份快照是什么时候的」。镜像 stale（长时间没更新）时它照样是 True，
    #   于是这里的判据会拿**过期的空/非空**去给一张出场单定性：
    #   一张其实已经成交的单会被记成已撤（真实成交消失、引擎反复重试），
    #   或者一张其实撤掉的单被记成成交（凭空多出一笔平仓）。
    #
    #   这是产品裁决（用户 2026-12-09）：**宁可不下结论**。
    #   stale 时返回 None → ALREADY_GONE 停在「不写 ledger_status」，
    #   账本保持原状等人核对。两边的代价不对称：
    #     · 不下结论 = 一个待核对的矛盾（可逆、看得见）
    #     · 拿过期快照下结论 = 一条错账（不可逆、且看起来完全正常）
    if facts.stale:
        return None
    reduce_only = bool(row.get("reduce_only"))
    has_stop = _num(row.get("stop_price")) > 0
    if not (reduce_only or has_stop):
        return None
    return facts.net_position() == ""


def judge_cancel(req: Dict[str, Any], facts: Facts) -> Verdict:
    """判一笔**撤单**请求。

    `req` 字段：`client_id` / `order_id` / `is_ours` / `warrant` /
    `reason` / `reduce_only`。

    ★ 撤单几乎全部放行 —— 它的目的状态是「这张单不再挂着」，
      达成方式越多越好。只拦两种情况，两种都是**红线**：

        1. 撤**人工单**却没有已授权的凭证（09:00 事故正是这条）
        2. 以**保证金理由**撤保护性单（保护单只能由持仓逻辑撤）
    """
    cid = str(req.get("client_id") or "")
    is_ours = req.get("is_ours")
    warrant = req.get("warrant")
    reason = str(req.get("reason") or "")
    reduce_only = bool(req.get("reduce_only"))

    # ---- 1. 撤人工单必须有已授权凭证（SPEC §5.7 红线）
    if is_ours is False:
        granted = bool(getattr(warrant, "granted", False))
        if not granted:
            return Verdict(MANUAL_NO_WARRANT, BLOCK,
                           "撤人工单 %s 但没有已授权的凭证（reason=%r）"
                           % (cid or req.get("order_id"), reason))

    # ---- 2. 以保证金理由撤保护单：永远不许
    if reduce_only and reason in ("margin", "reclaim_margin", "leverage"):
        return Verdict(REDUCE_ONLY_CANCEL, BLOCK,
                       "不能以 %r 理由撤保护性单 %s" % (reason, cid))

    # ---- 3. 「这张单根本不存在」：照发（幂等，交易所会说已不在），
    #        但结论必须是矛盾而不是成功。判定交给调用方按交易所回报赋值。
    row = facts.ledger_row(cid) if cid else {}
    known = bool(row)
    alive_on_ex = cid in (facts.exchange_alive or set())
    if cid and not known and not alive_on_ex:
        return Verdict(NO_SUCH_ORDER, WARN,
                       "账本与交易所都没有 %s —— 撤一张不存在的单" % cid)
    if cid and known and not alive_on_ex:
        # ★★ 2026-12-09：不再用「多为已成交/已撤」这种猜法下结论。
        #
        #   旧实现只凭挂单簿就返回 ALREADY_GONE，调用方（网关）拿到
        #   「目的达成」就把账本补成 CANCELED —— 于是一张**已经成交**的
        #   单子在本地被记成"撤掉了"，成交事实消失；而引擎若在等它撤掉
        #   才继续（撤旧挂新 / 幽灵单清理），就会一遍遍重试同一件事。
        #
        #   现在按证据分三档：
        #     · 减风险单 + 持仓已不在 → GONE_FILLED（已成交，必须按成交记账）
        #     · 减风险单 + 持仓还在   → ALREADY_GONE（确实是撤了/过期了）
        #     · 证明不了             → ALREADY_GONE，但**不许推进账本终态**
        filled = exit_order_fill_evidence(facts, row)
        if filled is True:
            return Verdict(GONE_FILLED, WARN,
                           "%s 已不在挂单簿，且它守护的持仓已不在"
                           " → 判为**已成交**（不得记成撤销）" % cid,
                           ledger_status="FILLED")
        if filled is False:
            return Verdict(ALREADY_GONE, WARN,
                           "%s 已不在挂单簿，但持仓仍在"
                           " → 判为已撤/已过期（不是成交）" % cid,
                           ledger_status="CANCELED")
        return Verdict(ALREADY_GONE, WARN,
                       "%s 账本记着但交易所已不在挂单簿，持仓无法证明"
                       "（取不到持仓或不是减风险单）→ 不下结论、账本保持原状"
                       % cid,
                       ledger_status="")
    return Verdict(OK, ALLOW, "")


# --------------------------------------------------------------- 改杠杆

def judge_leverage(lev: float, facts: Facts) -> Verdict:
    """判一笔**改杠杆**请求。

    ★ 有挂单占着保证金时改杠杆，交易所会拒（或有仓位时改会立即影响
      维持保证金）。旧代码已经会跳过，但**跳过是静默的** ——
      这里把它变成一条可记录的矛盾。
    """
    if _num(lev) <= 0:
        return Verdict(BAD_ARGS, BLOCK, "杠杆 %r 必须为正" % (lev,))
    if facts.stale:
        return Verdict(STALE_VIEW, BLOCK,
                       "账户视图陈旧（%s），不改杠杆"
                       % (facts.stale_reason or "未知原因"))
    if (facts.open_orders or 0) > 0:
        return Verdict(LEVERAGE_BUSY, WARN,
                       "仍有 %d 张挂单占着保证金，改杠杆可能被拒"
                       % int(facts.open_orders))
    return Verdict(OK, ALLOW, "")
