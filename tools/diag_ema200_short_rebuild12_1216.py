# -*- coding: utf-8 -*-
"""v12: use the big-structure band detector of automate-k-trader as a regime gate.

Source doc (sibling repo D:/workspace/automate-k-trader):
  docs/当前波段区间表.md        -- 4h band table (BULL/PULLBACK/CRASH/REBOUND; 31 segs)
  docs/当前波段检测-设计验证.md  -- rules: 4h ZigZag th=15%, T=84 bars, weekly10% structure,
                                    CRASH = retracement from leg swing high >= 30%
  docs/band_segments.json / band_online_state.json
  cryptobot/tools/_band_detect.py -- imported directly (rules not copied)

This tool:
  1. extends the detector to 2026-12-16 using research 15m -> 4h (BTC: khist to 2026-09-09
     then research), validates against docs/band_online_state.json.
  2. maps each v10 entry to: hindsight pivot-band label, hindsight super-cycle label,
     online 4h state, confirmed-super direction, and big-structure drawdown
     (min low since the last CONFIRMED super high / that high - 1).
  3. prints gate stats for 2025/2026 (exit 30m W=48 rank=1, rm = remove largest trade).

Usage: python tools/diag_ema200_short_rebuild12_1216.py
"""
import json, sqlite3, sys, os
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, '..', '..', 'automate-k-trader', 'cryptobot', 'tools'))
import _band_detect as BD
import diag_ema200_short_rebuild10_1216 as V10
from diag_ema200_short_rebuild8_1216 import d8, size_params

SYMS = V10.SYMS
KROOT = os.path.join(HERE, '..', '..', 'automate-k-trader')
KH = os.path.join(KROOT, 'cryptobot', 'scripts', 'khist_2y_rich.json')
ONLINE = os.path.join(KROOT, 'docs', 'band_online_state.json')
OUT_JSON = os.path.join(HERE, '..', 'reports', 'ema200_short_rebuild12_1216.json')

def bars4h(sym):
    con = sqlite3.connect('data/research_klines.db')
    rows = con.execute("select open_time,o,h,l,c from klines where symbol=? and interval_ms=900000 order by open_time", (sym,)).fetchall()
    con.close()
    out = []; cur = None
    for t, o, h, l, c in rows:
        k = t - (t % 14400000)
        if cur is None or cur[0] != k:
            cur = [k, o, h, l, c, 1]; out.append(cur)
        else:
            cur[2] = max(cur[2], h); cur[3] = min(cur[3], l); cur[4] = c; cur[5] += 1
    return [x[:5] for x in out if x[5] == 16]

def band_states():
    k = json.load(open(KH, encoding='utf-8'))['4h']
    out = {}
    for s in SYMS:
        b = bars4h(s)
        if s == 'BTCUSDT':
            last = k[-1][0]
            bars = [list(x) for x in k] + [list(x) for x in b if x[0] > last]
        else:
            bars = [list(x) for x in b]
        st, info = BD.run_machine(bars)
        out[s] = (bars, st, info)
    return out

def bands_of(bars, info, st):
    pb = BD.pivot_bands(bars, info, st)
    return pb, BD.super_cycle(pb, 0.20)

def band_of_entry(bands, bars, t):
    for b in bands:
        if bars[b['a']][0] < t <= bars[b['b']][0] + 14400000:
            return b['label']
    return None

def online_at(bars, st, t):
    lo, hi = 0, len(bars) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if bars[mid][0] + 14400000 <= t: lo = mid
        else: hi = mid - 1
    return st[lo]

def known_super_dir(bars, sc, t):
    last = -1
    for i, b in enumerate(sc):
        if bars[b['conf_i']][0] + 14400000 <= t:
            last = i
    if last < 0:
        return None, None
    cur = min(last + 1, len(sc) - 1)
    return sc[cur]['dir'], sc[cur]['label']

def big_drawdown(bars, sc, t):
    """>=0%: 自上一个已确认超周期摆动高的回撤（min low since high / high - 1）。只看已确认枢轴。"""
    hi = hi_i = None
    for b in sc:
        if b['dir'] == 1 and bars[b['conf_i']][0] + 14400000 <= t:
            hi, hi_i = b['px1'], b['b']
    if hi is None:
        return None
    last = len(bars) - 1
    for i, x in enumerate(bars):
        if x[0] + 14400000 > t:
            last = i - 1; break
    return min(bars[i][3] for i in range(hi_i, max(hi_i, last) + 1)) / hi - 1.0

def trade_u(x):
    d = (x['stop'] - x['entry']) / x['entry'] * 100
    L, risk, notional = size_params(d)
    return x['pnl'] / 100 * notional

def line(us):
    us = sorted(us)
    if not us:
        return 'n= 0'
    return 'n=%2d w=%2d tot=%+7.1f rm=%+7.1f' % (len(us), sum(1 for u in us if u > 0), sum(us), sum(us[:-1]))

def main():
    BS = band_states()
    ref = {x['ts_ms']: x['band'] for x in json.load(open(ONLINE, encoding='utf-8'))}
    bars, st, _ = BS['BTCUSDT']
    bad = sum(1 for i, x in enumerate(bars) if x[0] in ref and ref[x[0]] != st[i])
    print('validate vs docs/band_online_state.json: %d mismatch / %d bars; extended to %s (%s)'
          % (bad, len(ref), d8(bars[-1][0]), st[-1]))
    rows = []
    for s in SYMS:
        bars, st, info = BS[s]
        pb, sc = bands_of(bars, info, st)
        r15, r1, e200, entries = V10.base(s)
        tr = V10.sim(r15, entries, '30m', 48, 1)
        for x in tr:
            if d8(x['t'])[:4] < '2025':
                continue
            sd, sl = known_super_dir(bars, sc, x['t'])
            rows.append({'sym': s, 't': x['t'], 'dt': d8(x['t']), 'u': trade_u(x),
                         'pb': band_of_entry(pb, bars, x['t']),
                         'super_h': band_of_entry(sc, bars, x['t']),
                         'online': online_at(bars, st, x['t']),
                         'sdir': sd, 'sdir_label': sl,
                         'dd': big_drawdown(bars, sc, x['t'])})
    gates = [
        ('ALL', lambda r: True),
        ('big-structure dd >= 30% (live)', lambda r: r['dd'] is not None and r['dd'] <= -0.30),
        ('confirmed super direction DOWN (live)', lambda r: r['sdir'] == -1),
        ('confirmed super direction UP (live)', lambda r: r['sdir'] == 1),
        ('online 4h state CRASH (live)', lambda r: r['online'] == 'CRASH'),
        ('online 4h state DOWN (live)', lambda r: r['online'] in ('CRASH', 'PULLBACK')),
        ('hindsight pivot band CRASH (lookahead)', lambda r: r['pb'] == 'CRASH'),
        ('hindsight pivot band DOWN (lookahead)', lambda r: r['pb'] in ('CRASH', 'PULLBACK')),
        ('hindsight super band CRASH (lookahead)', lambda r: r['super_h'] == 'CRASH'),
    ]
    print()
    for name, fn in gates:
        s = '%-40s' % name
        for yr in ('2025', '2026'):
            s += ' | %s %s' % (yr, line([r['u'] for r in rows if r['dt'].startswith(yr) and fn(r)]))
        print(s)
    print()
    for name, fn in (('ALL', lambda r: True),
                     ('dd>=30%', lambda r: r['dd'] is not None and r['dd'] <= -0.30)):
        for yr in ('2025', '2026'):
            print('%s %-10s %s' % (yr, name, ' ; '.join(
                '%s %s' % (s[:3], line([r['u'] for r in rows if r['sym'] == s and r['dt'].startswith(yr) and fn(r)]))
                for s in SYMS)))
    print()
    for thr in (0.15, 0.20, 0.25, 0.30, 0.35, 0.40):
        s = 'dd >= %2.0f%%' % (thr * 100)
        for yr in ('2025', '2026'):
            s += ' | %s %s' % (yr, line([r['u'] for r in rows if r['dt'].startswith(yr) and r['dd'] is not None and r['dd'] <= -thr]))
        print(s)
    json.dump(rows, open(OUT_JSON, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('wrote', os.path.abspath(OUT_JSON))

if __name__ == '__main__':
    main()
