# -*- coding: utf-8 -*-
import os, sys, types, logging
_here = os.path.dirname(os.path.abspath(__file__))
for _p in (os.getcwd(), _here, os.path.dirname(_here)):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
logging.basicConfig(level=logging.ERROR)
from ai_trader import main as M
from ai_trader.trading import pending_plan as P
from ai_trader.trading.plan_source import PlanSource, resolve_range_db

cfg = types.SimpleNamespace(store=types.SimpleNamespace(path="data/market_trade.db"),
                            trading=types.SimpleNamespace(strategy="pending"))
lines = M.kbar_lines_for(cfg)
print("book provider:", "None" if lines is None else "callable")
book = lines() if lines else None
print("LineBook:", type(book).__name__ if book else None)
try:
    keys = sorted(getattr(book, "_keys", None) or getattr(book, "keys", lambda: [])())
except Exception as e:
    keys = []
print("线键数:", len(keys), keys[:6])

base = os.path.dirname(os.path.abspath(cfg.store.path))
src = PlanSource(book_provider=lines, kbar_db=M._kbar_db_path(cfg),
                 range_db=resolve_range_db(base), symbol="BTCUSDT",
                 vol_by_tag_provider=lambda: dict(P.WINDOW_VOL_MULT_BY_TAG))
tags = src._tags()
b1h = src._bars_1h(None)
vols = src._h1_volumes()
print("1h 根数:", len(b1h), "| tag 条数:", len(tags), "| 量能条数:", len(vols))
from collections import Counter
print("tag 分布:", Counter(t for t, d in tags.values() if t).most_common(8))

cap = {}
real = P.build_open_windows
def spy(*a, **kw):
    cap["a"], cap["kw"] = a, kw
    return real(*a, **kw)
P.build_open_windows = spy
try:
    src._windows(b1h, book)
finally:
    P.build_open_windows = real
a, kw = cap["a"], cap["kw"]
h1arg, tag_of, line_of = a[0], a[1], a[2]

def cnt(label, **over):
    k2 = dict(kw); k2.update(over)
    ws = real(h1arg, tag_of, line_of, **k2)
    print("%-46s 窗口 %3d" % (label, len(ws)))
    return ws

print()
cnt("生产口径(forming, vol_future=2, 真线值)")
cnt("起点改成 breakout", start_at="breakout")
cnt("量能口径收紧 vol_future=0", vol_future=0)
cnt("线值恒真（绕开顺向边界是否就绪）", start_at="forming", vol_future=2) if False else None

# 绕开线值：line_of 一律返回常量价
ws_const = real(h1arg, tag_of, lambda ts, k: 12345.0, **dict(kw, start_at="forming", vol_future=2))
print("%-46s 窗口 %3d" % ("line_of 恒返回常量（只看线是否就绪）", len(ws_const)))

# 绕开量能：门槛降到 0
ws_novol = real(h1arg, tag_of, line_of, **dict(kw, start_at="forming", vol_future=2, vol_mult=0.0, vol_mult_by_tag={}))
print("%-46s 窗口 %3d" % ("量能门槛降到 0（只看结构）", len(ws_novol)))

# 起点 tag 扩到全部
ws_alltag = real(h1arg, tag_of, line_of, **dict(kw, start_at="forming", vol_future=2, start_tags=("突破", "反转", "forming")))
print("%-46s 窗口 %3d" % ("start_tags 加上 forming", len(ws_alltag)))

# 只做结构：不看线、不卡量
ws_bare = real(h1arg, tag_of, lambda ts, k: 12345.0, **dict(kw, start_at="forming", vol_future=2, vol_mult=0.0, vol_mult_by_tag={}))
print("%-46s 窗口 %3d" % ("线恒真 + 量能 0（纯结构）", len(ws_bare)))