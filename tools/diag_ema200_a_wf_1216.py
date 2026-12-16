#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A 型（band + 趋势过滤 + 1% 止损 + 30m EMA200 T48 止盈）参数邻域 + walk-forward (2026-12-16)."""
import argparse, json, math, statistics as st
import diag_ema200_short_census4_1216 as C
import diag_ema200_short_census5_1216 as C5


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
    ap.add_argument("--json", default="reports/ema200_a_wf_1216.json")
    a = ap.parse_args()
    cache = C5.load_cache()

    def run(band, K, stop_pct, T):
        vals = []; syms = []; ts = []
        for s in C.SYMBOLS:
            c = cache[s]; r1 = c["r1"]; r30 = c["r30"]; e200 = c["e200"]
            ev = C.detect_A(r1, e200, c["e144"], c["e169"], band, K)
            idx30 = {r[0]: k for k, r in enumerate(r30)}
            last = -1
            for i, _ in ev:
                t1 = r1[i][0] + 1800000
                if t1 not in idx30:
                    continue
                i30 = idx30[t1]
                if r30[i30][0] <= last:
                    continue
                stop = r1[i][4] * (1 + stop_pct / 100.0)
                r = C5.sim_30_stop(r30, c["e200_30"], i30, stop, T)
                if r is None:
                    continue
                vals.append(r[0]); syms.append(s); ts.append(r1[i][0]); last = r30[r[1]][0]
        return vals, syms, ts

    out = {"grid": {}, "wf": {}}
    print("=== A 参数邻域 (band x K x stop x T) ===")
    for band in (0.25, 0.5):
        for K in (24, 48, 72, 96):
            for stop_pct in (1.0, 1.5, 2.0):
                for T in (24, 48, 72):
                    v, sym, ts = run(band, K, stop_pct, T)
                    qq = q(v)
                    key = "b%.2f|K%d|s%.1f|T%d" % (band, K, stop_pct, T)
                    out["grid"][key] = qq
                    if qq:
                        qq["bysym"] = {s: round(sum(x for x, y in zip(v, sym) if y == s) / max(1, sum(1 for y in sym if y == s)), 3) for s in C.SYMBOLS}
    ranked = sorted(out["grid"].items(), key=lambda kv: -kv[1]["t"])
    print("top 12 by t:")
    for k, v in ranked[:12]:
        print("  %-24s n=%3d mean=%+6.3f t=%5.2f win=%.2f" % (k, v["n"], v["mean"], v["t"], v["win"]))
    print("... bottom 4:")
    for k, v in ranked[-4:]:
        print("  %-24s n=%3d mean=%+6.3f t=%5.2f" % (k, v["n"], v["mean"], v["t"]))

    # ---- walk-forward on chosen combo ----
    pick = ranked[0][0]
    b2, k2, s2, t2 = pick.split("|")
    band = float(b2[1:]); K = int(k2[1:]); stop_pct = float(s2[1:]); T = int(t2[1:])
    print("\nwalk-forward combo:", pick)
    v, sym, ts = run(band, K, stop_pct, T)
    recs = sorted(zip(ts, v))
    n = len(recs); seg = max(1, n // 6)
    for k in range(6):
        chunk = recs[k * seg:(k + 1) * seg if k < 5 else n]
        vv = [x[1] for x in chunk]; qq = q(vv)
        print("  段%d n=%3d mean=%+7.3f t=%5.2f win=%.2f 时间 %s → %s" % (
            k + 1, qq["n"], qq["mean"], qq["t"], qq["win"],
            __import__("datetime").datetime.utcfromtimestamp(chunk[0][0] / 1000).strftime("%Y-%m"),
            __import__("datetime").datetime.utcfromtimestamp(chunk[-1][0] / 1000).strftime("%Y-%m")))
        out["wf"]["seg%d" % (k + 1)] = qq

    # rolling: train 12 months pick best combo on train, test 6 months
    from datetime import datetime, timezone
    allrecs = []
    for band2 in (0.25, 0.5):
        for K2 in (24, 48, 72, 96):
            for sp2 in (1.0, 1.5, 2.0):
                for T2 in (24, 48, 72):
                    vv, _, tt = run(band2, K2, sp2, T2)
                    for t, x in zip(tt, vv):
                        allrecs.append((t, band2, K2, sp2, T2, x))
    tmin = min(x[0] for x in allrecs); tmax = max(x[0] for x in allrecs)
    print("\nrolling walk-forward (train 12m 选参, test 6m):")
    rows = []
    t0 = tmin
    while True:
        tr_end = t0 + 365 * 86400000
        te_end = tr_end + 182 * 86400000
        if tr_end >= tmax:
            break
        train = [x for x in allrecs if t0 <= x[0] < tr_end]
        test = [x for x in allrecs if tr_end <= x[0] < te_end]
        if train and test:
            best = None
            for band2 in (0.25, 0.5):
                for K2 in (24, 48, 72, 96):
                    for sp2 in (1.0, 1.5, 2.0):
                        for T2 in (24, 48, 72):
                            vv = [x[5] for x in train if x[1] == band2 and x[2] == K2 and x[3] == sp2 and x[4] == T2]
                            if len(vv) < 10:
                                continue
                            qq = q(vv)
                            if best is None or qq["t"] > best[0]:
                                best = (qq["t"], band2, K2, sp2, T2)
            vv = [x[5] for x in test if x[1] == best[1] and x[2] == best[2] and x[3] == best[3] and x[4] == best[4]]
            qt = q(vv)
            print("  train %s→%s best b%.2f K%d s%.1f T%d (train t=%.2f) | test %s→%s n=%d mean=%+.3f t=%+.2f" % (
                datetime.fromtimestamp(t0 / 1000, tz=timezone.utc).strftime("%Y-%m"),
                datetime.fromtimestamp(tr_end / 1000, tz=timezone.utc).strftime("%Y-%m"), best[1], best[2], best[3], best[4], best[0],
                datetime.fromtimestamp(tr_end / 1000, tz=timezone.utc).strftime("%Y-%m"),
                datetime.fromtimestamp(te_end / 1000, tz=timezone.utc).strftime("%Y-%m"),
                len(vv), qt["mean"] if qt else 0, qt["t"] if qt else 0))
            rows.append({"train": datetime.fromtimestamp(t0 / 1000, tz=timezone.utc).strftime("%Y-%m"),
                         "test": datetime.fromtimestamp(te_end / 1000, tz=timezone.utc).strftime("%Y-%m"),
                         "best": [best[1], best[2], best[3], best[4]], "train_t": best[0], "test": qt})
        t0 = tr_end
    out["wf"]["rolling"] = rows
    with open(a.json, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\nsaved", a.json)


if __name__ == "__main__":
    main()
