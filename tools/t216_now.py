# -*- coding: utf-8 -*-
import os, sys, types, time, logging
_here = os.path.dirname(os.path.abspath(__file__))
for _p in (os.getcwd(), _here, os.path.dirname(_here)):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
logging.basicConfig(level=logging.ERROR)
from ai_trader import main as M
from ai_trader.trading.plan_source import PlanSource, resolve_range_db

cfg = types.SimpleNamespace(store=types.SimpleNamespace(path="data/market_trade.db"),
                            trading=types.SimpleNamespace(strategy="pending"))
lines = M.kbar_lines_for(cfg); book = lines() if lines else None
base = os.path.dirname(os.path.abspath(cfg.store.path))
src = PlanSource(book_provider=lines, kbar_db=M._kbar_db_path(cfg),
                 range_db=resolve_range_db(base), symbol="BTCUSDT")
b1h = src._bars_1h(None)
ws = src._windows(b1h, book)
f = lambda ms: time.strftime("%m-%d %H:%M", time.gmtime(int(ms)/1000))
now = int(time.time()*1000)
print("当前 UTC: %s | 最新 1h bar: %s" % (f(now), f(b1h[-1].ts)))
print("窗口 %d 个；最后 4 个：" % len(ws))
for w in ws[-4:]:
    live = "  <== 覆盖当前" if w.contains(now) else ""
    print("  %s → %s  dir=%s%s" % (f(w.start_ms), f(w.end_ms), w.direction, live))
last = ws[-1]
print("最后窗口结束距今: %.1f 小时" % ((now - last.end_ms) / 3600000.0))
