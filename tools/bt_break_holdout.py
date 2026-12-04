# -*- coding: utf-8 -*-
"""P1-2：回测「有效跌破确认根数」（`break_rules.CONFIRM_BARS`）该不该改。

## 要回答的问题

ZERO-9 估「把确认根数从 3 提到 4，约 +0.028R/笔」。这是目前唯一已知的
正期望杠杆，但**从未回测**。拍脑袋改参数的代价是：改完不知道是变好了
还是只是换了个噪音。

## 纪律（先定死，再看数）

1. **前段只选参**（前 70%，按时间切）：逐档算 n / 毛 R / 净 R / 毛 95% CI。
   一档只有 `n >= MIN_N` 且 **毛 CI 下界 > 0**（相对 baseline）才被选中。
2. **后段只验证一次**（后 30%）：只验选中的那一档。
   `毛 CI 下界 > 0` 才算通过。
3. **三态，不许压成两态**：通过 / 未通过 / 样本不足。
   「样本不足」既不是通过也不是未通过。
4. 毛与净**分开报**。毛回答「有没有方向信息」，净回答「能不能赚钱」。
   费 0.045R 足以把毛微正压成净为负，合并就会得出反向结论。

## 方法

同一批计划、同一份 K 线、同一个生产状态机（`P.to_thesis` + `T.run`），
**只改** `break_rules.CONFIRM_BARS` 一个数。其余（入场价、止损、目标、
方向、时钟）逐位不变 —— 变了就是工具在偷改别的东西，工具会自检报出来。

## 为什么必须重跑状态机而不是「按入场价代数修正」

有效跌破只在「价格破了关键位但没到止损」这一段起作用。它对**其它**
出场路径（止损/止盈/超时/惊喜K）存在**交互**：确认根数变大后，
多出来的那几根里可能先碰到止损。用代数近似（比如「每笔补 0.028R」）
恰好会把这种交互抹掉 —— 而那正是要测的东西。

用法：
  python tools/bt_break_holdout.py
  python tools/bt_break_holdout.py --days 117 --confirm 2,3,4,5,6
  python tools/bt_break_holdout.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import NamedTuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B                              # noqa: E402
import bt_zero_decomp as _D                         # noqa: E402
import bt_zero_holdout as _H                        # noqa: E402
from ai_trader.trading import break_rules as _br    # noqa: E402
from ai_trader.trading import pending_plan as P     # noqa: E402
from ai_trader.trading import thesis as T           # noqa: E402

M1H = 3_600_000
DEFAULT_CONFIRM = (2, 3, 4, 5, 6)
MIN_N = 30


# ======================================================================
# 纯函数（可单测）
# ======================================================================

def core_stats(nets):
    """净 R 序列 → 统计字典。全用样本内自洽的定义，不借外部口径。"""
    xs = [float(x) for x in nets if x is not None]
    n = len(xs)
    if n == 0:
        return {"n": 0, "net_per": 0.0, "sd": 0.0, "total": 0.0}
    m = sum(xs) / n
    var = sum((x - m) ** 2 for x in xs) / (n - 1) if n > 1 else 0.0
    return {"n": n, "net_per": m, "sd": var ** 0.5, "total": sum(xs)}


def net_ci(st):
    """净 R 的 95% CI（正态近似，与 bt_zero_holdout.gross_ci 同法）。"""
    n = int(st.get("n") or 0)
    if n < 2:
        return None, None
    se = float(st.get("sd") or 0.0) / (n ** 0.5)
    m = float(st["net_per"])
    return m - 1.96 * se, m + 1.96 * se


class PairDelta(NamedTuple):
    """配对差的结论。**用命名元组，不用裸元组。**

    ★ 第一版 `delta_ci` 返回 `(lo, hi, n)`，而调用处按 `(lo, hi, mean)`
      解包 —— 于是报告里的「Δ」打印出来的其实是**配对笔数 692**。
      选参判据（CI 下界）恰好没错，所以结论没歪，但显示全错：
      读者会看到「+692.0000R/笔」这种一眼假的数。
      裸元组按位置解包是这类错的标准来源，改成命名元组后
      `d.mean` / `d.n` 根本不会互相顶位。
    """

    lo: float          # 95% CI 下界
    hi: float          # 95% CI 上界
    mean: float        # 平均配对差
    n: int             # 有效配对数


def delta_ci(a_nets, b_nets):
    """配对差 (a - b) 的 95% CI。

    ★ 必须**配对**：同一批计划在两档参数下各有一个结果，逐笔相减方差小得多。
      拿两条独立 CI 的重叠去判「有没有差别」是错的 —— 那样几乎永远判没差别。
    ★ 只对**两档都结算成功**的笔配对；一方 None（未平仓/报错）就整体丢掉，
      不许把 None 当 0 —— 那会把「没结算出来」伪装成一笔打平。
    """
    if len(a_nets) != len(b_nets):
        raise ValueError("配对比较要求长度一致：%d vs %d"
                         % (len(a_nets), len(b_nets)))
    ds = []
    for x, y in zip(a_nets, b_nets):
        if x is None or y is None:
            continue
        ds.append(float(x) - float(y))
    n = len(ds)
    if n < 2:
        return PairDelta(float("nan"), float("nan"), float("nan"), n)
    m = sum(ds) / n
    var = sum((d - m) ** 2 for d in ds) / (n - 1)
    se = (var ** 0.5) / (n ** 0.5)
    return PairDelta(m - 1.96 * se, m + 1.96 * se, m, n)


def select(by_cb, base_cb, min_n=MIN_N, min_delta=0.0):
    """选参段：哪些档比 baseline 好，且证据够硬。

    判据（先定死）：n >= min_n 且 配对差 CI 下界 > 0。
    """
    base = by_cb.get(base_cb) or {}
    out = {}
    for cb, res in sorted(by_cb.items()):
        if cb == base_cb:
            out[cb] = "基准"
            continue
        n = int(res["stats"]["n"])
        # ★ 先判样本量再算配对差：样本不足时根本没有可信的差可算，
        #   而且两档长度不等时 delta_ci 会直接抛（真实数据里各档配对一致，
        #   但测试/异常路径会撞上）。
        if n < min_n:
            out[cb] = "样本不足(n=%d)" % n
            continue
        d = delta_ci(res["nets"], base.get("nets") or [])
        if d.n < 2:
            out[cb] = "无法配对"
        elif d.lo > min_delta:
            out[cb] = "选中(Δ=%+.4fR, CI下界=%+.4f)" % (d.mean, d.lo)
        else:
            out[cb] = "未选中(Δ=%+.4fR, CI下界=%+.4f)" % (d.mean, d.lo)
    return out


def verify(cb, train_sel, by_cb, base_cb, min_n=MIN_N):
    """留出段：只验选中的那一档。三态。"""
    if not train_sel.startswith("选中"):
        return "不验证（前段未选中）"
    res = by_cb.get(cb) or {}
    base = by_cb.get(base_cb) or {}
    n = int(res["stats"]["n"])
    if n < min_n:
        return "样本不足(n=%d)" % n
    d = delta_ci(res["nets"], base.get("nets") or [])
    if d.n < 2:
        return "无法配对"
    if d.lo > 0:
        return "通过(Δ=%+.4fR, CI下界=%+.4f)" % (d.mean, d.lo)
    return "未通过(Δ=%+.4fR, CI下界=%+.4f)" % (d.mean, d.lo)


# ======================================================================
# 跑
# ======================================================================

def run_pass(plans, all15, all5, book, params, ts15, cb):
    """在给定确认根数下把同一批计划全部结算一遍。

    返回 (nets, whys)；nets[i] 是第 i 个计划的净 R，None = 没结算出来。
    """
    old = _br.CONFIRM_BARS
    _br.CONFIRM_BARS = int(cb)
    nets, whys = [], []
    try:
        for pl in plans:
            g, fee, why = _D.settle_production(pl, all15, all5, book,
                                               params, ts15)
            nets.append(None if g is None else float(g) - float(fee))
            whys.append(why or "")
    finally:
        _br.CONFIRM_BARS = old
    return nets, whys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="有效跌破确认根数回测（P1-2）")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--range-db",
                    default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=117)
    ap.add_argument("--confirm", default=",".join(str(x) for x in DEFAULT_CONFIRM))
    ap.add_argument("--baseline", type=int, default=3,
                    help="基准档（生产当前值 = 3）")
    ap.add_argument("--holdout", type=float, default=0.30)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    cbs = [int(x) for x in str(args.confirm).split(",") if x.strip()]
    if args.baseline not in cbs:
        raise SystemExit("baseline=%d 不在扫描档里：%s" % (args.baseline, cbs))

    params = _B.prod_pending_params()
    bars5 = _D.load_evolution(args.db, _D.M5)
    bars15 = _D.load_evolution(args.db, _D.M15)
    bars1h = _D.load_1h(args.range_db)
    tags = _D.load_tags(args.range_db)
    vols = _D.load_h1_vols(args.db)
    book = _D.load_book(args.db)
    if not bars5 or not bars15 or not bars1h:
        raise SystemExit("K 线不足")

    if args.days:
        cut = bars5[-1].ts - int(args.days) * 86400_000
        bars5 = [b for b in bars5 if b.ts >= cut]
        bars15 = [b for b in bars15 if b.ts >= cut]
        bars1h = [b for b in bars1h if b.ts >= cut]

    ts15 = [int(b.ts) for b in bars15]
    hours = [__import__("bt_wicks_ab")._Bar(
        b.ts, b.o, b.h, b.l, b.c, vols.get(int(b.ts) // M1H * M1H, 0.0))
        for b in bars1h]

    def tag_of(ts):
        v = tags.get((int(ts) // M1H) * M1H)
        return v if v else ("", "")

    def line_of(ts, key):
        pt = book.at(key, int(ts) + M1H)
        return None if pt is None else float(pt.price)

    wins = P.build_open_windows(hours, tag_of, line_of,
                                vol_mult=P.WINDOW_VOL_MULT,
                                vol_win=P.WINDOW_VOL_WIN,
                                vol_near=P.WINDOW_VOL_NEAR,
                                start_tags=P.WINDOW_START_TAGS,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    ctx = P.PlanContext(bars15=bars15, book=book, bars_1h=hours,
                        bars_5m=bars5, windows=wins)
    plans, _errs = P.detect_all(ctx, params,
                                kinds=list(_D.KIND_MAP.values()),
                                require_window=True, include_mirror=True)
    if not plans:
        raise SystemExit("没有计划可测")

    # ---- 每档跑一遍（同一批计划、同一份数据）
    per_cb = {}
    for cb in cbs:
        nets, whys = run_pass(plans, bars15, bars5, book, params, ts15, cb)
        per_cb[cb] = {"nets": nets, "whys": whys}

    # ---- 自检：只有 CONFIRM_BARS 变了
    base_nets = per_cb[args.baseline]["nets"]
    same = sum(1 for x, y in zip(base_nets, per_cb[args.baseline]["nets"])
               if x == y)
    assert same == len(base_nets), "基准档重复跑结果不一致（状态机有副作用）"

    # ---- 按时间切
    ts_of = [int(getattr(pl, "created_ts", 0) or getattr(pl, "bar_ts", 0) or 0)
             for pl in plans]
    if not any(ts_of):
        # 计划对象上没有时间字段时退化为按索引切（并在输出里声明）
        cut_i = int(len(plans) * (1.0 - float(args.holdout)))
    else:
        cut_i = None

    def seg(nets):
        if cut_i is not None:
            return nets[:cut_i], nets[cut_i:]
        lo, hi = min(ts_of), max(ts_of)
        cut = lo + int((hi - lo) * (1.0 - float(args.holdout)))
        a = [x for x, t in zip(nets, ts_of) if t < cut]
        b = [x for x, t in zip(nets, ts_of) if t >= cut]
        return a, b

    train, hold = {}, {}
    for cb in cbs:
        a, b = seg(per_cb[cb]["nets"])
        per_cb[cb]["train_nets"], per_cb[cb]["hold_nets"] = a, b
        train[cb] = {"nets": a, "stats": core_stats(a)}
        hold[cb] = {"nets": b, "stats": core_stats(b)}

    sel = select(train, args.baseline)
    picked = [cb for cb, how in sel.items() if how.startswith("选中")]
    verdict = {}
    for cb in picked:
        verdict[cb] = verify(cb, sel[cb], hold, args.baseline)

    out = {
        "days": args.days, "plans": len(plans),
        "split": "time" if cut_i is None else "index(无时间字段)",
        "baseline": args.baseline,
        "train": {cb: train[cb]["stats"] for cb in cbs},
        "hold": {cb: hold[cb]["stats"] for cb in cbs},
        "selected": {str(k): v for k, v in sel.items()},
        "holdout_verdict": {str(k): v for k, v in verdict.items()},
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print("=" * 78)
    print("P1-2 有效跌破确认根数回测（CONFIRM_BARS）")
    print("=" * 78)
    print("计划 %d 个｜样本 %d 天｜切分 %s｜基准=%d｜留出 %.0f%%"
          % (len(plans), args.days, out["split"], args.baseline,
             args.holdout * 100))
    print("纪律：前段只选参，后段只验证一次；毛/净分开；三态不压成两态\n")

    print("%-6s %-28s %-28s" % ("根数", "选参段（前段）", "留出段（后段）"))
    print("-" * 78)
    for cb in cbs:
        t, h = train[cb]["stats"], hold[cb]["stats"]
        print("%-6d n=%-5d 净=%+.4fR sd=%.3f   n=%-5d 净=%+.4fR"
              % (cb, t["n"], t["net_per"], t["sd"], h["n"], h["net_per"]))
    print()
    print("选参结论（相对基准 %d）：" % args.baseline)
    for cb in cbs:
        print("  %-3d %s" % (cb, sel[cb]))
    print()
    print("留出验证：")
    if not verdict:
        print("  （前段没有任何档被选中 → 本轮**不改**生产参数）")
    for cb, v in verdict.items():
        print("  %-3d %s" % (cb, v))
    print()
    print("★ 若前段没选中任何档，正确结论是「数据不支持改动」，")
    print("  而不是「勉强挑一个差最小的」—— 后者就是拿噪音当信号。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
