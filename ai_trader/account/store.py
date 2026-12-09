"""账户事件的落库与查询。

## 为什么账户事件要单独一个库文件

它有自己的生命周期：随时可删、可重建、可整表导出。
`market_trade.db` 里是**记账**（真实盈亏、成交、决策），删了就说不清了；
`account_events` 里是**观察记录**（账户上发生过什么），它的价值在于
「事后能回放」。两种数据的保留策略完全不同，混在一张库里会互相绑架。

## seq 就是主键，不是自己数的计数器

`seq` 直接用 `AUTOINCREMENT` 主键。这样有三件事同时成立：
1. 全局单调（前端查空洞只需要比较相邻两条）
2. 重启后接着涨（不会跳回 1，前端不会误判 GAP）
3. **只有一处产生**（不许再有一个 `self._seq += 1` 的平行计数器）

第 3 条是关键：两个计数器一定会错位，而错位产生的是**假空洞** ——
前端会插一条假的红色 `[GAP]`，人会开始不信这个界面。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from dataclasses import replace
from typing import Any, Dict, List, Optional, Set

from . import events as EV

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS account_events (
    seq       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        INTEGER NOT NULL,
    kind      TEXT NOT NULL,
    client_id TEXT NOT NULL DEFAULT '',
    reason    TEXT NOT NULL DEFAULT '',
    text      TEXT NOT NULL DEFAULT '',
    payload   TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_acct_ev_ts   ON account_events(ts);
CREATE INDEX IF NOT EXISTS idx_acct_ev_kind ON account_events(kind, ts);

-- 我方挂单的权威登记簿。第 1 期先建表并按需写入；第 3 期接管归属判定。
CREATE TABLE IF NOT EXISTS order_ledger (
    client_id   TEXT PRIMARY KEY,
    origin      TEXT NOT NULL,              -- SYSTEM / MANUAL
    purpose     TEXT NOT NULL DEFAULT '',
    thesis_id   TEXT NOT NULL DEFAULT '',
    symbol      TEXT NOT NULL DEFAULT '',
    side        TEXT NOT NULL DEFAULT '',
    otype       TEXT NOT NULL DEFAULT '',
    qty         REAL NOT NULL DEFAULT 0,
    price       REAL NOT NULL DEFAULT 0,
    stop_price  REAL NOT NULL DEFAULT 0,
    reduce_only INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT '',
    created_ts  INTEGER NOT NULL DEFAULT 0,
    observed_ts INTEGER NOT NULL DEFAULT 0,
    updated_ts  INTEGER NOT NULL DEFAULT 0,
    raw_json    TEXT NOT NULL DEFAULT ''
);

-- 操作意图/结果双行。第 3 期 OrderGateway 用。
CREATE TABLE IF NOT EXISTS order_ops (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL,
    stage     TEXT NOT NULL,                -- PENDING / OK / FAILED
    action    TEXT NOT NULL,
    client_id TEXT NOT NULL DEFAULT '',
    ts        INTEGER NOT NULL,
    detail    TEXT NOT NULL DEFAULT '',
    raw       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ops_intent ON order_ops(intent_id);
"""


class AccountStore:
    """`account_events` / `order_ledger` / `order_ops` 的唯一读写点。"""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------ 事件

    def append(self, ev: EV.AccountEvent) -> EV.AccountEvent:
        """写一条事件，返回**带真实 seq** 的那一条。

        调用方必须用返回值（而不是自己那份），否则 seq 永远是 0，
        前端会看到一条永远的空洞。
        """
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO account_events (ts, kind, client_id, reason, text, payload)"
                " VALUES (?,?,?,?,?,?)",
                (int(ev.ts or 0), ev.kind, ev.client_id or "", ev.reason or "",
                 ev.text or "", json.dumps(ev.payload or {}, ensure_ascii=False)))
            self._conn.commit()
            seq = int(cur.lastrowid or 0)
        return replace(ev, seq=seq)

    @staticmethod
    def _row_to_dict(r: Any) -> Dict[str, Any]:
        try:
            payload = json.loads(r[6] or "{}")
        except Exception:
            payload = {}
        return {"seq": int(r[0]), "ts": int(r[1]), "kind": r[2],
                "client_id": r[3], "reason": r[4], "text": r[5],
                "payload": payload}

    def recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, ts, kind, client_id, reason, text, payload"
                " FROM account_events ORDER BY seq DESC LIMIT ?",
                (int(limit),)).fetchall()
        return [self._row_to_dict(r) for r in reversed(rows)]

    def max_seq(self) -> int:
        with self._lock:
            r = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM account_events").fetchone()
        return int((r or [0])[0] or 0)

    def since(self, seq: int, limit: int = 500) -> List[Dict[str, Any]]:
        """取 seq 之后的事件（回溯 / 补空洞用）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, ts, kind, client_id, reason, text, payload"
                " FROM account_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (int(seq), int(limit))).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def search(self, q: str, limit: int = 200) -> List[Dict[str, Any]]:
        """证据带的搜索。按 kind / client_id / text 模糊匹配。"""
        like = "%%%s%%" % (q or "")
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, ts, kind, client_id, reason, text, payload"
                " FROM account_events"
                " WHERE kind LIKE ? OR client_id LIKE ? OR text LIKE ?"
                " ORDER BY seq DESC LIMIT ?",
                (like, like, like, int(limit))).fetchall()
        return [self._row_to_dict(r) for r in rows]

    # ------------------------------------------------------------ 账本

    def ledger_ids(self) -> Set[str]:
        """我方发过的所有 client_id（归属判定的权威来源）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT client_id FROM order_ledger WHERE origin='SYSTEM'"
            ).fetchall()
        return {str(r[0]) for r in rows if r[0]}

    def ledger_row(self, client_id: str) -> Dict[str, Any]:
        """一张单的账本记录（没有则返回 `{}`，不抛）。

        ★ 返回 `{}` 而不是 None：一致性判定里「账本里没有」是一个**正常分支**
          （外来单/手单），调用方不该为它写 None 检查。
        """
        if not client_id:
            return {}
        with self._lock:
            r = self._conn.execute(
                "SELECT client_id, origin, purpose, thesis_id, symbol, side,"
                " otype, qty, price, stop_price, reduce_only, status,"
                " created_ts, observed_ts, updated_ts"
                " FROM order_ledger WHERE client_id=?", (str(client_id),)
            ).fetchone()
        if not r:
            return {}
        return {"client_id": r[0], "origin": r[1], "purpose": r[2],
                "thesis_id": r[3], "symbol": r[4], "side": r[5],
                "otype": r[6], "qty": float(r[7] or 0.0),
                "price": float(r[8] or 0.0), "stop_price": float(r[9] or 0.0),
                "reduce_only": bool(r[10]), "status": r[11],
                "created_ts": int(r[12] or 0), "observed_ts": int(r[13] or 0),
                "updated_ts": int(r[14] or 0)}

    def ledger_view(self, limit: int = 500) -> Dict[str, Dict[str, Any]]:
        """账本的轻量视图：`client_id -> {status, thesis_id, side, reduce_only, origin}`。

        一致性判定只需要这几个字段，不必整行取（回写状态时也不该连带改别的）。

        ★ `origin` 必须在里面（2026-12-01 自测抓到）：撤单红线要判
          「这张单是不是我方的」——少了 origin，网关就会把我方单当成
          人工单，于是**撤自己的单也会被凭证闸拦死**。那种误拦比漏拦更糟：
          撤不掉就腾不出保证金、也平不掉仓。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT client_id, status, thesis_id, side, reduce_only, origin"
                " FROM order_ledger ORDER BY updated_ts DESC LIMIT ?",
                (int(limit),)).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            out[str(r[0])] = {"status": str(r[1] or ""),
                              "thesis_id": str(r[2] or ""),
                              "side": str(r[3] or ""),
                              "reduce_only": bool(r[4]),
                              "origin": str(r[5] or "")}
        return out

    def ledger_alive_view(self, limit: int = 4000) -> Dict[str, Dict[str, Any]]:
        """账本里**自称活着**的全部单（NEW / PARTIALLY_FILLED / SENT）。

        ★ 为什么必须单开一个方法，而不是复用 `ledger_view`（2026-12-09 T213）：
          `ledger_view` 是「最近 500 行」的时间窗视图，给一致性判定做轻量查询用。
          但漂移扫描拿它当「账本全貌」是**错的**：实测生产账本 1134 行、
          154 张自称活着的人工单里有 **150 张落在 500 名之外** —— 扫描
          根本看不见它们，于是它们永远不会被发现、也永远不会被退休。
          一个为了省内存的 LIMIT 静默地把正确性截断了。

        ★ 为什么按 status 过滤而不是放大 limit：活单天然是有界的（正常只有几张
          到几十张），而历史行会无限增长（1134 且每天 +N）。按状态取才是
          「要什么取什么」，limit 只是最后的保险丝。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT client_id, status, thesis_id, side, reduce_only, origin"
                " FROM order_ledger WHERE UPPER(status) IN"
                " ('SENDING','NEW','PARTIALLY_FILLED')"
                " ORDER BY updated_ts DESC LIMIT ?", (int(limit),)).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            out[str(r[0])] = {"status": str(r[1] or ""),
                              "thesis_id": str(r[2] or ""),
                              "side": str(r[3] or ""),
                              "reduce_only": bool(r[4]),
                              "origin": str(r[5] or "")}
        return out
    def ledger_set_status(self, client_id: str, status: str, *,
                          ts: int = 0) -> bool:
        """只改状态的窄口子（成交/撤单/过期回写用）。

        ★ 为什么单开一个方法而不是复用 `ledger_upsert`：
          upsert 会把 qty/price 等字段一起覆盖。成交回写只带一个状态，
          若走 upsert，那些没传的字段会被写成 0/空 —— 账本里的
          「这张单多大、什么价」就被一次状态更新抹掉了。

        ★ 只对**已存在的行**生效（UPDATE 不插入）：账本里没有的 id
          （外来单/手单）不该因为我们观察到一个成交就凭空建一条 SYSTEM 行。
          归属是「我记不记得自己发过」，不是「我见过它成交」。
        """
        if not client_id or not status:
            return False
        with self._lock:
            cur = self._conn.execute(
                "UPDATE order_ledger SET status=?, updated_ts=?"
                " WHERE client_id=?",
                # ★ 统一大写落库（2026-12-06）：账本里同时存在 FILLED 与
                #   filled、REJECTED 与 rejected —— 同一个事实两种写法，
                #   任何按字符串精确比较的地方都会漏掉一半。
                (str(status or "").upper(),
                 int(ts or 0) or int(time.time() * 1000), str(client_id)))
            self._conn.commit()
            return int(cur.rowcount or 0) > 0

    def ledger_unsettled(self, limit: int = 200) -> List[Dict[str, Any]]:
        """账本里**还自称活着**的单（SENDING / NEW / PARTIALLY_FILLED）。

        ★ 2026-12-06（T158）：这个查询存在的唯一理由是发现
          「账本说活、交易所说没了」。

          实测事故：AI-SLP-1796449815341 在交易所侧已经
          algoStatus=CANCELED（14:37:44 撤销），而 order_ledger 一直到
          第二天上午还显示 NEW，持续近 17 小时。

          为什么之前发现不了：
            · 账本状态只有**推流**会回写（service._writeback_order_status）；
            · algo 条件单撤销**不保证**发 ORDER_TRADE_UPDATE；
            · trading 侧的对账只看自己那份 working_orders，
              order_ledger 完全在它的视野外。
          于是"谁都不看"—— 而项目里已经吃过一次这个亏
          （第 9 类：计数但没人看 = 没有计数）。

        ★ 只取 SYSTEM：外来单不该被我们改写状态。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT client_id, origin, purpose, side, otype, qty, price,"
                " stop_price, reduce_only, status, created_ts, updated_ts"
                " FROM order_ledger"
                # ★ 用 UPPER(status) 比较，不是裸比较：账本里历史遗留了
                #   小写状态（filled / rejected），而**同一个事实两种写法**
                #   会让任何精确比较漏掉一半。写入侧已统一转大写
                #   （见 ledger_upsert / ledger_set_status），这里再兜一层，
                #   免得老数据被漏扫。
                " WHERE origin='SYSTEM' AND UPPER(status) IN"
                " ('SENDING','NEW','PARTIALLY_FILLED')"
                " ORDER BY updated_ts ASC LIMIT ?", (int(limit),)
            ).fetchall()
        out = []
        for r in rows:
            out.append({"client_id": r[0], "origin": r[1], "purpose": r[2],
                        "side": r[3], "otype": r[4], "qty": float(r[5] or 0.0),
                        "price": float(r[6] or 0.0),
                        "stop_price": float(r[7] or 0.0),
                        "reduce_only": bool(r[8]), "status": r[9],
                        "created_ts": int(r[10] or 0),
                        "updated_ts": int(r[11] or 0)})
        return out

    def ledger_upsert(self, client_id: str, *, origin: str = "SYSTEM",
                      purpose: str = "", thesis_id: str = "", symbol: str = "",
                      side: str = "", otype: str = "", qty: float = 0.0,
                      price: float = 0.0, stop_price: float = 0.0,
                      reduce_only: bool = False, status: str = "",
                      ts: int = 0, raw: Optional[dict] = None) -> None:
        if not client_id:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO order_ledger (client_id, origin, purpose, thesis_id,"
                " symbol, side, otype, qty, price, stop_price, reduce_only,"
                " status, created_ts, observed_ts, updated_ts, raw_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(client_id) DO UPDATE SET"
                "   status=excluded.status, qty=excluded.qty,"
                "   price=excluded.price, updated_ts=excluded.updated_ts",
                (client_id, origin, purpose, thesis_id, symbol, side, otype,
                 float(qty or 0), float(price or 0), float(stop_price or 0),
                 # ★ 统一大写落库（2026-12-06）：账本里同时存在 FILLED 与
                 #   filled、REJECTED 与 rejected —— 同一个事实两种写法，
                 #   任何按字符串精确比较的地方都会漏掉一半。
                 1 if reduce_only else 0, str(status or "").upper(),
                 int(ts or 0),
                 int(ts or 0) if origin == "MANUAL" else 0, int(ts or 0),
                 json.dumps(raw or {}, ensure_ascii=False)))
            self._conn.commit()

    # ------------------------------------------------------------ 操作流水

    def op(self, intent_id: str, stage: str, action: str,
           client_id: str = "", ts: int = 0, detail: str = "",
           raw: Optional[dict] = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO order_ops (intent_id, stage, action, client_id,"
                " ts, detail, raw) VALUES (?,?,?,?,?,?,?)",
                (intent_id, stage, action, client_id or "", int(ts or 0),
                 detail or "", json.dumps(raw or {}, ensure_ascii=False)))
            self._conn.commit()
