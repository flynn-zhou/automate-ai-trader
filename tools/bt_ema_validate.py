# -*- coding: utf-8 -*-
"""EMA 拒绝形态的三关（实为五关）验证（T175）。

## 背景

T174 按形态拆开后发现：

    三引线    n=804  净 -0.226  t=-4.67   留出 -0.159
    倒V       n=403  净 -0.292  t=-4.35   留出 -0.372
    EMA 拒绝  n=554  净 +0.129  t=+2.04   留出 +0.613  t=+5.41   ← 唯一正的

三个致命疑点：

    1. 只有一次 70/30 切分 —— 换一个切点还成立吗？
    2. k_stop/k_target/min_rr 来自更早的标定 —— 是平台还是尖峰？
    3. 我在 3 条形态里挑出 t 最大的一条 —— 这是多重比较，
       「三条里有一条 t=2.04」到底有多意外？

## 五关

    第一关  5 折时间序列 CV：每折净期望是否同号
    第二关  参数网格：留出段多数格子是否为正（平台 vs 尖峰）
    第三关  best-of-3 标签置换 + Bonferroni 阈值
    第四关  方向拆分：基准（做空）与镜像（做多）是否只有一侧为正
    第五关  费敏感性：费口径偏差 50%% / 100%% 时结论还立不立得住

## 纪律

· 复用 bt_wicks_ab.scan / settle_production / build_open_windows，不新写判定。
· 不挑最优格当结论：第二关看平台宽度，不看最大值。
· 每一关单独给判语；任一致命关不过就写「不可上线」。

用法：
    python tools/bt_ema_validate.py
    python tools/bt_ema_validate.py --folds 7
    python tools/bt_ema_validate.py --quick        # 跳过参数网格
"""
from __future__ import annotations

import argparse
import dataclasses
import math
import os
import random
import sys
import time as _t

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ai_trader.trading.pending_plan as P          # noqa: E402
from tools import bt_wicks_ab as W                  # noqa: E402

HOUR = 3_600_000
KIND = P.KIND_EMA_REJECT


def _load_range(db):
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(
            "SELECT ts, tag, direction FROM range_evolution "
            "WHERE symbol='BTCUSDT' ORDER BY ts")]
    finally:
        con.close()


def _load_h1(db):
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [W._Bar(int(d["ts"]), d["open"], d["high"], d["low"],
                       d["close"], d["volume"])
                for d in (dict(r) for r in con.execute(
                    "SELECT * FROM bars_1h ORDER BY ts"))]
    finally:
        con.close()


def _load_book(kbar_db):
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % kbar_db, uri=True)
    con.row_factory = sqlite3.Row
    book = P.T.LineBook()
    try:
        for r in con.execute(
                "SELECT line_key, ts, line_price, line_ready_ms FROM kbar_line "
                "WHERE symbol='BTCUSDT' AND line_key IN "
                "('range_soft_dn@1h','range_soft_up@1h')"):
            book.add({"line_key": str(r["line_key"]), "ts": int(r["ts"]),
                      "line_price": float(r["line_price"]),
                      "line_ready_ms": int(r["line_ready_ms"] or 0)})
    finally:
        con.close()
    return book


def _stat(rows, fee_scale=1.0):
    n = len(rows)
    if not n:
        return None
    net = [r["r"] for r in rows]
    if fee_scale != 1.0:
        net = [r["r"] - (fee_scale - 1.0) * float(r.get("fee") or 0.0)
               for r in rows]
    gross = [x + float(r.get("fee") or 0.0) for x, r in zip(net, rows)]
    mn = sum(net) / n
    t = 0.0
    if n > 1:
        sd = math.sqrt(sum((x - mn) ** 2 for x in net) / (n - 1))
        if sd > 0:
            t = mn / (sd / math.sqrt(n))
    return {"n": n, "net": mn, "gross": sum(gross) / n, "t": t,
            "win": sum(1 for x in net if x > 0) / n}


def _line(tag, st):
    if st is None:
        return "  %-26s n=0" % tag
    return ("  %-26s n=%-4d 毛%+7.3f 净%+7.3f 胜率%5.1f%% t%+6.2f"
            % (tag, st["n"], st["gross"], st["net"], st["win"] * 100, st["t"]))


def _perm_mean(rows, perms, seed=20261207):
    """单侧符号置换检验：净期望 > 0 的 p 值。"""
    vals = [r["r"] for r in rows]
    if len(vals) < 2:
        return 1.0
    obs = sum(vals) / len(vals)
    rnd = random.Random(seed)
    hit = 0
    for _ in range(int(perms)):
        s = 0.0
        for v in vals:
            s += v if rnd.random() < 0.5 else -v
        if s / len(vals) >= obs:
            hit += 1
    return (hit + 1.0) / (int(perms) + 1.0)


def _scan_kind(bars5, bars15, bars1h, wins, kind):
    """扫一条形态的两个方向，返回带 inwin / dir 的行。"""
    space = P.BAR_SPACE.get(kind, "15m")
    seq = bars5 if space == "5m" else bars15
    ctx = W.make_ctx(seq, bars15=bars15, bars1h=bars1h)
    ctx.windows = list(wins)
    out = []
    for d, label in W.sides(kind):
        bg = P.background_of(kind, d)
        for r in W.scan(seq, ctx, d, kind=kind,
                        settle_fn=W.settle_production):
            w = ctx.window_at(int(r["ts"]) + P._space_ms(space))
            inwin = (w is not None and (bg is None or w.direction == bg))
            out.append({"r": r["r"], "fee": r.get("fee"), "ts": int(r["ts"]),
                        "kind": kind, "dir": d, "label": label,
                        "inwin": inwin})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--range-db", default=os.path.join(_ROOT, "data/market_range.db"))
    ap.add_argument("--kbar-db", default=os.path.join(_ROOT, "data/kbar.db"))
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--perms", type=int, default=2000)
    ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()

    rows_r = _load_range(args.range_db)
    tag_of = {int(r["ts"]): (str(r["tag"] or ""), str(r["direction"] or ""))
              for r in rows_r}
    h1 = _load_h1(args.range_db)
    book = _load_book(args.kbar_db)
    if not h1 or not tag_of:
        print("!! 缺数据")
        return 1

    def line_of(ts, key):
        pt = book.at(key, int(ts) + HOUR)
        return None if pt is None else float(getattr(pt, "price", pt))

    from ai_trader.trading.plan_source import WINDOW_VOL_MULT, WINDOW_VOL_WIN
    wins = P.build_open_windows(h1, lambda ts: tag_of.get(int(ts), ("", "")),
                                line_of, vol_mult=WINDOW_VOL_MULT,
                                vol_win=WINDOW_VOL_WIN,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    bars5 = W.load_bars(args.kbar_db, 0, interval=300_000)
    bars15 = W.aggregate(bars5, 3)
    bars1h = W.aggregate_h1(bars5, 12)

    print("形态: %s" % KIND)
    print("窗口 %d 个 ｜ 折数 %d ｜ min_rr=%g k_stop=%g k_target=%g"
          % (len(wins), args.folds,
             float(getattr(W._PARAMS, "min_rr", -1)),
             float(getattr(W._PARAMS, "k_stop", -1)),
             float(getattr(W._PARAMS, "k_target", -1))))

    rows_all = _scan_kind(bars5, bars15, bars1h, wins, KIND)
    rows = [r for r in rows_all if r["inwin"]]
    out_win = [r for r in rows_all if not r["inwin"]]
    print("")
    print("=== 基准：生产参数 ===")
    print(_line("全部", _stat(rows_all)))
    print(_line("窗口内（生产采信）", _stat(rows)))
    print(_line("窗口外（生产丢弃）", _stat(out_win)))

    print("")
    print("=== 第一关：%d 折时间序列 CV ===" % args.folds)
    srt = sorted(rows_all, key=lambda r: r["ts"])
    k = max(2, int(args.folds))
    size = max(1, len(srt) // k)
    fold_stats = []
    for i in range(k):
        lo = i * size
        hi = len(srt) if i == k - 1 else (i + 1) * size
        seg = srt[lo:hi]
        st = _stat(seg)
        fold_stats.append(st)
        a = _t.strftime("%m-%d", _t.localtime(seg[0]["ts"] / 1000)) if seg else "-"
        b = _t.strftime("%m-%d", _t.localtime(seg[-1]["ts"] / 1000)) if seg else "-"
        print(_line("折%d %s~%s" % (i + 1, a, b), st))
    good = sum(1 for s in fold_stats if s and s["net"] > 0)
    print("  -> 净期望为正的折: %d / %d" % (good, k))
    if good >= k - 1:
        print("  -> 判语：一致性成立（多数折同号）")
    elif good * 2 <= k:
        print("  -> 判语：方向不稳定（半数及以下为正）")
    else:
        print("  -> 判语：边缘（仅一折反向）")

    print("")
    print("=== 第四关：方向拆分 ===")
    by_dir = {}
    for r in rows_all:
        by_dir.setdefault(r["dir"], []).append(r)
    for d, rs in sorted(by_dir.items()):
        print(_line("dir=%s" % d, _stat(rs)))
    dirs_pos = [d for d, rs in by_dir.items()
                if (_stat(rs) or {}).get("net", 0) > 0]
    if len(by_dir) >= 2 and len(dirs_pos) == 1:
        print("  -> 只有一侧为正（%s）：可能是真不对称，也可能是该侧样本在起作用"
              % dirs_pos[0])
    elif len(dirs_pos) == len(by_dir):
        print("  -> 两侧都为正：不是单侧样本造成的")
    else:
        print("  -> 两侧同号且为负 —— 与主结论矛盾，需就地查")

    print("")
    print("=== 第五关：费敏感性 ===")
    for fs in (1.0, 1.5, 2.0):
        print("  费x%.1f %s" % (fs, _line("", _stat(rows_all, fee_scale=fs)).strip()))
    st0 = _stat(rows_all)
    if st0 and st0["gross"]:
        print("  毛 %.3f ｜ 费 %.3f ｜ 费占毛 %.0f%%"
              % (st0["gross"], st0["gross"] - st0["net"],
                 (st0["gross"] - st0["net"]) / st0["gross"] * 100))

    print("")
    print("=== 第三关：多重比较（best-of-%d 标签置换）===" % len(P.ENABLED_KINDS))
    pooled = []
    for kind in P.ENABLED_KINDS:
        if kind == KIND:
            pooled.extend((r["r"], kind) for r in rows_all)
        else:
            pooled.extend((r["r"], kind) for r in _scan_kind(
                bars5, bars15, bars1h, wins, kind))
    labels = [x[1] for x in pooled]
    vals = [x[0] for x in pooled]

    def _max_t(vs, ls):
        best = -9e9
        for kind in P.ENABLED_KINDS:
            v = [x for x, l in zip(vs, ls) if l == kind]
            n = len(v)
            if n < 2:
                continue
            m = sum(v) / n
            sd = math.sqrt(sum((x - m) ** 2 for x in v) / (n - 1))
            if sd > 0:
                best = max(best, m / (sd / math.sqrt(n)))
        return best

    # ★★ 更正（2026-12-07）：原来的零假设写错了。
    #   合并样本的净均值是 %d 条形态加权后的**负数**（三引线/倒V 都是负的），
    #   所以「随机打乱标签」得到的每个子集都继承那个负均值，
    #   t 必然全是负的，永远不可能 >= 观测值 —— p 于是被压到 1/(N+1) 的最小值。
    #   第一版就因此打出 p=0.0010 的假显著。
    #   正确的零假设是「三条形态的均值相同（等于合并均值）」，
    #   所以必须先**按合并均值中心化**再打乱，这样每个子集的期望才是 0。
    mu = sum(vals) / len(vals)
    vals_c = [x - mu for x in vals]
    print("  （合并净均值 %.4f 已扣除；不去掉会让 p 假的压到最小值）" % mu)
    obs_t = _max_t(vals_c, labels)
    rnd = random.Random(20261207)
    idx = list(range(len(vals)))
    hit = 0
    NPERM = max(200, args.perms // 2)
    for _ in range(NPERM):
        rnd.shuffle(idx)
        sl = [labels[j] for j in idx]
        if _max_t(vals_c, sl) >= obs_t:
            hit += 1
    p_bo3 = (hit + 1.0) / (NPERM + 1.0)
    print("  观测到的最大 t = %+.2f（%d 次打乱）" % (obs_t, NPERM))
    print("  best-of-%d 置换 p = %.4f" % (len(P.ENABLED_KINDS), p_bo3))
    print("  Bonferroni 阈值 0.05/%d = %.4f"
          % (len(P.ENABLED_KINDS), 0.05 / len(P.ENABLED_KINDS)))
    print("  EMA 自身 vs 0 的符号置换 p = %.4f"
          % _perm_mean(rows_all, args.perms))

    if args.quick:
        print("")
        print("=== 第二关：参数网格（--quick 跳过）===")
        return 0

    print("")
    print("=== 第二关：参数网格（选参 70%% / 留出 30%%）===")
    print("  %-7s %-9s %-7s | %-18s | %-22s"
          % ("k_stop", "k_target", "min_rr", "选参 净", "留出 净"))
    base = W._PARAMS
    tss = sorted(set(r["ts"] for r in rows_all))
    cut = tss[int(len(tss) * 0.7)] if len(tss) > 3 else tss[-1]
    grid_pos = 0
    grid_both = 0
    grid_n = 0
    for ks in (2.0, 3.0, 4.0, 6.0):
        for kt in (4.0, 6.0, 8.0):
            for mr in (0.0, 2.0):
                try:
                    W._PARAMS = dataclasses.replace(base, k_stop=ks,
                                                    k_target=kt, min_rr=mr)
                except Exception as e:
                    print("  !! replace 失败 %s" % e)
                    W._PARAMS = base
                    continue
                rs = _scan_kind(bars5, bars15, bars1h, wins, KIND)
                W._PARAMS = base
                par = [r for r in rs if r["ts"] <= cut]
                hold = [r for r in rs if r["ts"] > cut]
                sp, sh = _stat(par), _stat(hold)
                grid_n += 1
                if sh and sh["net"] > 0:
                    grid_pos += 1
                if sp and sh and sp["net"] > 0 and sh["net"] > 0:
                    grid_both += 1
                print("  %-7.1f %-9.1f %-7.1f | n=%-4d 净%+7.3f | n=%-4d 净%+7.3f t%+6.2f"
                      % (ks, kt, mr, (sp["n"] if sp else 0),
                         (sp["net"] if sp else float("nan")),
                         (sh["n"] if sh else 0),
                         (sh["net"] if sh else float("nan")),
                         (sh["t"] if sh else float("nan"))))
    print("  -> %d 个格子里：留出为正 %d 个，**两段同时为正 %d 个**"
          % (grid_n, grid_pos, grid_both))
    # ★ 判定必须看「两段同时为正」。只看留出为正会被**时期效应**骗过去：
    #   留出段恰好落在唯一那段强势期（见第一关折5）时，任何参数都会是正的，
    #   那测的不是参数稳健性。
    if grid_both * 2 >= grid_n:
        print("  -> 判语：平台（多数格子两段同为正）→ 不依赖某一点")
    else:
        print("  -> 判语：**不是参数的平台**（多数格子选参段为负）")
        print("     留出段全为正只能说明「那段时间好」，不能说明「参数稳健」")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())