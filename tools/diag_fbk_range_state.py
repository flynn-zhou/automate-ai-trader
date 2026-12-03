# -*- coding: utf-8 -*-
"""区间反包延续为什么没有真实产出？—— 检验「最近行情在区间内、振幅小」的假设。

判据链（`fbk_continue.plans()`）按顺序是：
    1. 总开关                → `反包tag:未启用`
    2. 时钟                  → `反包tag:no_cur15`
    3. 品种白名单            → `反包tag:品种不在白名单`
    4. 前一个整点的 tag      → `反包tag:no_tag`   ← 最近日志一直是这个
    5. 方向合法              → `反包tag:方向不明`
    6. 那根 15m 收盘价        → `反包tag:no_bar`

所以「有没有产出」等价于「前几小时里有没有出现过 `tag='反包'`」。
本工具直接看区间引擎**实际在发什么 tag**，以及区间的振幅在变宽还是变窄。
"""
import sqlite3
import time

RG = "/home/cryptobot/ai-trader/data/market_range.db"
KB = "/home/cryptobot/ai-trader/data/kbar.db"


def ts(v):
    return time.strftime("%m-%d %H:%M", time.localtime(int(v) / 1000))


c = sqlite3.connect("file:%s?mode=ro" % RG, uri=True)
c.row_factory = sqlite3.Row

print("=== range_evolution 表结构 ===")
print([r[1] for r in c.execute("PRAGMA table_info(range_evolution)")])

print("\n=== 全部 tag 分布（全历史）===")
for r in c.execute(
        "SELECT tag, COUNT(*), MIN(ts), MAX(ts) FROM range_evolution "
        "WHERE symbol='BTCUSDT' GROUP BY tag ORDER BY 2 DESC"):
    print("  tag=%-8r %4d 行   %s ~ %s" % (r[0], r[1], ts(r[2]), ts(r[3])))

print("\n=== 最近 200 行实际在发什么 ===")
rows = list(c.execute(
    "SELECT ts, tag, direction, soft_up, soft_dn, hard_up FROM range_evolution "
    "WHERE symbol='BTCUSDT' ORDER BY ts DESC LIMIT 200"))
from collections import Counter
cnt = Counter((str(r["tag"] or ""), str(r["direction"] or "")) for r in rows)
for k, v in cnt.most_common():
    print("  tag=%-8r dir=%-5s %3d" % (k[0], k[1], v))
print("  时间范围：%s ~ %s" % (ts(rows[-1]["ts"]), ts(rows[0]["ts"])))

print("\n=== 最近 24 小时有没有『反包』===")
mx = c.execute("SELECT MAX(ts) FROM range_evolution WHERE symbol='BTCUSDT'"
               ).fetchone()[0]
for hours in (24, 72, 168, 720):
    n = c.execute(
        "SELECT COUNT(*) FROM range_evolution WHERE symbol='BTCUSDT' "
        "AND tag='反包' AND ts > ?", (int(mx) - hours * 3600_000,)).fetchone()[0]
    print("  最近 %4d 小时：反包 %d 次" % (hours, n))
last = c.execute("SELECT MAX(ts) FROM range_evolution WHERE symbol='BTCUSDT' "
                 "AND tag='反包'").fetchone()[0]
print("  最后一次反包：%s（距今 %.1f 小时）"
      % (ts(last), (int(mx) - int(last)) / 3600_000.0))

print("\n=== 区间宽度（振幅）最近 30 行 vs 更早 ===")
rows = list(c.execute(
    "SELECT ts, tag, soft_up, soft_dn, hard_up FROM range_evolution "
    "WHERE symbol='BTCUSDT' AND soft_up IS NOT NULL AND soft_dn IS NOT NULL "
    "ORDER BY ts DESC LIMIT 400"))
if rows:
    widths = [(int(r["ts"]), float(r["soft_up"]) - float(r["soft_dn"]), r["tag"])
              for r in rows]
    import statistics as S
    recent = [w for _, w, _ in widths[:60]]
    older = [w for _, w, _ in widths[200:400]]
    px = c.execute("SELECT close FROM bars_1h WHERE symbol='BTCUSDT' "
                   "ORDER BY ts DESC LIMIT 1").fetchone()[0]
    print("  现价 %.2f" % px)
    if recent:
        print("  最近 60 根：宽度中位 %.1f 点（%.3f%%）"
              % (S.median(recent), S.median(recent) / px * 100))
    if older:
        print("  更早 200 根：宽度中位 %.1f 点（%.3f%%）"
              % (S.median(older), S.median(older) / px * 100))
    print("\n  最近 25 根明细（时间 / tag / 宽度点数 / 宽度%%）")
    for t, w, tag in widths[:25]:
        print("    %s  tag=%-8r 宽 %7.1f 点  %.3f%%"
              % (ts(t), tag, w, w / px * 100))
c.close()
