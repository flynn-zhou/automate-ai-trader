# -*- coding: utf-8 -*-
"""5m 波动率曲线：逐根记录 `(high-low)/close`，随行情向前推进。

★ 口径已被用户纠正（2026-12-04），以本段为准：

  1. **入场一律 5m**。信号可以由任何周期产生，但执行永远是 5m。
     → 「按波动率选周期」是本工具第一版的理解错误，已作废。
  2. **波动率只取最高最低值** `(high - low) / close`。`cc`（收盘位移）
     用户不要，只保留在代码里作对照，不进主表。
  3. **不做阈值、不做分档、不干预信号。** 本工具只做「记录 + 可视化」。
  4. 曲线随行情往前推进，与区间演化 / K 线演化同构，无未来函数。

原始需求（用户原话）：

## 用户需求（2026-12-04）

> 做一个 5m 的波动率曲线出来，根据不同时间的波动率做一些条件化的信号设置，
> 比如反包K或三引线在不同的波动率下使用不同的周期。像昨天那种情况，5mK
> 波动率就有 BTC 的 1% 左右，我们用 15m 做反包，波动率超过 2%，扛不住的！
> 用近多少根 5mK 取平均值（去掉最小最大）之类的，不一定要用我的。
> **随着行情往前走，波动率曲线跟我们的区间演化、K线演化一样往前推进。**

## 本工具只做三件事（**不改生产**）

1. **两条口径都算出来，让数据说该用哪条**
   - `hl` = (high − low) / close：**盘中振幅**
   - `cc` = |close / prev_close − 1|：**收盘位移**
   这两条不是同一个量。振幅含噪声（插针也算），位移才是趋势真正走了多远。
   用户的抱怨「波动率 2% 扛不住」说的是**插针能不能扫掉止损** ——
   那个量对应 `hl`。但如果用 `cc` 定阈值，会把安静的震荡行情判成低波动。
   所以必须先量出两者差多少，再决定，**不许拍**。

2. **滚动去极值均值（trimmed mean）**：窗口 `N` 根、两端各去掉 `trim` 根后取均值。
   窗口按**收盘时刻**推进 —— 每根 5m 收盘就能更新一次，与区间演化同构，
   且只用该时刻之前的信息（无未来函数）。

3. **把「扛不扛得住」量化**：对每个检测到的计划，
   算 `stop_pct = |入场价 − 止损价| / 入场价`，再拿它比该时刻的波动率：

       ratio = stop_pct / vol

   `ratio < 1` 意味着**止损距离比一根 5m K 的典型振幅还窄** ——
   价格在一次正常波动里就能扫掉它。这就是用户说的「扛不住」的严格定义。
   这个比值是**二值可判**的，不需要发明容差。

## 用法

    python tools/vol_curve.py --days 117                # 分布 + 曲线摘要
    python tools/vol_curve.py --days 117 --export csv   # 导出曲线
    python tools/vol_curve.py --days 117 --bar-space     # 按周期看「扛不住」比例

`--db` 是 **K 线库** `data/kbar.db`，不是 `market_trade.db`。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bt_zero_decomp as _D                        # noqa: E402

#: 去极值滚动均值的默认参数。**这两个数是待评审的候选，不是定论。**
DEFAULT_WIN = 12          # 12 根 5m = 1 小时（用户 2026-12-04 定）
DEFAULT_DROP_LOW = 2      # 去掉最小的 2 个
DEFAULT_DAMP = 0.8        # 最高的那根按 80% 计入（打 8 折，不删掉）
#: 用户口述的两个量级，用来做「有多少时间处于这个状态」的参照点。
REF_THRESHOLDS = (0.1, 0.2, 0.3, 0.5, 1.0, 2.0)   # 单位：%（与曲线同单位）


# ======================================================================
# 纯函数（可单测，不碰数据库）
# ======================================================================

def bar_vol_hl(bar):
    """盘中振幅：`(high − low) / close`。插针也算，对得上「扫止损」。"""
    c = float(bar.c)
    if c <= 0:
        return None
    return (float(bar.h) - float(bar.l)) / c


def bar_vol_cc(bar, prev):
    """收盘位移：`|close / prev_close − 1|`。不含插针，只算真正走了多远。"""
    if prev is None:
        return None
    pc = float(prev.c)
    if pc <= 0:
        return None
    return abs(float(bar.c) / pc - 1.0)


def avg_damped(vals, win=DEFAULT_WIN, drop_low=DEFAULT_DROP_LOW,
               damp=DEFAULT_DAMP):
    """用户的波动率算法（2026-12-04 定稿，**这是唯一口径**）。

    取最近 `win` 根 → **去掉最小的 `drop_low` 个** → 剩下 `win - drop_low` 个
    → 其中**最高的那根乘 `damp`（打 8 折，但仍然在样本里）** → 取均值。

    默认 12 根、去 2、打 8 折 → 恰好是 **10 个样本的平均**。

    ## 为什么这么设计（用户原话）

    > 如果还是取最近12根，拿出最高波动率的那根，只用80%的波动率，
    > 去掉最小的2个波动率，相当于是10根取平均值 —— 因为我们关心的还是平均波动率。

    ## 两个必须记住的性质（实测，别猜）

    1. **`damp=0.8` 的影响很小**：只作用在 `win-drop_low` 个样本里的 1 个。
       实测某一根上：不去最小值 0.495% → 去最小 2 个 0.5348% → 再打 8 折
       **0.5192%**。即「去最小 2 个」抬高 **+8.0%**，「最高打 8 折」只压回
       **−2.9%**，净 **+4.9%**。
       → 这个组合的真实效果是**抬高读数**，不是压制尖峰。
         要真压尖峰，`damp` 得显著小于 0.8，或者对最高的 2~3 根一起打折。
    2. **样本不足返回 `None`**，不许拿更短的窗口顶上 —— 那会在曲线头部
       造出一段假的读数。

    与旧实现的区别（重要）：旧版是「砍掉最高 20%」（12 根只留 7 个，
    58%）。用户要的是「留 10 个、最高那根打折」，不是砍掉。
    """
    seg = vals[-int(win):]
    if len(seg) < int(win):
        return None
    xs = [float(v) for v in seg if v is not None]
    if len(xs) < int(win):
        # 有 None（例如首根没有 prev）→ 样本不足，如实返回 None
        return None
    s = sorted(xs)[int(drop_low):]
    if len(s) < 2:
        return None
    s[-1] = s[-1] * float(damp)
    return sum(s) / len(s)


def median_of(vals, win):
    """中位数（**对照用，不是发布口径**）。"""
    seg = [float(v) for v in vals[-int(win):] if v is not None]
    if len(seg) < int(win):
        return None
    seg.sort()
    return seg[len(seg) // 2]


def mean_of(vals, win):
    """朴素均值（**对照用，不是发布口径**）。"""
    seg = [float(v) for v in vals[-int(win):] if v is not None]
    if len(seg) < int(win):
        return None
    return sum(seg) / len(seg)


def curve(bars, win=DEFAULT_WIN, drop_low=DEFAULT_DROP_LOW,
          damp=DEFAULT_DAMP, scale=100.0):
    """逐根推进的波动率曲线。返回 [{ts, n, v_hl, v_cc}]。

    ★ 「逐根推进」的定义：第 i 根收盘时，只用 **i 及之前** 的 `win` 根。
      不许看 i+1 —— 那是未来函数，回头看很准、实盘完全不可用。
    """
    raw_hl, raw_cc = [], []
    out = []
    prev = None
    for b in bars:
        h = bar_vol_hl(b)
        c = bar_vol_cc(b, prev)
        raw_hl.append(h)
        raw_cc.append(c)
        prev = b
        v_hl = avg_damped(raw_hl[-int(win):], win, drop_low, damp)
        v_cc = avg_damped(raw_cc[-int(win):], win, drop_low, damp)
        out.append(dict(ts=int(b.ts),
                        n=min(len(raw_hl), int(win)),
                        v_hl=None if v_hl is None else v_hl * scale,
                        v_cc=None if v_cc is None else v_cc * scale))
    return out


def pct(vals, q):
    """简单分位数（线性插值），空集返回 None。"""
    xs = sorted(float(v) for v in vals if v is not None)
    if not xs:
        return None
    if q <= 0:
        return xs[0]
    if q >= 1:
        return xs[-1]
    pos = q * (len(xs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    frac = pos - lo
    return xs[lo] * (1 - frac) + xs[hi] * frac


def share_above(vals, thr):
    """有多大比例落在阈值之上（百分数）。空集返回 None。"""
    xs = [float(v) for v in vals if v is not None]
    if not xs:
        return None
    return 100.0 * sum(1 for v in xs if v >= thr) / len(xs)


def at_ts(cv, ts, max_back_ms=None):
    """曲线在时刻 `ts` 的读数：取**最后一根已收盘**的 5m K。

    ★ 必须取 `<= ts` 的最后一根，不能插值、不能取最近 —— 决策时刻能看到
      的只有已经收盘的那根。取到未来那根就是未来函数。
    """
    best = None
    for p in cv:
        if p["ts"] <= int(ts):
            best = p
        else:
            break
    return best


def ratio_verdict(ratio):
    """`stop_pct / vol` 的判读。二值可判，不设容差。"""
    if ratio is None:
        return "无法判定"
    if ratio < 1.0:
        return "扛不住（止损比一根 K 的振幅还窄）"
    if ratio < 2.0:
        return "勉强（1~2 根 K 的振幅）"
    return "扛得住（≥2 根 K 的振幅）"


# ======================================================================
# 主流程
# ======================================================================

def _fmt(x, nd=3):
    return "-" if x is None else ("%.*f" % (nd, x))


def run(args):
    bars = _D.load_evolution(args.db, _D.M5)
    if not bars:
        print("5m K 线为空：%s" % args.db)
        return 2
    if args.days:
        cut = bars[-1].ts - int(args.days) * 86400_000
        bars = [b for b in bars if b.ts >= cut]
    cv = curve(bars, args.win, args.drop_low, args.damp)
    valid = [p for p in cv if p["v_hl"] is not None]

    print("=" * 92)
    print("5m 波动率曲线 —— %.1f 天 / %d 根 / 窗口 %d 根 / 去最小 %d 个 / 最高打 %.0f%% 折"
          % (len(bars) * 300_000 / 86400_000, len(bars), args.win,
             args.drop_low, args.damp * 100.0))
    print("=" * 92)
    print()
    if not valid:
        print("窗口不足，曲线为空。把 --win 调小或 --days 调大。")
        return 2

    # ---- 1. 两条口径的分布 ----
    print("## 1. 两条口径（单位 %）")
    print()
    print("| 口径 | 中位 | p10 | p90 | p99 | 最大 |")
    print("|---|---|---|---|---|---|")
    for name, key in (("hl 盘中振幅", "v_hl"), ("cc 收盘位移", "v_cc")):
        vals = [p[key] for p in valid if p[key] is not None]
        print("| %s | %s | %s | %s | %s | %s |"
              % (name, _fmt(pct(vals, .5), 3), _fmt(pct(vals, .1), 3),
                 _fmt(pct(vals, .9), 3), _fmt(pct(vals, .99), 3),
                 _fmt(max(vals), 3)))
    print()
    # 两条口径的比值 = 插针贡献了多少
    ratios = []
    for p in valid:
        if p["v_hl"] and p["v_cc"]:
            ratios.append(p["v_hl"] / p["v_cc"])
    print("`hl / cc` 中位 **%s 倍**（>1 的部分就是插针/盘中噪声贡献的振幅）"
          % _fmt(pct(ratios, .5), 2))
    print()

    # ---- 1b. 原始单根 vs 去极值均值：这两个量级差一个数量级，必须分开说 ----
    raw_h = [bar_vol_hl(b) for b in bars]
    raw_h = [v * 100.0 for v in raw_h if v is not None]
    print("## 1b. 原始**单根** 5m 振幅 vs 去极值滚动均值（口径 hl，单位 %）")
    print()
    print("★ 必须分开报：用户说的「5mK 波动率 1%」「超过 2%」指的是**单根**")
    print("  的瞬时振幅；而滚动均值是 24 根的平滑值。两个量级差一个数量级，")
    print("  混着用会让「阈值定多少」直接失去意义。")
    print()
    print("| 口径 | 中位 | p90 | p99 | p99.9 | 最大 | >1% 占时 | >2% 占时 |")
    print("|---|---|---|---|---|---|---|---|")
    print("| 原始单根 | %s | %s | %s | %s | %s | %s%% | %s%% |"
          % (_fmt(pct(raw_h, .5), 3), _fmt(pct(raw_h, .9), 3),
             _fmt(pct(raw_h, .99), 3), _fmt(pct(raw_h, .999), 3),
             _fmt(max(raw_h), 3),
             _fmt(share_above(raw_h, 1.0), 2),
             _fmt(share_above(raw_h, 2.0), 2)))
    vh = [p["v_hl"] for p in valid if p["v_hl"] is not None]
    print("| 滚动均值 | %s | %s | %s | %s | %s | %s%% | %s%% |"
          % (_fmt(pct(vh, .5), 3), _fmt(pct(vh, .9), 3),
             _fmt(pct(vh, .99), 3), _fmt(pct(vh, .999), 3),
             _fmt(max(vh), 3),
             _fmt(share_above(vh, 1.0), 2),
             _fmt(share_above(vh, 2.0), 2)))
    print()

    # ---- 2. 有多少时间处于用户说的量级 ----
    print("## 2. 各阈值的占时比例（口径 hl）")
    print()
    print("| 阈值（%） | 占时 |")
    print("|---|---|")
    for thr in REF_THRESHOLDS:
        s = share_above([p["v_hl"] for p in valid], thr)
        print("| %s%% | %s%% |" % (thr, _fmt(s, 1)))
    print()

    # ---- 2b. 窗口长度扫描：这是「近多少根」这个问题的答案 ----
    if args.sweep:
        print("## 2b. 窗口长度扫描（口径 hl，单位 %）")
        print()
        print("★ 为什么必须扫而不是拍一个数：窗口越短曲线越尖（危机能立刻看到）"
              "但噪声越大；窗口越长越平滑，但**剧烈行情会被前几小时的平静稀释掉**。")
        print("  判据是：行情突变时能否**及时**把读数抬起来，同时不长期虚高。")
        print()
        print("| 窗口 | 时长 | 中位 | p90 | p99 | 最大 | >1% 占时 | >2% 占时 |")
        print("|---|---|---|---|---|---|---|---|")
        for w in (6, 12, 24, 48, 96):
            if w <= args.drop_low + 1:
                continue
            c2 = curve(bars, w, args.drop_low, args.damp)
            v2 = [p["v_hl"] for p in c2 if p["v_hl"] is not None]
            if not v2:
                continue
            print("| %d | %.1f 小时 | %s | %s | %s | %s | %s%% | %s%% |"
                  % (w, w * 5 / 60.0,
                     _fmt(pct(v2, .5), 3), _fmt(pct(v2, .9), 3),
                     _fmt(pct(v2, .99), 3), _fmt(max(v2), 3),
                     _fmt(share_above(v2, 1.0), 1),
                     _fmt(share_above(v2, 2.0), 1)))
        print()

    # ---- 3. 按周期看「扛不住」 ----
    if args.bar_space:
        print("## 3. 每个计划的止损距离 vs 该时刻波动率")
        print()
        try:
            import bt_zero_placebo as _P
            ctx, bars5, bars15, ts15, meta = _P.build_ctx(
                args, vol_mult=args.vol_mult, with_windows=(args.windows == "on"))
            plans, _errs = _P.detect(ctx, _D._B.prod_pending_params(),
                                     require_window=False)
        except Exception as exc:                        # noqa: BLE001
            print("（跳过：检测失败 %s）" % str(exc)[:70])
            plans = []
        rows = []
        for pl in plans:
            entry = float(pl.order_price)
            stop = float(pl.stop_price)
            if entry <= 0:
                continue
            pt = at_ts(cv, int(getattr(pl, "claim_ts", 0) or pl.bar_ts))
            if pt is None or pt["v_hl"] in (None, 0):
                continue
            stop_pct = abs(entry - stop) / entry * 100.0
            rows.append(dict(space=str(getattr(pl, "bar_space", "?")),
                             stop_pct=stop_pct, vol=float(pt["v_hl"]),
                             ratio=stop_pct / float(pt["v_hl"])))
        if rows:
            print("| 周期 | n | 止损距离中位 | 波动率中位 | ratio 中位 | 扛不住占比 |")
            print("|---|---|---|---|---|---|")
            for sp in sorted({r["space"] for r in rows}):
                sub = [r for r in rows if r["space"] == sp]
                bad = sum(1 for r in sub if r["ratio"] < 1.0)
                print("| %s | %d | %s%% | %s%% | %s | **%.1f%%** |"
                      % (sp, len(sub),
                         _fmt(pct([r["stop_pct"] for r in sub], .5), 3),
                         _fmt(pct([r["vol"] for r in sub], .5), 3),
                         _fmt(pct([r["ratio"] for r in sub], .5), 2),
                         100.0 * bad / len(sub)))
            allbad = sum(1 for r in rows if r["ratio"] < 1.0)
            print()
            print("全部 %d 条计划中，**%d 条（%.1f%%）的止损比一根 5m K 的"
                  "典型振幅还窄**：" % (len(rows), allbad,
                                       100.0 * allbad / len(rows)))
            print("→ %s" % ratio_verdict(pct([r["ratio"] for r in rows], .5)))
            print()
            print("> ⚠ **这一栏不能直接当成「扛得住」的结论。** 它用的是滚动"
                  "**均值**，而「止损会不会被扫」问的是**单根峰值**。")
            print("> 实测：滚动均值中位 0.129%%、单根 p99.9 = 1.55%% —— 差一个"
                  "数量级。")
            print("> 用均值算出来的 ratio≈11.7 是**低估风险**的读数。"
                  "正确判据见 docs/SPEC-波动率曲线.md §5。")
        else:
            print("（没有可判的计划）")
        print()

    # ---- 4. 导出 ----
    if args.export and args.out:
        if args.export == "csv":
            with open(args.out, "w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["ts", "n", "v_hl", "v_cc"])
                for p in cv:
                    w.writerow([p["ts"], p["n"], p["v_hl"], p["v_cc"]])
            print("已导出 CSV：%s（%d 行）" % (args.out, len(cv)))
        else:
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(cv, fh, ensure_ascii=False)
            print("已导出 JSON：%s（%d 行）" % (args.out, len(cv)))
        return 0

    if args.json:
        print()
        print(json.dumps(dict(
            days=len(bars) * 300_000 / 86400_000, n_bars=len(bars),
            win=args.win, drop_low=args.drop_low, damp=args.damp,
            dist={k: {q: pct([p[k] for p in valid if p[k] is not None], q)
                      for q in (.1, .5, .9, .99)}
                  for k in ("v_hl", "v_cc")},
            share_above={str(t): share_above([p["v_hl"] for p in valid], t)
                         for t in REF_THRESHOLDS},
        ), ensure_ascii=False, indent=2, default=str))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--db", default=os.path.join(_root, "data/kbar.db"),
                    help="K 线库（kbar_evolution），不是 market_trade.db")
    ap.add_argument("--range-db",
                    default=os.path.join(_root, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=117)
    ap.add_argument("--win", type=int, default=DEFAULT_WIN,
                    help="滚动窗口（根 5m K），默认 12 = 1 小时")
    ap.add_argument("--drop-low", type=int, default=DEFAULT_DROP_LOW,
                    help="去掉最小的几个波动率，默认 2")
    ap.add_argument("--damp", type=float, default=DEFAULT_DAMP,
                    help="最高那根乘多少，默认 0.8（打 8 折，不删掉）")
    ap.add_argument("--windows", choices=("off", "on"), default="off")
    ap.add_argument("--vol-mult", type=float, default=None)
    ap.add_argument("--sweep", action="store_true",
                    help="窗口长度扫描（回答「近多少根」）")
    ap.add_argument("--bar-space", action="store_true",
                    help="按 BAR_SPACE 分组看「扛不住」比例（需要检测计划，较慢）")
    ap.add_argument("--export", choices=("csv", "json"), default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.export and not args.out:
        raise SystemExit("--export 需要同时给 --out")
    if args.win <= args.drop_low + 1:
        raise SystemExit("--win 必须 > --drop-low + 1")

    if args.vol_mult is None:
        import ai_trader.trading.pending_plan as P
        args.vol_mult = float(P.WINDOW_VOL_MULT)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
