# -*- coding: utf-8 -*-
"""v9: 1h background + 15m reversal-structure entry (BOS/engulf, close < 1h EMA200) + volume top-N exit.
- background = v8 events() (e144<e169<e200, no cross in M=200 bars, rebound>=REB%), 1h close below e200
- 15m trigger inside the 1h entry bar (or next hour):
    ref = e200 of the previous completed 1h bar
    swing_hi = max high in window; swing_lo = min low since the swing_hi bar (incl. its own low)
    15m close < ref AND (close < swing_lo  OR  engulf: h > prev_h and c < prev_l)
- stop = v8 stop (rebound high)
- exit variants:
    'leg'      : top-N 15m volumes of the hold leg (entry -> 1h close back above e200 or stop)
    'roll15'   : 15m volume >= 2nd largest of the previous W 15m bars (24h)  [operational, no look-ahead]
    'roll30'   : 30m volume >= 3rd largest of the previous W 30m bars (24h)
- sequential: one position at a time.
"""
import sqlite3, sys
from datetime import datetime, timezone
sys.path.insert(0, 'tools')
from diag_ema200_short_rebuild8_1216 import d8, prep, size_params, events

DB = 'data/research_klines.db'
SYMS = ['BTCUSDT','ETHUSDT','SOLUSDT','BNBUSDT']

def load15(sym):
    con = sqlite3.connect(DB)
    rows = con.execute("select open_time,o,h,l,c,v from klines where symbol=? and interval_ms=900000 order by open_time", (sym,)).fetchall()
    con.close()
    return rows

def build(sym, M=200, REB=4.0):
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
        for kk in range(k0, min(k0+8, len(r15))):
            t,o,h,l,c,v = r15[kk]
            if kk > k0 and sw_lo < 1e17 and c < ref and (c < sw_lo or (h > r15[kk-1][2] and c < r15[kk-1][3])):
                found = kk; break
            if h > sw_hi:
                sw_hi = h; sw_lo = l
            elif l < sw_lo:
                sw_lo = l
        if found is not None:
            out.append(dict(k=found, t=r15[found][0], entry=r15[found][4], stop=e['stop'], i=i, src=e['kind']))
    return r15, r1, e200, out

def sim(sym, variant='roll15', topn=2, W=96):
    r15, r1, e200, entries = build(sym)
    b30 = []
    for k in range(0, len(r15)-1):
        a = r15[k]; b = r15[k+1]
        if a[0] % 1800000 == 0 and b[0] - a[0] == 900000:
            b30.append((a[0], b[4], a[5] + b[5]))
    trades = []; last = -1
    for e in entries:
        k = e['k']
        if e['t'] <= last: continue
        stop_k = None
        for j in range(k+1, len(r15)):
            if r15[j][2] >= e['stop']:
                stop_k = j; break
        ex = None
        if variant in ('roll15', 'leg'):
            if variant == 'roll15':
                for j in range(k+1, len(r15)):
                    if stop_k is not None and j >= stop_k: break
                    win = sorted([r15[q][5] for q in range(max(0, j-W), j)], reverse=True)
                    thr = win[topn-1] if len(win) >= topn else 1e18
                    if r15[j][5] >= thr:
                        ex = (j, r15[j][4], 'vol'); break
            else:
                leg_end = r15[-1][0]
                for j in range(e['i']+1, len(r1)):
                    if r1[j][4] > e200[j]:
                        leg_end = r1[j][0] + 45*60*1000; break
                end_k = len(r15)-1
                for j in range(k+1, len(r15)):
                    if r15[j][0] >= leg_end: end_k = j; break
                if stop_k is not None and stop_k < end_k: end_k = stop_k
                seg = [(r15[j][5], j) for j in range(k, end_k+1)]
                top = sorted(seg, key=lambda x: -x[0])[:topn]
                cand = sorted([j for _, j in top if j > k])
                if cand: ex = (cand[0], r15[cand[0]][4], 'vol')
        else:
            for bi in range(1, len(b30)):
                ts = b30[bi][0]; px = b30[bi][1]; v = b30[bi][2]
                if ts < e['t'] - (e['t'] % 1800000): continue
                ck = None
                for j in range(k+1, len(r15)):
                    if r15[j][0] == ts + 900000: ck = j; break
                if ck is None: continue
                if stop_k is not None and ck >= stop_k: break
                win = sorted([b30[q][2] for q in range(max(0, bi-W), bi)], reverse=True)
                thr = win[topn-1] if len(win) >= topn else 1e18
                if v >= thr:
                    ex = (ck, px, 'vol'); break
        if stop_k is not None and (ex is None or stop_k <= ex[0]):
            ex = (stop_k, e['stop'], 'stop')
        if ex is None: continue
        last = r15[ex[0]][0]
        trades.append(dict(t=e['t'], entry=e['entry'], stop=e['stop'], ex_t=r15[ex[0]][0], ex_px=ex[1],
                           pnl=(e['entry']-ex[1])/e['entry']*100-0.07, why=ex[2]))
    return trades

def stats(variant, topn, W, year='2026'):
    tot = 0; n = 0; w = 0; us = []; per = []
    for s in SYMS:
        tr = sim(s, variant, topn, W)
        ys = [x for x in tr if d8(x['t']).startswith(year)]
        ts = 0
        for x in ys:
            d = (x['stop'] - x['entry']) / x['entry'] * 100
            L, risk, notional = size_params(d)
            u = x['pnl'] / 100 * notional
            us.append(u); tot += u; ts += u; n += 1; w += 1 if u > 0 else 0
        per.append('%s %d/%+.0f' % (s[:3], len(ys), ts))
    us.sort()
    return n, w, tot, sum(us[:-1]), ' '.join(per)

if __name__ == '__main__':
    for variant, topn, W in (('roll15',2,96), ('roll30',3,48), ('leg',2,0)):
        n, w, tot, rm, per = stats(variant, topn, W)
        print('%-7s top%d W=%d 2026 4sym n=%d wins=%d total=%+.0fU 去最大=%+.0fU | %s' % (variant, topn, W, n, w, tot, rm, per))
    for variant, topn, W in (('roll15',2,96), ('roll30',3,48), ('leg',2,0)):
        tr = sim('BTCUSDT', variant, topn, W)
        print('=== BTC 2026 [%s top%d] ===' % (variant, topn))
        for x in tr:
            if not d8(x['t']).startswith('2026'): continue
            d = (x['stop'] - x['entry']) / x['entry'] * 100
            L, risk, notional = size_params(d)
            print(' %s entry=%.0f stop=%.0f d=%.2f%% L=%.1fx not=%.0f btc=%.4f -> %s px=%.0f %+.2f%% %+.1fU %s' % (
                d8(x['t']), x['entry'], x['stop'], d, L, notional, notional/x['entry'], d8(x['ex_t']), x['ex_px'], x['pnl'], x['pnl']/100*notional, x['why']))
