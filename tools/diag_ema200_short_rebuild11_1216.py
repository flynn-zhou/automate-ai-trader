# -*- coding: utf-8 -*-
"""v11: v10 entries (1h signal never dropped, 15m structure refines) + drawdown regime filter:
   (recent_high over last D days / entry - 1)*100 >= TH   (recent_high uses bars up to entry, no look-ahead)
   exit: 30m volume >= rank-th largest of previous W 30m bars (W=48=24h) or 15m W=96 rank=2.
"""
import sys
sys.path.insert(0, 'tools')
import diag_ema200_short_rebuild10_1216 as V
from diag_ema200_short_rebuild8_1216 import d8, size_params

SYMS = V.SYMS
CACHE = {s: V.base(s) for s in SYMS}

def dd_at(r1, r15, t, D_days):
    """drawdown % from max 1h high in last D_days (None = since start)."""
    idx = {x[0]: k for k, x in enumerate(r1)}
    # entry ts is 15m; hour bar index = ts aligned hour start
    h0 = t - (t % 3600000)
    # find hour index of the last completed hour <= h0
    hi = None
    for k, b in enumerate(r1):
        if b[0] <= h0: hi = k
        else: break
    if hi is None: return -1
    lo = 0 if D_days is None else max(0, hi - D_days*24 + 1)
    hi_px = max(b[2] for b in r1[lo:hi+1])
    px = None
    for x in r15:
        if x[0] == t: px = x[4]; break
    if px is None: return -1
    return (hi_px/px - 1)*100

def filt(D_days, TH):
    out = {}
    for s in SYMS:
        r15, r1, e200, entries = CACHE[s]
        keep = [e for e in entries if dd_at(r1, r15, e['t'], D_days) >= TH]
        out[s] = (r15, r1, e200, keep)
    return out

def stats(entries_by_sym, tf='30m', W=48, rank=1, year='2026'):
    tot=0; n=0; w=0; us=[]; per=[]
    for s in SYMS:
        r15, r1, e200, entries = entries_by_sym[s]
        tr = V.sim(r15, entries, tf, W, rank)
        ys = [x for x in tr if d8(x['t']).startswith(year)]
        ts=0
        for x in ys:
            d=(x['stop']-x['entry'])/x['entry']*100
            L,risk,notional=size_params(d); u=x['pnl']/100*notional
            us.append(u); tot+=u; ts+=u; n+=1; w+=1 if u>0 else 0
        per.append('%s %d/%+.0f'%(s[:3],len(ys),ts))
    us.sort()
    return n,w,tot,sum(us[:-1]) if us else 0,' '.join(per)

if __name__ == '__main__':
    # dd distribution of signals
    for s in SYMS:
        r15,r1,e200,entries = CACHE[s]
        for yr in ('2025','2026'):
            dds = sorted(round(dd_at(r1,r15,e['t'],None),1) for e in entries if d8(e['t']).startswith(yr))
            print(s,yr,'n=%d dd(since start)=%s'%(len(dds),dds))
    print()
    for D in (30,60,90,None):
        for TH in (0,10,15,20,25,30):
            f = filt(D, TH)
            r26 = stats(f,'30m',48,1,'2026')
            r25 = stats(f,'30m',48,1,'2025')
            print('D=%-4s TH=%2d | 2026 n=%2d w=%2d tot=%+7.1f rm=%+7.1f [%s] | 2025 n=%2d tot=%+7.1f rm=%+7.1f'%(
                str(D),TH,r26[0],r26[1],r26[2],r26[3],r26[4],r25[0],r25[2],r25[3]), flush=True)
