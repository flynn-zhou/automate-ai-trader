# -*- coding: utf-8 -*-
"""一次性诊断：620 笔回测样本里，有多少笔的 MFE 到过 1.0R？

目的：验证「N=1 时规则永不触发」是**规则语义**导致的（每次只查最后 1 根，
每根最多记一个警惕项，需要 3 根各自 mfe>=1R），而不是回放写错了。

只读，不改任何东西。
"""
import sys

sys.path.insert(0, ".")
sys.path.insert(0, "tools")

import bt_erm_study as S


def main():
    trades = S.load_backtest_trades(days=60, which="both")
    print("样本：%d 笔" % len(trades))
    lo = min(t["entry_ts"] for t in trades)
    hi = max(t["entry_ts"] for t in trades) + 100 * S.M5
    bars = S.load_bars("data/kbar.db", S.M5, lo, hi, symbol="BTCUSDT")

    buckets = {"<0.5": 0, "0.5~0.8": 0, "0.8~1.0": 0, ">=1.0": 0, ">=2.0": 0}
    n_bars_above_1r = []
    for t in trades:
        risk = abs(t["entry"] - t["stop"])
        if risk <= 0:
            continue
        d = 1.0 if t["side"] == "long" else -1.0
        seq = [b for b in bars if t["entry_ts"] < b[0] <= t["entry_ts"] + 96 * S.M5]
        if not seq:
            continue
        ext = t["entry"]
        cnt_above = 0
        for _ts, _o, h, l, _c in seq:
            ext = max(ext, h) if d > 0 else min(ext, l)
            if ((ext - t["entry"]) * d) / risk >= 1.0:
                cnt_above += 1
        mfe = ((ext - t["entry"]) * d) / risk
        if mfe < 0.5:
            buckets["<0.5"] += 1
        elif mfe < 0.8:
            buckets["0.5~0.8"] += 1
        elif mfe < 1.0:
            buckets["0.8~1.0"] += 1
        else:
            buckets[">=1.0"] += 1
            if mfe >= 2.0:
                buckets[">=2.0"] += 1
        n_bars_above_1r.append(cnt_above)

    print()
    print("MFE 分布（96 根 5m = 8 小时窗口内）：")
    for k, v in buckets.items():
        print("  %-8s %4d 笔  %5.1f%%" % (k, v, v / max(1, len(trades)) * 100))
    print()
    reached = buckets[">=1.0"]
    print("到过 1.0R 的：%d 笔（%.1f%%）" % (reached, reached / len(trades) * 100))
    print()
    print("★ 规则语义（expectation.evaluate）：")
    print("  · 只有 mfe_r >= MFE_ACTIVATE_R 的根**才会记录**警惕项")
    print("  · 每次调用只检查 closes[-STAND_BACK_N:]，且**每根最多记一项**")
    print("  · 三项（①反抽②回到入场③穿边界）全记满才 fire")
    print()
    print("  → STAND_BACK_N=1 时，一次调用只能记 1 项，")
    print("    必须**3 个不同根**都满足 mfe>=1R 才可能凑齐 —— 所以几乎不触发。")
    print("    实测 N=1 / N=2 在 620 笔上触发 0 笔，N=3 才有 53 笔。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
