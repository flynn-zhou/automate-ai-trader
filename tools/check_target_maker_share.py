# -*- coding: utf-8 -*-
"""T153 上线后的观测指标：**target 出场里 maker 占多少**。

## 为什么必须盯这个数

回测 `tools/bt_maker_exit_15m.py» 假设 target 出场 **100% 走 maker**
（0.02%），于是净期望从 +0.0509R 抬到 +0.1014R。实盘一定低于 100%：

  · 价格跳空越过目标价 → 限价单以更优价成交（仍然是 maker，好事）；
  · 价格贴着目标价只差一个 tick 没穿过 → 限价单不成交，本地
    `_pending_close» 的市价路径在同一根 K 上平掉 → 那是 **taker**；
  · 限价单挂失败（保证金/参数被拒/执行器熔断）→ 退回市价 → taker。

所以净期望的改善 = 0.0505R × **maker 占比**。这个数低于 90% 就说明
"提前挂"没有真的提前，得回去看挂单失败的原因。

## 判定口径（只认 close_reason，不猜）

  maker  target 出场，且 `close_reason» 里带 `交易所限价单»
  taker  target 出场，走本地市价（`挂单策略出场»）

★ 不按"盈亏为正"或"价格==目标价"去猜：那两条都会被止损单和手工单污染。
  本项目「同一事实两个来源」已经出事过 8 次，这里只认记账时写下的那个串。

## 用法

    python tools/check_target_maker_share.py                 # 最近 7 天
    python tools/check_target_maker_share.py --days 30
    python tools/check_target_maker_share.py --db /path/to/market_trade.db

只读，不写库、不下单。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 限价止盈单成交时记的 close_reason 片段（`_book_system_target_fill» 写的）。
MAKER_MARK = "交易所限价单"
#: 本地市价出场的 close_reason 片段（`_pending_close» 写的）。
TAKER_MARK = "挂单策略出场"


def classify(rows):
    """把已平仓的交易按「target 出场是 maker 还是 taker」分类。

    Args:
        rows: 可迭代的 (close_reason,) 或 (close_reason, pnl_net) 元组。

    Returns:
        dict(maker, taker, other, maker_share, net_maker, net_taker)。
        `maker_share» 在样本为 0 时返回 None（**不是 0** —— 0 会被读成
        "一笔都没走 maker"，而真相是"还没有样本"）。
    """
    maker = taker = other = 0
    net_maker = net_taker = 0.0
    for row in rows:
        reason = str(row[0] or "")
        net = float(row[1] or 0.0) if len(row) > 1 else 0.0
        if MAKER_MARK in reason:
            maker += 1
            net_maker += net
        elif TAKER_MARK in reason:
            taker += 1
            net_taker += net
        else:
            other += 1
    n = maker + taker
    return {
        "maker": maker, "taker": taker, "other": other,
        "maker_share": (float(maker) / n) if n > 0 else None,
        "net_maker": net_maker, "net_taker": net_taker,
    }


def _q(db_path, days):
    since = int((time.time() - days * 86400) * 1000)
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    try:
        cur = con.execute(
            "SELECT close_reason, pnl_net FROM trades "
            "WHERE exit_ts > ? AND close_reason IS NOT NULL", (since,))
        return cur.fetchall()
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "market_trade.db"))
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print("找不到库：%s" % args.db)
        return 2
    rows = _q(args.db, args.days)
    r = classify(rows)
    print("最近 %d 天已平仓 %d 笔" % (args.days, len(rows)))
    print("  target 出场 · maker : %d 笔，净 %+.4fU" % (r["maker"], r["net_maker"]))
    print("  target 出场 · taker : %d 笔，净 %+.4fU" % (r["taker"], r["net_taker"]))
    print("  其它原因（止损/接管/对账）: %d 笔" % r["other"])
    if r["maker_share"] is None:
        print("  maker 占比：**还没有 target 出场的样本**（不是 0）")
        return 0
    share = r["maker_share"]
    print("  maker 占比：%.1f%%（回测假设 100%%）" % (share * 100.0))
    print("  => 净期望改善约 %.4fR（0.0505R × 占比）" % (0.0505 * share))
    if share < 0.9:
        print("  [!] 低于 90%：回去看 pending_target_order_failed / "
              "「目标价已被穿过」两条风险事件，别只看这个比例")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
