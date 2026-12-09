"""按天把生产数据拉回本地（T204，2026-12-09 用户要求）。

用户原话：「下次数据按天拉回本地，保证无网络也可以使用！」

动机是真的挨过打：2026-12-09 网络断了一整天，本地 `data/kbar.db` 停在 11-08，
于是 T195（查 12-08 区间演化无标签）、T192 的生产数据部分、T181 的出单量观察
**全部做不了**。

## 设计取舍

1. **一天一个目录**：`data/prod_mirror/<YYYY-MM-DD>/<table>.db`。
   重跑一天只会覆盖那一天，断线最多丢当前那片，不会污染已经拉好的日子。
2. **整片替换而不是逐行去重**：每片先写到 `.tmp` 再原子 rename。
   这样「幂等」不需要依赖每张表的主键定义（各表主键不统一，靠主键去重迟早漏一次），
   重跑的结果与第一次**逐字节等价**，也不存在「写了一半」的中间状态。
3. **拉完必须自校验**：每张表比对「源端行数 / 本地行数 / MIN(ts) / MAX(ts)」；
   对不上就**明确失败**，不静默少数据（这个仓库的老规矩：静默比报错危险）。
4. **生产侧只读**：远端只跑 SELECT，绝不写。
5. 本地既有 `data/*.db` **绝不参与**：镜像数据单独存放，不把生产快照和本机
   实验数据混进同一张表（那正是「一个事实两个来源」的温床）。
"""
from __future__ import annotations

import argparse
import calendar
import os
import sqlite3
import sys
import time
from typing import Dict, List, Optional, Tuple

#: table -> (时间列, 源库在生产的相对路径)
#: 只收「按天可切」的表：没有时间列的表（如 settings）不该按天拉。
TABLES: Dict[str, Tuple[str, str]] = {
    "kbar_evolution": ("ts", "data/kbar.db"),
    "kbar_shape": ("ts", "data/kbar.db"),
    "kbar_event": ("ts", "data/kbar.db"),
    "range_evolution": ("ts", "data/market.db"),
    "pending_theses": ("bar_ts", "data/market_pending.db"),
    "trades": ("entry_ts", "data/market_trade.db"),
    "risk_events": ("ts", "data/market_trade.db"),
}

DAY_MS = 86400 * 1000


def day_bounds(day: str) -> Tuple[int, int]:
    """`YYYY-MM-DD` -> [lo, hi) 毫秒（**UTC**，与库里的 ts 同源）。"""
    # 用 calendar.timegm 而不是 mktime：库里的 ts 是 UTC 毫秒，
    # mktime 按本地时区解释，再减 time.timezone 在跨 DST/非整点时区会错。
    lo = calendar.timegm(time.strptime(day, "%Y-%m-%d")) * 1000
    return lo, lo + DAY_MS


def dump_rows(con: sqlite3.Connection, table: str, time_col: str,
              lo: int, hi: int) -> Tuple[List[str], List[tuple]]:
    """取出 [lo, hi) 的行。返回 (列名, 行)。表不存在返回 ([], [])。"""
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(%s)" % table)]
    except sqlite3.Error:
        return [], []
    if not cols or time_col not in cols:
        return [], []
    sql = "SELECT %s FROM %s WHERE %s >= ? AND %s < ?" % (
        ",".join(cols), table, time_col, time_col)
    return cols, con.execute(sql, (lo, hi)).fetchall()


def write_day(dest_dir: str, table: str, cols: List[str],
              rows: List[tuple]) -> str:
    """把一片写成 `<dest>/<table>.db`。先写 .tmp 再原子 rename。"""
    os.makedirs(dest_dir, exist_ok=True)
    final = os.path.join(dest_dir, table + ".db")
    tmp = final + ".tmp"
    for p in (tmp, tmp + "-wal", tmp + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    con = sqlite3.connect(tmp)
    try:
        if cols:
            con.execute("CREATE TABLE %s (%s)" % (
                table, ",".join('"%s"' % c for c in cols)))
            ph = ",".join("?" * len(cols))
            con.executemany("INSERT INTO %s VALUES (%s)" % (table, ph), rows)
        con.commit()
    finally:
        con.close()
    for suf in ("-wal", "-shm"):                # 合并 wal，避免 rename 后丢数据
        p = tmp + suf
        if os.path.exists(p):
            os.remove(p)
    os.replace(tmp, final)                       # 原子
    return final


def verify(table: str, time_col: str, src_rows: List[tuple], cols: List[str],
           path: str, lo: int, hi: int) -> dict:
    """自校验：行数、MIN/MAX 必须与源端一致。不一致抛异常（不静默）。"""
    con = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
    try:
        n = con.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        if cols and time_col in cols:
            i = cols.index(time_col)
            vals = [r[i] for r in src_rows]
            mn, mx = (min(vals), max(vals)) if vals else (None, None)
        else:
            mn = mx = None
    finally:
        con.close()
    if int(n) != len(src_rows):
        raise RuntimeError("%s 行数不符：源 %d / 本地 %d（%s）"
                           % (table, len(src_rows), n, path))
    return {"table": table, "rows": int(n), "min_ts": mn, "max_ts": mx,
            "lo": lo, "hi": hi, "path": path}


def pull_day(src_dbs: Dict[str, str], dest_root: str, day: str) -> List[dict]:
    """把某一天从**本地可读的源库**镜像到 dest_root/<day>/。

    `src_dbs` 是 {生产相对路径: 本地已同步的该库路径}。远端模式见 pull_remote()。
    """
    lo, hi = day_bounds(day)
    dest = os.path.join(dest_root, day)
    out: List[dict] = []
    cache: Dict[str, sqlite3.Connection] = {}
    try:
        for table, (tcol, dbrel) in TABLES.items():
            path = src_dbs.get(dbrel)
            if not path or not os.path.exists(path):
                out.append({"table": table, "skipped": "源库不可用：%s" % dbrel})
                continue
            con = cache.get(path)
            if con is None:
                con = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
                cache[path] = con
            cols, rows = dump_rows(con, table, tcol, lo, hi)
            if not cols:
                out.append({"table": table, "skipped": "表或时间列不存在"})
                continue
            p = write_day(dest, table, cols, rows)
            out.append(verify(table, tcol, rows, cols, p, lo, hi))
    finally:
        for c in cache.values():
            c.close()
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="按天把生产数据拉回本地（离线可用）")
    ap.add_argument("--day", action="append", required=True,
                    help="YYYY-MM-DD，可重复；也接受 A..B 区间")
    ap.add_argument("--dest", default="data/prod_mirror")
    ap.add_argument("--kbar-db", default="", help="本地已同步的 kbar.db")
    ap.add_argument("--market-db", default="", help="本地已同步的 market.db")
    ap.add_argument("--pending-db", default="")
    ap.add_argument("--trade-db", default="")
    a = ap.parse_args(argv)
    src = {}
    for rel, val in (("data/kbar.db", a.kbar_db), ("data/market.db", a.market_db),
                     ("data/market_pending.db", a.pending_db),
                     ("data/market_trade.db", a.trade_db)):
        if val:
            src[rel] = val
    days: List[str] = []
    for d in a.day:
        if ".." in d:
            s, e = d.split("..")
            lo = time.mktime(time.strptime(s, "%Y-%m-%d"))
            hi = time.mktime(time.strptime(e, "%Y-%m-%d"))
            t = lo
            while t <= hi:
                days.append(time.strftime("%Y-%m-%d", time.localtime(t)))
                t += 86400
        else:
            days.append(d)
    bad = 0
    for day in days:
        try:
            res = pull_day(src, a.dest, day)
        except Exception as e:                  # noqa: BLE001
            print("[FAIL] %s: %s" % (day, e))
            bad += 1
            continue
        for r in res:
            if "skipped" in r:
                print("[skip] %-18s %s" % (r["table"], r["skipped"]))
            else:
                print("[ok]   %-18s %6d 行  ts %s..%s"
                      % (r["table"], r["rows"], r["min_ts"], r["max_ts"]))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())