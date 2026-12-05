# -*- coding: utf-8 -*-
"""出场归因审计：close_reason 写的那个原因，能不能用「持仓期间的真实价格路径」证明。

## 为什么要有这个工具

生产 trade id=92（2026-12-05 10:12）：
    short 0.021 @ 44622.88，止损 45288.00，止盈 44109.46
    10:15:06 以 44800.00 市价平仓，净 -4.38U
    close_reason = 挂单策略出场（target）

「target」意味着价格到过 44109.46（空头要往下走）。但持仓只活了 174 秒
（10:12:12 -> 10:15:06），而 5m K 线显示这段时间的**最低价是 43788.8**，
从没到过 44109.46。真正到过 44109 以下的是**成交之前**那一段
（10:00~10:05，15m 那根最低 43124.8）。

也就是说：出场判定看的是「成交那根 15m 的完整 OHLC」，而挂单是**盘中成交**的，
这根 K 线里成交之前的那段行情，这笔仓根本没经历过。于是状态机用一段
持仓前的价格宣布「打到止盈」，再用当时的市价（44800）平掉 —— 一笔本该
+10.4U 的单被记成 -4.38U，而账本上写的原因是 target。

## 这个工具判什么

对每笔已平仓交易，只看**有价格锚**的标签（target / stop）：

    target 标签  空头要求持仓期间 某根 5m 的 low <= target_price
                 多头要求 某根 5m 的 high >= target_price
    stop   标签  镜像（空头看 high >= stop，多头看 low <= stop）

若持仓期间（entry_ts ~ exit_ts，按重叠取的 5m K）**没有任何一根**满足，
那就是标签与价格路径矛盾 —— 原因只能来自持仓前的行情（lookback），
或者来自别的规则冒用了这个标签。

★ 判定只用「重叠的 5m 全部不满足」这一**最强**形式：连成交那根 5m 都不满足。
  这样不会把「成交那根里前半段没穿过、后半段穿过」误判成矛盾。

★ 不做的事：不判断「该不该平」，不重算收益。这里只回答一个问题 ——
  **账本上写的原因，是不是这笔仓真实经历过的价格能解释的。**

## 用法

    python tools/diag_exit_attribution.py                        # 最近 60 天
    python tools/diag_exit_attribution.py --days 180
    python tools/diag_exit_attribution.py --trade-db data/market_trade.db --bar-db data/market.db

只读。
"""
from __future__ import annotations

import argparse
import os
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 标签片段 -> 用哪个价格当锚。
LABEL_TARGET = "（target）"
LABEL_STOP = "（stop）"

CONFIRMED = "CONFIRMED"            # 持仓期间价格确实到过锚点
CONTRADICTED = "CONTRADICTED"      # 持仓期间从没到过锚点 -> 标签与路径矛盾
NO_ANCHOR = "NO_ANCHOR"            # 没有锚价（对账接管/补记），不参与判定
NO_BARS = "NO_BARS"                # 缺 K 线，无法判定（**不当作通过**）


def label_of(close_reason):
    """从 close_reason 里取判定标签。返回 (label, anchor_kind) 或 (None, None)。"""
    reason = str(close_reason or "")
    if LABEL_TARGET in reason:
        return "target", "target"
    if LABEL_STOP in reason:
        return "stop", "stop"
    return None, None


def _f(v):
    try:
        return float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0


def label_gap_u(trade, anchor):
    """标签兑现 vs 实际成交的金额差（U）。正数 = 标签比现实乐观。

    空头：本应平在 anchor（低于成交价才赚）-> 差额 (exit - anchor) x qty
    多头：本应平在 anchor（高于成交价才赚）-> 差额 (anchor - exit) x qty
    """
    qty = _f(trade.get("qty"))
    exit_price = _f(trade.get("exit_price"))
    anchor = _f(anchor)
    if qty <= 0 or exit_price <= 0 or anchor <= 0:
        return 0.0
    if str(trade.get("side")) == "short":
        return (exit_price - anchor) * qty
    return (anchor - exit_price) * qty


def touched(bars, lo_ts, hi_ts, anchor, side, label):
    """持仓期间有没有一根 K 线碰到锚点。

    Args:
        bars: 可迭代的 (open_time, o, h, l, c, interval_ms)，**越细越好**（1m）。
        lo_ts: 持仓开始（成交时刻，毫秒）。
        hi_ts: 持仓结束（平仓时刻，毫秒）。

    Returns:
        (hit, n_overlap)：hit 为 True/False；n_overlap=0 表示窗口内没有 K 线
        （调用方必须把它当成**判不了**，不能当成「没碰过」）。

    ★★ 只认 «open_time >= lo_ts» 的 K 线，**跨越成交时刻的那根不算**。
    这是本工具的判定命门，写错就会把 bug 判成「没问题」：

    id=92 那笔的 5m 成交根（02:10~02:15）low=43788.8 ≤ target 44109.46，
    看上去「目标价确实到过」。但 1m 数据显示 43788.8 出现在 **02:10 那一分钟**，
    而成交是 02:12:12 —— 那段行情发生在建仓**之前**，这笔仓从没经历过。
    持仓期间（02:12:12~02:15:06）最低只有 44496.3。

    既然一根 K 线跨越了成交时刻，就没法用它的极值证明「建仓后到过」——
    宁可判不了，也不能拿它当证据。
    """
    n = 0
    hit = False
    for row in bars:
        open_time = int(row[0])
        iv = int(row[5]) if len(row) > 5 else 60000
        if open_time >= hi_ts or open_time + iv <= lo_ts or open_time < lo_ts:
            continue                      # 不重叠，或跨越成交时刻（不能当证据）
        n += 1
        high, low = _f(row[2]), _f(row[3])
        if label == "target":
            # 止盈：空头等价格跌到锚点以下，多头等涨到锚点以上
            hit = hit or (low <= anchor if side == "short" else high >= anchor)
        else:
            # 止损：空头等价格涨到锚点以上，多头等跌到锚点以下
            hit = hit or (high >= anchor if side == "short" else low <= anchor)
    return hit, n


def audit(trades, bars):
    """逐笔判定标签能否被持仓期间的价格路径证明。

    Args:
        trades: dict 列表，需含 id/side/qty/entry_ts/exit_ts/close_reason/
                target_price/stop_price/exit_price/pnl_net。
        bars: (open_time, o, h, l, c, interval_ms) 序列（**5m**）。

    Returns:
        list[dict]：每笔一条，带 verdict / anchor / gap_u / n_bars。
    """
    out = []
    for t in trades:
        label, kind = label_of(t.get("close_reason"))
        rec = {"id": t.get("id"), "side": t.get("side"),
               "close_reason": t.get("close_reason"),
               "exit_price": _f(t.get("exit_price")),
               "pnl_net": _f(t.get("pnl_net")),
               "label": label, "anchor": 0.0, "gap_u": 0.0, "n_bars": 0,
               "verdict": NO_ANCHOR if label is None else ""}
        if label is None:
            out.append(rec)
            continue
        anchor = _f(t.get("%s_price" % kind))
        rec["anchor"] = anchor
        if anchor <= 0:
            rec["verdict"] = NO_ANCHOR
            out.append(rec)
            continue
        entry_ts = int(t.get("entry_ts") or 0)
        exit_ts = int(t.get("exit_ts") or 0)
        hit, n = touched(bars, entry_ts, exit_ts, anchor,
                         str(t.get("side") or ""), label)
        rec["n_bars"] = n
        rec["gap_u"] = label_gap_u(t, anchor)
        if n == 0:
            rec["verdict"] = NO_BARS
        else:
            rec["verdict"] = CONFIRMED if hit else CONTRADICTED
        out.append(rec)
    return out


def summarize(rows):
    """汇总：各标签的确认/矛盾笔数与金额差。"""
    agg = {}
    for r in rows:
        key = r["label"] or "other"
        a = agg.setdefault(key, {"total": 0, CONFIRMED: 0, CONTRADICTED: 0,
                                 NO_ANCHOR: 0, NO_BARS: 0, "gap_u": 0.0,
                                 "pnl_net": 0.0})
        a["total"] += 1
        a[r["verdict"]] = a.get(r["verdict"], 0) + 1
        a["gap_u"] += r["gap_u"]
        a["pnl_net"] += r["pnl_net"]
    return agg


def _load_trades(db, days):
    import time
    since = int((time.time() - days * 86400) * 1000)
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(
            "SELECT id, side, qty, entry_ts, exit_ts, entry_price, exit_price,"
            " stop_price, target_price, close_reason, pnl_net FROM trades"
            " WHERE exit_ts > ? ORDER BY id", (since,))
        return [dict(r) for r in cur.fetchall()]
    finally:
        con.close()


def _load_bars(db, interval_ms=60000):
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        cur = con.execute(
            "SELECT open_time, o, h, l, c, interval_ms FROM bars"
            " WHERE interval_ms = ? ORDER BY open_time", (interval_ms,))
        return [tuple(r) for r in cur.fetchall()]
    finally:
        con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--trade-db",
                    default=os.path.join(ROOT, "data", "market_trade.db"))
    ap.add_argument("--bar-db", default=os.path.join(ROOT, "data", "market.db"))
    ap.add_argument("--bar-ms", type=int, default=60000,
                    help="K 线周期（默认 1m；越细判定越硬）")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    trades = _load_trades(args.trade_db, args.days)
    bars = _load_bars(args.bar_db, args.bar_ms)
    rows = audit(trades, bars)
    agg = summarize(rows)

    print("最近 %d 天已平仓 %d 笔 / %dm K %d 根"
          % (args.days, len(trades), args.bar_ms // 60000, len(bars)))
    for key in sorted(agg):
        a = agg[key]
        print("  [%s] 共 %d 笔：确认 %d / **矛盾 %d** / 无锚 %d / 缺K %d"
              "｜净 %+.2fU｜标签差 %+.2fU"
              % (key, a["total"], a.get(CONFIRMED, 0), a.get(CONTRADICTED, 0),
                 a.get(NO_ANCHOR, 0), a.get(NO_BARS, 0),
                 a["pnl_net"], a["gap_u"]))

    bad = [r for r in rows if r["verdict"] == CONTRADICTED]
    if bad:
        print("")
        print("矛盾明细（标签说的价格，持仓期间从没到过）：")
        for r in bad:
            print("  id=%s %s 锚 %.2f 实际平在 %.2f 标签差 %+.2fU 净 %+.2fU"
                  % (r["id"], r["label"], r["anchor"], r["exit_price"],
                     r["gap_u"], r["pnl_net"]))
    if args.verbose:
        for r in rows:
            if r["label"]:
                print("  #%s %s %s n=%d gap=%+.2f"
                      % (r["id"], r["label"], r["verdict"], r["n_bars"],
                         r["gap_u"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
