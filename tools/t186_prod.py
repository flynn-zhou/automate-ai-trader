# -*- coding: utf-8 -*-
import os, sys, types, logging
_here = os.path.dirname(os.path.abspath(__file__))
for _p in (os.getcwd(), _here, os.path.dirname(_here)):
    if _p and _p not in sys.path: sys.path.insert(0, _p)
logging.basicConfig(level=logging.ERROR)
from ai_trader import main as M
from ai_trader.trading import pending_plan as P
from ai_trader.trading.plan_source import PlanSource, resolve_range_db, _ro, _H1Bar

cfg = types.SimpleNamespace(store=types.SimpleNamespace(path="data/market_trade.db"),
                            trading=types.SimpleNamespace(strategy="pending"))
lines = M.kbar_lines_for(cfg)
book = lines()
base = os.path.dirname(os.path.abspath(cfg.store.path))
rdb = resolve_range_db(base)
src = PlanSource(book_provider=lines, kbar_db=M._kbar_db_path(cfg), range_db=rdb,
                 symbol="BTCUSDT",
                 vol_by_tag_provider=lambda: dict(P.WINDOW_VOL_MULT_BY_TAG))

# bars_1h 的量能覆盖
con = _ro(rdb)
rows = con.execute("select ts, volume from bars_1h where symbol=? order by ts", ("BTCUSDT",)).fetchall()
con.close()
import datetime as dt
f = lambda ms: dt.datetime.utcfromtimestamp(ms/1000).strftime("%m-%d %H:%M")
nonz = [r for r in rows if float(r[1] or 0) > 0]
print("bars_1h 行数 %d | 量 >0 的 %d 根" % (len(rows), len(nonz)))
if rows: print("覆盖 %s → %s" % (f(rows[0][0]), f(rows[-1][0])))
vols_h1 = {int(r[0]): float(r[1] or 0.0) for r in rows}

b1h_src = src._bars_1h(None)
h1bar = [_H1Bar(b, vols_h1) for b in b1h_src]
tags = src._tags()
def tag_of(ts): return tags.get(((int(ts)//3600000)*3600000), ("", ""))
def line_of(ts, k):
    pt = book.at(k, int(ts) + 3600000)
    return None if pt is None else float(pt.price)

kw = dict(vol_mult=P.WINDOW_VOL_MULT, vol_win=P.WINDOW_VOL_WIN,
          vol_future=P.WINDOW_VOL_NEAR,
          vol_mult_by_tag=dict(P.WINDOW_VOL_MULT_BY_TAG),
          extra_bars=P.WINDOW_EXTRA_BARS)
real = P.build_open_windows

def run(label, **over):
    k2 = dict(kw); k2.update(over)
    ws = real(h1bar, tag_of, line_of, **k2)
    slots = [sum(1 for b in h1bar if w.contains(int(b.ts)+3600000)) for w in ws]
    tot = sum(slots)
    print("%-40s 窗口 %3d | 1h 槽位 %4d | 每窗 min/中位/max = %s/%s/%s"
          % (label, len(ws), tot,
             min(slots) if slots else 0,
             sorted(slots)[len(slots)//2] if slots else 0,
             max(slots) if slots else 0))
    if ws:
        w0 = ws[0]
        print("    首窗 start=%d end=%d 跨度=%dh dir=%s k2keys=%s"
              % (w0.start_ms, w0.end_ms,
                 (w0.end_ms - w0.start_ms) // 3600000 + 1, w0.direction,
                 ",".join(sorted(k for k in k2 if k in ("start_at", "vol_future")))))
    return len(ws), tot, slots

print()
print("=== 用 bars_1h.volume 作量能（生产 1h 全历史）===")
b = run("vol_future=2 start_at=breakout", start_at="breakout", vol_future=2)
f2 = run("vol_future=2 start_at=forming ", start_at="forming", vol_future=2)
print()
print("=== D1=乙 口径（vol_future=0，只看突破根当时已知量的回测口径）===")
z_b = run("vol_future=0 start_at=breakout", start_at="breakout", vol_future=0)
z_f = run("vol_future=0 start_at=forming ", start_at="forming", vol_future=0)
print()
print("D2 影响: 槽位 %d→%d (%+d, %.1f%%) | 窗口 %d→%d"
      % (b[1], f2[1], f2[1]-b[1], 100.0*(f2[1]-b[1])/b[1] if b[1] else 0, b[0], f2[0]))
print("D1 影响: 窗口 %d→%d (%+d) | 槽位 %d→%d (%+d)"
      % (b[0], z_b[0], z_b[0]-b[0], b[1], z_b[1], z_b[1]-b[1]))
print("两者同改(生产→回测口径+forming): 窗口 %d→%d | 槽位 %d→%d"
      % (b[0], z_f[0], b[1], z_f[1]))