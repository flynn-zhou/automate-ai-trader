import sqlite3, os, time
from collections import Counter
c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/market_pending.db"), uri=True)
rows = c.execute("select kind, family, state, bar_ts from pending_theses order by bar_ts desc limit 500").fetchall()
print("pending_theses 近 500 条")
print("  按 kind:", Counter(r[0] for r in rows).most_common(10))
print("  按 family:", Counter(r[1] for r in rows).most_common(10))
print("  按 state:", Counter(r[2] for r in rows).most_common(8))
if rows:
    f = lambda ms: time.strftime("%m-%d %H:%M", time.gmtime(int(ms)/1000))
    print("  bar_ts 范围:", f(rows[-1][3]), "→", f(rows[0][3]))
c.close()