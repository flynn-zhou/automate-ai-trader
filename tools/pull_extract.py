# -*- coding: utf-8 -*-
"""Server-side slice extractor for tools/pull_daily.py (T204).

READ-ONLY on production DBs: every source is opened with mode=ro. The only
thing written is a scratch SQLite file under /tmp, which pull_daily.py copies
back and then deletes.

    .venv/bin/python /tmp/_pull_extract.py <from_ms> <to_ms> <out.db> <spec.json>

spec.json: [["kbar.db", "kbar_evolution", "ts"], ...]   (tscol null = full copy)

★ 为什么由「源库连接」去 ATTACH 快照片，而不是反过来（2026-12-09 实测）：
  生产库是 WAL 模式，且有些表的建表记录**还在 WAL 里没 checkpoint**。
  从快照片那侧 ATTACH 生产库时，读到的是**主文件的旧 schema** ——
  实测 kbar_evolution 直接「no such table」，而表其实有 82701 行。
  反过来做（源库连接 ATTACH 快照片 → 写 dst."t"）用的是源库自己的
  连接与快照，看到的就是它真正看到的那份 schema。

Prints one ASCII JSON line per table plus a final {"done": true, ...}.
Non-zero exit on any hard error so the caller can fail loudly.
"""
import json
import os
import sqlite3
import sys

DATA = os.environ.get("AI_TRADER_DATA", "/home/cryptobot/ai-trader/data")


def make_scratch(out):
    if os.path.exists(out):
        os.remove(out)
    con = sqlite3.connect(out)
    con.execute("CREATE TABLE _meta (db TEXT, tbl TEXT, rows INTEGER,"
                " min_ts INTEGER, max_ts INTEGER, tscol TEXT)")
    con.commit()
    con.close()


def main(argv):
    from_ms, to_ms = int(argv[0]), int(argv[1])
    out, spec_path = argv[2], argv[3]
    spec = json.load(open(spec_path, "r"))

    make_scratch(out)
    total = 0
    errors = []
    # 同一个源库只开一次连接（也少踩一次 WAL 快照不一致）
    by_db = {}
    for db, table, tscol in spec:
        by_db.setdefault(db, []).append((table, tscol))

    for db, items in by_db.items():
        path = os.path.join(DATA, db)
        if not os.path.exists(path):
            errors.extend(["%s: db missing" % db] * len(items))
            continue
        src = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            names = set(r[0] for r in src.execute(
                "SELECT name FROM main.sqlite_master WHERE type='table'"))
            src.execute("ATTACH DATABASE ? AS dst", (out,))
            try:
                for table, tscol in items:
                    if table not in names:
                        errors.append("%s.%s: table missing" % (db, table))
                        continue
                    cols = [r[1] for r in src.execute(
                        'PRAGMA main.table_info("%s")' % table)]
                    if tscol and tscol not in cols:
                        # 时间列必须真的存在：写错列名会让整片静默变空。
                        errors.append("%s.%s: no time column %s"
                                      % (db, table, tscol))
                        continue
                    src.execute('DROP TABLE IF EXISTS dst."%s"' % table)
                    if tscol:
                        src.execute(
                            'CREATE TABLE dst."%s" AS SELECT * FROM main."%s"'
                            ' WHERE "%s" >= ? AND "%s" < ?'
                            % (table, table, tscol, tscol), (from_ms, to_ms))
                    else:
                        src.execute(
                            'CREATE TABLE dst."%s" AS SELECT * FROM main."%s"'
                            % (table, table))
                    n = list(src.execute(
                        'SELECT COUNT(*) FROM dst."%s"' % table))[0][0]
                    lo = hi = None
                    if tscol and n:
                        lo, hi = list(src.execute(
                            'SELECT MIN("%s"), MAX("%s") FROM dst."%s"'
                            % (tscol, tscol, table)))[0]
                    src.execute("INSERT INTO dst._meta VALUES (?,?,?,?,?,?)",
                                (db, table, n, lo, hi, tscol))
                    src.commit()
                    total += n
                    print(json.dumps({"db": db, "table": table, "rows": n,
                                      "min": lo, "max": hi, "tscol": tscol},
                                     ensure_ascii=True))
            finally:
                src.execute("DETACH DATABASE dst")
        finally:
            src.close()

    print(json.dumps({"done": True, "total": total, "errors": errors},
                     ensure_ascii=True))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
