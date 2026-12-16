#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1h EMA200 short-only census v4 (2026-12-16):
  - A 型初始止损距离分布
  - C 型: 价格穿透 EMA200 但收针 (长上影, close<e200) + 趋势过滤
  - 持有满 T 小时后, 30m EMA200 跌破止盈
  - 防前视: 入场延后一根 (shift) 复核
"""
import argparse, json, math, random, sqlite3, statistics as st

DB = "data/research_klines.db"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
COST = 0.07
WARMUP = 200


def load_bars(sym, ms):
    con = sqlite3.connect(DB)
    rows = con.execute(
        "select open_time,o,h,l,c,v from klines where symbol=? and interval_ms=900000 order by open_time",
        (sym,)).fetchall()
    con.close()
    per = ms // 900000
    out = []; cur = None; o = hi = lo = c = v = 0.0; cnt = 0
    for ts, oo, hh, ll, cc, vv in rows:
        b = ts // ms * ms
        if cur is None:
            cur = b; o, hi, lo, c, v = oo, hh, ll, cc, vv; cnt = 1
        elif b == cur:
            hi = max(hi, hh); lo = min(lo, ll); c = cc; v += vv; cnt += 1
        else:
            if cnt == per and v > 0:
                out.append((cur, o, hi, lo, c, v))
            cur = b; o, hi, lo, c, v = oo, hh, ll, cc, vv; cnt = 1
    if cnt == per and v > 0:
        out.append((cur, o, hi, lo, c, v))
    return out


def ema(vals, n):
    k = 2.0 / (n + 1); e = None; out = []
    for x in vals:
        e = x if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


def trend_ok(e144, e169, i, K):
    if i - K < 0:
        return False
    for j in range(i - K, i + 1):
        if not (e144[j] < e169[j]):
            return False
    return e144[i] < e144[i - K] and e169[i] < e169[i - K]


def detect_A(rows, e200, e144, e169, band, K):
    ev = []
    for i in range(WARMUP, len(rows)):
        ts, o, h, l, c, v = rows[i]
        if c < e200[i] and abs(c - e200[i]) / e200[i] * 100.0 <= band and c < o:
            if trend_ok(e144, e169, i, K):
                ev.append((i, None))
    return ev


def detect_C(rows, e200, e144, e169, K):
    """C: 价格穿透 EMA200 (h > e200) 但收针 (close < e200, 上影 >= 50% 振幅)."""
    ev = []
    for i in range(WARMUP, len(rows)):
        ts, o, h, l, c, v = rows[i]
        rng = h - l
        if h > e200[i] and c < e200[i] and rng > 0 and (h - max(o, c)) / rng >= 0.5:
            if trend_ok(e144, e169, i, K):
                ev.append((i, None))
    return ev


def detect_B(rows, e200, e144, e169, N, K):
    n = len(rows); phases = []; i = WARMUP
    while i < n:
        if rows[i][4] > e200[i]:
            j = i; hi = rows[i][2]
            while j < n and rows[j][4] > e200[j]:
                hi = max(hi, rows[j][2]); j += 1
            phases.append((i, j - 1, hi)); i = j
        else:
            i += 1
    ev = []
    for k in range(1, len(phases)):
        p0 = phases[k - 1]; p1 = phases[k]
        if p1[2] < p0[2] and (p1[0] - p0[1]) <= N and p1[1] + 1 < n:
            entry = p1[1] + 1
            if trend_ok(e144, e169, entry, K):
                ev.append((entry, p0[2]))
    return ev


def sim_1h(rows, e200, i, stop_h, mode="ema"):
    entry = rows[i][4]; n = len(rows); j = i + 1
    mfe = -99.0
    risk = (stop_h - entry) if stop_h else None
    while j < n:
        ts, o, h, l, c, v = rows[j]
        mfe = max(mfe, (entry - l) / entry * 100.0)
        if stop_h is not None and h >= stop_h:
            return (-(stop_h - entry) / entry * 100.0 - COST, j, mfe, "stop")
        if c > e200[j]:
            return ((entry - c) / entry * 100.0 - COST, j, mfe, "ema")
        j += 1
    return None


def sim_30m(rows30, e200_30, i30, stop_h, T_hours, max_hours=168.0):
    """30m 级模拟: 止损=stop_h (若给), 持有满 T 小时后 30m 收盘跌破 EMA200 止盈."""
    entry = rows30[i30][4]
    n = len(rows30); t0 = rows30[i30][0]
    j = i30 + 1; mfe = -99.0
    while j < n:
        ts, o, h, l, c, v = rows30[j]
        mfe = max(mfe, (entry - l) / entry * 100.0)
        if stop_h is not None and h >= stop_h:
            return (-(stop_h - entry) / entry * 100.0 - COST, j, mfe, "stop")
        el = (ts - t0) / 3600000.0
        if el >= T_hours and c < e200_30[j]:
            return ((entry - c) / entry * 100.0 - COST, j, mfe, "tp30")
        if el >= max_hours:
            return ((entry - c) / entry * 100.0 - COST, j, mfe, "max")
        j += 1
    return None


def q(v):
    if not v:
        return None
    n = len(v); m = sum(v) / n; sd = st.stdev(v) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n else 0.0
    return {"n": n, "mean": round(m, 4), "t": round(m / se, 2) if se else 0.0,
            "win": round(sum(1 for x in v if x > 0) / n, 3),
            "ex1": round((sum(v) - max(v)) / (n - 1), 4) if n > 1 else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="reports/ema200_short_census4_1216.json")
    a = ap.parse_args()

    cache = {}
    for s in SYMBOLS:
        rows1 = load_bars(s, 3600000); rows30 = load_bars(s, 1800000)
        v1 = [r[4] for r in rows1]; v30 = [r[4] for r in rows30]
        cache[s] = {"r1": rows1, "r30": rows30,
                    "e144": ema(v1, 144), "e169": ema(v1, 169), "e200": ema(v1, 200),
                    "e200_30": ema(v30, 200)}

    out = {"A_init_stop": {}, "C": {}, "B": {}, "tp30": {}, "shift": {}}

    # ---- A/B 初始止损距离分布 ----
    for name in ("A", "B"):
        dists = []
        for s in SYMBOLS:
            c = cache[s]; rows = c["r1"]; e200 = c["e200"]
            ev = detect_A(rows, e200, c["e144"], c["e169"], 0.25, 72) if name == "A" else detect_B(rows, e200, c["e144"], c["e169"], 48, 24)
            for i, sh in ev:
                entry = rows[i][4]
                stop = sh if sh is not None else e200[i]
                dists.append((stop - entry) / entry * 100.0)
        ds = sorted(dists)
        n = len(ds)
        out["A_init_stop" if name == "A" else "B_init_stop"] = {
            "n": n, "median": round(ds[n // 2], 3), "p25": round(ds[n // 4], 3),
            "p75": round(ds[int(n * 0.75)], 3), "p90": round(ds[int(n * 0.9)], 3),
            "max": round(max(ds), 3), "min": round(min(ds), 3)}

    # ---- C 型 ----
    for K in (24, 48, 72):
        for stopmode in ("ema", "pin"):
            vals = []; syms = []; ts = []
            for s in SYMBOLS:
                c = cache[s]; rows = c["r1"]; e200 = c["e200"]
                ev = detect_C(rows, e200, c["e144"], c["e169"], K)
                last = -1
                for i, _ in ev:
                    if i <= last:
                        continue
                    sh = rows[i][2] if stopmode == "pin" else None
                    r = sim_1h(rows, e200, i, sh, "ema")
                    if r is None:
                        continue
                    vals.append(r[0]); syms.append(s); ts.append(rows[i][0]); last = r[1]
            out["C"]["K%d|%s" % (K, stopmode)] = q(vals)
            if vals and out["C"]["K%d|%s" % (K, stopmode)]:
                out["C"]["K%d|%s" % (K, stopmode)]["bysym"] = {
                    s: round(sum(x for x, y in zip(vals, syms) if y == s) / max(1, sum(1 for y in syms if y == s)), 3) for s in SYMBOLS}

    # ---- 30m EMA200 止盈 (A/B/C 三型, 各种 T) ----
    # 建立 30m 时间->index 映射
    for kind in ("A", "B", "C"):
        for T in (0, 6, 12, 24, 48):
            vals = []; syms = []; bars_ = []; outs = []
            for s in SYMBOLS:
                c = cache[s]; rows = c["r1"]; rows30 = c["r30"]; e200 = c["e200"]
                if kind == "A":
                    ev = detect_A(rows, e200, c["e144"], c["e169"], 0.25, 72)
                elif kind == "B":
                    ev = detect_B(rows, e200, c["e144"], c["e169"], 48, 24)
                else:
                    ev = detect_C(rows, e200, c["e144"], c["e169"], 48)
                idx30 = {r[0]: k for k, r in enumerate(rows30)}
                last_ts = -1
                for i, sh in ev:
                    t_entry = rows[i][0] + 1800000  # 1h 收盘对应 30m 第二根
                    if t_entry in idx30:
                        i30 = idx30[t_entry]
                    else:
                        continue
                    if rows30[i30][0] <= last_ts:
                        continue
                    stop_h = sh if sh is not None else None
                    r = sim_30m(rows30, c["e200_30"], i30, stop_h, T)
                    if r is None:
                        continue
                    vals.append(r[0]); syms.append(s); bars_.append(r[1] - i30); outs.append(r[3])
                    last_ts = rows30[r[1]][0]
            out["tp30"]["%s|T%d" % (kind, T)] = q(vals)
            if vals:
                out["tp30"]["%s|T%d" % (kind, T)]["bysym"] = {
                    s: round(sum(x for x, y in zip(vals, syms) if y == s) / max(1, sum(1 for y in syms if y == s)), 3) for s in SYMBOLS}
                out["tp30"]["%s|T%d" % (kind, T)]["exit_mix"] = {k: outs.count(k) for k in set(outs)}

    # ---- 前视检查: 入场延后一根 ----
    for kind in ("A", "B", "C"):
        vals = []
        for s in SYMBOLS:
            c = cache[s]; rows = c["r1"]; e200 = c["e200"]
            if kind == "A":
                ev = detect_A(rows, e200, c["e144"], c["e169"], 0.25, 72)
            elif kind == "B":
                ev = detect_B(rows, e200, c["e144"], c["e169"], 48, 24)
            else:
                ev = detect_C(rows, e200, c["e144"], c["e169"], 48)
            last = -1
            for i, sh in ev:
                i2 = i + 1
                if i2 <= last or i2 >= len(rows):
                    continue
                r = sim_1h(rows, e200, i2, sh, "ema")
                if r is None:
                    continue
                vals.append(r[0]); last = r[1]
        out["shift"][kind] = q(vals)

    with open(a.json, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
