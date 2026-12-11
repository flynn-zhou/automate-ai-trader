# -*- coding: utf-8 -*-
"""修复 `market.db` 里 K 线的**缺口**（默认只报告，`--apply` 才写）。

## 为什么需要这个工具（2026-12-07 事故）

5m 演化管线从 2026-12-05 05:55 起**静默停摆 2.4 天**：

    K 线不等间隔：第 1499 根 ts=1796421300000 与第 1500 根 ts=1796421900000
    相差 600000 ms，期望 300000

1796421300000 = 12-05 05:55，1796421900000 = 12-05 06:05 ——
**market.db 的原生 5m 少了 06:00 那一根**。

`ingest_kbar.py` 的连续性校验是对的（它会拦住「静默画错数据」），
但它是**硬失败**：一根源数据缺失，后面所有 5m 都再也落不了库，
而唯一信号是新鲜度闸的 WARN。这就是它能停 2.4 天的原因。

★ 正确的修法是**修源数据**，不是放宽校验。
  校验存在的理由正是「宁可停摆，也不要让下游在错数据上跑」；
  把它改宽容，等于用一个已知会沉默的错误换一个已知会响的告警。

## 数据从哪来

1m 数据是**齐的**（06:00 有 289.646 的量）。所以缺口可以从 1m 聚合补回，
口径与 `tools/ingest_kbar.py::_bucket_rows` **完全一致**（直接 import 那一份，
不复制 —— 两份聚合实现就会有一份先被修）。

## 安全边界

· 只补「1m 完整覆盖」的桶（5 根 1m 全在）。半桶不补：那会造出一根
  看起来合法、实际少了下影线的假 K 线。
· 只 INSERT，不改已有行、不删行。
· `--apply` 前自动备份数据库。
· 默认只报告，退出码 1 表示「有缺口」（可以进 CI / 定时器）。

用法:
    python tools/fix_kbar_gaps.py                      # 报告所有周期
    python tools/fix_kbar_gaps.py --interval 300000    # 只看 5m
    python tools/fix_kbar_gaps.py --interval 300000 --apply
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
import datetime as dt

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

MARKET_DB = os.path.join(ROOT, "data", "market.db")

#: 已知需要盯的周期。1m 是**数据源**，不修（它自己缺就是源头缺）。
INTERVALS = ((300000, "5m"), (900000, "15m"), (180000, "3m"))
SOURCE_IV = 60000


def _human(ts) -> str:
    if not ts:
        return "-"
    return dt.datetime.fromtimestamp(int(ts) / 1000).strftime("%m-%d %H:%M")


def _source_rows(con, symbol: str) -> list:
    """1m 全序列，按 ts 升序（`_bucket_rows` 的契约要求）。"""
    return con.execute(
        "SELECT open_time, o, h, l, c, v FROM bars "
        "WHERE symbol=? AND interval_ms=? ORDER BY open_time",
        (symbol, SOURCE_IV)).fetchall()


def find_gaps(con, symbol: str, interval_ms: int) -> dict:
    """找出「1m 完整覆盖、但目标周期缺失」的桶。

    Returns:
        {"missing": [ts...],  # 可以补的
         "partial": [ts...],  # 1m 只覆盖一部分 → 不补，只报告
         "have": int, "source_bars": int}
    """
    from tools.ingest_kbar import _bucket_rows

    src = _source_rows(con, symbol)
    if not src:
        return {"missing": [], "partial": [], "have": 0, "source_bars": 0}

    # 每个 1m 桶里有多少根：完整桶必须等于 interval_ms // SOURCE_IV
    per_bucket = int(interval_ms) // SOURCE_IV
    counts = {}
    for ts, _o, _h, _l, _c, _v in src:
        k = (int(ts) // int(interval_ms)) * int(interval_ms)
        counts[k] = counts.get(k, 0) + 1

    have = {int(r[0]) for r in con.execute(
        "SELECT open_time FROM bars WHERE symbol=? AND interval_ms=?",
        (symbol, int(interval_ms))).fetchall()}

    missing, partial = [], []
    for k in sorted(counts):
        if k in have:
            continue
        (missing if counts[k] == per_bucket else partial).append(k)
    return {"missing": missing, "partial": partial,
            "have": len(have), "source_bars": len(src)}


def build_rows(con, symbol: str, interval_ms: int, buckets: list) -> list:
    """把待补的桶从 1m 聚合出来（复用 ingest 的唯一那份实现）。"""
    from tools.ingest_kbar import _bucket_rows

    src = _source_rows(con, symbol)
    # 源周期就是本工具读的那一层（SOURCE_IV）；末桶不完整会被丢掉 ——
    # 那些桶本来就只在 `find_gaps` 的 partial 里报告，不该被补进来。
    _gaps: list = []
    agg = _bucket_rows(src, int(interval_ms), SOURCE_IV, gaps=_gaps)
    want = set(int(b) for b in buckets)
    return [r for r in agg if int(r[0]) in want]


def apply_rows(con, symbol: str, interval_ms: int, rows: list) -> int:
    """写入补齐的桶。**只 INSERT**，不改不删。

    ★ q/n/b/s（成交额/笔数/主动买量等）1m 里没有，只能留 NULL。
      留 0 会变成「这根没有成交」，那是**假数据**；NULL 才是「不知道」。
    """
    now = int(time.time() * 1000)
    sql = ("INSERT INTO bars "
           "(symbol, interval_ms, open_time, o, h, l, c, v, q, n, b, s, updated_at) "
           "VALUES (?,?,?,?,?,?,?,?,NULL,NULL,NULL,NULL,?)")
    n = 0
    for ts, o, h, l, c, v in rows:
        con.execute(sql, (symbol, int(interval_ms), int(ts),
                          float(o), float(h), float(l), float(c),
                          float(v or 0.0), now))
        n += 1
    return n


def _backup(path: str) -> str:
    """写前备份。★ 修生产数据的工具必须先能回滚。"""
    dst = "%s.bak-gaps-%s" % (path, dt.datetime.now().strftime("%Y%m%d%H%M%S"))
    shutil.copy2(path, dst)
    return dst


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="修复 market.db 的 K 线缺口")
    ap.add_argument("--db", default=MARKET_DB)
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--interval", type=int, default=0,
                    help="只处理这个周期（毫秒）；0=全部")
    ap.add_argument("--apply", action="store_true", help="真的写库")
    a = ap.parse_args(argv)

    if not os.path.exists(a.db):
        print("[x] 库不存在：%s" % a.db)
        return 2

    targets = [(iv, lb) for iv, lb in INTERVALS
               if not a.interval or int(a.interval) == iv]
    if not targets:
        print("[x] 未知周期：%s" % a.interval)
        return 2

    con = sqlite3.connect(a.db)
    try:
        total_missing = 0
        plan = []
        for iv, lb in targets:
            g = find_gaps(con, a.symbol, iv)
            total_missing += len(g["missing"])
            print("[%s] 已有 %d 根；1m 源 %d 根"
                  % (lb, g["have"], g["source_bars"]))
            if g["missing"]:
                print("    可补 %d 根：%s"
                      % (len(g["missing"]),
                         ", ".join(_human(x) for x in g["missing"][:12])))
                plan.append((iv, lb, g["missing"]))
            if g["partial"]:
                # ★ 不补：半桶补出来的 K 线看起来合法，实际少了下影线。
                print("    ⚠ %d 根 1m 不完整，**不补**（补了就是假数据）：%s"
                      % (len(g["partial"]),
                         ", ".join(_human(x) for x in g["partial"][:6])))

        if not plan:
            print("\n✅ 没有可补的缺口")
            return 0

        if not a.apply:
            print("\n共 %d 根待补。加 --apply 才会写库。" % total_missing)
            return 1

        bak = _backup(a.db)
        print("\n备份：%s" % bak)
        written = 0
        for iv, lb, buckets in plan:
            rows = build_rows(con, a.symbol, iv, buckets)
            n = apply_rows(con, a.symbol, iv, rows)
            con.commit()
            written += n
            print("  [%s] 已补 %d 根" % (lb, n))

        # 复核：补完必须真的没缺口了，否则「修好了」只是错觉。
        print("\n复核：")
        left = 0
        for iv, lb in targets:
            g = find_gaps(con, a.symbol, iv)
            left += len(g["missing"])
            print("  [%s] 仍缺 %d 根" % (lb, len(g["missing"])))
        if left:
            print("\n❌ 还有 %d 根没补上" % left)
            return 1
        print("\n✅ 全部补齐（共 %d 根）" % written)
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
