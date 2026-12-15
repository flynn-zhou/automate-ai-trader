# -*- coding: utf-8 -*-
"""一次性探针：测量 plan_source 在每个「确认根」当轮到底产出几条计划。

不改任何被测代码，只调用：
    CH.detect_long(全历史)              -> 55 条信号的 fill_i 偏移分布
    PS.PlanSource.plans(ctx=截至确认根) -> 该轮真实产出条数 / 丢弃原因

用法： python tools/diag_probe_plan_emit.py [limit]
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import chan_pb_long as CH
from ai_trader.trading import pending_plan as P
from ai_trader.trading import plan_source as PS
from ai_trader.trading import thesis as T
from ai_trader.trading.multipin import Bar

LOCAL = dt.timedelta(hours=8)
DB = os.path.join(ROOT, "data", "mp_klines.db")


def fmt(ms):
    return (dt.datetime.utcfromtimestamp(int(ms) / 1000.0) + LOCAL
            ).strftime("%Y-%m-%d %H:%M")


def load_klines(iv, path=DB):
    import sqlite3
    uri = "file:%s?mode=ro" % path.replace("\\", "/")
    con = sqlite3.connect(uri, uri=True)
    try:
        rows = con.execute(
            "select open_time,o,h,l,c,v from klines where interval=?"
            " order by open_time", (iv,)).fetchall()
    finally:
        con.close()
    return [Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                float(r[4]), float(r[5])) for r in rows]


def main(argv):
    limit = int(argv[1]) if len(argv) > 1 else 0
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    b15 = load_klines("15m")
    b5 = load_klines("5m")
    print("15m=%d 5m=%d" % (len(b15), len(b5)))
    t0 = time.time()
    sigs = CH.detect_long(b15, fine5=b5)
    print("detect_long(全历史) = %d 条信号（%.1fs）" % (len(sigs), time.time() - t0))
    offs = {}
    for s in sigs:
        offs[s.fill_i - s.confirm_i] = offs.get(s.fill_i - s.confirm_i, 0) + 1
    print("成交根偏移分布（fill_i - confirm_i）：%s"
          % ", ".join("%+d:%d" % (k, offs[k]) for k in sorted(offs)))
    print("其中偏移 0 的 = %d 条" % offs.get(0, 0))

    rows = []
    t0 = time.time()
    for idx, s in enumerate(sigs, 1):
        ci = int(s.confirm_i)
        ctx = P.PlanContext(bars15=b15[:ci + 1], book=T.LineBook(),
                            bars_5m=b5, windows=[])
        src = PS.PlanSource(trade_db="", shadow_db="")
        plans, stats = src.plans(ctx=ctx)
        chan = [p for p in plans if p.kind == CH.KIND]
        st = {k: v for k, v in stats.items() if CH.KIND in k}
        rows.append((idx, ci, s.fill_i, len(chan), st,
                     float(chan[0].order_price) if chan else 0.0,
                     float(s.entry), float(s.stop)))
        print("  %2d/%d 确认根 %s  偏移 %+d  -> 产出 %d 条  %s"
              % (idx, len(sigs), fmt(b15[ci].ts), s.fill_i - ci, len(chan),
                 " ".join("%s=%s" % (k.split(":")[-1], v) for k, v in st.items())))
        if limit and idx >= limit:
            break
    n_emit = sum(1 for r in rows if r[3] > 0)
    print("")
    print("汇总：探测信号 %d 条 ｜ 逐轮实际产出计划的确认根 = %d 个 ｜ 用时 %.1fs"
          % (len(rows), n_emit, time.time() - t0))
    bad = [r for r in rows if r[3] and abs(r[5] - r[6]) > 1e-9]
    print("计划挂单价 != 探测器 entry 的：%d 条" % len(bad))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
