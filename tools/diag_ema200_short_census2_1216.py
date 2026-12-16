#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1h EMA200 short-only census v2 (2026-12-16, 用户对齐后).

A 型「区域拒绝」(band): |c-e|/e <= band 且 c < e（收盘在 EMA200 下方的带内）
  A_wick: + 上影线 >= 振幅 50%
B 型「二次站上又失败」(四步):
  ① 上穿 EMA200 (c>e 的一段 = 上方段)

  ② 反穿透 (回到 c<e)
  ③ 反弹造次高点 (第二个上方段的高点 < 前一个上方段的高点)
  ④ 1h 再跌破 EMA200 (该上方段结束的那根) -> 做空入场
  窗口 N ∈ {24,48,72} 根 1h (从上一个上方段结束算起)
去重: 一次只持一仓 (last exit 之后才可再入场)。
"""
import argparse, json, math, random, sqlite3, statistics as st

DB = "data/research_klines.db"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
COST = 0.07
WARMUP = 200


def load_1h(sym):
    con = sqlite3.connect(DB)
    rows = con.execute(
        "select open_time,o,h,l,c,v from klines where symbol=? and interval_ms=900000 order by open_time",
        (sym,)).fetchall()
    con.close()
    out = []; cur = None; o = hi = lo = c = v = 0.0; cnt = 0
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
    k = 2.0 / (n + 1); e = None; out = []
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


def detect_A(rows, e, band):
    """A 型：|c-e|/e <= band 且 c < e。返回 (A, A_wick, A_bear) 三个列表。"""
    A = []; Aw = []; Ab = []
    for i in range(WARMUP, len(rows)):
        ts, o, h, l, c, v = rows[i]
        if c < e[i] and abs(c - e[i]) / e[i] * 100.0 <= band:
            A.append(i)
            rng = h - l
            if rng > 0 and (h - max(o, c)) / rng >= 0.5:
                Aw.append(i)
            if c < o:
                Ab.append(i)
    return {"A": A, "A_wick": Aw, "A_bear": Ab}


def detect_B(rows, e, N):
    """B 型四步：上穿段 → 反穿透 → 次高点(第二个上方段高点<前一个) → 再跌破。"""
    n = len(rows)
    # 找上方段 (c > e 的连续段)
    phases = []
    i = WARMUP
    while i < n:
        if rows[i][4] > e[i]:
            j = i
            hi = rows[i][2]
            while j < n and rows[j][4] > e[j]:
                hi = max(hi, rows[j][2]); j += 1
            phases.append((i, j - 1, hi))  # start, end, high
            i = j
        else:
            i += 1
    ev = []
    for k in range(1, len(phases)):
        p0 = phases[k - 1]; p1 = phases[k]
        if p1[2] < p0[2]:  # 次高点 < 前高
            gap = p1[0] - p0[1]
            if gap <= N and p1[1] + 1 < n:
                ev.append(p1[1] + 1)  # 该上方段结束后第一根 (c<e) = 再跌破
    return ev


def stops(rows, e, atr, i):
    ts, o, h, l, c, v = rows[i]
    d = {"hi0": h, "hi005": h * 1.0005, "hi01": h * 1.001,
         "atr05": max(c * 1.0005, e[i] + 0.5 * atr[i]),
         "atr10": max(c * 1.0005, e[i] + 1.0 * atr[i])}
    return {k: v for k, v in d.items() if v > c}


def sim(rows, e, i, stop, mode, cost=COST):
    entry = rows[i][4]; risk = stop - entry
    if risk <= 0:
        return None
    n = len(rows); j = i + 1
    H = int(mode[4:]) if mode.startswith("hold") else None
    mfe = -99.0
    while j < n:
        ts, o, h, l, c, v = rows[j]
        mfe = max(mfe, (entry - l) / entry * 100.0)
        if h >= stop:
            return (-risk / entry * 100.0 - cost, j, mfe, "stop")
        if mode.startswith("tp"):
            mult = float(mode[2:])
            if l <= entry - mult * risk:
                return (mult * risk / entry * 100.0 - cost, j, mfe, "tp")
        if mode == "ema" and c > e[j]:
            return ((entry - c) / entry * 100.0 - cost, j, mfe, "ema")
        if H is not None and j == i + H:
            return ((entry - c) / entry * 100.0 - cost, j, mfe, "hold")
        j += 1
    return None


def stt(v):
    if not v:
        return None
    n = len(v); m = sum(v) / n
    sd = st.stdev(v) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n else 0.0
    return {"n": n, "mean": round(m, 4), "t": round(m / se, 2) if se else 0.0,
            "win": round(sum(1 for x in v if x > 0) / n, 3),
            "ex1": round((sum(v) - max(v)) / (n - 1), 4) if n > 1 else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="reports/ema200_short_census2_1216.json")
    ap.add_argument("--md", default="reports/ema200_short_census2_1216.md")
    ap.add_argument("--seed", type=int, default=17)
    a = ap.parse_args()
    random.seed(a.seed)

    cache = {}
    for s in SYMBOLS:
        rows = load_1h(s); e = ema([r[4] for r in rows]); atr = atr14(rows)
        cache[s] = (rows, e, atr)

    out = {"meta": {"cost": COST, "symbols": SYMBOLS}, "counts": {}, "A": {}, "B": {}, "placebo": {}}

    # ---------- A: band 区域 ----------
    for band in (0.25, 0.5, 1.0):
        for var in ("A", "A_wick", "A_bear"):
            # counts
            cnt = {}
            for s in SYMBOLS:
                rows, e, atr = cache[s]
                cnt[s] = len(detect_A(rows, e, band)[var])
            out["counts"]["A_%s_%s" % (band, var)] = cnt
            # pooled, dedupe, all stop/exit
            for sk in ("hi0", "hi005", "hi01", "atr05", "atr10"):
                for ex in ("hold24", "hold48", "hold72", "tp1", "tp2", "ema"):
                    vals = []; syms = []
                    for s in SYMBOLS:
                        rows, e, atr = cache[s]
                        ev = detect_A(rows, e, band)[var]
                        last = -1
                        for i in ev:
                            if i <= last:
                                continue
                            stp = stops(rows, e, atr, i).get(sk)
                            if stp is None:
                                continue
                            r = sim(rows, e, i, stp, ex)
                            if r is None:
                                continue
                            vals.append(r[0]); syms.append(s); last = r[1]
                    key = "b%.2f_%s|%s|%s" % (band, var, sk, ex)
                    out["A"][key] = stt(vals)
                    if vals and sk == "hi0" and ex == "hold24":
                        out["A"][key]["bysym"] = {s: round(sum(x for x, y in zip(vals, syms) if y == s) / max(1, sum(1 for y in syms if y == s)), 3) for s in SYMBOLS}

    # ---------- B: 四步 ----------
    for N in (24, 48, 72):
        cnt = {}
        for s in SYMBOLS:
            rows, e, atr = cache[s]
            cnt[s] = len(detect_B(rows, e, N))
        out["counts"]["B_N%d" % N] = cnt
        for sk in ("hi0", "hi005", "hi01", "atr05", "atr10"):
            for ex in ("hold24", "hold48", "hold72", "tp1", "tp2", "ema"):
                vals = []; syms = []
                for s in SYMBOLS:
                    rows, e, atr = cache[s]
                    ev = detect_B(rows, e, N)
                    last = -1
                    for i in ev:
                        if i <= last:
                            continue
                        stp = stops(rows, e, atr, i).get(sk)
                        if stp is None:
                            continue
                        r = sim(rows, e, i, stp, ex)
                        if r is None:
                            continue
                        vals.append(r[0]); syms.append(s); last = r[1]
                key = "N%d|%s|%s" % (N, sk, ex)
                out["B"][key] = stt(vals)
                if vals and sk == "hi0" and ex == "hold24":
                    out["B"][key]["bysym"] = {s: round(sum(x for x, y in zip(vals, syms) if y == s) / max(1, sum(1 for y in syms if y == s)), 3) for s in SYMBOLS}

    with open(a.json, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("counts:", json.dumps(out["counts"], ensure_ascii=False))
    print("\n--- A best (band,var) by t ---")
    for k, v in sorted(((k, v) for k, v in out["A"].items() if v), key=lambda kv: -kv[1]["t"])[:8]:
        print("%-28s n=%4d mean=%+7.3f t=%5.2f ex1=%+7.3f" % (k, v["n"], v["mean"], v["t"], v["ex1"] or 0))
    print("\n--- B best (N) by t ---")
    for k, v in sorted(((k, v) for k, v in out["B"].items() if v), key=lambda kv: -kv[1]["t"])[:10]:
        print("%-28s n=%4d mean=%+7.3f t=%5.2f ex1=%+7.3f" % (k, v["n"], v["mean"], v["t"], v["ex1"] or 0))


if __name__ == "__main__":
    main()
