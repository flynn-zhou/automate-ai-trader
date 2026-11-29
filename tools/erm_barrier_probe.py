# -*- coding: utf-8 -*-
"""诊断：上一版标定「规则R -68.43 / 18 笔」= 每笔 -3.8R 是否可能。

一场有止损的仓，最大亏损是 -1R。若规则出场算到 -3.8R，说明
**回放没有在止损处终止**，于是 ERM 是在「现实里早已平掉的仓」上继续判定 ——
这个对比对规则不公平，结论（1 好 17 坏）可能是伪的。

本脚本只读，不改任何东西。
"""
import sys

sys.path.insert(0, ".")
sys.path.insert(0, "tools")

import bt_erm_study as S
from ai_trader.trading import expectation as EX


def main():
    trades = S.load_backtest_trades(days=60, which="both")
    print("样本：%d 笔" % len(trades))
    lo = min(t["entry_ts"] for t in trades)
    hi = max(t["entry_ts"] for t in trades) + 100 * S.M5
    bars5 = S.load_bars("data/kbar.db", S.M5, lo, hi, symbol="BTCUSDT")
    bars15 = S._agg_15m(bars5)
    print("15m：%d 根" % len(bars15))

    n_fire = 0
    n_breach_first = 0
    worse_than_1r = 0
    rows = []
    for t in trades:
        res = S.simulate(t, bars5, 1.0, 1, 0.5)
        if res is None:
            continue
        n_fire += 1
        entry, stop = t["entry"], t["stop"]
        d = 1.0 if t["side"] == "long" else -1.0
        risk = abs(entry - stop)
        t0 = int(t["entry_ts"])
        seq15 = [b for b in bars15 if t0 < b[0] <= t0 + 96 * S.M5]
        # 规则触发之前，价格有没有先打穿止损？
        breach_idx = None
        for i, (ts, o, h, l, c) in enumerate(seq15):
            hit = (l <= stop) if d > 0 else (h >= stop)
            if hit:
                breach_idx = i
                break
        if breach_idx is not None and breach_idx <= res["fired_at"]:
            n_breach_first += 1
        if res["rule_r"] < -1.0 - 1e-9:
            worse_than_1r += 1
        rows.append((t["id"], round(res["rule_r"], 2), res["fired_at"],
                     breach_idx))

    print()
    print("触发（规则出场）笔数：%d" % n_fire)
    print("其中「规则触发之前价格已打穿止损」：%d 笔（%.0f%%）"
          % (n_breach_first, n_breach_first / max(1, n_fire) * 100))
    print("其中 rule_r 差于 -1R（超过止损上限）：%d 笔（%.0f%%）"
          % (worse_than_1r, worse_than_1r / max(1, n_fire) * 100))
    print()
    print("逐笔（id, rule_r, 触发根序号, 打穿止损根序号）：")
    for r in rows[:20]:
        print("  ", r)
    print()
    if n_breach_first:
        print("★ 结论：回放**没有在止损处终止** —— ERM 在现实里早已平仓的")
        print("  仓上继续判定，出场价可以差到 -3.8R。这个对比对规则不公平，")
        print("  「1 好 17 坏」不足以作为关掉/重定义规则的依据。")
        print("  必须先修成「止损/止盈优先」的公平回放，再谈重定义。")
    else:
        print("  没有出现「先打穿止损」，上一版对比成立。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
