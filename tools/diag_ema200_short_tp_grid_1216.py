# -*- coding: utf-8 -*-
"""TP 阈值网格（2026-12-16）：看「止盈」从哪个阈值开始真的先于基线出场触发、以及有没有帮助。"""
import sys
sys.path.insert(0, 'tools'); sys.path.insert(0, '.')
from diag_ema200_short_rebuild8_1216 import d8
import diag_ema200_short_rebuild10_1216 as V10
import diag_ema200_short_tp_1216 as TP
import statistics as st


def tp_hit(r1, i0, kind, th):
    for j in range(i0 + 1, len(r1)):
        ts, o, h, l, c = r1[j][0], r1[j][1], r1[j][2], r1[j][3], r1[j][4]
        if kind == 'h4_bar_pct':
            hit = (j % 4 == 3) and (c / o - 1.0) <= -th
        elif kind == 'h4_cc_pct':
            hit = (j % 4 == 3) and j >= 4 and (c / r1[j - 4][4] - 1.0) <= -th
        elif kind == 'h1_bar_pts':
            hit = (o - c) >= th
        elif kind == 'h1_bar_pct':
            hit = (c / o - 1.0) <= -th
        else:
            raise ValueError(kind)
        if hit:
            return ts + 45 * 60000, c
    return None


def run(kind, th, yr, gate=True):
    us = []; aff = 0; gain = 0.0; n = 0
    for s in TP.SYMS:
        r15, r1, ents = TP.data[s][0], TP.data[s][1], TP.data[s][2]
        for tr in TP.data[s][3]:
            if d8(tr['t'])[:4] != yr:
                continue
            g = [e for e in ents if e['t'] == tr['t']]
            if gate and not (g and g[0]['gate']):
                continue
            n += 1
            u0 = TP.trade_u(tr['entry'], tr['ex_px'], tr['stop'])
            r = tp_hit(r1, g[0]['i'], kind, th)
            if r is not None and r[0] < tr['ex_t']:
                u1 = TP.trade_u(tr['entry'], r[1], tr['stop'])
                us.append(u1); aff += 1; gain += (u1 - u0)
            else:
                us.append(u0)
    us = sorted(us)
    if not us: return None
    m = st.mean(us); sd = st.stdev(us) if len(us) > 1 else 0
    t = m / (sd / len(us) ** 0.5) if sd > 0 else 0
    return dict(n=n, aff=aff, gain=gain, tot=sum(us), rm=sum(us[:-1]), t=t, w=sum(1 for u in us if u > 0))


TP.data = {}
for s in TP.SYMS:
    r15, r1, ents = TP.entries_for(s)
    TP.data[s] = (r15, r1, ents, V10.sim(r15, ents, '30m', 48, 1))

for yr in ('2026', '2025'):
    b = run('h4_bar_pct', 5, yr); b0 = run('h1_bar_pts', 2500, yr)
    print('== %s gate (base: %s)' % (yr, b))
    for kind, ths in (('h4_bar_pct', [0.02, 0.03, 0.04, 0.05, 0.06, 0.08, 0.10]),
                      ('h4_cc_pct', [0.03, 0.05, 0.07, 0.10]),
                      ('h1_bar_pct', [0.01, 0.015, 0.02, 0.025, 0.03, 0.04, 0.05]),
                      ('h1_bar_pts', [500, 800, 1000, 1200, 1500, 2000, 2500, 3000])):
        for th in ths:
            r = run(kind, th, yr)
            print('%-11s %-7s n=%2d 替换=%2d ΔU=%+7.1f tot=%+7.1f rm=%+7.1f t=%+5.2f' % (
                kind, th, r['n'], r['aff'], r['gain'], r['tot'], r['rm'], r['t']))
    print()
