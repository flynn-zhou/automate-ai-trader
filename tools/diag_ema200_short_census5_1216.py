#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1h EMA200 short-only census v5 (2026-12-16):
  1) A 型止损放大: 固定止损 s% (>=1%) + 30m EMA200 止盈(T=48h) 是否比 EMA200 止损好
  2) B 型参数邻域 (N x K)
  3) B 型 walk-forward (按时间分段 + 滚动训练/测试)
"""
import argparse, json, math, sqlite3, statistics as st
import diag_ema200_short_census4_1216 as C

DB = "data/research_klines.db"


def load_cache():
    cache = {}
    for s in C.SYMBOLS:
        r1 = C.load_bars(s, 3600000); r30 = C.load_bars(s, 1800000)
        v1 = [r[4] for r in r1]; v30 = [r[4] for r in r30]
        cache[s] = {"r1": r1, "r30": r30,
                    "e144": C.ema(v1, 144), "e169": C.ema(v1, 169), "e200": C.ema(v1, 200),
                    "e200_30": C.ema(v30, 200)}
    return cache


def q(v):
    if not v:
        return None
    n = len(v); m = sum(v) / n; sd = st.stdev(v) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n else 0.0
    return {"n": n, "mean": round(m, 4), "t": round(m / se, 2) if se else 0.0,
            "win": round(sum(1 for x in v if x > 0) / n, 3),
            "ex1": round((sum(v) - max(v)) / (n - 1), 4) if n > 1 else None}


def sim_30_stop(r30, e30, i30, stop_h, T, maxh=168.0):
    entry = r30[i30][4]; t0 = r30[i30][0]; n = len(r30); j = i30 + 1
    while j < n:
        ts, o, h, l, c, v = r30[j]
        if h >= stop_h:
            return (entry - stop_h) / entry * 100.0 - C.COST, j, "stop"
        el = (ts - t0) / 3600000.0
        if el >= T and c < e30[j]:
            return (entry - c) / entry * 100.0 - C.COST, j, "tp30"
        if el >= maxh:
            return (entry - c) / entry * 100.0 - C.COST, j, "max"
        j += 1
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="reports/ema200_short_census5_1216.json")
    a = ap.parse_args()
    cache = load_cache()
    out = {"A_stop": {}, "B_grid": {}, "B_wf": {}}

    # ---------- 1) A 型止损放大 ----------
    print("=== A 型止损放大 (band0.25 + c<o + K72 + 30m EMA200 止盈 T=48h) ===")
    for s_pct in (1.0, 1.5, 2.0, 3.0, 5.0):
        vals = []; syms = []
        for s in C.SYMBOLS:
            c = cache[s]; r1 = c["r1"]; r30 = c["r30"]; e200 = c["e200"]
            ev = C.detect_A(r1, e200, c["e144"], c["e169"], 0.25, 72)
            idx30 = {r[0]: k for k, r in enumerate(r30)}
            last = -1
            for i, sh in ev:
                t1 = r1[i][0] + 1800000
                if t1 not in idx30:
                    continue
                i30 = idx30[t1]
                if r30[i30][0] <= last:
                    continue
                stop = r1[i][4] * (1 + s_pct / 100.0)
                r = sim_30_stop(r30, c["e200_30"], i30, stop, 48.0)
                if r is None:
                    continue
                vals.append(r[0]); syms.append(s); last = r30[r[1]][0]
        qq = q(vals)
        out["A_stop"]["stop%.1f%%" % s_pct] = qq
        if qq:
            qq["bysym"] = {s: round(sum(x for x, y in zip(vals, syms) if y == s) / max(1, sum(1 for y in syms if y == s)), 3) for s in C.SYMBOLS}
            print("stop %.1f%% n=%3d mean=%+7.3f t=%5.2f ex1=%+7.3f win=%.2f %s" % (
                s_pct, qq["n"], qq["mean"], qq["t"], qq["ex1"] or 0, qq["win"], qq.get("bysym")))

    # 对照: EMA200 动态止损 + 30m TP T48 (v4 结果)
    vals = []
    for s in C.SYMBOLS:
        c = cache[s]; r1 = c["r1"]; r30 = c["r30"]; e200 = c["e200"]
        ev = C.detect_A(r1, e200, c["e144"], c["e169"], 0.25, 72)
        idx30 = {r[0]: k for k, r in enumerate(r30)}
        idx1 = {r[0]: k for k, r in enumerate(r1)}
        last = -1
        for i, sh in ev:
            t1 = r1[i][0] + 1800000
            if t1 not in idx30:
                continue
            i30 = idx30[t1]
            if r30[i30][0] <= last:
                continue
            entry = r30[i30][4]; t0 = r30[i30][0]; j = i30 + 1; res = None
            while j < len(r30):
                ts, o, h, l, c2, v = r30[j]
                if ts % 3600000 == 0:
                    h0 = ts - 3600000
                    if h0 in idx1 and r1[idx1[h0]][4] > e200[idx1[h0]]:
                        res = ((entry - c2) / entry * 100.0 - C.COST, j); break
                el = (ts - t0) / 3600000.0
                if el >= 48 and c2 < c["e200_30"][j]:
                    res = ((entry - c2) / entry * 100.0 - C.COST, j); break
                if el >= 168:
                    res = ((entry - c2) / entry * 100.0 - C.COST, j); break
                j += 1
            if res is None:
                continue
            vals.append(res[0]); last = r30[res[1]][0]
    qq = q(vals)
    out["A_stop"]["ema_stop+tp30"] = qq
    print("EMA200 止损 + tp30: n=%d mean=%+.3f t=%.2f" % (qq["n"], qq["mean"], qq["t"]))

    # ---------- 2) B 参数邻域 ----------
    print("\n=== B 参数邻域 (N x K, ema 出场) ===")
    grid = {}
    for N in (36, 42, 48, 54, 60):
        row = {}
        for K in (18, 21, 24, 27, 30):
            vals = []
            for s in C.SYMBOLS:
                c = cache[s]; r1 = c["r1"]; e200 = c["e200"]
                ev = C.detect_B(r1, e200, c["e144"], c["e169"], N, K)
                last = -1
                for i, sh in ev:
                    if i <= last:
                        continue
                    r = C.sim_1h(r1, e200, i, sh, "ema")
                    if r is None:
                        continue
                    vals.append(r[0]); last = r[1]
            qq = q(vals); row[K] = qq; grid["N%d|K%d" % (N, K)] = qq
            out["B_grid"]["N%d|K%d" % (N, K)] = qq
            print("N%2d K%2d n=%3d mean=%+7.3f t=%5.2f" % (N, K, qq["n"], qq["mean"], qq["t"]))
    print("\nbest 5 by t:")
    for k, v in sorted(out["B_grid"].items(), key=lambda kv: -kv[1]["t"])[:5]:
        print(" ", k, v)

    # ---------- 3) B walk-forward ----------
    print("\n=== B walk-forward ===")
    # 固定 (N48,K24): 按时间 6 段
    allt = []
    for s in C.SYMBOLS:
        c = cache[s]; r1 = c["r1"]; e200 = c["e200"]
        ev = C.detect_B(r1, e200, c["e144"], c["e169"], 48, 24)
        last = -1
        for i, sh in ev:
            if i <= last:
                continue
            r = C.sim_1h(r1, e200, i, sh, "ema")
            if r is None:
                continue
            allt.append((r1[i][0], r[0], s)); last = r[1]
    allt.sort()
    n = len(allt); seg = n // 6
    print("fixed N48 K24, 按笔数分 6 段 (每段 ~%d 笔):" % seg)
    for k in range(6):
        chunk = allt[k * seg:(k + 1) * seg if k < 5 else n]
        v = [x[1] for x in chunk]
        qq = q(v)
        print("  段%d n=%3d mean=%+7.3f t=%5.2f win=%.2f 时间 %s → %s" % (
            k + 1, qq["n"], qq["mean"], qq["t"], qq["win"],
            __import__("datetime").datetime.utcfromtimestamp(chunk[0][0] / 1000).strftime("%Y-%m"),
            __import__("datetime").datetime.utcfromtimestamp(chunk[-1][0] / 1000).strftime("%Y-%m")))
        out["B_wf"]["seg%d" % (k + 1)] = qq

    # 滚动: 前 12 个月训练选参数, 后 6 个月测试
    from datetime import datetime, timezone
    def ts_utc(ms):
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)

    # 收集所有 (timestamp, N, K, ret)
    recs = []
    for N in (36, 42, 48, 54, 60):
        for K in (18, 21, 24, 27, 30):
            for s in C.SYMBOLS:
                c = cache[s]; r1 = c["r1"]; e200 = c["e200"]
                ev = C.detect_B(r1, e200, c["e144"], c["e169"], N, K)
                last = -1
                for i, sh in ev:
                    if i <= last:
                        continue
                    r = C.sim_1h(r1, e200, i, sh, "ema")
                    if r is None:
                        continue
                    recs.append((r1[i][0], N, K, r[0])); last = r[1]

    t_min = min(x[0] for x in recs); t_max = max(x[0] for x in recs)
    print("\n滚动 walk-forward: 训练 12 个月, 测试 6 个月, 滚动")
    wf_rows = []
    t_start = t_min
    while True:
        train_end = t_start + 365 * 86400000
        test_end = train_end + 182 * 86400000
        if train_end >= t_max:
            break
        train = [x for x in recs if t_start <= x[0] < train_end]
        test = [x for x in recs if train_end <= x[0] < test_end]
        if train and test:
            # 选 train 上 t 最高的 (N,K)
            best = None
            for N in (36, 42, 48, 54, 60):
                for K in (18, 21, 24, 27, 30):
                    v = [x[3] for x in train if x[1] == N and x[2] == K]
                    if len(v) < 10:
                        continue
                    qq = q(v)
                    if best is None or qq["t"] > best[0]:
                        best = (qq["t"], N, K, qq)
            v = [x[3] for x in test if x[1] == best[1] and x[2] == best[2]]
            qt = q(v)
            print("  train %s→%s best N%d K%d (t=%.2f) | test %s→%s n=%d mean=%+.3f t=%.2f" % (
                ts_utc(t_start).strftime("%Y-%m"), ts_utc(train_end).strftime("%Y-%m"), best[1], best[2], best[0],
                ts_utc(train_end).strftime("%Y-%m"), ts_utc(test_end).strftime("%Y-%m"),
                qt["n"] if qt else 0, qt["mean"] if qt else 0, qt["t"] if qt else 0))
            wf_rows.append({"train": ts_utc(t_start).strftime("%Y-%m"), "test": ts_utc(test_end).strftime("%Y-%m"),
                            "best_N": best[1], "best_K": best[2], "train_t": best[0], "test": qt})
        t_start = train_end
    out["B_wf"]["rolling"] = wf_rows

    with open(a.json, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\nsaved", a.json)


if __name__ == "__main__":
    main()
