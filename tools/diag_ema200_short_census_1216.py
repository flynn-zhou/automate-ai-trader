#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1h EMA200 short-only census (2026-12-16).

策略（用户提出）：1h 周期、只做空、一条 EMA200。
  A 型「插针」: h[i] >= e[i] 且 c[i] < e[i] 且 c[i-1] < e[i-1]
  A2 型「拒绝」: A 型 + 上影线 >= 振幅 50%
  B 型「站上又收回」(k=1,2,3): c[i] < e[i] 且 最近 k 根内出现过 c > e
  B2 型「二次站上又失败」: c[i] < e[i] 且 最近 24 根内 c 上穿 e 的次数 >= 2

数据：data/research_klines.db 15m 重采样成 1h（每桶恰好 4 根 15m，v>0）。
成本：往返 0.07%（maker 0.02 + taker 0.05）。
"""
import argparse, json, math, random, sqlite3, statistics as st, sys

DB = "data/research_klines.db"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
COST = 0.07  # % round trip
WARMUP = 200


def load_1h(sym, db=DB):
    con = sqlite3.connect(db)
    rows = con.execute(
        "select open_time,o,h,l,c,v from klines where symbol=? and interval_ms=900000 order by open_time",
        (sym,)).fetchall()
    con.close()
    out = []
    cur = None; o = hi = lo = c = v = 0.0; cnt = 0
    for ts, oo, hh, ll, cc, vv in rows:
        b = ts // 3600000 * 3600000
        if cur is None:
            cur = b; o, hi, lo, c, v = oo, hh, ll, cc, vv; cnt = 1
        elif b == cur:
            hi = max(hi, hh); lo = min(lo, ll); c = cc; v += vv; cnt += 1
        else:
            if cnt == 4 and v > 0:
                out.append((cur, o, hi, lo, c, v))
            cur = b; o, hi, lo, c, v = oo, hh, ll, cc, vv; cnt = 1
    if cnt == 4 and v > 0:
        out.append((cur, o, hi, lo, c, v))
    return out


def ema(vals, n=200):
    k = 2.0 / (n + 1)
    e = None; out = []
    for x in vals:
        e = x if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


def atr14(rows):
    trs = []; out = []
    for i, (ts, o, h, l, c, v) in enumerate(rows):
        if i == 0:
            tr = h - l
        else:
            pc = rows[i - 1][4]
            tr = max(h - l, abs(h - pc), abs(l - pc))
        trs.append(tr)
        out.append(sum(trs[-14:]) / min(len(trs), 14))
    return out


def detect(rows, e):
    n = len(rows)
    ev = {k: [] for k in ("A", "A2", "B1", "B2", "B3", "B2nd")}
    for i in range(WARMUP, n):
        ts, o, h, l, c, v = rows[i]
        if h >= e[i] and c < e[i] and rows[i - 1][4] < e[i - 1]:
            ev["A"].append(i)
            rng = h - l
            if rng > 0 and (h - max(o, c)) / rng >= 0.5:
                ev["A2"].append(i)
        for k in (1, 2, 3):
            if c < e[i] and any(rows[j][4] > e[j] for j in range(max(0, i - k), i)):
                ev["B%d" % k].append(i)
        # 二次站上又失败：最近 24 根内 c 上穿 e 的次数 >= 2
        cross = 0
        for j in range(max(1, i - 24), i + 1):
            if rows[j][4] > e[j] and rows[j - 1][4] <= e[j - 1]:
                cross += 1
        if c < e[i] and cross >= 2:
            ev["B2nd"].append(i)
    return ev


def stops(rows, e, atr, i):
    ts, o, h, l, c, v = rows[i]
    out = {
        "hi0": h,
        "hi005": h * 1.0005,
        "hi01": h * 1.001,
        "atr05": max(c * 1.0005, e[i] + 0.5 * atr[i]),
        "atr10": max(c * 1.0005, e[i] + 1.0 * atr[i]),
    }
    return {k: v for k, v in out.items() if v > c}


EXITS = ["hold24", "hold48", "hold72", "tp1", "tp2", "ema"]


def simulate(rows, e, i, stop, mode):
    entry = rows[i][4]
    risk = stop - entry
    if risk <= 0:
        return None
    n = len(rows)
    j = i + 1
    H = int(mode[4:]) if mode.startswith("hold") else None
    while j < n:
        ts, o, h, l, c, v = rows[j]
        if h >= stop:
            return -risk / entry * 100.0 - COST
        if mode.startswith("tp"):
            mult = float(mode[2:])
            if l <= entry - mult * risk:
                return mult * risk / entry * 100.0 - COST
        if mode == "ema" and c > e[j]:
            return (entry - c) / entry * 100.0 - COST
        if H is not None and j == i + H:
            return (entry - c) / entry * 100.0 - COST
        j += 1
    return None


def stats(vals):
    if not vals:
        return None
    n = len(vals)
    m = sum(vals) / n
    sd = st.stdev(vals) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n > 0 else 0.0
    t = m / se if se > 0 else 0.0
    win = sum(1 for x in vals if x > 0) / n
    return {"n": n, "mean": round(m, 4), "sum": round(sum(vals), 2), "win": round(win, 3),
            "t": round(t, 2), "sd": round(sd, 3),
            "mean_ex1": round((sum(vals) - max(vals)) / (n - 1), 4) if n > 1 else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="reports/ema200_short_census_1216.json")
    ap.add_argument("--seed", type=int, default=11)
    args = ap.parse_args()
    random.seed(args.seed)

    result = {"meta": {"cost": COST, "symbols": SYMBOLS, "warmup": WARMUP},
              "counts": {}, "per_symbol": {}, "pooled": {}}
    allrows = {}
    for sym in SYMBOLS:
        rows = load_1h(sym)
        e = ema([r[4] for r in rows])
        atr = atr14(rows)
        ev = detect(rows, e)
        allrows[sym] = (rows, e, atr, ev)
        result["counts"][sym] = {k: len(v) for k, v in ev.items()}
        print(sym, "bars", len(rows), {k: len(v) for k, v in ev.items()})

    # 主表：每 (event, stop, exit) 汇总 4 标的
    for et in ("A", "A2", "B1", "B2", "B3", "B2nd"):
        pooled = {}
        for sk in ("hi0", "hi005", "hi01", "atr05", "atr10"):
            for ex in EXITS:
                vals = []
                for sym in SYMBOLS:
                    rows, e, atr, ev = allrows[sym]
                    for i in ev[et]:
                        s = stops(rows, e, atr, i).get(sk)
                        if s is None:
                            continue
                        r = simulate(rows, e, i, s, ex)
                        if r is not None:
                            vals.append(r)
                pooled["%s|%s" % (sk, ex)] = stats(vals)
        result["pooled"][et] = pooled

    # 每标的（只报 hi0 + hold24 / ema 两个主口径）
    for et in ("A", "A2", "B1", "B2", "B3", "B2nd"):
        per = {}
        for sym in SYMBOLS:
            rows, e, atr, ev = allrows[sym]
            vs = []
            for i in ev[et]:
                s = stops(rows, e, atr, i).get("hi0")
                if s is None:
                    continue
                r = simulate(rows, e, i, s, "hold24")
                if r is not None:
                    vs.append(r)
            per[sym] = stats(vs)
        result["per_symbol"][et] = per

    # 安慰剂：同 regime（c<e）随机锚点，同止损% 同持有
    placebo = {}
    for et in ("A", "A2", "B1", "B2", "B3", "B2nd"):
        real = []; placeb = []
        for sym in SYMBOLS:
            rows, e, atr, ev = allrows[sym]
            n = len(rows)
            for i in ev[et]:
                s = stops(rows, e, atr, i).get("hi0")
                if s is None:
                    continue
                risk_pct = (s - rows[i][4]) / rows[i][4] * 100.0
                r = simulate(rows, e, i, s, "hold24")
                if r is None:
                    continue
                real.append(r)
                for _ in range(3):
                    j = random.randrange(WARMUP, n - 24)
                    if rows[j][4] >= e[j]:
                        continue
                    s2 = rows[j][4] * (1 + risk_pct / 100.0)
                    r2 = simulate(rows, e, j, s2, "hold24")
                    if r2 is not None:
                        placeb.append(r2)
        if real and placeb:
            d = sum(real) / len(real) - sum(placeb) / len(placeb)
            bs = []
            for _ in range(2000):
                a = sum(random.choices(real, k=len(real))) / len(real)
                b = sum(random.choices(placeb, k=len(placeb))) / len(placeb)
                bs.append(a - b)
            bs.sort()
            placebo[et] = {"real_mean": round(sum(real)/len(real), 4), "placebo_mean": round(sum(placeb)/len(placeb), 4),
                           "n_real": len(real), "n_placebo": len(placeb),
                           "diff": round(d, 4), "ci": [round(bs[50], 4), round(bs[1950], 4)]}
    result["placebo"] = placebo

    with open(args.json, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)

    # 打印主表
    for et in ("A", "A2", "B1", "B2", "B3", "B2nd"):
        print("\n===", et, "===")
        for k, s in result["pooled"][et].items():
            if s:
                print("%-22s n=%4d mean=%+7.3f t=%5.2f win=%.2f ex1=%+7.3f" % (k, s["n"], s["mean"], s["t"], s["win"], s["mean_ex1"] or 0))
    print("\n=== placebo ===")
    for k, v in placebo.items():
        print(k, v)


if __name__ == "__main__":
    main()
