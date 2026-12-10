import sqlite3, os, json, time
f = lambda ms: time.strftime("%m-%d %H:%M", time.gmtime(int(ms)/1000)) if ms else "-"
kb = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/kbar.db"), uri=True)
print("--- kbar_meta: last_build_facts / 覆盖率 ---")
for k, v, u in kb.execute("select key, value, updated_at from kbar_meta order by key"):
    if "facts" in k or "coverage" in k or "params" in k:
        try: d = json.loads(v)
        except Exception: d = v
        print("  %-42s %s" % (k, str(d)[:180]))
print()
print("--- 重叠日：两种量能口径对比（15m 聚合 vs bars_1h.volume）---")
ev = kb.execute("select (ts/3600000)*3600000 as h, sum(vol) from kbar_evolution where symbol=? and interval_ms=900000 group by h order by h", ("BTCUSDT",)).fetchall()
kb.close()
rg = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/market_range.db"), uri=True)
h1 = dict(rg.execute("select ts, volume from bars_1h where symbol=?", ("BTCUSDT",)).fetchall())
rg.close()
print("  kbar_evolution 小时桶 %d | bars_1h 根 %d" % (len(ev), len(h1)))
print("  %-14s %14s %14s %8s" % ("小时", "15m聚合", "bars_1h", "比值"))
both = 0; diffs = []
for h, v15 in ev:
    v1 = h1.get(int(h))
    if v1 is None: continue
    both += 1
    r = (float(v15) / float(v1)) if float(v1) else 0.0
    diffs.append(r)
    if both <= 8:
        print("  %-14s %14.3f %14.3f %8.4f" % (f(h), float(v15), float(v1), r))
if diffs:
    diffs.sort()
    print("  重叠 %d 小时 | 比值 min %.4f 中位 %.4f max %.4f"
          % (both, diffs[0], diffs[len(diffs)//2], diffs[-1]))
    print("  → 若比值恒≈1，说明两种口径同源，换源安全；若差异大，换源会改变窗口集")