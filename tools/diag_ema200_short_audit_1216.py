# -*- coding: utf-8 -*-
"""「熊市1h反弹ema200做空」§6 审查计算（v13 因果口径，2026-12-16）。

复用 diag_ema200_short_tp_1216 的 entries_for/sim 与生产模块 bear_1h_short；输出：
  1) 成本敏感性 0.07/0.12/0.15/0.20%
  2) 截断（2026 上半/下半、去最大、去 11-12 月集群）
  3) 互斥（同刻/重叠持仓笔数）
  4) 参数邻域 REB / TAU / M / W(出场窗)
"""
import sys, dataclasses
sys.path.insert(0, 'tools'); sys.path.insert(0, '.')
from diag_ema200_short_rebuild8_1216 import prep, d8, size_params
import diag_ema200_short_rebuild10_1216 as V10
from ai_trader.trading import bear_1h_short as BS
import statistics as st

SYMS = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT']
P0 = BS.production_params()
H1 = 3_600_000


def build(p, W=48):
    out = {}
    for s in SYMS:
        r15 = V10.load15(s)
        r1 = prep(s)[0]
        b1 = [tuple(x[:5]) for x in r1]
        ev = BS.detect_events(b1, p)
        idx15 = {x[0]: k for k, x in enumerate(r15)}
        b4 = BS.bars_4h_from_1h(b1)
        ents = []
        for e in ev:
            i = e['i']
            k45 = idx15.get(r1[i][0] + 45 * 60000)
            if k45 is None:
                continue
            t = r15[k45][0]
            ok, dd = BS.gate_open(b4, t, p)
            ents.append(dict(k=k45, t=t, entry=r15[k45][4], stop=e['stop'], i=i, dd=dd, gate=ok, via='1h'))
        tr = V10.sim(r15, ents, '30m', W, 1)
        out[s] = (r15, r1, ents, tr)
    return out


def u(tr, cost=0.07):
    d = (tr['stop'] - tr['entry']) / tr['entry'] * 100.0
    L, risk, notional = size_params(d)
    pnl = (tr['entry'] - tr['ex_px']) / tr['entry'] * 100.0 - cost
    return pnl / 100.0 * notional


def line(us):
    us = sorted(us)
    if not us: return 'n=0'
    m = st.mean(us); sd = st.stdev(us) if len(us) > 1 else 0.0
    t = m / (sd / len(us) ** 0.5) if sd > 0 else 0.0
    return 'n=%2d w=%2d tot=%+8.1f rm=%+8.1f t=%+5.2f' % (len(us), sum(1 for x in us if x > 0), sum(us), sum(us[:-1]), t)


def gated_rows(data, cost=0.07):
    rows = []
    for s in SYMS:
        r15, r1, ents, tr = data[s]
        for x in tr:
            g = [e for e in ents if e['t'] == x['t']]
            if not (g and g[0]['gate']):
                continue
            rows.append(dict(sym=s, t=x['t'], ex_t=x['ex_t'], u=u(x, cost), dt=d8(x['t']),
                             entry=x['entry'], stop=x['stop'], ex_px=x['ex_px']))
    rows.sort(key=lambda r: r['t'])
    return rows


def main():
    data = build(P0)
    rows = gated_rows(data)
    for yr in ('2025', '2026'):
        print('GATE %s %s' % (yr, line([r['u'] for r in rows if r['dt'][:4] == yr])))
    print()
    print('== 1) 成本敏感性（每笔多扣 (cost-0.07)%）')
    for cost in (0.07, 0.12, 0.15, 0.20):
        for yr in ('2025', '2026'):
            print('  cost=%.2f%% %s %s' % (cost, yr, line([u(r, cost) for r in rows if r['dt'][:4] == yr])))
    print()
    print('== 2) 截断')
    u26 = [r for r in rows if r['dt'][:4] == '2026']
    print('  2026 全部        ', line([r['u'] for r in u26]))
    print('  2026 去最大一笔  ', line(sorted([r['u'] for r in u26])[:-1]))
    print('  2026 1-7 月      ', line([r['u'] for r in u26 if r['dt'][5:7] <= '07']))
    print('  2026 11-12 月    ', line([r['u'] for r in u26 if r['dt'][5:7] >= '11']))
    print('  2026 去 11-12 月 ', line([r['u'] for r in u26 if r['dt'][5:7] < '11']))
    print('  2026 前 12 笔    ', line([r['u'] for r in u26[:12]]))
    print('  2026 后 11 笔    ', line([r['u'] for r in u26[12:]]))
    for s in SYMS:
        print('  2026 %s         %s' % (s[:3], line([r['u'] for r in u26 if r['sym'] == s])))
    print()
    print('== 3) 互斥（同日/同刻重叠持仓）')
    # 持仓区间 = [t, ex_t]
    ov = 0; same = 0; tot = len(u26)
    for a in range(tot):
        for b in range(a + 1, tot):
            A, B = u26[a], u26[b]
            if A['t'] == B['t']:
                same += 1
            if A['t'] < B['ex_t'] and B['t'] < A['ex_t']:
                ov += 1
    print('  2026 门控 %d 笔里：同刻同向 %d 对；持仓区间重叠 %d 对' % (tot, same, ov))
    # 若同刻/重叠只取先到（按 t 排序、后到跳过）
    last = -1; seq = []
    for r in u26:
        if r['t'] <= last:
            continue
        seq.append(r); last = r['ex_t']
    print('  若「同一时刻只持一仓（后到跳过）」：%s' % line([r['u'] for r in seq]))
    print()
    print('== 4) 参数邻域（各自单变量；W 改的是出场窗）')
    for name, kw in (('REB=3.0', dict(rebound_min_pct=3.0)), ('REB=5.0', dict(rebound_min_pct=5.0)),
                     ('TAU=0.2', dict(touch_tau_pct=0.2)), ('TAU=0.4', dict(touch_tau_pct=0.4)),
                     ('M=150', dict(bg_no_cross_bars=150)), ('M=250', dict(bg_no_cross_bars=250)),
                     ('dd=25%', dict(gate_dd_max_pct=25.0)), ('dd=35%', dict(gate_dd_max_pct=35.0))):
        p = dataclasses.replace(P0, **kw)
        d2 = build(p)
        r2 = gated_rows(d2)
        print('  %-8s 2026 %s | 2025 %s' % (name,
              line([r['u'] for r in r2 if r['dt'][:4] == '2026']),
              line([r['u'] for r in r2 if r['dt'][:4] == '2025'])))
    for W in (16, 24, 48, 96):
        d2 = build(P0, W=W)
        r2 = gated_rows(d2)
        print('  %-8s 2026 %s | 2025 %s' % ('W=%d' % W,
              line([r['u'] for r in r2 if r['dt'][:4] == '2026']),
              line([r['u'] for r in r2 if r['dt'][:4] == '2025'])))


if __name__ == '__main__':
    main()
