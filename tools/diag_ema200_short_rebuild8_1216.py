# -*- coding: utf-8 -*-
"""15m回调通道多? no — EMA200 short rebuild v8 diagnostics (2026-12-16).
Rule v8:
  background: e144<e169<e200, no cross among the three in last M bars
  E1 phase: rebound closes above e200 (above-phase p1, p1.high < p0.high), entry = first close back below e200
  E2 touch: no close above in below-run, bar high >= e200*(1+tau), close < e200, next bar close < e200 -> entry at next close
  stop = max high since below-run start (for both)
  rebound strength filter: high/low_since_below_start - 1 >= REB%
times shown in UTC+8.
"""
import sys, json, math, statistics as st
from datetime import datetime, timezone
sys.path.insert(0, 'tools')
import diag_ema200_short_census5_1216 as C5

def d8(ms):
    return datetime.fromtimestamp(ms/1000+8*3600, tz=timezone.utc).strftime('%Y-%m-%d %H:%M')

cache = C5.load_cache()

def prep(s):
    c = cache[s]; r1 = c['r1']; e200 = c['e200']; e144 = c['e144']; e169 = c['e169']; n = len(r1)
    lc_arr = [-1]*n; lc = -1
    for j in range(1, n):
        a=e144[j-1]-e169[j-1]; b=e144[j]-e169[j]
        c1=e144[j-1]-e200[j-1]; c2=e144[j]-e200[j]
        c3=e169[j-1]-e200[j-1]; c4=e169[j]-e200[j]
        if a*b<0 or c1*c2<0 or c3*c4<0: lc=j
        lc_arr[j]=lc
    return r1, e200, e144, e169, lc_arr

def events(s, M=200, TAU=0.3, REB=4.0):
    r1,e200,e144,e169,lc_arr = prep(s); n=len(r1)
    phases=[]; i=200
    while i<n:
        if r1[i][4] > e200[i]:
            j=i; hi=r1[i][2]; hi_i=i
            while j<n and r1[j][4] > e200[j]:
                if r1[j][2] > hi: hi=r1[j][2]; hi_i=j
                j+=1
            phases.append((i,j-1,hi,hi_i)); i=j
        else:
            i+=1
    ev=[]
    for k in range(1, len(phases)):
        p0=phases[k-1]; p1=phases[k]
        if p1[2] < p0[2] and p1[1]+1 < n:
            i = p1[1]+1
            bg = (e144[i] < e169[i] < e200[i]) and lc_arr[i] >= 0 and (i-lc_arr[i]) >= M
            if not bg: continue
            s0 = p0[1]+1
            low = min(r1[j][3] for j in range(s0, i+1))
            reb = (p1[2]/low - 1)*100
            if reb < REB: continue
            stop = max(p1[2], r1[i][2])
            ev.append(dict(i=i, stop=stop, kind='phase', reb=reb, gap=p1[0]-p0[1]))
    below_len=0; touched=False
    for i in range(200, n):
        c = r1[i][4]
        if c > e200[i]:
            below_len=0; touched=False; continue
        below_len += 1
        if below_len < 2: continue
        bg = (e144[i] < e169[i] < e200[i]) and lc_arr[i] >= 0 and (i-lc_arr[i]) >= M
        if not bg: continue
        if (not touched) and r1[i][2] >= e200[i]*(1+TAU/100.0):
            touched = True
            if i+1 < n and r1[i+1][4] < e200[i+1]:
                s0 = i - below_len + 1
                low = min(r1[j][3] for j in range(s0, i+2))
                reb = (r1[i][2]/low - 1)*100
                if reb >= REB:
                    hi = max(r1[j][2] for j in range(s0, i+2))
                    ev.append(dict(i=i+1, stop=hi, kind='touch', reb=reb, gap=below_len))
    ev.sort(key=lambda e: e['i'])
    return ev, r1, e200

def size_params(d_pct, R=20.0, cap=90.0, capital=100.0):
    safe = 1.0/(2.5*(d_pct/100.0)+0.005)
    L = min(cap, safe)
    x = L*(d_pct/100.0)
    risk_fit = capital*x/(1.0+x)
    risk = min(R, risk_fit)
    notional = risk/(d_pct/100.0)
    return L, risk, notional

def sim(r1, e200, i, stop, kind, arg, max_h=24*30):
    entry = r1[i][4]; n=len(r1); j=i+1
    lo = entry; mfe = 0.0; exit_px=None; exit_i=None; why=None
    while j < n and j <= i + max_h:
        ts,o,h,l,cl,v = r1[j]
        lo = min(lo, l); mfe = max(mfe, (entry-lo)/entry*100)
        if h >= stop:
            exit_px, exit_i, why = stop, j, 'stop'; break
        if kind == 'r':
            tgt = entry - (stop-entry)*arg
            if l <= tgt:
                exit_px, exit_i, why = tgt, j, 'tp'; break
        elif kind == 'ema' and cl > e200[j]:
            exit_px, exit_i, why = cl, j, 'ema'; break
        elif kind == 'trail':
            tgt = lo*(1+arg/100.0)
            if h >= tgt:
                exit_px, exit_i, why = min(h, tgt), j, 'trail'; break
        elif kind == 'time' and j >= i + arg:
            exit_px, exit_i, why = cl, j, 'time'; break
        j += 1
    if exit_px is None:
        exit_px, exit_i, why = r1[min(j, n-1)][4], min(j, n-1), 'end'
    pnl_pct = (entry-exit_px)/entry*100 - 0.07
    return dict(exit_i=exit_i, exit_px=exit_px, why=why, pnl_pct=pnl_pct, mfe=mfe, held_h=exit_i-i)

def run(s, kind, arg, M=200, TAU=0.3, REB=4.0, allow_overlap=True):
    ev, r1, e200 = events(s, M, TAU, REB)
    out=[]; last=-1
    for e in ev:
        i=e['i']
        if not allow_overlap and i <= last: continue
        r = sim(r1, e200, i, e['stop'], kind, arg)
        if not allow_overlap: last = r['exit_i']
        out.append((e, r))
    return out, r1

if __name__ == '__main__':
    kinds = [('ema',0),('r',1.0),('r',1.5),('r',2.0),('r',3.0),('trail',2.0),('trail',3.0),('trail',5.0),('time',48),('time',72)]
    syms=['BTCUSDT','ETHUSDT','SOLUSDT','BNBUSDT']
    for kind,arg in kinds:
        row=[]
        for s in syms:
            tr,r1 = run(s, kind, arg)
            v26=[r['pnl_pct'] for e,r in tr if d8(r1[e['i']][0]).startswith('2026')]
            row.append((s[:3], len(v26), sum(v26)/len(v26) if v26 else 0, sum(v26)))
        print('%-5s %-4s |'%(kind,arg), ' | '.join('%s n=%d mean=%+.2f sum=%+.1f'%(a,b,c,d) for a,b,c,d in row))
    print()
    print('=== BTC 2026 with 3R TP ===')
    tr, r1 = run('BTCUSDT','r',3.0)
    for e,r in tr:
        t = d8(r1[e['i']][0])
        if not t.startswith('2026'): continue
        entry=r1[e['i']][4]; stop=e['stop']; d=(stop-entry)/entry*100
        L,risk,notional = size_params(d)
        qty = notional/entry
        print('%s entry=%d stop=%d d=%.2f%% L=%.1fx notional=%.0f qty=%.4f %s exit=%s px=%.0f pnl=%+.2f%% %s %.2fU mfe=%+.2f%%'%(
            t, entry, stop, d, L, notional, qty, e['kind'], d8(r1[r['exit_i']][0]), r['exit_px'], r['pnl_pct'], r['why'], r['pnl_pct']/100*notional, r['mfe']))
