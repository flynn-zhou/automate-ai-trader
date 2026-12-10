import sqlite3, time
c = sqlite3.connect("file:data/market_trade.db?mode=ro", uri=True)
now = int(time.time()*1000)
print("--- pending_theses 近 7 天按 kind/形态 ---")
try:
    cols = [r[1] for r in c.execute("PRAGMA table_info(pending_theses)")]
    print("列:", cols[:14])
    for row in c.execute("select thesis_id, state, note from pending_theses order by rowid desc limit 6"):
        print("  ", str(row[0])[:46], "|", row[1], "|", str(row[2])[:40])
except Exception as e:
    print("查询失败:", e)
print()
print("--- 近 24h 决策里带形态名的明细（前 12 条）---")
try:
    rows = c.execute("select ts, action, substr(detail,1,150) from decisions where ts > ? and action like \"pending%\" order by ts desc limit 12", (now-86400000,)).fetchall()
    for ts, a, d in rows:
        print("  ", time.strftime("%m-%d %H:%M", time.gmtime(ts/1000)), a, "|", d)
except Exception as e:
    print("查询失败:", e)
c.close()