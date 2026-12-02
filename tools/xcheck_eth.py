# -*- coding: utf-8 -*-
"""ETH 交叉验证取数：从币安永续拉 K 线 + **用同一个 range 引擎**生成 tag。

## 为什么必须用同一个引擎

如果 ETH 的 tag 我用另一套逻辑算，那验证的就不是「同一个信号在别的品种上
成不成立」，而是「两条不同的判据」。所以这里直接调
`ai_trader.range.engine.build()` —— 和生产、和 BTC 复盘**同一份代码**。

## 产出

两个临时库，字段与生产表一致，好让 `bt_push_reversal.py` 原样跑：

· `data/_x_eth_kbar.db`  → `kbar_evolution(symbol, interval_ms, ts, o, h, l, c, vol)`
· `data/_x_eth_range.db` → `range_evolution(symbol, ts, tag, direction)`
"""
import os
import sqlite3
import sys
import time
import urllib.request
import json

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ai_trader.range.engine import build       # noqa: E402

API = "https://fapi.binance.com/fapi/v1/klines"
KBAR = "data/_x_eth_kbar.db"
RANGE = "data/_x_eth_range.db"
SYMBOL = "ETHUSDT"
IV_1H = 3_600_000
IV_15M = 900_000


def fetch(interval, start_ms, end_ms):
    """分页拉 K 线（币安单次上限 1500 根）。"""
    out = []
    cur = start_ms
    while cur < end_ms:
        url = ("%s?symbol=%s&interval=%s&startTime=%d&endTime=%d&limit=1500"
               % (API, SYMBOL, interval, cur, end_ms))
        with urllib.request.urlopen(url, timeout=25) as r:
            rows = json.loads(r.read().decode("utf-8"))
        if not rows:
            break
        out.extend(rows)
        last = int(rows[-1][0])
        if last <= cur:
            break
        cur = last + 1
        time.sleep(0.25)
        if len(out) % 6000 < 1500:
            print("    ...%s %d 根" % (interval, len(out)))
    # 去重 + 按 ts 升序
    seen = {}
    for r in out:
        seen[int(r[0])] = r
    return [seen[k] for k in sorted(seen)]


def main():
    # 取最近 N 天：先拉 1h，再按 1h 的实际跨度拉 15m
    now = int(time.time() * 1000)
    end = now
    start_1h = now - 200 * 86_400_000
    print("[1/4] 拉 %s 1h ..." % SYMBOL)
    k1 = fetch("1h", start_1h, end)
    if len(k1) < 1000:
        print("1h 数据不足（%d 根）" % len(k1))
        return 1
    print("      1h %d 根（%.1f 天）"
          % (len(k1), (int(k1[-1][0]) - int(k1[0][0])) / 86_400_000.0))

    print("[2/4] 拉 %s 15m ..." % SYMBOL)
    k15 = fetch("15m", int(k1[0][0]), end)
    print("      15m %d 根" % len(k15))

    # --- 引擎：1h 元组 (ts, o, h, l, c) ---
    print("[3/4] range 引擎回放 ...")
    t0 = time.time()
    bars_1h = [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]))
               for r in k1]
    _events, states = build(bars_1h)
    print("      states=%d（%.1fs）" % (len(states), time.time() - t0))

    tags = [(int(s[0]), str(s[8] or ""), str(s[4] or ""))
            for s in states if (s[8] or "")]
    from collections import Counter
    print("      tag 分布 %s" % dict(Counter(t[1] for t in tags)))

    # --- 写临时库 ---
    for p in (KBAR, RANGE):
        if os.path.exists(p):
            os.remove(p)
    print("[4/4] 落库 ...")
    c = sqlite3.connect(KBAR)
    c.execute("CREATE TABLE kbar_evolution (symbol TEXT, interval_ms INTEGER,"
              " ts INTEGER, o REAL, h REAL, l REAL, c REAL, vol REAL)")
    c.executemany(
        "INSERT INTO kbar_evolution VALUES (?,?,?,?,?,?,?,?)",
        [(SYMBOL, IV_15M, int(r[0]), float(r[1]), float(r[2]), float(r[3]),
          float(r[4]), float(r[5])) for r in k15])
    c.commit()
    c.close()

    c = sqlite3.connect(RANGE)
    c.execute("CREATE TABLE range_evolution (symbol TEXT, ts INTEGER,"
              " tag TEXT, direction TEXT)")
    c.executemany("INSERT INTO range_evolution VALUES (?,?,?,?)",
                  [(SYMBOL, ts, tag, d) for ts, tag, d in tags])
    c.commit()
    c.close()
    print("      完成 → %s / %s" % (KBAR, RANGE))

    span = (int(k15[-1][0]) - int(k15[0][0])) / 86_400_000.0
    print("\nETH 样本：%.1f 天 / %d 根 15m / %d 个 tag" % (span, len(k15), len(tags)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
