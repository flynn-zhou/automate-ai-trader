# -*- coding: utf-8 -*-
"""多针吞没策略（MPIN）· K 线抓取：币安月度 zip -> 本地 sqlite。

为什么不用 fapi 逐页拉
----------------------
fapi 单次 1500 根，3m 两年 = 350,400 根 = 234 次请求。实测经 clash 代理
每次约 10s，全量要 40 分钟；而 data.binance.vision 的月度 zip 一个月一个
文件（3m 约 650KB），26 个月总共 ~25 秒。差两个数量级，且 zip 是官方
落库版，不会因为分页边界重复/漏根。

为什么必须走代理
----------------
本机直连 data.binance.vision 与 fapi.binance.com 都不通（地区封锁），
clash 在 127.0.0.1:4780 上；不走代理会一直超时。所以代理地址可由
AI_HTTP_PROXY 覆盖，默认就是 clash 那个端口。

口径
----
- 时间统一 **UTC 毫秒开盘时间**（与全仓一致，见 ai_trader/kbar/lines.py）。
- 只存原始 OHLCV；不在这里算任何指标（EMA 在 multipin.py 里算，避免两套）。
- 主键 (interval, open_time)：重跑幂等，不会把同一根插两遍。
- 当月月包可能还没生成（币安按月归档有延迟），所以月包 404 时自动回落到
  REST 逐页补当月剩余部分。**不许静默少数据**：每天每周期数量写进输出。

用法
----
    python tools/mp_fetch_klines.py                      # 默认 3m/15m/1h，2024-11 起
    python tools/mp_fetch_klines.py --intervals 3m --start 2025-01
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
import zipfile

BASE = "https://data.binance.vision/data/futures/um/monthly/klines"
FAPI = "https://fapi.binance.com/fapi/v1/klines"
SYMBOL = "BTCUSDT"
DEFAULT_DB = os.path.join("data", "mp_klines.db")
INTERVAL_MS = {"3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
               "1h": 3_600_000, "4h": 14_400_000}

SCHEMA = """
CREATE TABLE IF NOT EXISTS klines (
    interval   TEXT    NOT NULL,
    open_time  INTEGER NOT NULL,
    o REAL, h REAL, l REAL, c REAL, v REAL,
    PRIMARY KEY (interval, open_time)
);
CREATE INDEX IF NOT EXISTS ix_klines_interval_time ON klines(interval, open_time);
"""


def _proxy() -> str:
    return os.environ.get("AI_HTTP_PROXY", "http://127.0.0.1:4780")


def _opener():
    p = _proxy()
    if not p:
        return urllib.request.build_opener()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": p, "https": p}))


def _months(start: str, end: str):
    y, m = int(start[:4]), int(start[5:7])
    ey, em = int(end[:4]), int(end[5:7])
    while (y, m) <= (ey, em):
        yield "%04d-%02d" % (y, m)
        m += 1
        if m == 13:
            y, m = y + 1, 1


def _parse_csv(raw: bytes):
    """币安 CSV：no header（老）或带 header（2025 起部分文件）。

    认 header 的办法是看第一行第一个字段能不能转 float —— 不看行数、不看
    列数，因为两种格式列数一样，只有内容不同。
    """
    text = raw.decode("utf-8", "replace")
    rdr = csv.reader(io.StringIO(text))
    rows = []
    for i, r in enumerate(rdr):
        if not r:
            continue
        try:
            ot = int(float(r[0]))
        except ValueError:
            continue  # header 行
        rows.append((ot, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])))
    return rows


def fetch_month(opener, interval: str, month: str):
    url = "%s/%s/%s/%s-%s-%s.zip" % (BASE, SYMBOL, interval, SYMBOL, interval, month)
    try:
        blob = opener.open(url, timeout=90).read()
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = z.namelist()[0]
        return _parse_csv(z.read(name))


def fetch_rest(opener, interval: str, start_ms: int, end_ms: int):
    out = []
    cur = start_ms
    while cur < end_ms:
        url = "%s?symbol=%s&interval=%s&startTime=%d&limit=1500" % (FAPI, SYMBOL, interval, cur)
        try:
            d = json.loads(opener.open(url, timeout=40).read().decode())
        except urllib.error.HTTPError as e:
            print("  REST %s %s" % (e.code, url), file=sys.stderr)
            break
        if not d:
            break
        for r in d:
            out.append((int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])))
        nxt = int(d[-1][0]) + INTERVAL_MS[interval]
        if nxt <= cur:
            break
        cur = nxt
        if len(d) < 1500:
            break
    return out


def store(db: str, interval: str, rows) -> int:
    if not rows:
        return 0
    con = sqlite3.connect(db)
    try:
        before = con.execute("select count(*) from klines where interval=?", (interval,)).fetchone()[0]
        con.executemany(
            "insert or replace into klines(interval,open_time,o,h,l,c,v) values(?,?,?,?,?,?,?)",
            [(interval,) + r for r in rows])
        con.commit()
        after = con.execute("select count(*) from klines where interval=?", (interval,)).fetchone()[0]
        return after - before
    finally:
        con.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="抓币安 K 线月度 zip 入库")
    ap.add_argument("--intervals", default="3m,15m,1h")
    ap.add_argument("--start", default="2024-11", help="YYYY-MM（含）")
    ap.add_argument("--end", default=None, help="YYYY-MM（含），默认当月")
    ap.add_argument("--db", default=DEFAULT_DB)
    a = ap.parse_args(argv)

    now = dt.datetime.now(dt.timezone.utc)
    end = a.end or now.strftime("%Y-%m")
    os.makedirs(os.path.dirname(a.db) or ".", exist_ok=True)
    con = sqlite3.connect(a.db)
    con.executescript(SCHEMA)
    con.close()

    opener = _opener()
    report = {}
    for interval in [x.strip() for x in a.intervals.split(",") if x.strip()]:
        if interval not in INTERVAL_MS:
            print("跳过未知周期", interval, file=sys.stderr)
            continue
        total_new, total_rows = 0, 0
        for month in _months(a.start, end):
            rows = fetch_month(opener, interval, month)
            if rows is None:
                print("  %s %s 无月包 -> REST 补" % (interval, month))
                m0 = dt.datetime.strptime(month + "-01", "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
                y, m = int(month[:4]), int(month[5:7])
                m1 = dt.datetime(y + (1 if m == 12 else 0), 1 if m == 12 else m + 1, 1, tzinfo=dt.timezone.utc)
                rows = fetch_rest(opener, interval, int(m0.timestamp() * 1000), int(m1.timestamp() * 1000))
            new = store(a.db, interval, rows)
            total_new += new
            total_rows += len(rows)
            if new or rows:
                print("  %s %s  %6d 行 (新 %5d)" % (interval, month, len(rows), new))
        report[interval] = {"rows_in": total_rows, "new": total_new}
        print("%s 完成: 读入 %d 行, 新增 %d 行" % (interval, total_rows, total_new))

    con = sqlite3.connect(a.db)
    print("\n== 落库自校验 ==")
    for interval, _, n, lo, hi in con.execute(
            "select interval,count(*),count(*),min(open_time),max(open_time) from klines group by interval"):
        span_ms = INTERVAL_MS.get(interval, 0)
        expect = (hi - lo) // span_ms + 1 if span_ms else 0
        print("  %-4s %7d 根  %s -> %s  期望 %d 根  缺口 %d" % (
            interval, n,
            dt.datetime.utcfromtimestamp(lo / 1000).strftime("%Y-%m-%d %H:%M"),
            dt.datetime.utcfromtimestamp(hi / 1000).strftime("%Y-%m-%d %H:%M"),
            expect, expect - n))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
