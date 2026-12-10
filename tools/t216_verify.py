# -*- coding: utf-8 -*-
import os, sys, types, logging, json
_here = os.path.dirname(os.path.abspath(__file__))
for _p in (os.getcwd(), _here, os.path.dirname(_here)):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
logging.basicConfig(level=logging.ERROR)
from ai_trader import main as M
from ai_trader.trading.plan_source import PlanSource, resolve_range_db

cfg = types.SimpleNamespace(store=types.SimpleNamespace(path="data/market_trade.db"),
                            trading=types.SimpleNamespace(strategy="pending"))
lines = M.kbar_lines_for(cfg)
book = lines() if lines else None
base = os.path.dirname(os.path.abspath(cfg.store.path))
src = PlanSource(book_provider=lines, kbar_db=M._kbar_db_path(cfg),
                 range_db=resolve_range_db(base), symbol="BTCUSDT")
vols = src._h1_volumes()
b1h = src._bars_1h(None)
ws = src._windows(b1h, book)
slots = [sum(1 for b in b1h if w.contains(int(b.ts) + 3600000)) for w in ws]
print("量能小时桶: %d（应 ~3057）" % len(vols))
print("有量根数: %d / %d" % (sum(1 for v in vols.values() if v > 0), len(vols)))
print("★ 生产真实路径窗口数: %d（修复前 1，预期 ~52）" % len(ws))
print("1h 槽位合计: %d | 每窗 min/中位/max: %s/%s/%s"
      % (sum(slots), min(slots) if slots else 0,
         sorted(slots)[len(slots)//2] if slots else 0, max(slots) if slots else 0))
