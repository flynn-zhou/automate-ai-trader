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
from typing import Any, Callable, Dict, List, Optional, Set

from . import consistency as CN
from . import events as EV
from . import policy as P
from . import provenance
from .mirror import AccountMirror, _now_ms
from .poller import AccountPoller, make_fetch
from .store import AccountStore

# 人工单的归属标记。★ 必须与 `provenance.SYSTEM` 分开：
# `ledger_ids()` 只认 SYSTEM，它就是全系统的归属判据。
_ORIGIN_MANUAL = provenance.MANUAL

#: 挂单簿视图"够新"的门限（毫秒）。超过就不许据它退休账本行。
#:
#: ★ 为什么不是"只要不 stale 就行"：`stale` 是镜像自己按轮询间隔算的，
#:   而退休是**不可逆**的写操作（把用户手工单的账本行判死）。留 5 分钟
#:   余量意味着「哪怕轮询刚刚开始变慢，也别拿一份可能过时的挂单簿去
#:   抹掉用户的在挂单」。轮询间隔是 45 秒量级，5 分钟是它的 6 倍多。
_ORDERS_FRESH_MS = 300_000


def _count_manual(ledger) -> int:
    """账本里还活着的人工单张数（给看板显示用）。"""
    n = 0
    for row in (ledger or {}).values():
        if str(row.get("origin") or "") != _ORIGIN_MANUAL:
            continue
        if str(row.get("status") or "").upper() in CN.ALIVE_CONFIRMED:
            n += 1
    return n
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
        #: 绑上来的交易引擎（见 bind_engine）。None = 不转发。
        self._engine = None
        self._buffer: deque = deque(maxlen=P.EVENT_BUFFER_MAX)
        self._tasks: List[asyncio.Task] = []
        self.enable_stream = bool(enable_stream)
        self._poll_interval_s = float(poll_interval_s)
        self.poller = AccountPoller(make_fetch(executor), self.mirror,
                                    interval_s=poll_interval_s,
                                    on_event=self.dispatch,
                                    on_poll_ok=self.verify_invariants)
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

    # ------------------------------------------------------------ 事实

    def ledger_ids(self) -> Set[str]:
        """我方发过的 client_id 全集（`engine._is_ours()` 的权威来源）。

        ★ 这个方法**必须有**（2026-12-01 审查发现）：`engine._is_ours()`
          调的就是 `self.account.ledger_ids()`，而 `AccountService` 原先
          没有它 —— `AttributeError` 被 `except Exception` 吞掉、`ids=None`、
          `provenance.classify` 退回前缀判定，于是**第 3 期的归属切换
          在生产里从未生效**，而且一条日志都不打。
          单元测试全绿是因为测试替身自己定义了 `ledger_ids`
          （`tests/test_account_decision.py`）—— 测试比生产多一个能力。

          所以这里只做**一行委托**，不新造口径：账本的唯一读写点是 store。
        """
        return set(self.store.ledger_ids() or set())

    def facts(self) -> CN.Facts:
        """给一致性判定用的账户事实快照。

        ★ 取数只从两个地方：镜像（账户视图）+ 账本（归属）。
          绝不在判据里现查交易所 —— 判据必须是纯函数，否则它就成了
          第三个「账户口径」。
        """
        try:
            snap = self.mirror.snapshot() or {}
        except Exception:
            snap = {}
        try:
            ledger = self.store.ledger_view() or {}
        except Exception:
            ledger = {}
        orders = snap.get("orders") or []
        alive = set()
        for o in orders:
            st = str(o.get("status") or "").upper()
            cid = str(o.get("client_id") or "")
            if cid and st in CN.WORKING_STATUS:
                alive.add(cid)
        return CN.Facts(
            stale=bool(snap.get("stale")),
            stale_reason=str(snap.get("stale_reason") or ""),
            ledger=ledger,
            exchange_alive=alive,
            positions=list(snap.get("positions") or []),
            # ★★ 2026-12-09：空列表有两种含义（真空仓 / 没取到），
            #   而它们要推出的结论正好相反。只有镜像**给出了**持仓字段
            #   才敢说"我知道现在是空仓"（见 consistency.Facts 的注释）。
            positions_known=("positions" in snap),
            open_orders=len([o for o in orders
                             if str(o.get("status") or "").upper()
                             in CN.WORKING_STATUS]),
            # ★★ 2026-12-09（T213）：挂单簿视图新不新鲜，单独成为一份事实。
            #
            #   两个条件缺一不可：
            #     · `not stale` —— 镜像自己不认为陈旧；
            #     · `0 <= age_ms <= 5min` —— age_ms 为 -1 表示「从来没成功
            #       同步过」，此时「交易所没有挂单」只是**不知道**；
            #       照此退休会把账本里所有人工单一次性抹掉。
            #
            #   ★ 曾经还要求过 `data_ts > 0`（账户 updateTime），上线后
            #     诊断发现**本交易所这个账户根本不返回 updateTime**，
            #     于是 `_data_ts` 恒为 0、退休永远不触发 —— 一个看起来
            #     很谨慎的条件把整个修复静默关掉了。而 age_ms 已经完整
            #     表达了「有没有成功同步过」，data_ts 是多余的第二个来源。
            orders_fresh=bool(
                (not snap.get("stale"))
                and 0 <= int(snap.get("age_ms") if snap.get("age_ms")
                             is not None else -1) <= _ORDERS_FRESH_MS),
        )

    def verify_invariants(self, emit: bool = True) -> Dict[str, Any]:
        """账本 vs 交易所的漂移扫描：**我记的和真实的对得上吗。**

        ★ 为什么要有这条（用户要求「清晰的认知」）：
          逐个请求校验只能发现「这一次请求不对」，发现不了
          「我对整个账户的认知已经错了」。后者才是静默缺陷的温床 ——
          账本说有一张单挂着、交易所上早就没有了，这种偏差不会自己报错。

        三类差异：
          · `ghost`  账本说活、交易所没有 → 账本状态没闭合（或单已成交未回写）
          · `unknown` 交易所有、账本没有   → 外来单/未留痕单（归属风险）
          · `alive`  两边都说活            → 正常

        Returns: `{"ghost": [...], "unknown": [...], "alive": [...], "ok": bool}`
        """
        f = self.facts()
        # ★★ 2026-12-09（T213）：这里必须用**活单完整视图**，不能用 f.ledger。
        #
        #   `f.ledger` 来自 `store.ledger_view()` —— 一个「最近 500 行」的
        #   时间窗视图。生产实测 1134 行账本里，154 张自称活着的人工单
        #   有 150 张落在 500 名之外：扫描看不见它们，它们就永远不退休、
        #   也永远不被任何人发现。`LIMIT` 是为了省内存，但它静默地
        #   把正确性截断了 —— 这类「看起来在工作、其实只看了一部分」
        #   是本项目最容易长期潜伏的缺陷形状。
        ledger_rows = self.store.ledger_alive_view()
        ledger_alive = {cid for cid, row in (ledger_rows or {}).items()
                        if str(row.get("status") or "").upper()
                        in CN.ALIVE_CONFIRMED}
        ex_alive = set(f.exchange_alive or set())
        ghost = sorted(ledger_alive - ex_alive)
        unknown = sorted(ex_alive - ledger_alive)
        alive = sorted(ledger_alive & ex_alive)

        # ★★ 2026-12-09（T213）：把**人工单**的幽灵行退休（与纳管互为收尾）。
        #
        #   纳管做了"看见"，却没人做"放手"：用户撤掉的手工单永久停在
        #   NEW，ghost 只增不减 —— 实测 3 天 49 张 aos_* 停在 NEW
        #   （只有 3 张 CANCELED），LEDGER_DRIFT 每天 32~62 条。
        #
        #   ★ 只退休 MANUAL：SYSTEM 单从挂单簿消失**可能是成交**，
        #     那是 pending_fill_unbooked 的领域，拿「不在簿上」去写死它
        #     会把一笔真成交判成撤单（账就错了）。人工单我们本来就不记账成交，
        #     账本对它唯一要回答的问题是"它还占不占额度"。
        retired = []
        if emit:
            retired = self._retire_manual_ghosts(ghost, f, ledger_rows)
            if retired:
                ghost = [c for c in ghost if c not in retired]

        # ★★ 把未留痕的外来单**纳管**（2026-12-01，用户要求）。
        #
        #   用户原话：「交易所上还有 1 张未留痕外来单，是我挂的，
        #   你要把我的单子同步进系统，我回头会撤单再挂单」。
        #
        #   改造前这张单只是被"看见"（unknown 计数 +1），系统对它一无所知：
        #   不知道是谁的、不能撤（没有凭证）、不参与任何判断。于是「账户视角」
        #   缺了真实存在的一张单 —— 而它正占着保证金。
        #
        #   现在登记成 `origin=MANUAL`：
        #     · 归属判据不变 —— `ledger_ids()` 只返回 origin='SYSTEM'，
        #       所以登记之后它**仍然不是我方单**（撤它照样要 ConcelWarrant，
        #       止损照样不动用户的）。
        #     · 但它进了系统视野：能查、能显示、能算占用、能被一致性判据看见。
        #
        #   ★ 为什么不是"一律登记成 SYSTEM"：那等于把用户的单认成自己的，
        #     从此系统会以主人的身份去撤、去改 —— 比看不见更危险。
        registered = []
        if emit:
            registered = self._register_manual_orders(unknown, f)
            if registered:
                # 刚登记完，这一轮它们已经从 unknown 变成"账本已知"了。
                # 不重算的话会先报一次"不一致"，下一轮才好 —— 那条假告警
                # 会让人以为系统把用户的单弄丢了。
                unknown = [c for c in unknown if c not in registered]

        out = {"ghost": ghost, "unknown": unknown, "alive": alive,
               "manual_registered": registered,
               "manual_retired": retired,
               "ok": not ghost and not unknown}
        self.stats = getattr(self, "stats", {}) or {}
        self.stats["drift_ghost"] = len(ghost)
        self.stats["drift_unknown"] = len(unknown)
        self.stats["manual_retired"] = len(retired)
        self.stats["manual_orders"] = _count_manual(ledger_rows) + len(registered)

        # ★★ 只在漂移**特征变化**时发事件（2026-12-01 上线后发现）。
        #
        #   第一版每轮都发。而用户自己挂一张手工单就会让 unknown 恒为 1 ——
        #   于是每 45 秒一条 LEDGER_DRIFT，一天 1900+ 条。这正是本项目
        #   反复付出的代价：一个正常状态被报成告警，人很快学会无视它，
        #   之后真出事时没人看（POLL_STALE 误报、推流降级常年挂着都是同族）。
        #
        #   「说一次就够」的信息：这张单我们不知道是谁的。说一次，
        #   等它变了（多了/少了/换了）再说。恢复正常后清空签名，
        #   下次再出现会重新报 —— 不会因为「报过」而永久静默。
        sig = (tuple(ghost), tuple(unknown))
        changed = sig != getattr(self, "_drift_sig", None)
        if not ghost and not unknown:
            self._drift_sig = None
        if emit and (ghost or unknown) and changed:
            self._drift_sig = sig
            try:
                self.dispatch(EV.local_event(
                    EV.LEDGER_DRIFT,
                    "LEDGER_DRIFT 账本与交易所不一致："
                    "账本多 %d 张（幽灵）、交易所多 %d 张（未留痕）"
                    % (len(ghost), len(unknown)),
                    {"ghost": ghost[:20], "unknown": unknown[:20],
                     "amt": 0.0}))
            except Exception:
                logger.debug("[账户] 漂移事件落库失败", exc_info=True)
        return out

    def _retire_manual_ghosts(self, ghost, facts, ledger_rows=None) -> List[str]:
        """把「账本说活、交易所挂单簿里已没有」的**人工单**行收敛成 GONE。

        ★ 为什么必须有（2026-12-09 T213 生产实测）：
          2026-12-01 的纳管只做了「看见」，没做「放手」—— 用户的手工单
          被登记成 MANUAL/NEW 之后，**没有任何路径让它退休**。
          实测 3 天：账本里 49 张 aos_* 停在 NEW，只有 3 张 CANCELED；
          ghost 集合只增不减（12-07 恒 20 张、12-08 涨到 20+），
          LEDGER_DRIFT 每天 32~62 条。

          后果不只是告警刷屏：那些「早已不存在的单」仍被算作在挂，
          于是「已挂额度」永远是错的 —— 用户原话「经不起我随意改单、
          改完系统就不对了」，这就是它的一个具体出口。

        ★ 三条红线（都是从同一类事故里学来的）：
          1. **只退休 MANUAL**。SYSTEM 单从挂单簿消失可能是**成交**，
             那是 pending_fill_unbooked / position_shrunk_by_own_fill
             的领域；用「不在簿上」去写死它，会把真成交判成撤单。
             人工单本来就不由我们记账成交，账本对它只需回答「还占不占额度」。
          2. **只在挂单簿新鲜时动手**（facts.orders_fresh）。
             镜像 stale / 从没同步成功时 exchange_alive 是空的，
             照此退休会把用户**还挂着**的单全判死 —— 比不修更糟。
          3. **不删行，只改状态**。撤单历史是审计证据；GONE 不在
             ALIVE_CONFIRMED 里，所以它既不参与额度、也不会再算幽灵。

        Args:
            ghost: verify_invariants 算出的「账本活、交易所没有」集合。
            facts: 同一轮的事实快照（只读，用来查新鲜度）。
            ledger_rows: 本轮算 ghost 用的那份活单视图（含 origin）。
                ★ 必须与算 ghost 用的是同一份数据，否则会出现「ghost 里有它、
                  这份里没有」的错位，于是该退休的不退休（静默漏修）。

        Returns: 被退休的 client_id 列表（顺序稳定，便于测试与签名比较）。
        """

        if not ghost:
            return []
        if not getattr(facts, "orders_fresh", False):
            # 挂单簿不新鲜 → 一律不动账本。宁可让幽灵多挂一会，
            # 也不能拿「不知道」去把用户的单判死。
            return []
        rows = ledger_rows if ledger_rows is not None else (facts.ledger or {})
        out: List[str] = []
        for cid in ghost:
            row = dict(rows.get(str(cid)) or {})
            if str(row.get("origin") or "") != _ORIGIN_MANUAL:
                continue                       # SYSTEM 的幽灵留给对账链路判
            try:
                ok = self.store.ledger_set_status(cid, "GONE")
            except Exception:                  # noqa: BLE001
                logger.debug("[账户] 人工单退休失败 %s", cid, exc_info=True)
                continue
            if ok:
                out.append(str(cid))
        if out:
            out.sort()
            self.stats = getattr(self, "stats", {}) or {}
            self.stats["manual_retired_total"] = (
                int(self.stats.get("manual_retired_total", 0)) + len(out))
            try:
                self.dispatch(EV.local_event(
                    EV.MANUAL_ORDER_RETIRED,
                    "MANUAL_ORDER_RETIRED 人工单已不在交易所挂单簿，账本行收敛为 GONE：%d 张 %s"
                    % (len(out), ",".join(out[:10])),
                    {"retired": out[:20], "amt": 0.0}))
            except Exception:                  # noqa: BLE001
                logger.debug("[账户] 人工单退休事件落库失败", exc_info=True)
        return out
    def _register_manual_orders(self, unknown, facts) -> List[str]:
        """把「交易所上有、账本里没有」的单登记成 `origin=MANUAL`。

        ★ 为什么 must 是 MANUAL 而不是 SYSTEM：
          `ledger_ids()` 只返回 SYSTEM，它就是全系统的归属判据。
          登记成 SYSTEM 等于把用户的单认成自己的 —— 系统从此会以主人的
          身份去撤它、改它。那比"看不见"危险得多（§13.2 裁决 C：
          用户的止损归用户，系统不碰）。

        ★ 为什么必须登记（而不是只 +1 计数）：
          一张真实的单占着真实保证金、真实名义额。账户模块号称"账户视角"，
          却看不见它，那么所有基于账户的估算都是错的 —— 而它不会报错。
        """
        snap = {}
        try:
            snap = self.mirror.snapshot() or {}
        except Exception:
            snap = {}
        by_cid = {}
        for o in (snap.get("orders") or ()):
            c = str(o.get("client_id") or o.get("cid") or "")
            if c:
                by_cid[c] = o
        out: List[str] = []
        for cid in (unknown or ()):
            o = by_cid.get(cid) or {}
            try:
                self.store.ledger_upsert(
                    cid,
                    origin=_ORIGIN_MANUAL,
                    purpose="人工",
                    thesis_id="",
                    symbol=str(o.get("symbol") or ""),
                    side=str(o.get("side") or ""),
                    otype=str(o.get("otype") or o.get("type") or ""),
                    qty=abs(float(o.get("qty") or 0.0)),
                    price=float(o.get("price") or 0.0),
                    stop_price=float(o.get("stop_price") or 0.0),
                    reduce_only=bool(int(o.get("reduce_only") or 0)),
                    status=str(o.get("status") or "NEW"),
                    ts=_now_ms(),
                    raw={"from": "drift_scan", "order": o})
                out.append(cid)
            except Exception:
                logger.debug("[账户] 登记外来单失败 %s", cid, exc_info=True)
        if out:
            logger.info("[账户] 已把 %d 张人工单纳管（origin=MANUAL，"
                        "归属判据不变）：%s", len(out), out[:5])
            try:
                self.dispatch(EV.local_event(
                    EV.ORDER_ADOPTED_MANUAL,
                    "ORDER_ADOPTED_MANUAL 交易所上有 %d 张未留痕单，已按人工单"
                    "登记进账户账本（撤销仍需要凭证）：%s"
                    % (len(out), out[:5]),
                    {"client_ids": out[:50], "amt": 0.0},
                    client_id=out[0] if out else ""))
            except Exception:
                logger.debug("[账户] 人工单纳管事件落库失败", exc_info=True)
        return out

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

    def on_stream_gap(self, detail: str = "") -> None:
        """推流断开：除了记 GAP 事件，还要让引擎强制全量对账。

        ★ `stream.py:189` 写着「断线期间的 ORDER_TRADE_UPDATE 不会补发」。
          所以断线等于「账本永久缺一段」，必须立刻对账追平 ——
          否则界面一切正常，而账面是旧的。
        """
        eng = getattr(self, "_engine", None)
        if eng is None:
            return
        try:
            eng.on_exchange_stream_gap(detail)
        except Exception:
            logger.warning("[账户] 通知引擎「断线需对账」失败", exc_info=True)

    def bind_engine(self, engine) -> None:
        """把交易引擎接上来，让推流成交**进账本**。

        ★ 2026-12-04：改造前 `ORDER_TRADE_UPDATE` 只喂了「账户流场」页面
          和 `order_ledger.status`，`trading/` 目录对它零引用 ——
          于是引擎只能靠 5 分钟全量对账才知道自己的单成交了。
          12-04 那次硬停（3h58m）的上游就是这个缺口。

        为什么用 `bind_engine` 而不是构造参数：
          `AccountService` 建得比 `engine` 早（main.py 里的顺序），
          构造期拿不到引擎；而且引擎可能为 None（纸面/失败降级），
          绑定期赋值天然允许「不绑」——不需要给构造参数编一个假默认值。
        """
        self._engine = engine
        if engine is not None:
            logger.warning("[账户] 已绑定交易引擎：推流成交会直接进账本")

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
            # ★ 转给交易引擎：这是「成交回报接进账本」的唯一通路。
            #   放在 dispatch 之后：先让人看见事件，再让账本跟上。
            eng = getattr(self, "_engine", None)
            if eng is not None:
                try:
                    eng.on_exchange_order_update(d)
                except Exception:
                    logger.warning("[账户] 转发成交给引擎失败", exc_info=True)
            self.mirror.apply_order_event(d)
            # ★★ 账本状态机闭合（2026-12-01 审查发现）：
            #   改造前 `order_ledger.status` 只在下单那一刻写一次，
            #   成交/撤单/过期全靠推流进来，却**没有任何代码回写**。
            #   于是账本里一张早就成交的单永远显示 `NEW` —— 回溯工具
            #   （`acct_trace.py`）会据此报出错误的生命周期，
            #   而「账本说活、交易所说没了」会让一致性判定的双源确认
            #   永远差一边。所以状态必须在这里跟着交易所走。
            #
            #   ★ 只对**账本里已存在**的行生效（store 用 UPDATE 不 INSERT）：
            #     外来单/手单的成就不该让我们凭空建一条 SYSTEM 行 ——
            #     归属是「我记不记得自己发过」，不是「我见过它成交」。
            self._writeback_order_status(o, cid)
            # ★★ T212（2026-12-10）：`working_orders`（看板/回溯读的那张表）
            #    以前只在 5 分钟周期对账时刷新 → 用户撤单/改单后本地视图
            #    最长 5 分钟还在说"这张单挂着"。推流里本来就带着最终状态，
            #    只是没人回写。这里与上面的 ledger 回写并列：同样只改已存在
            #    的行（外来单不入账），同样只做 UPDATE。
            self._writeback_working_order(o, cid)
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

    def _writeback_working_order(self, o: Dict[str, Any], cid: str) -> None:
        """把推流里的订单状态回写 `working_orders`（只改已有行）。

        ★ 与 `_writeback_order_status`（order_ledger）并列存在，不是重复：
          两张表回答不同的问题 —— ledger 是「我打算/已经做了什么」，
          working_orders 是「交易所上现在挂着什么」。用户撤单时两张都要变，
          少改一张就有一处视图在骗人。

        ★ 绝不抛：推流路径上任何异常都会影响成交回报与账户镜像，
          而这一行只是让看板早点收敛，代价不对等。
        """
        fn = getattr(self.store, "apply_order_status_event", None)
        if fn is None:
            return
        try:
            _st = str((o or {}).get("X") or "").upper()
            if not _st:
                return
            _filled = (o or {}).get("z")
            _avg = (o or {}).get("ap")
            _oid = str((o or {}).get("i") or "")
            _ts = int((o or {}).get("T") or 0)
            _hit = fn(str(cid or ""), _st,
                      executed_qty=(float(_filled) if _filled not in (None, "") else None),
                      avg_price=(float(_avg) if _avg not in (None, "") else None),
                      exchange_order_id=_oid, now_ms=_ts,
                      note="推流回写：交易所报 %s" % _st)
            if _hit:
                logger.debug("[账户] working_orders 已回写 %s → %s", cid[:24], _st)
        except Exception:
            logger.debug("[账户] working_orders 回写失败（忽略）", exc_info=True)

    def _writeback_order_status(self, o: Dict[str, Any], cid: str) -> None:
        """把推流里的订单状态回写到账本（只改状态，不动别的字段）。

        ★ 写失败必须 fail-open：账本是**观察**，观察坏了不该让广播链断掉。
          这里吞异常但不静默 —— 计一个数，供 `/api/account/state` 暴露。
        """
        if not cid:
            return
        status = str(o.get("X") or "").upper()      # 交易所口径的订单终态/中间态
        if not status:
            return
        try:
            self.store.ledger_set_status(cid, status,
                                         ts=int(o.get("T") or 0) or 0)
        except Exception:
            self.stats = getattr(self, "stats", {}) or {}
            self.stats["ledger_writeback_fail"] = \
                int(self.stats.get("ledger_writeback_fail", 0)) + 1
            logger.debug("[账户] 回写账本状态失败 %s=%s", cid, status,
                         exc_info=True)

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
                                         on_event=self.dispatch,
                                         on_gap=self.on_stream_gap)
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

    def position_view(self, symbol: str = "") -> Dict[str, Any]:
        """**同步**。交易所净持仓 + 它的证据（版本/新鲜度）。

        `symbol` 必须传（镜像存的是全账户所有品种，加总会串味）。

        ★ T211 立场反转的唯一读出口：决策侧「交易所现在有多少仓」
          只应该走这里，而不是读引擎内存里的 self.pos / adopted_pos。
          内存是「我打算做什么」的记录，交易所只有净持仓 ——
          把前者当后者用，就是用户那句「经不起我随意改单」的根。
        """
        return self.mirror.position_view(symbol)

    def loop_beat_ts(self) -> int:
        return self.mirror.loop_beat_ts()

    def is_stale(self) -> bool:
        return self.mirror.is_stale()

    def state(self) -> Dict[str, Any]:
        """给 Flask `/api/account/state` 与诊断用。"""
        snap = self.snapshot()
        stats = dict(self.mirror.stats() or {})
        # 本服务自己攒的计数（账本回写失败、漂移条数）并进 stats ——
        # 界面上「同步有没有跟上」必须能一眼看到，而不是只有翻了日志才知道
        for k, v in (getattr(self, "stats", None) or {}).items():
            stats[k] = v
        return {"snapshot": snap, "stats": stats,
                "gateway": dict(getattr(self, "_gw_stats", None) or {}),
                "guard": self.guard_status(),
                "stream_connected": bool(self.stream and self.stream.connected),
                "stream_reconnects": (self.stream.reconnects if self.stream else 0),
                "poller_rounds": self.poller.rounds}

    def guard_status(self) -> Dict[str, Any]:
        """无人值守闸的状态（硬停/临时限制）。

        ★ 为什么要接进账户页（2026-12-01 用户要求）：
          「硬停后的状态放在 web 端显眼的位置，让我能容易看到」。

          在此之前，硬停的唯一可见入口是 `/api/guard` 和飞书通知 ——
          而通知会滚走、`/api/guard` 要另外去敲。用户是**通过交易停摆
          才发现**自己被硬停的（当天实际发生），这不合逻辑：
          一个会停止整个系统的东西，必须出现在他每天看的那一页上。

        ★ 用 provider 注入而不是让 AccountService 认识 Guard：
          账户模块是「账户事实」的模块，Guard 是「决策闸」的模块。
          让前者 import 后者会把两个域焊在一起（分层退化的开始）。
          这里只接受一个**取快照的可调用对象**，与 `_gw_stats` 同一手法。

        ★ 任何异常都返回 `{"known": False}` 而不是抛：这一格的用途是
          「让我看见」，它自己坏掉不该把整个账户页打成 500。
        """
        fn = getattr(self, "guard_provider", None)
        if fn is None:
            return {"known": False}
        try:
            st = dict(fn() or {})
        except Exception:                                   # noqa: BLE001
            logger.debug("[账户] 读闸状态失败", exc_info=True)
            return {"known": False}
        st["known"] = True
        return st
