# -*- coding: utf-8 -*-
"""旧口径 vs 甲方案（结构位 + 波动率）—— 用**真实信号**和**生产结算**。

★ 这个脚本要回答的唯一问题：**新口径是不是真的更好**（不是「不一样」）。

★★ 三条「不自己实现」的纪律（这是本文件存在的全部意义）：

    1. **信号不自己造**。用生产 `pending_plan.detect_all()` 跑全部形态，
       连镜像版一起。第一版我用「两根 5m 涨就做多」造方向点 —— 那不是策略，
       结论没有意义（实测两种口径都负期望，但那是信号没边际，不是口径问题）。
    2. **定价不自己实现**。两种臂都调生产 `plan_prices`，差别只在
       `PendingParams.pricing` 这**一个字段**：
           legacy     → pricing="legacy" + max_stop_pct（83x 推出来的）
           structural → pricing="structural"
    3. **结算不自己实现**。用 `bt_zero_decomp.settle_production()`，
       它跑的是生产 `thesis.run` 状态机（含撤销/失效/移动止损）。

★ 两条臂用**同一批计划**：先跑 `detect_all` 拿全集，再把每条计划分别用
  两种口径重定价。这样样本完全相同，差异 100% 来自定价。
  （若让 `detect_all` 各自跑，凡是拿止损距离当判据的闸门都会变，
   样本也就变了，于是分不清「定价变好」还是「只是换了样本」。）

用法：
    python tools/bt_structural_r.py                 # 全量
    python tools/bt_structural_r.py --days 60       # 最近 60 天
    python tools/bt_structural_r.py --k-stop 4      # 扫参
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import json
import math
import os
import sys
from typing import Any, Dict, List, Optional, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B                      # noqa: E402
import bt_zero_decomp as ZD                 # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading import policy             # noqa: E402

NEW = "新（甲方案）"
OLD = "旧（83x + 4R）"


# ------------------------------------------------------------ 重定价

def _lev_of(r_pct: float) -> float:
    """该止损宽度下允许的杠杆（无策略上限，只夹物理上限）。"""
    try:
        from ai_trader.trading.sizing import resolve_leverage
        lp = resolve_leverage(1.0, float(r_pct), 1e9,
                              policy.EXCHANGE_MAX_LEVERAGE)
        return float(lp.safe_max)
    except Exception:
        return 0.0


def repricing(plan, params) -> Optional[Dict[str, Any]]:
    """按 ``params.pricing`` 给一条已探测的计划重新定价。

    ★ 只换价格，不换身份：kind / direction / 探测时刻全部沿用，
      所以两臂是**逐条可配对**的对比，而不是两组不同样本的比较。

    ★ 结构位/波动率取自原计划的 `evidence`（探测时刻算出来的），
      不在这里重算 —— 重算会用到探测之后的数据，属于未来数据。
    """
    entry = float(plan.order_price)
    if entry <= 0:
        return None
    ev = dict(getattr(plan, "evidence", None) or {})
    pp_ev = dict(ev.get("price_plan") or {})
    amp5 = float(ev.get("amp5") or pp_ev.get("amp5") or 0.0)
    h1 = float(ev.get("h1_amp") or pp_ev.get("h1_amp") or 0.0) or amp5 or 1.0
    a5 = amp5 or h1
    vol5 = pp_ev.get("vol5_median")
    s_stop = pp_ev.get("struct_stop_dist")
    s_tgt = pp_ev.get("struct_target_dist")
    try:
        pp = P.plan_prices(entry, plan.direction, h1, a5, params,
                           order_type=getattr(plan, "order_type", "LIMIT"),
                           struct_stop_dist=s_stop,
                           struct_target_dist=s_tgt, vol5_med=vol5)
    except Exception:
        return None
    risk = abs(entry - float(pp.stop_price))
    if risk <= 0:
        return None
    r_pct = risk / entry * 100.0
    return {
        "entry": entry, "stop": float(pp.stop_price),
        "target": float(pp.target_price), "risk": risk, "r_pct": r_pct,
        "rr": abs(float(pp.target_price) - entry) / risk,
        "src": pp.evidence.get("stop_from"),
        "pricing": pp.evidence.get("pricing"),
        "lev": _lev_of(r_pct),
    }


def with_prices(plan, px: Dict[str, Any]):
    """换了价格、其余照旧的计划副本 —— 供生产结算用。"""
    try:
        return dataclasses.replace(plan, stop_price=px["stop"],
                                   target_price=px["target"])
    except Exception:
        return None


# ------------------------------------------------------------------ 统计

def _q(a: Sequence[float], p: float) -> float:
    if not a:
        return 0.0
    k = (len(a) - 1) * p
    lo, hi = int(math.floor(k)), int(math.ceil(k))
    return a[lo] if lo == hi else a[lo] * (hi - k) + a[hi] * (k - lo)


def summarize(rows: Sequence[Dict[str, Any]],
              results: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(results)
    if not n:
        return {"n": 0}
    rs = [r["net_r"] for r in results]
    wins = [x for x in rs if x > 0]
    losses = [x for x in rs if x <= 0]
    gw = sum(wins)
    gl = -sum(losses)
    rrs = sorted(r["rr"] for r in rows)
    rp = sorted(r["r_pct"] for r in rows)
    levs = sorted(r["lev"] for r in rows)
    return {
        "n": n,
        "expectancy_r": round(sum(rs) / n, 4),
        "total_r": round(sum(rs), 2),
        "win_rate": round(len(wins) / n, 4),
        "avg_win_r": round(gw / len(wins), 4) if wins else 0.0,
        "avg_loss_r": round(-gl / len(losses), 4) if losses else 0.0,
        "profit_factor": round(gw / gl, 3) if gl else 0.0,
        # ★★ 毛/费/净必须分开报：净值为负时，是「策略没边际」还是
        #    「手续费吃掉了边际」，处置完全相反（改信号 vs 放宽止损/少交易）。
        "gross_r_total": round(sum(r["gross_r"] for r in results), 2),
        "fee_r_total": round(sum(r["fee_r"] for r in results), 2),
        "fee_r_avg": round(sum(r["fee_r"] for r in results) / n, 4),
        "gross_expectancy_r": round(sum(r["gross_r"] for r in results) / n, 4),
        "rr_p50": round(_q(rrs, 0.5), 3),
        "rr_ge_2": round(sum(1 for x in rrs if x >= 2.0) / len(rrs), 4),
        "r_pct_p10": round(_q(rp, 0.10), 4),
        "r_pct_p50": round(_q(rp, 0.5), 4),
        "r_pct_p90": round(_q(rp, 0.90), 4),
        "lev_p50": round(_q(levs, 0.5), 1),
        "lev_p90": round(_q(levs, 0.90), 1),
        "lev_over_125": round(sum(1 for x in levs if x > 125.0) / len(levs), 4),
        "stop_from": dict(collections.Counter(r["src"] for r in rows)),
        "why": dict(collections.Counter(r["why"] for r in results)),
    }


def ruin_prob(results: Sequence[Dict[str, Any]], risk_pct: float = 5.0,
              start: float = 100.0, ruin_at: float = 40.0,
              trials: int = 4000, seed: int = 7) -> Dict[str, float]:
    """随机重排这些单子，看打到 ``ruin_at`` 的概率。

    ★ 为什么重排而不是按时间跑：库里只有**一段**行情，按时间跑只有一个样本。
      重排回答的是「这套 R 分布 + 这套胜率，在不同顺序下的破产概率」。

    ★ 前提：每笔风险恰好 = ``risk_pct``% 权益。实际仓位 = risk_usd / R，
      所以 R 变化**不改变**每笔的风险金额（这正是口径的意义）。
    """
    import random

    rs = [r["net_r"] for r in results]
    if not rs:
        return {"ruin": 0.0, "median_final": start, "p10_final": start,
                "trials": 0}
    rnd = random.Random(seed)
    ruined = 0
    finals: List[float] = []
    for _ in range(int(trials)):
        eq = float(start)
        order = rs[:]
        rnd.shuffle(order)
        for r in order:
            eq += eq * (float(risk_pct) / 100.0) * float(r)
            if eq <= ruin_at:
                ruined += 1
                eq = ruin_at
                break
        finals.append(eq)
    finals.sort()
    return {"ruin": round(ruined / float(trials), 4),
            "median_final": round(finals[len(finals) // 2], 2),
            "p10_final": round(finals[int(len(finals) * 0.1)], 2),
            "trials": int(trials)}


# ------------------------------------------------------------------ 数据

def build_data(args):
    """读数据并组装 `PlanContext`（照抄 bt_zero_context，不重写判定）。"""
    bars5 = ZD.load_evolution(args.db, ZD.M5)
    bars15 = ZD.load_evolution(args.db, ZD.M15)
    bars1h = ZD.load_1h(args.range_db)
    tags = ZD.load_tags(args.range_db)
    vols = ZD.load_h1_vols(args.db)
    book = ZD.load_book(args.db)
    if not (bars5 and bars15 and bars1h):
        raise SystemExit("K 线不足：%d/%d/%d" % (len(bars5), len(bars15),
                                                 len(bars1h)))
    if args.days:
        cut = bars5[-1].ts - int(args.days) * 86400_000
        bars5 = [b for b in bars5 if b.ts >= cut]
        bars15 = [b for b in bars15 if b.ts >= cut]
        bars1h = [b for b in bars1h if b.ts >= cut]
    hours = [ZD.W._Bar(b.ts, b.o, b.h, b.l, b.c,
                       vols.get(int(b.ts) // ZD.M1H * ZD.M1H, 0.0))
             for b in bars1h]

    def tag_of(ts):
        v = tags.get((int(ts) // ZD.M1H) * ZD.M1H)
        return v if v else ("", "")

    def line_of(ts, key):
        pt = book.at(key, int(ts) + ZD.M1H)
        return None if pt is None else float(pt.price)

    wins = P.build_open_windows(hours, tag_of, line_of,
                                vol_mult=P.WINDOW_VOL_MULT,
                                vol_win=P.WINDOW_VOL_WIN,
                                vol_near=P.WINDOW_VOL_NEAR,
                                start_tags=P.WINDOW_START_TAGS,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    ctx = P.PlanContext(bars15=bars15, book=book, bars_1h=hours,
                        bars_5m=bars5, windows=wins)
    return bars5, bars15, hours, book, wins, ctx


# ------------------------------------------------------------------ 主流程

def run(args) -> int:
    print("[bt] 读数据…")
    bars5, bars15, hours, book, wins, ctx = build_data(args)
    ts15 = [int(b.ts) for b in bars15]
    days = (ts15[-1] - ts15[0]) / 86400_000
    print("[bt] %.1f 天  5m %d / 15m %d / 开仓窗口 %d"
          % (days, len(bars5), len(bars15), len(wins)))
    _B.describe_struct_caliber()

    new_params = _B.structural_prod_params()
    new_params = dataclasses.replace(new_params, k_stop=args.k_stop,
                                     k_target=args.k_target,
                                     struct_tp_discount=args.tp_discount)
    print("[bt] 探测（生产 detect_all）…")
    plans, _stats = P.detect_all(ctx, new_params, require_window=True,
                                 include_mirror=True)
    seen = set()
    uniq = []
    for p in plans:
        key = (getattr(p, "kind", ""), int(getattr(p, "decision_ts", 0) or 0),
               round(float(p.order_price), 2), str(p.direction))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(p)
    print("[bt] 计划 %d 条（去重后 %d）" % (len(plans), len(uniq)))
    if not uniq:
        print("[bt] 没有计划 —— 检查窗口/参数")
        return 2

    old_params = _B.prod_pending_params(leverage=args.lev_cap)
    old_params = dataclasses.replace(old_params, pricing="legacy")

    arms: Dict[str, Dict[str, Any]] = {}
    for tag, params in ((NEW, new_params), (OLD, old_params)):
        print("[bt] 结算 %s…" % tag)
        rows: List[Dict[str, Any]] = []
        results: List[Dict[str, Any]] = []
        for pl in uniq:
            px = repricing(pl, params)
            if px is None:
                continue
            pl2 = with_prices(pl, px)
            if pl2 is None:
                continue
            try:
                gross, fee, why = ZD.settle_production(pl2, bars15, bars5,
                                                       book, params, ts15)
            except Exception:
                continue
            if gross is None:
                continue
            rows.append(px)
            results.append({"net_r": float(gross) - float(fee),
                            "gross_r": float(gross), "fee_r": float(fee),
                            "why": why or "?",
                            "kind": str(getattr(pl, "kind", "") or "?")})
        arms[tag] = {"summary": summarize(rows, results),
                     "ruin5": ruin_prob(results, 5.0),
                     "ruin2": ruin_prob(results, 2.0),
                     "results": results}
        print("    样本 %d" % (arms[tag]["summary"].get("n") or 0))

    print(report(arms, {"days": days, "n5": len(bars5), "n15": len(bars15),
                        "wins": len(wins), "plans": len(uniq),
                        "t0": ts15[0], "t1": ts15[-1],
                        "k_stop": new_params.k_stop,
                        "k_target": new_params.k_target,
                        "tp_discount": new_params.struct_tp_discount}))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({k: {kk: vv for kk, vv in v.items() if kk != "results"}
                       for k, v in arms.items()}, f, ensure_ascii=False,
                      indent=2)
        print("[bt] 已写 %s" % args.json)
    return 0


def _row(label: str, a: Any, b: Any, better_high: Optional[bool] = None) -> str:
    if better_high is None:
        mark = "   "
    elif b == a:
        mark = "  ="
    elif (b > a) == better_high:
        mark = " ↑好"
    else:
        mark = " ↓差"
    return "  %-16s %-18s %-18s%s" % (label, a, b, mark)


def report(arms: Dict[str, Dict[str, Any]], meta: Dict[str, Any]) -> str:
    sa = arms.get(OLD, {}).get("summary") or {}
    sb = arms.get(NEW, {}).get("summary") or {}
    A: List[str] = []
    W = A.append
    W("=" * 86)
    W("旧口径 vs 甲方案（15m 结构位 + 5m 波动率）—— 真实信号 · 生产结算")
    W("=" * 86)
    W("样本 %.1f 天｜5m %d / 15m %d｜开仓窗口 %d 个"
      % (meta["days"], meta["n5"], meta["n15"], meta["wins"]))
    W("计划 %d 条（两种口径用**同一批**计划，差异只来自定价）" % meta["plans"])
    W("信号 = 生产 detect_all（全形态 + 镜像）｜结算 = 生产 thesis.run 状态机")
    W("")
    if not sa or not sb:
        W("（某一臂没有样本，无法对比）")
        W("  旧：%s" % json.dumps(sa, ensure_ascii=False))
        W("  新：%s" % json.dumps(sb, ensure_ascii=False))
        return "\n".join(A)

    W("  %-16s %-18s %-18s" % ("指标", "旧（83x + 4R）", "新（甲方案）"))
    W("  " + "-" * 70)
    W(_row("样本数", sa.get("n"), sb.get("n")))
    W(_row("期望值 R/笔", sa.get("expectancy_r"), sb.get("expectancy_r"), True))
    W(_row("合计 R（净）", sa.get("total_r"), sb.get("total_r"), True))
    W(_row("毛期望 R/笔", sa.get("gross_expectancy_r"), sb.get("gross_expectancy_r"), True))
    W(_row("手续费 R/笔", sa.get("fee_r_avg"), sb.get("fee_r_avg"), False))
    W(_row("毛合计 R", sa.get("gross_r_total"), sb.get("gross_r_total"), True))
    W(_row("费合计 R", sa.get("fee_r_total"), sb.get("fee_r_total"), False))
    W(_row("胜率", sa.get("win_rate"), sb.get("win_rate"), True))
    W(_row("平均赢 R", sa.get("avg_win_r"), sb.get("avg_win_r"), True))
    W(_row("平均亏 R", sa.get("avg_loss_r"), sb.get("avg_loss_r"), True))
    W(_row("盈亏比 PF", sa.get("profit_factor"), sb.get("profit_factor"), True))
    W(_row("R:R 中位", sa.get("rr_p50"), sb.get("rr_p50")))
    W(_row("R:R≥2 占比", sa.get("rr_ge_2"), sb.get("rr_ge_2"), True))
    W(_row("止损% p10", sa.get("r_pct_p10"), sb.get("r_pct_p10")))
    W(_row("止损% 中位", sa.get("r_pct_p50"), sb.get("r_pct_p50")))
    W(_row("止损% p90", sa.get("r_pct_p90"), sb.get("r_pct_p90")))
    W(_row("杠杆中位", sa.get("lev_p50"), sb.get("lev_p50")))
    W(_row("杠杆 p90", sa.get("lev_p90"), sb.get("lev_p90")))
    W(_row("超 125x 占比", sa.get("lev_over_125"), sb.get("lev_over_125"), False))
    W("")
    W("止损来源分布：")
    W("  旧：%s" % json.dumps(sa.get("stop_from", {}), ensure_ascii=False))
    W("  新：%s" % json.dumps(sb.get("stop_from", {}), ensure_ascii=False))
    W("平仓原因（生产状态机）：")
    W("  旧：%s" % json.dumps(sa.get("why", {}), ensure_ascii=False))
    W("  新：%s" % json.dumps(sb.get("why", {}), ensure_ascii=False))
    W("")
    W("破产概率（随机重排；起始 100U，打到 40U 算破产）：")
    for key, pct in (("ruin2", 2.0), ("ruin5", 5.0)):
        x = arms.get(OLD, {}).get(key) or {}
        y = arms.get(NEW, {}).get(key) or {}
        W("  每笔风险 %.0f%%：旧 破产 %.2f%% / 中位终值 %.1fU  ｜  "
          "新 破产 %.2f%% / 中位终值 %.1fU"
          % (pct, (x.get("ruin") or 0) * 100, x.get("median_final") or 0,
             (y.get("ruin") or 0) * 100, y.get("median_final") or 0))
    W("")
    W("口径：")
    W("  旧 = 止损从杠杆倒推（d_max − 成本）、止盈 4R、杠杆上限 83")
    W("  新 = R = max(15m 左侧结构位, %.1f×5m振幅中位)；" % meta["k_stop"])
    W("       目标 = max(%.1f×振幅中位, %.2f×对侧结构位距离)；杠杆无策略上限"
      % (meta["k_target"], meta["tp_discount"]))
    W("  net_r = 生产 thesis.run 的毛 R − 往返手续费折成的 R")
    W("")
    W("拆解（期望值 R/笔）：")
    A.extend(breakdown(arms))
    W("=" * 86)
    return "\n".join(A)



def breakdown(arms: Dict[str, Dict[str, Any]]) -> List[str]:
    """按形态、按平仓原因拆期望值。

    ★ 必须拆：一张总分表会掩盖「最大的亏损桶是哪一类」。
      以 60 天实测为例，`observation_reject` 占 30%+ 的样本，
      而它其实是「根本没进场就被拒」—— 把它和真止损混在一起，
      会让人以为是止损太窄，从而去调一个不相关的参数。
    """
    out: List[str] = []
    for tag in (OLD, NEW):
        res = (arms.get(tag) or {}).get("results") or []
        if not res:
            continue
        out.append("  %s" % tag)
        by_kind: Dict[str, List[float]] = collections.defaultdict(list)
        by_why: Dict[str, List[float]] = collections.defaultdict(list)
        for r in res:
            by_kind[r.get("kind") or "?"].append(r["net_r"])
            by_why[r.get("why") or "?"].append(r["net_r"])
        for label, d in (("按形态", by_kind), ("按平仓原因", by_why)):
            out.append("    %s：" % label)
            for k in sorted(d, key=lambda x: -len(d[x])):
                v = d[k]
                out.append("      %-26s n=%-4d 期望 %+.3f R  合计 %+.1f R"
                           % (k, len(v), sum(v) / len(v), sum(v)))
    return out

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="旧口径 vs 甲方案（真实信号）")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--range-db",
                    default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=0)
    ap.add_argument("--k-stop", type=float, default=3.0)
    ap.add_argument("--k-target", type=float, default=6.0)
    ap.add_argument("--tp-discount", type=float, default=0.8)
    ap.add_argument("--lev-cap", type=float, default=83.0,
                    help="旧口径的杠杆上限（生产是 83）")
    ap.add_argument("--json", default="")
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
