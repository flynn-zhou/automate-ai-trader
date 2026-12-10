import sqlite3, os, datetime as dt
c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/kbar.db"), uri=True)
f = lambda v: dt.datetime.utcfromtimestamp(float(v)/1000).strftime("%Y-%m-%d %H:%M") if v and float(v) > 1e11 else str(v)
print("--- kbar_meta ---")
try:
    cols = [r[1] for r in c.execute("PRAGMA table_info(kbar_meta)")]
    print("列:", cols)
    for row in c.execute("select * from kbar_meta"):
        print("  ", dict(zip(cols, row)))
except Exception as e:
    print("meta 读取失败:", e)
print()
print("--- kbar_evolution 各 interval 覆盖 ---")
for iv, n, mn, mx in c.execute("select interval_ms, count(*), min(ts), max(ts) from kbar_evolution group by interval_ms"):
    print("  interval=%-7s 行数 %6d  %s → %s" % (iv, n, f(mn), f(mx)))
print()
print("--- kbar_line 覆盖（线值）---")
for k, n, mn, mx in c.execute("select line_key, count(*), min(ts), max(ts) from kbar_line group by line_key order by n desc limit 12") if False else []:
    pass
for k, n, mn, mx in c.execute("select line_key, count(*) as n, min(ts), max(ts) from kbar_line group by line_key order by n desc"):
    print("  %-22s %6d  %s → %s" % (k, n, f(mn), f(mx)))
c.close()
print()
print("--- market_range.db bars_1h 覆盖 ---")
c2 = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/market_range.db"), uri=True)
n, mn, mx = c2.execute("select count(*), min(ts), max(ts) from bars_1h").fetchone()
print("  bars_1h %d 根  %s → %s" % (n, f(mn), f(mx)))
n2 = c2.execute("select count(*) from range_evolution").fetchone()[0]
print("  range_evolution %d 行" % n2)
c2.close()