import os, sys
_here = os.path.dirname(os.path.abspath(__file__))
for _p in (os.getcwd(), _here, os.path.dirname(_here)):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
# -*- coding: utf-8 -*-
"""T186：D1=甲 / D2=甲 之后，窗口数与可用槽位到底怎么变（用生产数据）。

做法：不重写数据加载，直接用生产的 main.kbar_lines_for / pending_source_for
构造真实 PlanSource，再用 monkeypatch 抓住 _windows 传给 build_open_windows 的
真实入参，然后按 4 种组合重放同一份入参：
    start_at = breakout / forming    ×    vol_future = 2（生产）/ 0（回测口径）
"""
import logging, types
logging.basicConfig(level=logging.ERROR)

from ai_trader import main as M
from ai_trader.trading import pending_plan as P

cfg = types.SimpleNamespace(
    store=types.SimpleNamespace(path="data/market_trade.db"),
    trading=types.SimpleNamespace(strategy="pending"),
)
lines = M.kbar_lines_for(cfg)
_base = os.path.dirname(os.path.abspath(cfg.store.path))
from ai_trader.trading.plan_source import PlanSource, resolve_range_db
_range_db = resolve_range_db(_base)
_kbar_db = M._kbar_db_path(cfg)
print("区间库:", _range_db)
print("kbar 库:", _kbar_db)
assert _range_db, "区间库没找到"
src = PlanSource(book_provider=lines, kbar_db=_kbar_db, range_db=_range_db,
                 symbol="BTCUSDT",
                 vol_by_tag_provider=lambda: dict(P.WINDOW_VOL_MULT_BY_TAG))

cap = {}
real = P.build_open_windows
def spy(*a, **kw):
    cap["a"], cap["kw"] = a, kw
    return real(*a, **kw)
P.build_open_windows = spy
try:
    ctx = src.context()          # 生产真实路径（start_at 默认 forming, vol_future=2）
finally:
    P.build_open_windows = real

a, kw = cap["a"], cap["kw"]
b1h = a[0]
print("生产 1h 根数:", len(b1h))
print("生产默认窗口数(forming,vol_future=%s):" % kw.get("vol_future"), len(ctx.windows))
print("捕获入参:", {k: kw[k] for k in ("vol_mult", "vol_win", "vol_near", "vol_future", "extra_bars", "start_at") if k in kw})
print()

def stats(ws, label):
    n = len(ws)
    dur = [max(0, (w.end_ms - w.start_ms) // 3600000 + 1) for w in ws]
    h1 = []
    for w in ws:
        c = sum(1 for b in b1h if w.contains(int(b.ts) + 3600000))
        h1.append(c)
    tot_d = sum(dur); tot_s = sum(h1)
    print("%-34s 窗口 %3d | 总时长 %5d h | 1h 槽位合计 %5d | 每窗槽位 min/中位/max = %s/%s/%s"
          % (label, n, tot_d, tot_s,
             min(h1) if h1 else 0,
             sorted(h1)[len(h1)//2] if h1 else 0,
             max(h1) if h1 else 0))
    return {"n": n, "dur": tot_d, "slots": tot_s, "per": sorted(h1)}

res = {}
for vf in (2, 0):
    for sa in ("breakout", "forming"):
        k2 = dict(kw); k2["vol_future"] = vf; k2["start_at"] = sa
        ws = real(*a, **k2)
        res[(vf, sa)] = stats(ws, "vol_future=%d  start_at=%-8s" % (vf, sa))

print()
print("=== 变化（同一 vol_future 下，起点 breakout → forming）===")
for vf in (2, 0):
    b, f = res[(vf, "breakout")], res[(vf, "forming")]
    print("vol_future=%d: 窗口 %d→%d (%+d) | 槽位 %d→%d (%+d, %.1f%%)"
          % (vf, b["n"], f["n"], f["n"] - b["n"], b["slots"], f["slots"],
             f["slots"] - b["slots"],
             100.0 * (f["slots"] - b["slots"]) / b["slots"] if b["slots"] else 0.0))

print()
print("=== 变化（同一 start_at 下，vol_future 2 → 0，即 D1=乙 的回测口径收紧）===")
for sa in ("breakout", "forming"):
    two, zero = res[(2, sa)], res[(0, sa)]
    print("start_at=%-8s: 窗口 %d→%d (%+d, %+.0f%%) | 槽位 %d→%d (%+d)"
          % (sa, two["n"], zero["n"], zero["n"] - two["n"],
             100.0 * (zero["n"] - two["n"]) / two["n"] if two["n"] else 0.0,
             two["slots"], zero["slots"], zero["slots"] - two["slots"]))

# 逐窗样例：第一个窗口在两种起点下的差异
ws_b = real(*a, **dict(kw, vol_future=2, start_at="breakout"))
ws_f = real(*a, **dict(kw, vol_future=2, start_at="forming"))
print()
print("=== 前 3 个窗口逐窗对照（生产口径 vol_future=2）===")
print("%-2s %-24s %-24s %s" % ("#", "breakout[start→end]", "forming[start→end]", "槽位 b→f"))
for i in range(min(3, len(ws_b), len(ws_f))):
    wb, wf = ws_b[i], ws_f[i]
    cb = sum(1 for b in b1h if wb.contains(int(b.ts) + 3600000))
    cf = sum(1 for b in b1h if wf.contains(int(b.ts) + 3600000))
    print("%-2d %-24s %-24s %d→%d"
          % (i + 1,
             "%s+%dh" % (wb.start_ms, (wb.end_ms - wb.start_ms) // 3600000 + 1),
             "%s+%dh" % (wf.start_ms, (wf.end_ms - wf.start_ms) // 3600000 + 1),
             cb, cf))
print()
print("两列表长度是否一致（逐窗对应）:", len(ws_b) == len(ws_f))