# -*- coding: utf-8 -*-
"""连赢影子拦截观测 —— **只记录，不拦截**（2026-12-09 用户裁定）。

来由：用户问「连赢两单之后，在第三单的执行链路上拦截一次，会不会把期望
跑正？」回测里方向对得上，但样本不够下注：

  baseline 74 笔，其中「连赢两单之后那一单」只有 10 笔（9 笔亏），
  条件期望 -0.6934R，拦掉后全体由 +0.1047R 抬到 +0.2294R；
  但 n=10、蒙特卡洛 p=0.048（卡在边界）、无法留出验证。
  新口径下更少：只有 4 次，4/4 全亏 —— 这个 n 连看都不用看。

所以先攒事件：**照常下单，只把「本应被拦」这件事记下来**，等攒够
约 30 次再回来判。两个好处：
  · 一条真实成交都不损失（用户要的是「先把各种路径跑通」）；
  · 判定用的是**真实成交**，不是回测口径的模拟。

为什么另开一个库
----------------
写 `data/streak_shadow.db`，不写进 `market_trade.db`。理由：这是纯观测，
不该碰记账库的 schema（那库「删了就说不清了」）；而且万一本模块有 bug，
最坏情况只是影子表写错，**不可能污染真实盈亏**。

事件怎么和真实成交对上
------------------------
`trades.thesis_id` 的格式是 kind + 竖线 + direction + 竖线 + bar_ts +
竖线 + price，kind 就在第一位。所以影子事件的 thesis_key 用同一套
kind/direction/bar_ts 三元组，事后按「thesis_id 以 thesis_key 前缀开头」
就能回填真实 pnl_net。前缀由事件自己的字段拼出来，不接受外部传入。

★ 不另算 R：R 需要合约面值 × 手数，本模块拿不到，硬算就是编造。
  这里只留 pnl_net（真实钱数）与 win/loss 符号，判定时按钱数比期望。

★ 当前生产状态（2026-12-09 实测）：break_support 在 pending_theses 里
  **0 行**，历史上从没真出过单 → 连赢数恒为 0 → 本模块天然惰性，
  第一次记录要等它真的连赢两单。这是预期行为，不是坏了。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: 判定「连赢几单」。用户口径是连赢两单后拦第三单。
NEED = 2

#: 影子库默认名（与区间库同目录）。
SHADOW_DB_NAME = "streak_shadow.db"
#: 记账库默认名（与区间库同目录）。
TRADE_DB_NAME = "market_trade.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS streak_shadow_events (
  thesis_key   TEXT PRIMARY KEY,
  created_ms   INTEGER NOT NULL,
  need         INTEGER NOT NULL,
  streak       INTEGER NOT NULL,
  kind         TEXT NOT NULL,
  direction    TEXT NOT NULL,
  bar_ts       INTEGER NOT NULL,
  order_price  REAL,
  stop_price   REAL,
  target_price REAL,
  risk_pts     REAL,
  entry_basis  TEXT NOT NULL,
  outcome      TEXT,
  pnl_net      REAL,
  settled_ms   INTEGER
)
"""


def kinds() -> Tuple[str, ...]:
    """本策略的 kind 白名单 —— 从 break_support 取，不在这里抄字符串。

    ★ 抄一遍就是造第二个事实源：那边改一个字，这边的连赢数会静默归零。
    """
    from . import break_support as BS
    return (BS.KIND, BS.KIND_MIRROR)


def parse_kind(thesis_id: Any) -> str:
    """从 thesis_id 里取 kind（第一段）。取不到返回空串。

    thesis_id 形如 kind|direction|bar_ts|price；老成交是空串（thesis_id
    是 2026-12-08 才加的），空串一律当作「不是本策略」。
    """
    s = str(thesis_id or "")
    return s.split("|", 1)[0] if s else ""


def thesis_key(kind: Any, direction: Any, bar_ts: Any) -> str:
    """影子事件与真实成交共用的三元组键。"""
    return "%s|%s|%d" % (str(kind or ""), str(direction or ""), int(bar_ts))


def _ensure(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)
    conn.commit()


def _ro(path: str) -> Optional[sqlite3.Connection]:
    """只读打开；文件不存在返回 None（观测不许把计划打掉）。"""
    if not path or not os.path.exists(path):
        return None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"),
                              uri=True, timeout=5.0)
        return con
    except Exception:
        return None


def closed_results(trade_db: str, limit: int = 400) -> List[Tuple[int, float, str]]:
    """最近的本策略**已平仓**成交，按平仓时间从旧到新：[(exit_ts, pnl_net, kind)]。

    ★ 只认 thesis_id 里 kind 命中白名单的单。老成交 thesis_id 为空 → 不认，
      宁可少算（连赢数偏低 → 少记事件）也不把别的策略算进来。
    """
    con = _ro(trade_db)
    if con is None:
        return []
    try:
        allow = set(kinds())
        rows = con.execute(
            "SELECT exit_ts, pnl_net, thesis_id FROM trades"
            " WHERE exit_ts IS NOT NULL AND pnl_net IS NOT NULL"
            " ORDER BY exit_ts DESC LIMIT ?", (int(limit),)).fetchall()
    except Exception:
        return []
    finally:
        con.close()
    # ★★ 2026-12-09（T196）：「数单」不「数行」。
    #
    #   `trades` 的一行是**一个 lot**，不是一个仓位（BOOK-1：同向加仓会
    #   追加 lot，不同价的两腿不能被压成均价）。一个仓位平仓时会逐腿各写
    #   一行，于是同一个决策变成 2~3 行。
    #
    #   原来这里一行一个结果 → 一次「连赢」决策被算成两次连赢，
    #   连胜数被放大，`need=2` 会过早触发。这正是本任务要找的那类错误：
    #   把行数当成了单数。
    #
    #   按 `thesis_id` 归并成一个仓位：盈亏求和、平仓时刻取最晚。
    #   `thesis_id` 为空的行**不合并**（证明不了是同一笔），各自算一个结果 ——
    #   宁可多算一个结果，也不要把两笔不相干的仓合并成一个。
    grouped: dict = {}
    for _i, (exit_ts, pnl, tid) in enumerate(rows):
        k = parse_kind(tid)
        if k not in allow:
            continue
        _tid = str(tid or "")
        key = ("t", _tid) if _tid else ("r", _i)
        acc = grouped.get(key)
        if acc is None:
            grouped[key] = [int(exit_ts), float(pnl), k]
        else:
            acc[0] = max(acc[0], int(exit_ts))
            acc[1] += float(pnl)
    out = [(ts, pnl, k) for (ts, pnl, k) in grouped.values()]
    out.sort(key=lambda r: r[0])        # 旧 -> 新，连赢数是「尾部连续」
    return out


def streak_of(results: Sequence[Tuple[int, float, str]], need: int = NEED,
              kind: Optional[str] = None) -> Dict[str, Any]:
    """尾部连续「赢」的笔数。传 kind 就只看那一种。

    赢 = pnl_net > 0（真实钱数，不是 R）。平局/亏损都会中断连赢 ——
    用户说的是「连赢两单」，0 收益不该被算成赢。
    """
    seq = [r for r in results if kind is None or r[2] == kind]
    n = 0
    for _, pnl, _k in reversed(seq):
        if pnl > 0:
            n += 1
        else:
            break
    return {"streak": n, "ready": n >= int(need), "n": len(seq)}


def should_record(results, need: int = NEED) -> Dict[str, Any]:
    """要不要记事件：整体连赢达标，或**任一方向**达标。

    两个方向合并统计是主口径（用户说的是「策略连赢」）；分开统计只为
    事后能回答「拦截是不是只对某一个方向有用」，不改变记录条件。
    """
    overall = streak_of(results, need)
    per = dict((k, streak_of(results, need, kind=k)) for k in kinds())
    hit = overall["ready"] or any(v["ready"] for v in per.values())
    return {"record": hit, "overall": overall, "by_kind": per}


def _plan_fields(pl: Any) -> Dict[str, Any]:
    """从 Plan 里抽出观测需要的字段。缺字段一律兜底，绝不抛。"""
    ev = getattr(pl, "evidence", None) or {}
    pp = ev.get("price_plan") if isinstance(ev, dict) else None
    risk = None
    try:
        risk = float(getattr(pp, "stop_distance"))
    except Exception:
        try:
            risk = abs(float(getattr(pl, "stop_price"))
                       - float(getattr(pl, "order_price")));
        except Exception:
            risk = None
    return {
        "kind": str(getattr(pl, "kind", "") or ""),
        "direction": str(getattr(pl, "direction", "") or ""),
        "bar_ts": int(getattr(pl, "bar_ts", 0) or 0),
        "order_price": _f(getattr(pl, "order_price", None)),
        "stop_price": _f(getattr(pl, "stop_price", None)),
        "target_price": _f(getattr(pl, "target_price", None)),
        "risk_pts": risk,
        "entry_basis": str(ev.get("pricing") or "break_support")
                        if isinstance(ev, dict) else "break_support",
    }


def _f(v: Any) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except Exception:
        return None


def observe(plans: Sequence[Any], trade_db: str, shadow_db: str,
            now_ms: int, need: int = NEED) -> Dict[str, Any]:
    """把「本应被拦」的计划记进影子库。**不改任何计划，不阻断下单。**

    返回摘要，供日志/看板用。任何异常都由调用方兜住（这里尽量不抛）。
    """
    res = {"events": 0, "added": 0, "backfilled": 0, "streak": 0,
           "plans": len(plans or ())}
    if not shadow_db:
        return res
    try:
        results = closed_results(trade_db)
        st = should_record(results, need)
        res["streak"] = st["overall"]["streak"]
        con = sqlite3.connect(shadow_db, timeout=10.0)
        try:
            _ensure(con)
            if st["record"] and plans:
                for pl in plans:
                    f = _plan_fields(pl)
                    if not f["kind"] or not f["bar_ts"]:
                        continue
                    key = thesis_key(f["kind"], f["direction"], f["bar_ts"])
                    cur = con.execute(
                        "INSERT OR IGNORE INTO streak_shadow_events"
                        " (thesis_key, created_ms, need, streak, kind,"
                        "  direction, bar_ts, order_price, stop_price,"
                        "  target_price, risk_pts, entry_basis)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (key, int(now_ms), int(need),
                         int(st["overall"]["streak"]), f["kind"],
                         f["direction"], f["bar_ts"], f["order_price"],
                         f["stop_price"], f["target_price"],
                         f["risk_pts"], f["entry_basis"]))
                    if cur.rowcount:
                        res["added"] += 1
                    res["events"] += 1
            con.commit()
            res["backfilled"] = _backfill_with(con, trade_db, now_ms)
        finally:
            con.close()
    except Exception as e:                 # 观测失败绝不许影响出单
        res["error"] = str(e)[:160]
    return res


def _backfill_with(shadow: sqlite3.Connection, trade_db: str,
                   now_ms: int) -> int:
    """把已平仓的真实结果回填到还没结论的影子事件上。返回回填条数。

    ★ 前缀由事件自己的字段拼出，不接受外部传入，避免拼出错误匹配。
    """
    pend = shadow.execute(
        "SELECT thesis_key FROM streak_shadow_events"
        " WHERE outcome IS NULL LIMIT 200").fetchall()
    if not pend:
        return 0
    con = _ro(trade_db)
    if con is None:
        return 0
    done = 0
    try:
        for (key,) in pend:
            row = con.execute(
                "SELECT pnl_net FROM trades"
                " WHERE thesis_id LIKE ? AND exit_ts IS NOT NULL"
                "   AND pnl_net IS NOT NULL"
                " ORDER BY exit_ts DESC LIMIT 1", (key + "|%",)).fetchone()
            if row is None:
                continue
            pnl = float(row[0])
            shadow.execute(
                "UPDATE streak_shadow_events SET outcome=?, pnl_net=?,"
                " settled_ms=? WHERE thesis_key=?",
                ("win" if pnl > 0 else "loss", pnl, int(now_ms), key))
            done += 1
        shadow.commit()
    finally:
        con.close()
    return done


def backfill(trade_db: str, shadow_db: str, now_ms: int) -> int:
    """单独跑回填（报告工具用）。"""
    if not shadow_db or not os.path.exists(shadow_db):
        return 0
    con = sqlite3.connect(shadow_db, timeout=10.0)
    try:
        _ensure(con)
        return _backfill_with(con, trade_db, now_ms)
    finally:
        con.close()


def report(shadow_db: str, min_n: int = 30) -> Dict[str, Any]:
    """判定工具：够不够下结论。

    输出三块：
      · total/unsettled —— 攒了多少、还有多少没结论
      · intercepted —— 被记下来的那些（若真拦，会损失的单）
      · verdict —— n 够不够，够了再看钱数期望是否显著为负
    """
    res: Dict[str, Any] = {"total": 0, "unsettled": 0,
                           "intercepted": {}, "verdict": ""}
    if not shadow_db or not os.path.exists(shadow_db):
        res["verdict"] = "影子库还不存在：一次都没记到"
        return res
    con = sqlite3.connect(shadow_db, timeout=10.0)
    try:
        _ensure(con)
        res["total"] = con.execute(
            "SELECT count(*) FROM streak_shadow_events").fetchone()[0]
        res["unsettled"] = con.execute(
            "SELECT count(*) FROM streak_shadow_events"
            " WHERE outcome IS NULL").fetchone()[0]
        rows = con.execute(
            "SELECT outcome, pnl_net FROM streak_shadow_events"
            " WHERE outcome IS NOT NULL").fetchall()
    finally:
        con.close()
    n = len(rows)
    wins = sum(1 for o, _p in rows if o == "win")
    pnls = [float(p) for _o, p in rows]
    mean_pnl = (sum(pnls) / n) if n else 0.0
    res["intercepted"] = {"n": n, "wins": wins,
                          "win_rate": (wins / float(n)) if n else 0.0,
                          "mean_pnl": mean_pnl}
    if n < int(min_n):
        res["verdict"] = ("攒到 %d / %d 次，还不够结论（用户裁定阈值 %d）"
                          % (n, int(min_n), int(min_n)))
    elif mean_pnl < 0:
        res["verdict"] = ("%d 次，真实期望 %.2f/单 为负 —— 拦截方向得到支持，"
                          "可以进下一步做真拦截的 A/B" % (n, mean_pnl))
    else:
        res["verdict"] = ("%d 次，真实期望 %+.2f/单 **不为负** —— 拦截不成立，"
                          "应当放弃这条规则" % (n, mean_pnl))
    return res
