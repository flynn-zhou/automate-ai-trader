# -*- coding: utf-8 -*-
"""一次性诊断：看最近的风险事件与桥接结果（裁决 C 线上核对用）。"""
import os
import sqlite3

db_path = os.environ.get("AI_DB_PATH") or "data/ai_trader.db"
print("db:", db_path)
con = sqlite3.connect(db_path)
cols = [r[1] for r in con.execute("PRAGMA table_info(risk_events)")]
print("risk_events 列:", cols)
order = "rowid DESC"
for row in con.execute(
        "select kind, substr(detail,1,110) from risk_events "
        "order by %s limit 12" % order):
    print(row)
