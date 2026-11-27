# -*- coding: utf-8 -*-
"""把 `bars_1h` 整段重刷成**交易所官方** K 线，并重算区间四线与事件。

为什么需要它
------------
`bars_1h` 里的历史是回填（币安官方 15m 聚合）来的，那部分是对的；但每一次
实时推进（`range.live.advance`）都会把 `market.db` 的本地聚合 1h 写进来，
而本地 1h 会因为 WS 断线/重启丢成交。2026-11-27 实测：

    2746 根里与官方不一致     约 24%（坏段从 2026-11-16 23:00 起）
    振幅不足真值 80%          19.4%（最坏一根 0.1 点 vs 官方 1334.7 点）

这个数字会一路乘进定价（`target = 1h_amp × target_mult`），所以必须整段修，
而不是只修最近几根 —— 库里根本没有"哪根是坏的"的完整记录，只有重刷能定案。

修完会同时改变**区间四线**的数值：四线的边界是从 high/low 推出来的，
换了正确的高低，边界自然跟着动。这是"改用正确数据"的必然结果，不是回归。

用法
----
    python tools/rebuild_range_1h.py --symbol BTCUSDT --dry-run   # 只看差异
    python tools/rebuild_range_1h.py --symbol BTCUSDT             # 真刷

安全措施
--------
  · 刷之前用 sqlite3 的在线 backup API 备份（WAL 模式下直接拷文件会漏掉
    还没 checkpoint 的提交，那种"备份"看着成功、恢复时少了最后一段）
  · `--dry-run` 不写任何东西，先看清差异量级
  · 取不到官方数据的那些 ts **保留原值**并把 src 置 NULL（= 来源未知），
    绝不用"猜的值"填 —— 决策闸只认 official，NULL 会被拦住
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.market import official as off                    # noqa: E402
from ai_trader.range.engine import WARMUP_1H_BARS, build, ts8   # noqa: E402
from ai_trader.range.store import (SRC_OFFICIAL, RangeStore,    # noqa: E402
                                   rows_from_bars, rows_from_events,
                                   rows_from_states)

H1_MS = 3_600_000


def _backup(db_path: str) -> str:
    """在线备份（WAL 安全）。返回备份文件路径。"""
    dst = "%s.bak_%s" % (db_path, time.strftime("%Y%m%d_%H%M%S"))
    src = sqlite3.connect(db_path)
    try:
        out = sqlite3.connect(dst)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    return dst


def _load_old(db_path: str, symbol: str):
    """读现有 bars_1h。

    ★ 必须容忍**还没有 src 列**的老库：补列是 `RangeStore.__init__` 的迁移做的，
      而本函数在它之前跑（要在 RangeStore 之前看清现状）。直接 `SELECT src`
      会报 "no such column"，工具第一步就崩 —— 实测就是这么崩的。
    """
    con = sqlite3.connect(db_path)
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(bars_1h)").fetchall()]
        sel = ("ts, open, high, low, close, volume, src" if "src" in cols
               else "ts, open, high, low, close, volume, NULL AS src")
        rows = con.execute(
            "SELECT %s FROM bars_1h WHERE symbol=? ORDER BY ts" % sel,
            (symbol,)).fetchall()
    finally:
        con.close()
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--range-db", default="data/market_range.db")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-backup", action="store_true")
    ap.add_argument("--fapi", default=off.DEFAULT_FAPI)
    a = ap.parse_args(argv)

    if not os.path.exists(a.range_db):
        print("[重刷] 找不到库：%s" % a.range_db)
        return 2

    old = _load_old(a.range_db, a.symbol)
    print("[重刷] 现有 bars_1h: %d 根，%s ~ %s"
          % (len(old), ts8(old[0][0]) if old else "-",
             ts8(old[-1][0]) if old else "-"))
    if not old:
        print("[重刷] 库里没有 1h，先跑 tools/backfill_range_evolution.py")
        return 2

    # 已经在 official 的比例 —— 重刷前先看一眼，别把好的也当坏的
    n_off = sum(1 for r in old if len(r) > 6 and r[6] == SRC_OFFICIAL)
    print("[重刷] 其中已标记 official: %d 根（%.1f%%）"
          % (n_off, 100.0 * n_off / len(old)))

    start = int(old[0][0])
    now = int(time.time() * 1000)
    print("[重刷] 拉官方 1h：%s 起 ..." % ts8(start))
    raw = off.fetch_range(a.fapi, a.symbol, "1h", start, end_ms=now)
    print("[重刷] 实拉官方 %d 根" % len(raw))

    good = {}
    for r in raw:
        got = off.parse_ohlcv(r, H1_MS, now_ms=now)
        if got is not None:
            good[int(got[0])] = got
    print("[重刷] 通过校验 %d 根（未收盘/畸形已剔除）" % len(good))

    if not good:
        print("[重刷] 失败：一根官方数据都没拿到，什么都不改")
        return 3

    # ---- 差异统计（这就是"坏数据"的体检报告）----
    worse = []
    for r in old:
        ts = int(r[0])
        g = good.get(ts)
        if g is None:
            continue
        amp_old = float(r[2]) - float(r[3])
        amp_new = float(g[2]) - float(g[3])
        dmax = max(abs(float(r[1]) - g[1]), abs(float(r[2]) - g[2]),
                   abs(float(r[3]) - g[3]), abs(float(r[4]) - g[4]))
        if dmax > 0.11:
            worse.append((ts, dmax, amp_old, amp_new))
    worse.sort(key=lambda x: -x[1])
    print("\n[重刷] 与官方不一致: %d / %d 根" % (len(worse), len(old)))
    if worse:
        print("[重刷] 偏差最大的 5 根：")
        for ts, dmax, ao, an in worse[:5]:
            print("   %s  最大偏差 %7.1f  振幅 旧 %7.1f -> 新 %7.1f"
                  % (ts8(ts), dmax, ao, an))
        sev = [w for w in worse if w[3] > 0 and w[2] < w[3] * 0.8]
        print("[重刷] 其中振幅不足真值 80%% 的: %d 根（这些会改变止损/止盈定价）"
              % len(sev))

    if a.dry_run:
        print("\n[重刷] --dry-run，未写库")
        return 0

    # ---- 备份 ----
    if not a.no_backup:
        b = _backup(a.range_db)
        print("[重刷] 已备份 -> %s (%.1f MB)"
              % (b, os.path.getsize(b) / 1e6))

    # ---- 组装最终序列：官方优先，取不到的保留原值（src=NULL）----
    final_official, final_unknown = [], []
    for r in old:
        ts = int(r[0])
        g = good.get(ts)
        if g is not None:
            final_official.append(g)
        else:
            final_unknown.append((ts, r[1], r[2], r[3], r[4], r[5]))
    print("[重刷] 将写入 official %d 根，保留未验证 %d 根"
          % (len(final_official), len(final_unknown)))

    bars = [tuple(int(x) if i == 0 else float(x) for i, x in enumerate(b))
            for b in (final_official + final_unknown)]
    bars.sort(key=lambda b: b[0])
    if len(bars) < WARMUP_1H_BARS:
        print("[重刷] 警告：只有 %d 根 < 引擎预热 %d，四线可能算不出"
              % (len(bars), WARMUP_1H_BARS))

    # ---- ① 重写 bars_1h ----
    store = RangeStore(a.range_db)
    try:
        con = store._con                     # 同库同连接，避免两套写锁
        con.execute("DELETE FROM bars_1h WHERE symbol=?", (a.symbol,))
        con.commit()
        n_off_w = store.upsert_bars_1h(
            a.symbol, rows_from_bars(final_official, ts8), src=SRC_OFFICIAL)
        n_unk_w = store.upsert_bars_1h(
            a.symbol, rows_from_bars(final_unknown, ts8), src=None)
        print("[重刷] bars_1h 写入: official=%d unknown=%d" % (n_off_w, n_unk_w))

        # ---- ② 重算四线与事件 ----
        t0 = time.time()
        events, states = build(bars)
        print("[重刷] 引擎: states=%d events=%d 耗时 %.1fs"
              % (len(states), len(events), time.time() - t0))
        if not states:
            print("[重刷] 失败：states 为空。bars_1h 已重写，四线未动 —— "
                  "请检查预热根数")
            return 4
        ns = store.upsert_states(a.symbol, rows_from_states(states, ts8))
        ne = store.replace_events(a.symbol,
                                  rows_from_events(events, ts8))
        print("[重刷] 四线写入: states=%d events=%d" % (ns, ne))
        print("[重刷] 当前计数: %s" % store.counts(a.symbol))
    finally:
        store.close()

    # ---- ③ 验收：重读一遍，逐根对官方 ----
    con = sqlite3.connect(a.range_db)
    try:
        chk = con.execute(
            "SELECT ts, open, high, low, close, src FROM bars_1h "
            "WHERE symbol=? ORDER BY ts", (a.symbol,)).fetchall()
    finally:
        con.close()
    bad = 0
    no_src = 0
    for r in chk:
        ts = int(r[0])
        if r[5] != SRC_OFFICIAL:
            no_src += 1
        g = good.get(ts)
        if g is None:
            continue
        if max(abs(float(r[1]) - g[1]), abs(float(r[2]) - g[2]),
               abs(float(r[3]) - g[3]), abs(float(r[4]) - g[4])) > 0.11:
            bad += 1
    print("\n[重刷] 验收：%d 根，与官方仍不一致 %d 根，src 非 official %d 根"
          % (len(chk), bad, no_src))
    print("[重刷] %s" % ("通过 ✅" if bad == 0 else "仍有差异 ❌"))
    return 0 if bad == 0 else 5


if __name__ == "__main__":
    raise SystemExit(main())
