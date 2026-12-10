import sqlite3, os, glob
for p in sorted(glob.glob("data/*.db")):
    try:
        c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(p), uri=True)
        ts = [r[0] for r in c.execute("select name from sqlite_master where type='table'")]
        c.close()
    except Exception as e:
        print(p, "打开失败:", str(e)[:40]); continue
    hit = [t for t in ts if "thes" in t or "pending" in t.lower()]
    print("%-28s 表 %2d | 相关: %s" % (os.path.basename(p), len(ts), hit or "-"))
c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath("data/market_trade.db"), uri=True)
cols = [r[1] for r in c.execute("PRAGMA table_info(decisions)")]
print()
print("decisions 列:", cols)
c.close()