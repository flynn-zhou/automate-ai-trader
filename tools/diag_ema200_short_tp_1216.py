# -*- coding: utf-8 -*-
"""「熊市1h反弹ema200做空」新增止盈的研究（2026-12-16）。

用户口径：4h 收盘跌幅 > 5% 或者 1 个小时跌幅 > 2500 点 → 平仓（止盈）。
基线 = v13 因果口径（事件 1h 收盘价入场；止损 15m high>=stop；30m 放量 rank1 W=48；4h 枢轴门控 dd<=-30%）。
本脚本只把「入场后的平仓」换成 min(基线出场, 止盈触发)，其余逐位不变；数据/事件/门控
全部用生产模块 bear_1h_short（与 v13 研究逐位对账过），不再另写一份口径。
"""
import sys, os
sys.path.insert(0, 'tools')
sys.path.insert(0, '.')
from diag_ema200_short_rebuild8_1216 import prep, d8, size_params
import diag_ema200_short_rebuild10_1216 as V10
from ai_trader.trading import bear_1h_short as BS
import statistics as st

SYMS = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT']
P = BS.production_params()
H1 = 3_600_000


def entries_for(sym):
    r15 = V10.load15(sym)
    r1 = prep(sym)[0]
    b1 = [tuple(x[:5]) for x in r1]
    ev = BS.detect_events(b1)
    idx15 = {x[0]: k for k, x in enumerate(r15)}
    b4 = BS.bars_4h_from_1h(b1)
    out = []
    for e in ev:
        i = e['i']
        k45 = idx15.get(r1[i][0] + 45 * 60_000)
        if k45 is None:
            continue
        t = r15[k45][0]
        ok, dd = BS.gate_open(b4, t, P)
        out.append(dict(k=k45, t=t, entry=r15[k45][4], stop=e['stop'], i=i, dd=dd, gate=ok, kind=e['kind'], via='1h'))
    return r15, r1, out


def tp_trigger(r1, i0, mode, th_pct=0.05, th_pts=2500.0):
    """从 i0+1（或 i0，见 mode 后缀）起第一根满足止盈条件的 1h 收盘 → (ts15, close) 或 None。"""
    n = len(r1)
    start = i0 if mode.endswith('_incl') else i0 + 1
    for j in range(start, n):
        ts, o, h, l, c = r1[j][0], r1[j][1], r1[j][2], r1[j][3], r1[j][4]
        base = mode.replace('_incl', '')
        hit = False
        if base == 'h1_bar_pts':          # 1 小时跌幅 > 2500 点（开→收）
            hit = (c - o) <= -th_pts
        elif base == 'h1_cc_pts':         # 1 小时收盘较前收跌 > 2500 点
            hit = j >= 1 and (c - r1[j - 1][4]) <= -th_pts
        elif base == 'h4_bar_pct':        # 4h 收盘跌幅 > 5%（4h 开→收，只在 4h 收盘判）
            hit = (j % 4 == 3) and (c / o - 1.0) <= -th_pct
        elif base == 'h4_cc_pct':         # 4h 收盘较前 4h 收跌 > 5%（4h 收盘判）
            hit = (j % 4 == 3) and j >= 4 and (c / r1[j - 4][4] - 1.0) <= -th_pct
        elif base == 'roll4_pct':         # 任意 1h 收盘较 4h 前收跌 > 5%（滚动 4h）
            hit = j >= 4 and (c / r1[j - 4][4] - 1.0) <= -th_pct
        elif base == 'h1_bar_pct3_6':     # 1h 开→收跌幅 > 3.6%（≈2500 点@BTC 69k）
            hit = (c / o - 1.0) <= -0.036
        if hit:
            return ts + 45 * 60_000, c
    return None


def trade_u(entry, exit_px, stop):
    d = (stop - entry) / entry * 100.0
    L, risk, notional = size_params(d)
    pnl = (entry - exit_px) / entry * 100.0 - 0.07
    return pnl / 100.0 * notional


def stats(us):
    us = sorted(us)
    if not us:
        return 'n=0'
    m = st.mean(us)
    sd = st.stdev(us) if len(us) > 1 else 0.0
    t = m / (sd / (len(us) ** 0.5)) if sd > 0 else float('inf')
    return 'n=%2d w=%2d tot=%+8.1f rm=%+8.1f t=%+5.2f' % (
        len(us), sum(1 for u in us if u > 0), sum(us), sum(us[:-1]), t)


def main():
    data = {}
    for s in SYMS:
        r15, r1, ents = entries_for(s)
        base = V10.sim(r15, ents, '30m', 48, 1)
        data[s] = (r15, r1, ents, base)
        print('%s events=%d baseline_trades=%d' % (s, len(ents), len(base)))
    # 基线（门控 / 无门控）
    for yr in ('2025', '2026'):
        for name, g in (('ALL', False), ('GATE', True)):
            us = []
            for s in SYMS:
                r15, r1, ents, base = data[s]
                for tr in base:
                    if d8(tr['t'])[:4] != yr:
                        continue
                    # 门控：按入场时刻 t 查
                    gate = [e for e in ents if e['t'] == tr['t']]
                    if g and not (gate and gate[0]['gate']):
                        continue
                    us.append(trade_u(tr['entry'], tr['ex_px'], tr['stop']))
            print('BASE %s %-5s %s' % (yr, name, stats(us)))
    print()
    modes = ['h4_bar_pct', 'h4_cc_pct', 'roll4_pct', 'h1_bar_pts', 'h1_cc_pts',
             'h1_bar_pct3_6', 'h4_bar_pct_incl', 'h1_bar_pts_incl']
    for mode in modes:
        for yr in ('2025', '2026'):
            us = []; aff = 0; gain = 0.0; n_gate = 0
            for s in SYMS:
                r15, r1, ents, base = data[s]
                for tr in base:
                    if d8(tr['t'])[:4] != yr:
                        continue
                    gate = [e for e in ents if e['t'] == tr['t']]
                    if not (gate and gate[0]['gate']):
                        continue
                    n_gate += 1
                    e = gate[0]
                    u0 = trade_u(tr['entry'], tr['ex_px'], tr['stop'])
                    tp = tp_trigger(r1, e['i'], mode)
                    if tp is not None and tp[0] < tr['ex_t']:
                        u1 = trade_u(tr['entry'], tp[1], tr['stop'])
                        us.append(u1); aff += 1; gain += (u1 - u0)
                    else:
                        us.append(u0)
            print('TP %-16s %s %s | 触发替换 %d/%d 笔  ΔU=%+.1f' % (
                mode, yr, stats(us), aff, n_gate, gain))
        print()


if __name__ == '__main__':
    main()
