"""账本终态核对：把「账本说活、交易所说没了」这件事变成一条可见的差异。

## 为什么需要它（2026-12-06，T158）

生产实测：AI-SLP-1796449815341 在交易所侧已经
algoStatus=CANCELED（algoId=3000002500005544，14:37:44 撤销），
而 order_ledger 一直到第二天上午还显示 NEW —— **持续近 17 小时**。

根因不是某一行写错，而是**没有任何人负责核对**：

| 链路 | 管什么 | 为什么漏掉这张单 |
|---|---|---|
| 推流回写（service） | ORDER_TRADE_UPDATE 里的状态 | algo 条件单撤销**不保证**发这条推流 |
| trading 侧对账 | 自己那份 working_orders | order_ledger 完全在它视野外 |
| 网关 | 我们主动撤单时改状态 | 这张单是**交易所/别人**撤的 |
| _resolve_vanished | 本地记着挂着、交易所查不到 | 本地 trading 账里早就没这张单了 |

四条链路各管一段，交界处这张单谁都不管。这正是仓库里记录的第 2 类
「按 id 查回来的不一定是当前那一个」与第 9 类「计数但没人看 = 没有计数」
的合体。

## 它做什么

周期性把 order_ledger 里**还自称活着**（SENDING / NEW /
PARTIALLY_FILLED）的单拿去交易所查真实终态，查清就回写账本。

## 三条不许越的线

1. **查不清就不改**。「查不到」不等于「已撤销」—— 把不知道写成已撤销，
   会让一张可能已经成交的单从此消失，账面上凭空少一笔真实平仓。
   这条 engine._resolve_vanished 已经写死过，这里照抄。
2. **只查 SYSTEM**。外来单/手单（aos_ 前缀）不该被我们改写状态。
3. **核对失败不许影响主循环**。它是观察，观察坏了不该让交易停摆；
   但必须计数并留痕，否则又是一个「沉默的失效」。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, List

logger = logging.getLogger(__name__)

#: 只回写这几类终态。中间态（NEW / PARTIALLY_FILLED）不回写 ——
#: 写回去等于用一次查询把「刚下的单」钉成「还挂着」，没有意义。
FINAL_STATES = ("FILLED", "CANCELED", "EXPIRED", "REJECTED")

#: 同一张单两次核对之间至少隔这么久，避免 3 秒一轮把接口打爆。
RECHECK_INTERVAL_MS = 60 * 1000


class LedgerSettler:
    """把账本里自称活着的单，逐张向交易所要一个真实终态。"""

    def __init__(self, store: Any, ex: Any,
                 interval_ms: int = RECHECK_INTERVAL_MS,
                 limit: int = 200,
                 on_diff: Callable[[Dict[str, Any]], None] = None) -> None:
        self.store = store
        self.ex = ex
        self._interval_ms = int(interval_ms)
        self._limit = int(limit)
        self._on_diff = on_diff
        #: client_id -> 上次核对时间（ms）
        self._last_check: Dict[str, int] = {}
        self.stats = {"checked": 0, "settled": 0, "unknown": 0,
                      "failed": 0, "diff": 0}

    def _due(self, cid: str, now: int) -> bool:
        last = int(self._last_check.get(cid, 0) or 0)
        return (now - last) >= self._interval_ms

    async def tick(self, now_ms: int = 0) -> List[Dict[str, Any]]:
        """跑一轮。返回本轮**查清并回写**的差异列表（便于测试断言）。"""
        now = int(now_ms or time.time() * 1000)
        store = self.store
        ex = self.ex
        if store is None or ex is None:
            return []
        fn = getattr(store, "ledger_unsettled", None)
        if fn is None:
            return []
        try:
            rows = fn(self._limit) or []
        except Exception as e:                       # noqa: BLE001
            logger.warning("[账本核对] 读未结账单失败：%s", e)
            self.stats["failed"] = int(self.stats.get("failed", 0)) + 1
            return []

        diffs: List[Dict[str, Any]] = []
        for row in rows:
            cid = str(row.get("client_id") or "")
            if not cid:
                continue
            # ★ 同一张单两次核对之间必须隔开：3 秒一轮，账本里几十张未结单
            #   会把这个接口打成限频。
            if not self._due(cid, now):
                continue
            self._last_check[cid] = now
            self.stats["checked"] = int(self.stats.get("checked", 0)) + 1
            try:
                cur = await ex.query_order(client_id=cid)
            except Exception as e:                   # noqa: BLE001
                logger.debug("[账本核对] 查 %s 失败：%s", cid, e)
                self.stats["failed"] = int(self.stats.get("failed", 0)) + 1
                continue
            if cur is None:
                # ★ 查不清就**不改**。这条比什么都重要，见模块 docstring。
                self.stats["unknown"] = int(self.stats.get("unknown", 0)) + 1
                continue
            st = str(getattr(cur, "status", "") or "").upper()
            if st not in FINAL_STATES:
                continue                             # 还是中间态，账本没说错
            old = str(row.get("status") or "")
            try:
                ok = store.ledger_set_status(cid, st, ts=now)
            except Exception as e:                   # noqa: BLE001
                logger.warning("[账本核对] 回写 %s=%s 失败：%s", cid, st, e)
                self.stats["failed"] = int(self.stats.get("failed", 0)) + 1
                continue
            if not ok:
                # 账本里没有这一行（UPDATE 不 INSERT）—— 不该发生，
                # 因为我们是**从账本里读出来**再查的。留痕备查。
                logger.debug("[账本核对] %s 回写未命中任何行", cid)
                continue
            self.stats["settled"] = int(self.stats.get("settled", 0)) + 1
            d = {"client_id": cid, "old_status": old, "new_status": st,
                 "side": row.get("side"), "otype": row.get("otype"),
                 "qty": row.get("qty"), "stop_price": row.get("stop_price")}
            diffs.append(d)
            self.stats["diff"] = int(self.stats.get("diff", 0)) + 1
            logger.warning(
                "[账本核对] ★ 账本说 %s 还是 %s，交易所说已经 %s"
                "（%s %s qty=%s 触发=%s）—— 已回写",
                cid, old or "?", st, d["side"], d["otype"], d["qty"],
                d["stop_price"])
            if self._on_diff is not None:
                try:
                    self._on_diff(d)
                except Exception:                    # noqa: BLE001
                    logger.debug("[账本核对] 差异回调失败", exc_info=True)
        return diffs
