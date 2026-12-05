# -*- coding: utf-8 -*-
"""跌破左侧支撑策略回测：参数扫描 + 选参/留出验证。

★★ 两条纪律（这个仓库栽过的地方）：

  ① **选参与留出必须按时间切**，不能按插入顺序切。上一轮 `diag_edge_buckets`
     用了不存在的 `decision_ts` 字段，`getattr(...,0)` 静默取 0，结果「时间切分」
     退化成「插入顺序切分」，留出段根本不是留出段。这里一律用 `plan.bar_ts`，
     取不到就抛，不给默认值。
  ② **不许拿全样本最优档当结论**。先在选参段挑，再在留出段验一次；留出段
     n < 30 或 CI 跨 0 就是「无法确认」，不许因为点估计好看就说成立。

结算口径（本工具的，写清楚以免被当成生产口径）：
  成交   = 挂单在 wait 根内被触及（容差 = 突破 K 振幅 × tol）
  止损   = 突破 K 的极值（做空=高点）→ −1R
  止盈   = target_r × 风险
  超时   = hold 根后按收盘价结算（可能是部分盈亏）
  ★ 同一根 K 同时触及止损与止盈时**按止损算**（保守）。
  ★ 这是朴素逐根结算，不含生产状态机的 observation_reject / effective_break
    等出场。所以这里的数字与生产结算不可直接比，只用于**同一口径下的参数对比**。

用法：
    python tools/bt_break_support.py            # 扫描 + 选参/留出
    python tools/bt_break_support.py --json     # 附全量结果
    python tools/bt_break_support.py --retr 0.5 --tol 0.1 --target-r 2
"""

from __future__ import annotations

import argparse
import datetime
import itertools
import json
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

BJ = 8 * 3600_000

#: 手续费按往返算（maker 0.0002 + taker 0.0005），与生产一致。
FEE_RATE = 0.0007


def bj(ms):
    return datetime.datetime.utcfromtimestamp(
        (int(ms) + BJ) / 1000.0).strftime("%m-%d %H:%M")


def load_1h(path):
    import sqlite3

    class B(object):
        __slots__ = ("ts", "o", "h", "l", "c", "v")

    c = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    out = []
    for r in c.execute("select ts,open,high,low,close,volume from bars_1h "
                       "order by ts"):
        b = B()
        b.ts, b.o, b.h, b.l, b.c, b.v = (
            int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
            float(r[5] or 0))
        out.append(b)
    c.close()
    return out


# ------------------------------------------------------------------ 统计

def mean(xs):
    return sum(xs) / float(len(xs)) if xs else 0.0


def stdev(xs):
    n = len(xs)
    if n < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / float(n - 1))


def tstat(xs):
    """★ n<2 → 0（未知）；零方差 → ±inf（确定，不是「没证据」）。

    上一轮把零方差当成样本不足返回 0，等于把「50 笔全是 +1.0R」这种铁证
    判成毫无显著性 —— 把确定当成了不确定。
    """
    n = len(xs)
    if n < 2:
        return 0.0
    m = mean(xs)
    sd = stdev(xs)
    if sd == 0.0:
        return math.inf if m > 0 else (-math.inf if m < 0 else 0.0)
    return m / (sd / math.sqrt(n))


def ci95(xs):
    n = len(xs)
    if n < 2:
        return (float("-inf"), float("inf"))
    sd = stdev(xs)
    if sd == 0.0:
        m = mean(xs)
        return (m, m)
    half = 1.96 * sd / math.sqrt(n)
    m = mean(xs)
    return (m - half, m + half)


# ------------------------------------------------------------------ 结算

def settle(plan, bars, hold, target_r):
    """朴素逐根结算。返回 (r_gross, risk_pct, exit_reason)。

    ★ 成交价用 ``fill_at`` 返回的**真实可得价**，不是挂单价。用挂单价会在
      容差档上制造前视（详见 ``break_support.fill_at`` 的说明）。
    """
    from ai_trader.trading import break_support as BS

    got = BS.fill_at(plan, bars)
    if got is None:
        return None
    j, entry = got
    stop = float(plan.stop_price)
    short = str(plan.direction).lower() == BS.DOWN
    risk = abs(stop - entry)
    if risk <= 0:
        return None
    risk_pct = risk / entry * 100.0
    target = (entry - target_r * risk) if short else (entry + target_r * risk)
    for k in range(j, min(len(bars), j + int(hold))):
        b = bars[k]
        hit_stop = (b.h >= stop) if short else (b.l <= stop)
        hit_tgt = (b.l <= target) if short else (b.h >= target)
        if hit_stop:                       # ★ 同根同时触及 → 按止损算
            return -1.0, risk_pct, "stop"
        if hit_tgt:
            return float(target_r), risk_pct, "target"
    k = min(len(bars) - 1, j + int(hold) - 1)
    r = ((entry - bars[k].c) if short else (bars[k].c - entry)) / risk
    return float(r), risk_pct, "timeout"


def fee_r(risk_pct):
    return FEE_RATE / (risk_pct / 100.0)


# ------------------------------------------------------------------ 单档

def run_config(bars, params, hold):
    from ai_trader.trading import break_support as BS

    plans = BS.detect(bars, params)
    rows = []
    for p in plans:
        out = settle(p, bars, hold, params.target_r)
        if out is None:
            continue
        r_gross, risk_pct, why = out
        rows.append({
            "ts": int(p.bar_ts),
            "dir": str(p.direction),
            "r_gross": r_gross,
            "fee_r": fee_r(risk_pct),
            "r_net": r_gross - fee_r(risk_pct),
            "risk_pct": risk_pct,
            "why": why,
            "support": (p.evidence or {}).get("support_level"),
        })
    return rows


def summarize(rows):
    if not rows:
        return {"n": 0}
    g = [x["r_gross"] for x in rows]
    n = [x["r_net"] for x in rows]
    rp = sorted(x["risk_pct"] for x in rows)
    lo, hi = ci95(g)
    why = {}
    for x in rows:
        why[x["why"]] = why.get(x["why"], 0) + 1
    srt = sorted(g)
    med = (srt[len(srt) // 2] if len(srt) % 2 else
           0.5 * (srt[len(srt) // 2 - 1] + srt[len(srt) // 2]))
    # ★ 去掉最大一笔后的毛期望：n 小的时候，一个 8R 的赢单就能把均值撑起来。
    #   这个数不参与选参，只用来告诉人「结论有多依赖单笔」。
    trimmed = mean(sorted(g)[:-1]) if len(g) >= 3 else mean(g)
    return {
        "n": len(rows),
        "gross": mean(g),
        "gross_t": tstat(g),
        "gross_ci": [lo, hi],
        "fee": mean([x["fee_r"] for x in rows]),
        "net": mean(n),
        "net_t": tstat(n),
        "win_rate": sum(1 for x in g if x > 0) / float(len(g)),
        "median_r": med,
        "trimmed_gross": trimmed,
        "max_r": max(g),
        "risk_pct_med": rp[len(rp) // 2],
        "exit_mix": why,
        "first_ts": min(x["ts"] for x in rows),
        "last_ts": max(x["ts"] for x in rows),
    }


def verdict_of(s, min_n):
    """★ 判语必须分开说「CI 跨 0」和「样本不足」—— 上一版把两者混成一句
    「跨 0 无法确认」，而留出段 CI 其实在 0 上方，判语直接说错了话。"""
    lo, hi = s["gross_ci"]
    if s["n"] < min_n:
        if lo > 0:
            return "⚠ CI 在 0 上方但 n=%d < %d，样本不足" % (s["n"], min_n)
        if hi < 0:
            return "⚠ CI 在 0 下方但 n=%d < %d，样本不足" % (s["n"], min_n)
        return "⚠ CI 跨 0 且 n=%d 不足" % s["n"]
    if lo > 0:
        return "✅ 可确认"
    if hi < 0:
        return "❌ 负"
    return "⚠ CI 跨 0 无法确认"


# ------------------------------------------------- 第二轮：量能 / 结构位目标

def settle_plan(plan, bars, hold):
    '''按 **plan 自带的 target_price** 结算（结构位口径必需）。

    与 settle 的区别只有一个：目标价不再按 target_r × 风险现算，
    而是用探测器给出的那个价。结构位模式下列目标是摆动点，
    R 倍数由「目标多远」反推，因此这里是 (entry-target)/risk。
    '''
    from ai_trader.trading import break_support as BS

    got = BS.fill_at(plan, bars)
    if got is None:
        return None
    j, entry = got
    stop = float(plan.stop_price)
    short = str(plan.direction).lower() == BS.DOWN
    risk = abs(stop - entry)
    target = float(plan.target_price)
    if risk <= 0 or target <= 0:
        return None
    r_at_target = abs(entry - target) / risk
    risk_pct = risk / entry * 100.0
    for k in range(j, min(len(bars), j + int(hold))):
        b = bars[k]
        hit_stop = (b.h >= stop) if short else (b.l <= stop)
        hit_tgt = (b.l <= target) if short else (b.h >= target)
        if hit_stop:
            return -1.0, risk_pct, 'stop'
        if hit_tgt:
            return float(r_at_target), risk_pct, 'target'
    k = min(len(bars) - 1, j + int(hold) - 1)
    r = ((entry - bars[k].c) if short else (bars[k].c - entry)) / risk
    return float(r), risk_pct, 'timeout'


def run_variant(bars, params, hold):
    '''用 plan 自带目标价跑一遍，返回逐笔行。'''
    from ai_trader.trading import break_support as BS

    rows = []
    for p in BS.detect(bars, params):
        out = settle_plan(p, bars, hold)
        if out is None:
            continue
        r_gross, risk_pct, why = out
        rows.append({
            'ts': int(p.bar_ts), 'dir': str(p.direction),
            'r_gross': r_gross, 'fee_r': fee_r(risk_pct),
            'r_net': r_gross - fee_r(risk_pct), 'risk_pct': risk_pct,
            'why': why,
            'target_from': (p.evidence or {}).get('target_from'),
            'vol_rel': (p.evidence or {}).get('vol_rel'),
        })
    return rows


def compare(bars, hold, pivot, wait, ema_lookback, ema_n, train_frac, min_n,
            vol_mults=(1.0, 1.5, 2.0)):
    '''多组变体 × 选参/留出。同一份数据、同一套切分，只改一个变量。'''
    from ai_trader.trading import break_support as BS

    base = dict(pivot=pivot, wait=wait, ema_lookback=ema_lookback,
                ema_n=ema_n, retr=0.5, tol=0.10, target_r=2.0)
    variants = [('基线(R倍 2.0)', dict(base))]
    for vm in vol_mults:
        variants.append(('量能>=%.1fx' % vm, dict(base, vol_mult=vm)))
    variants.append(('结构位目标', dict(base, target_mode='structure')))
    for vm in vol_mults:
        variants.append(('结构位+量能>=%.1fx' % vm,
                         dict(base, target_mode='structure', vol_mult=vm)))

    print('变体对比（1h，hold=%d 根，选参 %.0f%% / 留出 %.0f%%）'
          % (hold, train_frac * 100, (1 - train_frac) * 100))
    print('%-22s %5s %9s %7s %9s %7s %6s  %s'
          % ('变体', 'n', '毛R', 't', '净R', '费R', '胜率', '留出判语'))
    out = []
    for name, kw in variants:
        rows = run_variant(bars, BS.BreakSupportParams(**kw), hold)
        tr, te = split_rows(rows, train_frac)
        s_tr, s_te = summarize(tr), summarize(te)
        if s_tr.get('n', 0) == 0:
            print('%-22s 无信号' % name)
            continue
        v = verdict_of(s_te, min_n) if s_te.get('n', 0) else '留出段无样本'
        print('%-22s %5d %+9.4f %+7.2f %+9.4f %7.4f %5.1f%%  %s'
              % (name, s_tr['n'], s_tr['gross'], s_tr['gross_t'],
                 s_tr['net'], s_tr['fee'], s_tr['win_rate'] * 100, v))
        if s_te.get('n', 0):
            print('%-22s %5d %+9.4f %+7.2f %+9.4f %7.4f %5.1f%%  <- 留出段'
                  % ('  留出', s_te['n'], s_te['gross'], s_te['gross_t'],
                     s_te['net'], s_te['fee'], s_te['win_rate'] * 100))
        out.append({'name': name, 'kw': kw, 'train': s_tr, 'test': s_te})
    return out


# ------------------------------------------------------------------ 扫描

#: ★ 网格必须比「看起来最优的那个点」更宽。上一版 retr 上限 0.65、tol 上限
#:   0.20，结果最优全落在这两个边界上 —— 边界最优等于没找到最优，只说明
#:   网格太窄。这次把两端都推到合理极值，看它在哪儿掉头。
DEFAULT_GRID = {
    "retr": (0.40, 0.50, 0.55, 0.65, 0.75, 0.85),
    "tol": (0.0, 0.10, 0.20, 0.30, 0.40),
    "big_mult": (1.5, 2.0),
    "target_r": (1.5, 2.0, 3.0),
}


def sweep(bars, grid, pivot, wait, hold, ema_lookback, ema_n):
    from ai_trader.trading import break_support as BS

    keys = sorted(grid)
    out = []
    for combo in itertools.product(*[grid[k] for k in keys]):
        kw = dict(zip(keys, combo))
        params = BS.BreakSupportParams(pivot=pivot, wait=wait,
                                       ema_lookback=ema_lookback,
                                       ema_n=ema_n, **kw)
        rows = run_config(bars, params, hold)
        rec = dict(kw)
        rec.update(summarize(rows))
        out.append(rec)
    return out


def split_rows(rows, frac):
    """按 bar_ts 时间切分（★ 不是按插入顺序）。"""
    if not rows:
        return [], []
    s = sorted(rows, key=lambda x: x["ts"])
    cut = int(len(s) * float(frac))
    return s[:cut], s[cut:]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(
        ROOT, "data/market_range.db"))
    ap.add_argument("--pivot", type=int, default=3)
    ap.add_argument("--wait", type=int, default=3)
    ap.add_argument("--hold", type=int, default=48)
    ap.add_argument("--ema-lookback", type=int, default=24)
    ap.add_argument("--ema-n", type=int, default=20)
    ap.add_argument("--train-frac", type=float, default=0.70)
    ap.add_argument("--min-n", type=int, default=20)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--retr", type=float, default=None,
                    help="只跑单档时的 retr")
    ap.add_argument("--tol", type=float, default=None)
    ap.add_argument("--target-r", type=float, default=None)
    ap.add_argument("--big", type=float, default=None)
    ap.add_argument("--compare", action="store_true",
                    help="跑第二轮变体对比（量能过滤 / 结构位目标）")
    args = ap.parse_args(argv)

    bars = load_1h(args.db)
    print("1h 数据 %d 根  %s ~ %s" % (len(bars), bj(bars[0].ts),
                                     bj(bars[-1].ts)))

    if args.compare:
        compare(bars, args.hold, args.pivot, args.wait, args.ema_lookback,
                args.ema_n, args.train_frac, args.min_n)
        return 0

    if args.retr is not None:
        from ai_trader.trading import break_support as BS
        p = BS.BreakSupportParams(
            pivot=args.pivot, wait=args.wait, ema_lookback=args.ema_lookback,
            ema_n=args.ema_n, retr=args.retr,
            tol=0.10 if args.tol is None else args.tol,
            target_r=2.0 if args.target_r is None else args.target_r,
            big_mult=2.0 if args.big is None else args.big)
        rows = run_config(bars, p, args.hold)
        s = summarize(rows)
        print("单档 %s" % json.dumps(p.describe(), ensure_ascii=False))
        print("  n=%d 毛 %+.4fR (t %+.2f) 费 %.4f 净 %+.4fR"
              " 胜率 %.1f%% 风险中位 %.3f%% 出场 %s"
              % (s["n"], s["gross"], s["gross_t"], s["fee"], s["net"],
                 s["win_rate"] * 100, s["risk_pct_med"],
                 s.get("exit_mix")))
        return 0

    res = sweep(bars, DEFAULT_GRID, args.pivot, args.wait, args.hold,
                args.ema_lookback, args.ema_n)
    res = [r for r in res if r["n"] > 0]
    print("共 %d 档有信号" % len(res))

    # ---- 选参：在选参段按毛期望排序，n 够才允许参选
    train_pick = []
    for r in res:
        from ai_trader.trading import break_support as BS
        p = BS.BreakSupportParams(
            pivot=args.pivot, wait=args.wait, ema_lookback=args.ema_lookback,
            ema_n=args.ema_n, retr=r["retr"], tol=r["tol"],
            big_mult=r["big_mult"], target_r=r["target_r"])
        rows = run_config(bars, p, args.hold)
        tr, te = split_rows(rows, args.train_frac)
        if len(tr) < args.min_n:
            continue
        st = summarize(tr)
        train_pick.append({"cfg": r, "train": st, "test_rows": te})
    train_pick.sort(key=lambda x: -x["train"]["gross"])

    print()
    print("=== 选参段（前 %.0f%% 时间）最优 5 档 ===" % (args.train_frac * 100))
    for x in train_pick[:5]:
        c = x["cfg"]
        s = x["train"]
        print("  retr=%.2f tol=%.2f big=%.1f tgt=%.1f | n=%3d 毛%+.4f"
              " (t%+.2f) 净%+.4f 胜率%5.1f%%"
              % (c["retr"], c["tol"], c["big_mult"], c["target_r"],
                 s["n"], s["gross"], s["gross_t"], s["net"],
                 s["win_rate"] * 100))

    if not train_pick:
        print("选参段没有任何一档满足 n>=%d —— 样本不足，不许选参。"
              % args.min_n)
        return 0

    print()
    print("=== 留出验证（后 %.0f%% 时间，只看一次）==="
          % ((1 - args.train_frac) * 100))
    ok = 0
    for x in train_pick[:5]:
        c = x["cfg"]
        te = x["test_rows"]
        if not te:
            print("  retr=%.2f tol=%.2f big=%.1f tgt=%.1f | 留出段无成交"
                  % (c["retr"], c["tol"], c["big_mult"], c["target_r"]))
            continue
        s = summarize(te)
        lo, hi = s["gross_ci"]
        verdict = verdict_of(s, 30)
        if verdict.startswith("✅"):
            ok += 1
        print("  retr=%.2f tol=%.2f big=%.1f tgt=%.1f | n=%3d 毛%+.4f"
              " (t%+.2f) CI[%+.3f,%+.3f] 中位%+.2f 去最大%+.3f 净%+.4f"
              " 胜率%5.1f%% %s"
              % (c["retr"], c["tol"], c["big_mult"], c["target_r"],
                 s["n"], s["gross"], s["gross_t"], lo, hi, s["median_r"],
                 s["trimmed_gross"], s["net"], s["win_rate"] * 100, verdict))

    print()
    print("留出段可确认的档数：%d / %d" % (ok, min(5, len(train_pick))))
    if args.json:
        print()
        print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())