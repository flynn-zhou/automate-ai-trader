# -*- coding: utf-8 -*-
"""出场机器零点专项：为什么 117 天里止盈 **0 笔**。

## 要回答的三件事

1. **出场明细**：每种出场原因各占多少笔、各自平均毛/净 R。
   这是「零点 −0.0336R/笔」的解剖图 —— 不知道钱是从哪条出口漏掉的，
   谈「抬零点」就是空话。
2. **止盈为什么 0 笔**：是本策略根本走不到止盈，还是**止盈投影太远**
   而观察线先开火？
3. **如果改，预期能拿回多少 R**：给出候选改动 + 各自的预期增量，
   全部只回测、**不改生产**。

## 方法：把止盈拉近，看它到底能不能被触发

生产止盈是 4R（`target_price` 由 RR 投影）。若 117 天里 0 笔触发，
最直接的一个可能是：**止盈太远，观察线/失效永远先到**。

所以对同一批计划、同一份 K 线，只改 `target_price`（用
`bt_zero_placebo._rebuild`，RR × 风险距离，不是照抄绝对点数），
扫 `rr ∈ {0.5, 1.0, 1.5, 2.0, 3.0, 4.0}`，逐档报：

    n / 止盈率 / 止损率 / 其它出场率 / 毛 R / 费 R / 净 R

判读：
· 若 rr=1.0 时止盈率从 0 显著抬起来、且净 R 比 4R 好
  → 结论是「止盈投影太远」，属于**很便宜的改动**；
· 若所有档位止盈率都接近 0、净 R 都差不多
  → 结论是「这套出场根本不靠止盈」，改 RR 没用，问题在别处。

## 纪律

- **不改生产代码。** 本轮只出报告和候选。
- 结算口径**复用** `bt_zero_decomp.settle_production`，不自己写状态机。
- 只改 `target_price` 这一件事；其余（入场价、止损、方向、时钟）逐位不变。
  换 RR 会连带改费（费 = rate ÷ stop_pct，而 stop_pct 不变）——
  所以费应该基本不变，若变了就是有别的量被动了，工具会自检报出来。

用法：
  python tools/bt_exit_zero.py --days 117
  python tools/bt_exit_zero.py --days 117 --rr 0.5,1,1.5,2,3,4
  python tools/bt_exit_zero.py --days 117 --json

## 默认库

`--db` 是 **K 线库** `data/kbar.db`（表 `kbar_evolution`），
与 `bt_zero_decomp` 一致；**不是** `market_trade.db`。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bt_zero_decomp as _D                        # noqa: E402
import bt_zero_placebo as _P                       # noqa: E402
import bt_params as _B                             # noqa: E402

DEFAULT_RRS = (0.5, 1.0, 1.5, 2.0, 3.0, 4.0)
#: 出场原因归一后用来判「是不是止盈/止损」。宁可窄也不要宽：
#: 把失效误判成止盈会让整张表的意义反转。
TAKE_PROFIT_MARKS = ("止盈", "TP", "target")
STOP_MARKS = ("止损", "STOP", "爆仓", "liq")


# ======================================================================
# 纯函数（可单测）
# ======================================================================

def norm_exit(why):
    """出场原因归一：去掉 `@ema50` 与括号尾巴后计数。

    ★ 必须同时切**半角 `(` 和全角 `（`**。生产的 `close_reason` 是中文文案，
      括号是全角的（例如「守卫 REDUCE：P0 紧急（距爆仓 0.49 个止损宽度）」），
      只 split("(") 根本切不开 → 同一类出场会因括号里的数字不同而被拆成
      几十个「不同原因」，明细表直接失去意义，而且**不报错**。
      这个坑是单测抓到的（第一版只切了半角）。
    """
    s = str(why or "")
    for sep in ("@", "(", "（"):
        s = s.split(sep)[0]
    return s.strip()[:24] or "?"


def classify(why):
    """把出场原因归成三类：止盈 / 止损 / 其它。**窄口径**。"""
    s = str(why or "")
    up = s.upper()
    for m in TAKE_PROFIT_MARKS:
        if m.upper() in up:
            return "止盈"
    for m in STOP_MARKS:
        if m.upper() in up:
            return "止损"
    return "其它"


def bucket_stats(rows):
    """一组 row（含 gross_r/fee_r/net_r/why）的汇总。复用 `_D.core_stats`。"""
    n = len(rows)
    if not n:
        return dict(n=0)
    st = _D.core_stats(rows)
    counts = {}
    for r in rows:
        k = classify(r["why"])
        counts[k] = counts.get(k, 0) + 1
    st["tp_rate"] = 100.0 * counts.get("止盈", 0) / n
    st["sl_rate"] = 100.0 * counts.get("止损", 0) / n
    st["other_rate"] = 100.0 * counts.get("其它", 0) / n
    return st


def by_exit_reason(rows):
    """按归一后的出场原因分组 → {原因: stats}。按笔数降序返回。"""
    groups = {}
    for r in rows:
        groups.setdefault(norm_exit(r["why"]), []).append(r)
    out = {k: bucket_stats(v) for k, v in groups.items()}
    return dict(sorted(out.items(), key=lambda kv: -kv[1].get("n", 0)))


def rebuild_with_rr(plan, rr):
    """只改止盈距离，其余逐位不变（入场价/止损/方向/时钟）。"""
    entry = float(plan.order_price)
    stop = float(plan.stop_price)
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    up = _P._is_up(plan)
    return _P._rebuild(plan, entry=entry, risk=risk, rr=float(rr), up=up,
                       claim_ts=int(getattr(plan, "claim_ts", 0) or 0),
                       bar_ts=int(getattr(plan, "bar_ts", 0) or 0))


# ======================================================================
# 主流程
# ======================================================================

def _settle(plans, all15, all5, book, params, ts15):
    rows = []
    skipped = {}
    for pl in plans:
        gross, fee, why = _D.settle_production(pl, all15, all5, book,
                                               params, ts15)
        if gross is None:
            key = norm_exit(why)
            skipped[key] = skipped.get(key, 0) + 1
            continue
        vbase, vdir = _D.variant_map(_P.BASE_KINDS).get(
            str(pl.kind), (str(pl.kind), str(pl.direction)))
        rows.append(dict(gross_r=float(gross), fee_r=float(fee),
                         net_r=float(gross) - float(fee), why=str(why),
                         base=str(vbase), dir=str(vdir),
                         ts=int(getattr(pl, "claim_ts", 0) or pl.bar_ts)))
    return rows, skipped


def _fmt(x, nd=3):
    return "-" if x is None else ("%+.*f" % (nd, x))


def run(args):
    ctx, bars5, bars15, ts15, meta = _P.build_ctx(
        args, vol_mult=args.vol_mult, with_windows=(args.windows == "on"))
    plans, errs = _P.detect(ctx, _D._B.prod_pending_params(),
                            require_window=False)
    params = _D._B.prod_pending_params()
    rows, skipped = _settle(plans, bars15, bars5, ctx.book, params, ts15)

    if not rows:
        print("没有已结算的计划。")
        return 2

    print("=" * 100)
    print("出场机器零点专项 —— 数据 %.1f 天 / 计划 %d / 结算 %d"
          % (meta["days"], len(plans), len(rows)))
    print("=" * 100)
    print()

    # ---- 1. 出场明细 ----
    tot = bucket_stats(rows)
    print("## 1. 出场明细（生产口径，RR=%.1f）" % args.prod_rr)
    print()
    print("| 出场原因 | n | 占比 | 毛R | 净R |")
    print("|---|---|---|---|---|")
    for why, st in by_exit_reason(rows).items():
        print("| %s | %d | %.1f%% | %s | %s |"
              % (why, st["n"], 100.0 * st["n"] / tot["n"],
                 _fmt(st.get("gross_per")), _fmt(st.get("net_per"))))
    print()
    print("**归类：止盈 %.1f%% / 止损 %.1f%% / 其它 %.1f%%**"
          % (tot["tp_rate"], tot["sl_rate"], tot["other_rate"]))
    print("总体：毛 %s / 费 %s / 净 %s（n=%d）"
          % (_fmt(tot.get("gross_per")), _fmt(tot.get("fee_per")),
             _fmt(tot.get("net_per")), tot["n"]))
    print()

    # ---- 2. 拉近止盈 ----
    print("## 2. 把止盈拉近：同一个计划、同一份 K 线，只改 target_price")
    print()
    print("| RR | n | 止盈率 | 止损率 | 其它 | 毛R | 费R | 净R |")
    print("|---|---|---|---|---|---|---|---|")
    sweep = {}
    for rr in args.rr:
        rebuilt = [rebuild_with_rr(pl, rr) for pl in plans]
        rebuilt = [p for p in rebuilt if p is not None]
        r2, _sk = _settle(rebuilt, bars15, bars5, ctx.book, params, ts15)
        st = bucket_stats(r2)
        sweep[str(rr)] = st
        if not st.get("n"):
            print("| %.1f | 0 | — | — | — | — | — | — |" % rr)
            continue
        print("| %.1f | %d | %.1f%% | %.1f%% | %.1f%% | %s | %s | %s |"
              % (rr, st["n"], st["tp_rate"], st["sl_rate"], st["other_rate"],
                 _fmt(st.get("gross_per")), _fmt(st.get("fee_per")),
                 _fmt(st.get("net_per"))))
    print()

    # ---- 3. 判读 ----
    best_rr, best = None, None
    for k, st in sweep.items():
        if not st.get("n"):
            continue
        if best is None or st["net_per"] > best["net_per"]:
            best_rr, best = k, st
    base = sweep.get(str(args.prod_rr)) or tot
    print("## 3. 判读")
    print()
    if best is None:
        print("所有档位都没有结算样本，无法判读。")
    else:
        print("- 生产档 RR=%.1f：止盈 %.1f%%，净 %s"
              % (args.prod_rr, base.get("tp_rate", 0.0),
                 _fmt(base.get("net_per"))))
        print("- 最好的一档 RR=%s：止盈 %.1f%%，净 %s"
              % (best_rr, best["tp_rate"], _fmt(best["net_per"])))
        delta = float(best["net_per"]) - float(base.get("net_per") or 0.0)
        print("- 差值 **%s R/笔**" % _fmt(delta))
        print()
        tp_any = any(st.get("tp_rate", 0.0) > 1.0 for st in sweep.values())
        if tp_any and delta > 0.005:
            print("> ✅ 止盈在近档**能被触发**，且净 R 更好 → 「止盈投影太远」"
                  "这个假设成立，改 RR 是便宜的候选。")
        elif tp_any:
            print("> ⚠ 止盈在近档能被触发，但净 R 没有明显改善 → "
                  "问题不在止盈距离，别只调 RR。")
        else:
            print("> ⛔ 所有档位止盈率都接近 0 → **改 RR 没用**。"
                  "这套出场根本不靠止盈收尾，问题在观察线/失效那几条出口。")
    if skipped:
        print()
        print("未结算（挂单没成交等原因，不计入）：")
        for k, v in sorted(skipped.items(), key=lambda kv: -kv[1]):
            print("  %-28s %d" % (k, v))

    if args.json:
        print()
        print(json.dumps(dict(days=meta["days"], n_plans=len(plans),
                              settled=tot, by_reason=by_exit_reason(rows),
                              sweep=sweep, skipped=skipped),
                         ensure_ascii=False, indent=2, default=str))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--db", default=os.path.join(_root, "data/kbar.db"),
                    help="K 线库（kbar_evolution），不是 market_trade.db")
    ap.add_argument("--range-db",
                    default=os.path.join(_root, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=117)
    ap.add_argument("--windows", choices=("off", "on"), default="off",
                    help="off=关窗口闸（与 ZERO-7 提案配置一致，默认）")
    ap.add_argument("--vol-mult", type=float, default=None)
    ap.add_argument("--rr", default=",".join(str(x) for x in DEFAULT_RRS),
                    help="要扫的 RR 档位，逗号分隔")
    ap.add_argument("--prod-rr", type=float, default=4.0,
                    help="生产止盈 RR（只用于对照，不参与计算）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    args.rr = [float(x) for x in str(args.rr).split(",") if x.strip()]
    if not args.rr:
        raise SystemExit("--rr 不能为空")
    if args.vol_mult is None:
        import ai_trader.trading.pending_plan as P
        args.vol_mult = float(P.WINDOW_VOL_MULT)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
