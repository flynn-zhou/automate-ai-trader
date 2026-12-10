import sqlite3, os
p = "data/kbar.db"
c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(p), uri=True)
print("表:", [r[0] for r in c.execute("select name from sqlite_master where type='table'")])
for t in ("kbar_evolution", "bars_1h", "kbar_bar"):
    try:
        n = c.execute("select count(*) from %s" % t).fetchone()[0]
    except Exception as e:
        print(t, "-> 不存在或查询失败:", str(e)[:50]); continue
    print("%-16s 行数 %8d" % (t, n))
print()
try:
    for iv, n, mn, mx in c.execute(
        "select interval_ms, count(*), min(ts), max(ts) from kbar_evolution group by interval_ms"):
        import datetime as dt
        f = lambda ms: dt.datetime.utcfromtimestamp(ms/1000).strftime("%Y-%m-%d %H:%M")
        print("kbar_evolution interval=%s 行数 %6d  %s → %s" % (iv, n, f(mn), f(mx)))
except Exception as e:
    print("evolution 统计失败:", e)
print()
rows = c.execute("select (ts/3600000)*3600000 as hour_ms, count(*), sum(vol) from kbar_evolution where interval_ms=900000 group by hour_ms order by hour_ms").fetchall()
print("15m → 小时桶数:", len(rows))
if rows:
    import datetime as dt
    f = lambda ms: dt.datetime.utcfromtimestamp(ms/1000).strftime("%Y-%m-%d %H:%M")
    print("最早:", f(rows[0][0]), "最晚:", f(rows[-1][0]))
c.close()