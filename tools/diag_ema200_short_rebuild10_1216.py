# -*- coding: utf-8 -*-
"""v10: 1h signal (v8 events: touch / above-fail) NEVER dropped; 15m structure refines the entry
inside the signal hour (engulf or BOS with close < 1h EMA200), else entry at 1h close.
Exit: volume top-N over a rolling window grid (tf in 15m/30m/1h; W in bars; rank N). Sequential.
"""
import sqlite3, sys, bisect
sys.path.insert(0, 'tools')
from diag_ema200_short_rebuild8_1216 import d8, prep, size_params, events

DB = 'data/research_klines.db'
SYMS = ['BTCUSDT','ETHUSDT','SOLUSDT','BNBUSDT']

def load15(sym):
    con = sqlite3.connect(DB)
    rows = con.execute("select open_time,o,h,l,c,v from klines where symbol=? and interval_ms=900000 order by open_time", (sym,)).fetchall()
    con.close()
    return rows

def base(sym, M=200, REB=4.0):
    r15 = load15(sym)
    r1, e200, e144, e169, lc = prep(sym)
    idx = {x[0]: k for k, x in enumerate(r15)}
    ev, _, _ = events(sym, M, 0.3, REB)
    out = []
    for e in ev:
        i = e['i']
        k0 = idx.get(r1[i][0])
        if k0 is None: continue
        ref = e200[i-1] if i > 0 else e200[i]
        sw_hi = -1.0; sw_lo = 1e18; found = None
        for kk in range(k0, min(k0+4, len(r15))):
            t,o,h,l,c,v = r15[kk]
            if kk > k0 and sw_lo < 1e17 and c < ref and (c < sw_lo or (h > r15[kk-1][2] and c < r15[kk-1][3])):
                found = kk; break
            if h > sw_hi:
                sw_hi = h; sw_lo = l
            elif l < sw_lo:
                sw_lo = l
        if found is not None:
            out.append(dict(k=found, t=r15[found][0], entry=r15[found][4], stop=e['stop'], i=i, via='15m'))
        else:
            k45 = idx.get(r1[i][0] + 45*60*1000)
            if k45 is None: continue
            out.append(dict(k=k45, t=r15[k45][0], entry=r15[k45][4], stop=e['stop'], i=i, via='1h'))
    return r15, r1, e200, out

def resample(r15, mult):
    out = []
    step = 900000*mult
    for k in range(0, len(r15)-mult+1, mult):
        g = r15[k:k+mult]
        if g[-1][0]-g[0][0] != 900000*(mult-1): continue
        if g[0][0] % step != 0: continue
        out.append((g[0][0], g[-1][4], sum(x[5] for x in g), g[-1][0]))
    return out

def thr_array(vols, W, rank):
    """for each bar bi: rank-th largest of vols[bi-W:bi] (previous W bars), else inf"""
    out = [float('inf')]*len(vols)
    win = []
    for bi in range(len(vols)):
        if bi >= W:
            old = vols[bi-W]
            pos = bisect.bisect_left(win, old)
            if pos < len(win) and win[pos] == old: win.pop(pos)
        if len(win) >= rank:
            out[bi] = win[-rank]
        v = vols[bi]
        bisect.insort(win, v)
    return out

def sim(r15, entries, tf, W, rank):
    mult = {'15m':1,'30m':2,'1h':4}[tf]
    if mult == 1:
        bars = [(x[0], x[4], x[5], x[0]) for x in r15]
        idx_of = {i: i for i in range(len(r15))}
    else:
        bars = resample(r15, mult)
        idx15 = {x[0]: k for k, x in enumerate(r15)}
        idx_of = {i: idx15.get(b[3]) for i, b in enumerate(bars)}
    # map 15m idx -> bar index (the bar whose close is that 15m bar)
    bar_of15 = {}
    for bi in range(len(bars)):
        ck = idx_of.get(bi)
        if ck is not None: bar_of15[ck] = bi
    thr = thr_array([b[2] for b in bars], W, rank)
    # map 15m idx -> bar index for forward scans
    trades = []; last = -1
    for e in entries:
        k = e['k']
        if e['t'] <= last: continue
        stop_k = None
        for j in range(k+1, len(r15)):
            if r15[j][2] >= e['stop']:
                stop_k = j; break
        bi0 = bar_of15.get(k)
        if bi0 is None:
            # entry close may not align to bar close; start from next bar whose close > entry ts
            bi0 = 0
            for bi in range(len(bars)):
                if bars[bi][3] > e['t']: bi0 = bi-1 if bi>0 else 0; break
        ex = None
        for bi in range(bi0+1, len(bars)):
            ck = idx_of.get(bi)
            if ck is None: continue
            if ck <= k: continue
            if stop_k is not None and ck >= stop_k: break
            if bars[bi][2] >= thr[bi]:
                ex = (ck, bars[bi][1]); break
        if stop_k is not None and (ex is None or stop_k <= ex[0]):
            ex = (stop_k, e['stop'])
        if ex is None: continue
        last = r15[ex[0]][0]
        trades.append(dict(t=e['t'], entry=e['entry'], stop=e['stop'], ex_t=r15[ex[0]][0], ex_px=ex[1],
                           pnl=(e['entry']-ex[1])/e['entry']*100-0.07, via=e['via']))
    return trades

if __name__ == '__main__':
    cache = {s: base(s) for s in SYMS}
    for s in SYMS:
        r15, r1, e200, entries = cache[s]
        print(s, 'signals', len(entries), 'via15m', sum(1 for x in entries if x['via']=='15m'))
    print()
    grid = []
    for tf in ('15m','30m','1h'):
        for W in (48, 96, 192, 288, 672):
            for rank in (1,2,3,4):
                tot=0; n=0; w=0; us=[]
                for s in SYMS:
                    r15, r1, e200, entries = cache[s]
                    tr = sim(r15, entries, tf, W, rank)
                    for x in tr:
                        if not d8(x['t']).startswith('2026'): continue
                        d=(x['stop']-x['entry'])/x['entry']*100
                        L,risk,notional=size_params(d); u=x['pnl']/100*notional
                        us.append(u); tot+=u; n+=1; w+=1 if u>0 else 0
                us.sort(); rm = sum(us[:-1]) if us else 0
                grid.append((tf,W,rank,n,w,round(tot,1),round(rm,1)))
                print('%s W=%3d rank=%d n=%2d w=%2d tot=%+7.1f 去最大=%+7.1f' % (tf,W,rank,n,w,tot,rm), flush=True)
    print()
    best = sorted(grid, key=lambda x: -(x[6]))
    print('top by 去最大:', best[:8])
