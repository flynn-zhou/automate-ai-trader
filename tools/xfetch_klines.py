# -*- coding: utf-8 -*-
"""通用数据取数：把币安永续 K 线拉下来，并用**同一个 range 引擎**生成 tag。

## 为什么另建库、不动生产

`data/kbar.db` 的 `kbar_evolution` 是生产表，下游有一堆派生表
（`kbar_dims` / `kbar_shape` / `kbar_forward` …）。只往 `kbar_evolution`
里插历史而不重算派生表 = 制造「同一事实两个版本」，是最脏的那种不一致。

本工具只写**独立的分析库**，生产库一个字节都不碰：

· `<out>_kbar.db`  → `kbar_evolution(symbol, interval_ms, ts, o, h, l, c, vol)`
· `<out>_range.db` → `range_evolution(symbol, ts, tag, direction)`

## 为什么 tag 用同一个引擎

`ai_trader.range.engine.build()` 是**逐根因果回放**的（`engine.py:222`），
和生产实时推进、和 `rebuild_range_1h.py` 是同一份代码。用别的逻辑算 tag
验证的就不是「同一个信号换个样本成不成立」，而是「两条不同判据」。

## 用法

    python tools/xfetch_klines.py --symbol BTCUSDT --days 760 --interval 15m \
        --out data/_x_btc2y
    python tools/bt_push_reversal.py --db data/_x_btc2y_kbar.db \
        --range-db data/_x_btc2y_range.db --symbol BTCUSDT --interval 15m --follow
"""
import argparse
import http.client
import json
import os
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ai_trader.range.engine import build       # noqa: E402

API = "https://fapi.binance.com/fapi/v1/klines"
IV = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000}
IV_1H = 3_600_000


def fetch(symbol, interval, start_ms, end_ms, quiet=False):
    """分页拉 K 线（币安单次上限 1500 根）。按 ts 去重升序返回。"""
    out = {}
    cur = start_ms
    reqs = 0
    while cur < end_ms:
        url = ("%s?symbol=%s&interval=%s&startTime=%d&endTime=%d&limit=1500"
               % (API, symbol, interval, cur, end_ms))
        rows = None
        for attempt in range(5):
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    rows = json.loads(r.read().decode("utf-8"))
                break
            except (urllib.error.URLError, OSError, ValueError,
                    http.client.HTTPException, socket.timeout) as e:
                # ★ `IncompleteRead` 是 `http.client.HTTPException`，**不是**
                #   `URLError`/`OSError` —— 只捕前两个的话，一次网络抖动
                #   就把整轮取数打断（实测 760 天中途必踩）。
                if attempt == 4:
                    raise
                print("    重试 %d/4（%s: %s）"
                      % (attempt + 1, type(e).__name__, e))
                time.sleep(1.5 * (attempt + 1))
        if not rows:
            break
        reqs += 1
        for r in rows:
            out[int(r[0])] = r
        last = int(rows[-1][0])
        if last <= cur:
            break
        cur = last + 1
        if not quiet and reqs % 10 == 0:
            print("    ...%s %d 根（%d 次请求）" % (interval, len(out), reqs))
        time.sleep(0.22)
    return [out[k] for k in sorted(out)]


def main(argv=None):
    ap = argparse.ArgumentParser(description="拉 K 线 + 用 range 引擎生成 tag")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--days", type=float, default=760.0)
    ap.add_argument("--interval", default="15m", choices=tuple(IV))
    ap.add_argument("--out", default="data/_x_data")
    ap.add_argument("--skip-5m", action="store_true",
                    help="不额外拉 5m（省时间）")
    a = ap.parse_args(argv)

    now = int(time.time() * 1000)
    start = now - int(a.days * 86_400_000)
    print("=" * 78)
    print("%s · %.0f 天 · %s" % (a.symbol, a.days, a.interval))
    print("=" * 78)

    print("[1/4] 拉 1h（给 range 引擎用）...")
    k1 = fetch(a.symbol, "1h", start, now)
    if len(k1) < 700:
        print("1h 数据不足（%d 根 < 预热 600）" % len(k1))
        return 1
    span1 = (int(k1[-1][0]) - int(k1[0][0])) / 86_400_000.0
    print("      1h %d 根 / %.1f 天" % (len(k1), span1))

    print("[2/4] 拉 %s ..." % a.interval)
    kk = fetch(a.symbol, a.interval, int(k1[0][0]), now)
    if len(kk) < 1000:
        print("%s 数据不足（%d 根）" % (a.interval, len(kk)))
        return 1
    span = (int(kk[-1][0]) - int(kk[0][0])) / 86_400_000.0
    print("      %s %d 根 / %.1f 天" % (a.interval, len(kk), span))

    print("[3/4] range 引擎回放（因果、逐根）...")
    t0 = time.time()
    bars_1h = [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]))
               for r in k1]
    _events, states = build(bars_1h)
    tags = [(int(s[0]), str(s[8] or ""), str(s[4] or ""))
            for s in states if (s[8] or "")]
    cnt = Counter(t[1] for t in tags)
    print("      states=%d / tag=%d（%.1fs）%s"
          % (len(states), len(tags), time.time() - t0, dict(cnt)))

    print("[4/4] 落库 ...")
    kbar_db = a.out + "_kbar.db"
    range_db = a.out + "_range.db"
    for p in (kbar_db, range_db):
        if os.path.exists(p):
            os.remove(p)
    c = sqlite3.connect(kbar_db)
    c.execute("CREATE TABLE kbar_evolution (symbol TEXT, interval_ms INTEGER,"
              " ts INTEGER, o REAL, h REAL, l REAL, c REAL, vol REAL)")
    c.executemany(
        "INSERT INTO kbar_evolution VALUES (?,?,?,?,?,?,?,?)",
        [(a.symbol, IV[a.interval], int(r[0]), float(r[1]), float(r[2]),
          float(r[3]), float(r[4]), float(r[5])) for r in kk])
    c.execute("CREATE INDEX ix ON kbar_evolution(symbol, interval_ms, ts)")
    c.commit()
    c.close()

    c = sqlite3.connect(range_db)
    c.execute("CREATE TABLE range_evolution (symbol TEXT, ts INTEGER,"
              " tag TEXT, direction TEXT)")
    c.executemany("INSERT INTO range_evolution VALUES (?,?,?,?)",
                  [(a.symbol, ts, tag, d) for ts, tag, d in tags])
    c.execute("CREATE INDEX ix ON range_evolution(symbol, ts)")
    c.commit()
    c.close()

    print("\n完成：")
    print("  %-30s %.2f MB" % (kbar_db, os.path.getsize(kbar_db) / 1048576.0))
    print("  %-30s %.2f MB" % (range_db, os.path.getsize(range_db) / 1048576.0))
    print("  样本 %.1f 天 / %d 根 %s" % (span, len(kk), a.interval))
    return 0


if __name__ == "__main__":
    sys.exit(main())
