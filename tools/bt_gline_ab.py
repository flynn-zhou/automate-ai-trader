# -*- coding: utf-8 -*-
"""GLINE-2 对照实验：同一份数据、同一份代码，只换守卫线，看结论变不变。

为什么必须这么做：上一轮的修复把回测的守卫线从 `ema20@30m`（本地库有、
生产没有）换成 `ema20@15m`（生产口径）。直接拿「修复前那份报告」和
「修复后这次运行」比是**不成立的** —— 天数、样本窗口都不一样。

所以这里把两次运行都放在**同一个进程、同一份数据**上跑，只改
`pending_plan.GUARD_LINE_KEY` 一个常量。其余全部相同。

★ 这个脚本本身不改任何生产代码，只读库。
"""
import contextlib
import io
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading import thesis as T         # noqa: E402
import bt_zero_context as ZC                      # noqa: E402

WANT = [
    ("样本", r"样本 ([\d.]+) 天.*开仓窗口 (\d+) 个"),
    ("计划_基线", r"基线（生产口径，三引线免闸）\s+(\d+) 条"),
    ("计划_窗口", r"施加窗口闸后\s+(\d+) 条（被拒 (\d+) 条"),
    ("距离_中位", r"中位 ([\d.]+)%.*p25 ([\d.]+)%.*p75 ([\d.]+)%"),
    ("距离_ge05", r"≥ 0\.5%：(\d+) 条（(\d+)%）"),
    ("距离_ge10", r"≥ 1\.0%：(\d+) 条（(\d+)%）"),
    ("结算", r"结算成功 (\d+)，未结算 (\d+)"),
    ("基线_净", r"基线（生产口径：三引线免闸）\s+(\d+)\s+([-+][\d.]+)\s+"
                r"([\d.]+)\s+([-+][\d.]+)\s+\[([-+][\d.]+), ([-+]?[\d.]+)\]"),
    ("窗口_净", r"\+ 窗口闸（② 带量突破多次）\s+(\d+)\s+([-+][\d.]+)\s+"
                r"([\d.]+)\s+([-+][\d.]+)\s+\[([-+][\d.]+), ([-+]?[\d.]+)\]"),
]


def run_once(key):
    P.GUARD_LINE_KEY = key
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ZC.main(["--db", "data/kbar.db",
                 "--range-db", "data/market_range_rebuilt.db"])
    out = buf.getvalue()
    got = {}
    for name, pat in WANT:
        m = re.search(pat, out)
        got[name] = m.groups() if m else ("<未匹配>",)
    return got


def main():
    print("=" * 78)
    print("GLINE-2 对照：同一份数据，只换守卫线")
    print("=" * 78)
    a = run_once(T.FAST_LINE_KEY)      # 旧：ema20@30m（本地有、生产没有）
    b = run_once(T.SLOW_LINE_KEY)      # 新：ema20@15m（生产口径）
    print()
    print("%-14s %-34s %s" % ("", u"旧 @30m（本地库有）", u"新 @15m（生产口径）"))
    print("-" * 78)
    for name, _ in WANT:
        print("%-14s %-34s %s" % (name, " ".join(a[name]), " ".join(b[name])))
    print()
    print("判据：基线「净/笔」及其 95%CI 是否仍然整段为负、③ 的距离分布是否质变。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
