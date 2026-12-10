import sqlite3, os, time
f = lambda ms: time.strftime("%m-%d %H:%M", time.gmtime(int(ms)/1000)) if ms else "-"
kb = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/kbar.db"), uri=True)
# ★ 别名必须避开 h（最高价列），否则 group by 绑到列上 —— 这正是代码里踩过的坑
ev = kb.execute("select (ts/3600000)*3600000 as hour_ms, sum(vol), count(*), count(vol) from kbar_evolution where symbol=? and interval_ms=900000 group by hour_ms order by hour_ms", ("BTCUSDT",)).fetchall()
nz = kb.execute("select count(*), count(vol) from kbar_evolution where symbol=? and interval_ms=900000", ("BTCUSDT",)).fetchone()
kb.close()
rg = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/market_range.db"), uri=True)
h1 = dict(rg.execute("select ts, volume from bars_1h where symbol=?", ("BTCUSDT",)).fetchall())
rg.close()
print("15m 行数 %d，其中 vol 非空 %d" % (nz[0], nz[1]))
print("小时桶 %d（去重后应为 24 左右）" % len(ev))
print()
print("%-14s %12s %12s %7s %5s" % ("小时", "15m聚合", "bars_1h", "比值", "根数"))
ratios = []
for h, s, n, nv in ev:
    v1 = h1.get(int(h))
    if v1 is None or not float(v1): continue
    r = float(s or 0) / float(v1)
    ratios.append(r)
    print("%-14s %12.2f %12.2f %7.4f %5d" % (f(h), float(s or 0), float(v1), r, n))
if ratios:
    ratios.sort()
    print()
    print("重叠 %d 小时 | 比值 min %.4f 中位 %.4f max %.4f" % (len(ratios), ratios[0], ratios[len(ratios)//2], ratios[-1]))