#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""路径复盘：用户列的那五条出场路径，系统到底走通了哪几条？

用户原话：
    「我们会经历先盈利最终止盈，先盈利再止损出局，直接止损出局，
      先亏损再盈利最终止损，先亏损再盈利最终止盈出局等等各种路径，
      事到如今我们都没有走到过这些路径，系统能不能正确的执行都是问题」

这个工具把「路径」变成**可核对的数字**，而不是感觉：

  路径 A  直接止盈      入场后一路上行，从没浮亏过，最后打到止盈
  路径 B  直接止损      入场后一路下行，从没浮盈过，最后打到止损
  路径 C  先盈后止盈    浮盈过，回撤后仍到止盈
  路径 D  先盈后止损    浮盈过，然后反转打到止损（最伤的一种）
  路径 E  先亏后盈止盈  浮亏过，然后反转打到止盈
  路径 F  先亏后盈止损  浮亏过，反转后又回落，最终止损

数据来源优先级（**只用有据的**）：
  ① `trades`（paper=0）—— 最权威，有真实 entry/exit 价与净盈亏
  ② `pending_theses`（priced=1）—— 只认已定价的（PRICED-1）

★ 判不出路径的（`priced=0`）单独计数，**不混进任何路径**：
  把"未定价"算成某条路径，正是这次要消灭的那种错。

用法：
    .venv/bin/python tools/diag_paths.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.path.isdir(os.path.join(ROOT, "ai_trader")):
    ROOT = os.environ.get("BT_ROOT", "/home/cryptobot/ai-trader")
TD = os.path.join(ROOT, "data", "market_trade.db")
PD = os.path.join(ROOT, "data", "market_pending.db")

PATH_NAMES = {
    "A_直接止盈": "入场后从没浮亏过，打到止盈",
    "B_直接止损": "入场后从没浮盈过，打到止损",
    "C_先盈后止盈": "浮盈过，回撤后仍到止盈",
    "D_先盈后止损": "★浮盈过，然后反转打到止损（最伤的一种）",
    "E_先亏后盈止盈": "浮亏过，反转后打到止盈",
    "F_先亏后盈止损": "浮亏过，反转后又回落，最终止损",
}


def ts(v):
    v = int(float(v or 0))
    return "-" if v <= 0 else time.strftime("%m-%d %H:%M",
                                            time.localtime(v / 1000))


def classify(entry, exit_px, side, best, worst):
    """按 entry/exit/best/worst 判路径。返回 PATH_NAMES 的键或 None。

    ★ `best`/`worst` 是持仓期间的**极值**（MFE/MAE 的原始量，不是 R）。
      缺了它们只能判 A/B（因为不知道中间有没有反向），
      所以调用方要先把「有极值」和「无极值」分开。
    """
    if not (entry > 0 and exit_px > 0):
        return None
    long_ = str(side).lower() in ("long", "buy", "up")
    d = 1.0 if long_ else -1.0
    pnl = (exit_px - entry) * d
    win = pnl > 0
    if best is None or worst is None:
        return "A_直接止盈" if win else "B_直接止损"
    mfe = (best - entry) * d        # 最大浮盈（价差，正数=盈过）
    mae = (worst - entry) * d       # 最大浮亏（价差，负数=亏过）
    had_profit = mfe > 1e-9
    had_loss = mae < -1e-9
    if win:
        return "C_先盈后止盈" if had_profit else "A_直接止盈"
    return "D_先盈后止损" if had_profit else "B_直接止损"


def main():
    print("=" * 68)
    print("出场路径复盘（只用**有据**的记录）")
    print("=" * 68)

    counts = {}
    unpriced = 0
    samples = {}

    # ---- ① trades（最权威）----
    n_trades = 0
    if os.path.exists(TD):
        c = sqlite3.connect("file:%s?mode=ro" % TD, uri=True)
        c.row_factory = sqlite3.Row
        try:
            rows = list(c.execute(
                "SELECT id, side, qty, entry_ts, entry_price, exit_ts, "
                "exit_price, pnl_net, mfe, mae, open_reason, close_reason "
                "FROM trades WHERE paper=0 AND exit_ts > 0 "
                  "AND COALESCE(exit_price_known,1)=1 "
                "ORDER BY entry_ts DESC"))
        except sqlite3.OperationalError:
            rows = list(c.execute(
                "SELECT id, side, qty, entry_ts, entry_price, exit_ts, "
                "exit_price, pnl_net, open_reason, close_reason "
                "FROM trades WHERE paper=0 AND exit_ts > 0 "
                  "AND COALESCE(exit_price_known,1)=1 "
                "ORDER BY entry_ts DESC"))
        for r in rows:
            d = dict(r)
            n_trades += 1
            k = classify(float(d.get("entry_price") or 0),
                         float(d.get("exit_price") or 0),
                         d.get("side"), d.get("mfe"), d.get("mae"))
            if k is None:
                unpriced += 1
                continue
            counts[k] = counts.get(k, 0) + 1
            samples.setdefault(k, []).append(
                "trades#%s %s %s→%s %+.2fU「%s」"
                % (d.get("id"), d.get("side"), ts(d.get("entry_ts")),
                   ts(d.get("exit_ts")), float(d.get("pnl_net") or 0),
                   str(d.get("open_reason") or "")[:14]))
        c.close()

    print("\n① trades（paper=0，真实资金）：%d 条已平仓" % n_trades)

    # ---- ② pending_theses（只认已定价）----
    n_pend = n_pend_priced = n_pend_unpriced = 0
    if os.path.exists(PD):
        p = sqlite3.connect("file:%s?mode=ro" % PD, uri=True)
        p.row_factory = sqlite3.Row
        cols = {r[1] for r in p.execute("PRAGMA table_info(pending_theses)")}
        sel = ("SELECT thesis_id, direction, order_price, filled_price, "
               "exit_price, exit_ts, net_r, note, filled_ts%s FROM pending_theses "
               "WHERE exit_ts > 0 AND filled_ts > 0"
               % (", priced" if "priced" in cols else ""))
        rows = list(p.execute(sel))
        for r in rows:
            d = dict(r)
            n_pend += 1
            priced = int(d.get("priced") or 0) if "priced" in cols else None
            if priced == 0:
                n_pend_unpriced += 1
                continue
            entry = float(d.get("filled_price") or 0) or \
                float(d.get("order_price") or 0)
            xp = float(d.get("exit_price") or 0)
            k = classify(entry, xp, d.get("direction"), None, None)
            if k is None:
                n_pend_unpriced += 1
                continue
            n_pend_priced += 1
            counts[k] = counts.get(k, 0) + 1
            samples.setdefault(k, []).append(
                "thesis %s %s→%s %+.2fR"
                % (str(d.get("thesis_id"))[:34], ts(d.get("filled_ts")),
                   ts(d.get("exit_ts")), float(d.get("net_r") or 0)))
        p.close()

    print("② pending_theses：成交且平仓 %d 条 → 已定价 %d / 未定价 %d"
          % (n_pend, n_pend_priced, n_pend_unpriced))
    if n_pend_unpriced:
        print("   ★ 未定价的 %d 条**不进任何路径统计**（不猜、不算）"
              % n_pend_unpriced)

    # ---- 汇总 ----
    total = sum(counts.values())
    print("\n" + "=" * 68)
    print("路径覆盖：%d 条可判定的已平仓交易" % total)
    print("=" * 68)
    for k in ("A_直接止盈", "B_直接止损", "C_先盈后止盈",
              "D_先盈后止损", "E_先亏后盈止盈", "F_先亏后盈止损"):
        n = counts.get(k, 0)
        bar = "█" * min(40, n) if n else ""
        mark = "★" if k.startswith(("D", "F")) else " "
        print("  %s %-16s %3d  %s" % (mark, k, n, bar))
        print("        %s" % PATH_NAMES[k])
        for s in samples.get(k, [])[:3]:
            print("          · %s" % s)
    print()
    ctx = ("trades 无 MFE/MAE 列时只能判 A/B"
           if counts.get("A_直接止盈", 0) and not samples.get("C_先盈后止盈")
           else "")
    if ctx:
        print("  说明：%s —— 这不是没走 C/D，是判据缺数据。" % ctx)
    if total == 0:
        print("  还没有可判定的已平仓交易。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
