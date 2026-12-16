#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1h EMA200 short-only census v3 (2026-12-16, 用户设计).

A 型: band 0.25% 内 + 阴线 (c<o) 做空
    止损/出场 = 收盘重新上穿 EMA200 (EMA200 向下时止损位越来越低)
B 型: 四步 —— 上穿EMA200 → 反穿透 → 次高点(反弹高点<前高) → 再跌破EMA200 做空
    止损 = 结构位前高极值 (前一个上方段的最高价 H_prev)
趋势过滤: EMA144 与 EMA169 平行下跌一段时间 (默认 48 根 1h = 2 天)
    ema144 < ema169 且 两根都下降 且 窗口内 gap 一直 > 0
去重: 一次只持一仓。成本 0.07% 往返。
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


def ema(vals, n):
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


def trend_ok(rows, e144, e169, i, K):
    """EMA144/169 平行下跌: 窗口内 144<169 且 gap>0，两根都下降."""
    if i - K < 0:
        return False
    for j in range(i - K, i + 1):
        if not (e144[j] < e169[j]):
            return False
    return e144[i] < e144[i - K] and e169[i] < e169[i - K]


def detect_A(rows, e200, e144, e169, band=0.25, K=48):
    ev = []
    for i in range(WARMUP, len(rows)):
        ts, o, h, l, c, v = rows[i]
        if c < e200[i] and abs(c - e200[i]) / e200[i] * 100.0 <= band and c < o:
            if trend_ok(rows, e144, e169, i, K):
                ev.append(i)
    return ev


def detect_B(rows, e200, e144, e169, N=48, K=48):
    """四步: 上穿段 → 反穿透 → 次高点(<前高) → 再跌破。返回 (entry_i, stop_high)."""
    n = len(rows)
    phases = []
    i = WARMUP
    while i < n:
        if rows[i][4] > e200[i]:
            j = i; hi = rows[i][2]
            while j < n and rows[j][4] > e200[j]:
                hi = max(hi, rows[j][2]); j += 1
            phases.append((i, j - 1, hi))
            i = j
        else:
            i += 1
    ev = []
    for k in range(1, len(phases)):
        p0 = phases[k - 1]; p1 = phases[k]
        if p1[2] < p0[2] and (p1[0] - p0[1]) <= N and p1[1] + 1 < n:
            entry = p1[1] + 1
            if trend_ok(rows, e144, e169, entry, K):
                ev.append((entry, p0[2]))  # 止损 = 前高极值
    return ev


def sim_A(rows, e200, i, mode):
    """A: 出场 = 收盘上穿 EMA200 (止损/止盈同一规则)."""
    entry = rows[i][4]; n = len(rows); j = i + 1
    mfe = -99.0; low = entry
    while j < n:
        ts, o, h, l, c, v = rows[j]
        low = min(low, l)
        mfe = max(mfe, (entry - l) / entry * 100.0)
        if c > e200[j]:
            return ((entry - c) / entry * 100.0 - COST, j, mfe, "ema")
        if mode == "trail":
            # 追踪: 从最低点回撤 2*ATR 或 收盘站上 10 根均线
            pass
        if mode.startswith("hold"):
            H = int(mode[4:])
            if j == i + H:
                return ((entry - c) / entry * 100.0 - COST, j, mfe, "hold")
        if mode.startswith("tp"):
            mult = float(mode[2:])
            risk = e200[i] - entry
            if l <= entry - mult * risk:
                return (mult * risk / entry * 100.0 - COST, j, mfe, "tp")
        j += 1
    return None


def sim_B(rows, e200, atr, i, stop_h, mode):
    entry = rows[i][4]
    if stop_h <= entry:
        return None
    risk = stop_h - entry
    n = len(rows); j = i + 1; mfe = -99.0
    while j < n:
        ts, o, h, l, c, v = rows[j]
        mfe = max(mfe, (entry - l) / entry * 100.0)
        if h >= stop_h:
            return (-risk / entry * 100.0 - COST, j, mfe, "stop")
        if mode.startswith("tp"):
            mult = float(mode[2:])
            if l <= entry - mult * risk:
                return (mult * risk / entry * 100.0 - COST, j, mfe, "tp")
        if mode == "ema" and c > e200[j]:
            return ((entry - c) / entry * 100.0 - COST, j, mfe, "ema")
        if mode.startswith("hold"):
            H = int(mode[4:])
            if j == i + H:
                return ((entry - c) / entry * 100.0 - COST, j, mfe, "hold")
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
    ap.add_argument("--json", default="reports/ema200_short_census3_1216.json")
    ap.add_argument("--seed", type=int, default=23)
    a = ap.parse_args(); random.seed(a.seed)

    cache = {}
    for s in SYMBOLS:
        rows = load_1h(s); vals = [r[4] for r in rows]
        cache[s] = (rows, ema(vals, 144), ema(vals, 169), ema(vals, 200), atr14(rows))

    out = {"meta": {"cost": COST}, "A": {}, "B": {}, "counts": {}}
    # ---- A ----
    for band in (0.25, 0.5):
        for K in (24, 48, 72):
            vals = []; syms = []; ts = []
            cnt = 0
            for s in SYMBOLS:
                rows, e144, e169, e200, atr = cache[s]
                ev = detect_A(rows, e200, e144, e169, band, K)
                cnt += len(ev)
                last = -1
                for i in ev:
                    if i <= last:
                        continue
                    r = sim_A(rows, e200, i, "ema")
                    if r is None:
                        continue
                    vals.append(r[0]); syms.append(s); ts.append(rows[i][0]); last = r[1]
            out["counts"]["A_b%.2f_K%d" % (band, K)] = cnt
            key = "b%.2f|K%d" % (band, K)
            out["A"][key] = q(vals)
            if vals:
                out["A"][key]["bysym"] = {s: round(sum(x for x, y in zip(vals, syms) if y == s) / max(1, sum(1 for y in syms if y == s)), 3) for s in SYMBOLS}
                cut = sorted(ts)[len(ts) // 2]
                out["A"][key]["half1"] = q([x for x, t in zip(vals, ts) if t < cut])
                out["A"][key]["half2"] = q([x for x, t in zip(vals, ts) if t >= cut])

    # ---- B ----
    for N in (24, 48, 72):
        for K in (24, 48, 72):
            for mode in ("hold24", "hold48", "hold72", "tp2", "ema"):
                vals = []; syms = []; ts = []; cnt = 0; mfes = []; bars = []
                for s in SYMBOLS:
                    rows, e144, e169, e200, atr = cache[s]
                    evv = detect_B(rows, e200, e144, e169, N, K)
                    cnt += len(evv); last = -1
                    for i, stop_h in evv:
                        if i <= last:
                            continue
                        r = sim_B(rows, e200, atr, i, stop_h, mode)
                        if r is None:
                            continue
                        vals.append(r[0]); syms.append(s); ts.append(rows[i][0]); last = r[1]
                        mfes.append(r[2]); bars.append(r[1] - i)
                if not vals:
                    continue
                out["counts"]["B_N%d_K%d" % (N, K)] = cnt
                key = "N%d|K%d|%s" % (N, K, mode)
                out["B"][key] = q(vals)
                out["B"][key]["bysym"] = {s: round(sum(x for x, y in zip(vals, syms) if y == s) / max(1, sum(1 for y in syms if y == s)), 3) for s in SYMBOLS}
                cut = sorted(ts)[len(ts) // 2]
                out["B"][key]["half1"] = q([x for x, t in zip(vals, ts) if t < cut])
                out["B"][key]["half2"] = q([x for x, t in zip(vals, ts) if t >= cut])
                out["B"][key]["mfe"] = {"median": round(sorted(mfes)[len(mfes) // 2], 3), "p90": round(sorted(mfes)[int(len(mfes) * 0.9)], 3)}
                out["B"][key]["quick"] = {"le2": round(sum(1 for b in bars if b <= 2) / len(bars) * 100, 1),
                                          "le4": round(sum(1 for b in bars if b <= 4) / len(bars) * 100, 1)}

    with open(a.json, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("counts:", json.dumps(out["counts"], ensure_ascii=False))
    print("\n=== A (EMA200 止损) ===")
    for k, v in out["A"].items():
        if v:
            print("%-12s n=%4d mean=%+7.3f t=%5.2f ex1=%+6.3f half1=%s half2=%s %s" % (
                k, v["n"], v["mean"], v["t"], v["ex1"] or 0,
                (v["half1"] or {}).get("mean"), (v["half2"] or {}).get("mean"), v.get("bysym")))
    print("\n=== B (前高止损) top by t ===")
    for k, v in sorted(out["B"].items(), key=lambda kv: -kv[1]["t"])[:15]:
        print("%-20s n=%4d mean=%+7.3f t=%5.2f ex1=%+6.3f half1=%+6.3f half2=%+6.3f %s" % (
            k, v["n"], v["mean"], v["t"], v["ex1"] or 0,
            (v["half1"] or {}).get("mean", 0), (v["half2"] or {}).get("mean", 0), v["bysym"]))


if __name__ == "__main__":
    main()
