import sqlite3, os, time, re
c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/market_pending.db"), uri=True)
cols = [r[1] for r in c.execute("PRAGMA table_info(pending_theses)")]
print("pending_theses 列:", cols)
rows = c.execute("select thesis_id, state, created_ts from pending_theses order by created_ts desc limit 400").fetchall()
print("总行数(取近400):", len(rows))
from collections import Counter
def form(tid):
    for k in ("倒V", "中继EMA", "三引线", "反包"):
        if tid.startswith(k) or k in tid[:20]: return k
    return tid.split("|")[0][:12]
print("按形态计数:", Counter(form(r[0]) for r in rows).most_common(8))
if rows:
    f = lambda ms: time.strftime("%m-%d %H:%M", time.gmtime(int(ms)/1000))
    print("最近一条:", f(rows[0][2]), "| 最早一条:", f(rows[-1][2]))
c.close()
print()
c2 = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/market_trade.db"), uri=True)
now = int(time.time()*1000)
rows2 = c2.execute("select action, reason from decisions where ts > ? order by ts desc limit 4000", (now-86400000,)).fetchall()
hits = [(a, r) for a, r in rows2 if r and any(k in r for k in ("倒V", "中继EMA", "三引线"))]
print("近 24h 决策里提到三种形态的条数:", len(hits))
for a, r in hits[:6]:
    print("  ", a, "|", str(r)[:110])
c2.close()