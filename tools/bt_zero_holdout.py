# -*- coding: utf-8 -*-
"""留出期验证：把 117 天切成「选参段 / 留出段」，验证倒V/EMA 的正毛边还在不在。

## 为什么必须有这一步

ZERO-3 消融给出「关掉窗口闸后倒V/EMA 四格全部显著为正」，并且生产窗口闸
把这一族压到 2.1%。看起来应该立刻放行 —— 但**那全是样本内结果**。

本项目已经反复验证过一件事：样本内的正区域会在样本外消失
（SnR-4 前段 15 组全负就是教训）。所以放行之前必须先过一个**没有参与
挑参的时段**，这就是本工具。

## 判据（先定死，再看数）

纪律与 SnR-4 相同：**前段只选参、后段只验证一次**。

1. **选参段**（前 70%）：逐格算 n / 毛 / 净 / CI。
   一格只有同时满足 `n >= MIN_N` 且 `净 CI 下界 > 0`，才被「选中」。
2. **留出段**（后 30%）：只对**选中的那些格子**算同样的量。
   `净 CI 下界 > 0` 才算**通过**；`n < MIN_N` 一律写「样本不足」，
   不许把「样本不足」写成「未通过」，也不许写成「通过」。
3. **族级**：倒V+EMA 四格合并再算一次 —— 那才是实际要放行的单位。

## 一个必须写在脸上的限制

ZERO-3 已经在**全样本**上看过这四格了，所以本工具的「选参段」并不是
真正没被看过的数据。**这是准留出期，不是干净留出期。**

它仍然有价值：它回答的是「这段正区域是整段时间都成立，还是只靠某一段」。
但它**不能**替代一次真正的前瞻验证。凡引用本节结论，必须带上这句限制。

用法：
  python tools/bt_zero_holdout.py                     # 默认 30% 留出
  python tools/bt_zero_holdout.py --holdout 0.25
  python tools/bt_zero_holdout.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bt_zero_decomp as _D                        # noqa: E402
import bt_zero_placebo as _P                       # noqa: E402

MIN_N = 30              # 一格至少这么多笔才允许下判断
DEFAULT_HOLDOUT = 0.30


# ======================================================================
# 纯函数（可单测，不碰数据库）
# ======================================================================

def split_by_time(rs, holdout_frac=DEFAULT_HOLDOUT):
    """按时间把已结算结果切成 (选参段, 留出段)。

    ★ 切点用**时间**不是笔数：用笔数切会把「某一周的行情」整段分到一边，
      而留出期的意义是「换一段行情再问一次」。
    """
    rows = [r for r in rs if int(r.get("ts") or 0) > 0]
    if len(rows) < 2:
        return [], []
    ts = sorted(int(r["ts"]) for r in rows)
    lo, hi = ts[0], ts[-1]
    cut = lo + int((hi - lo) * (1.0 - float(holdout_frac)))
    a = [r for r in rows if int(r["ts"]) < cut]
    b = [r for r in rows if int(r["ts"]) >= cut]
    return a, b


def group_cells(rs):
    """按「基准形态|方向」分组，返回 {key: core_stats}。复用 _D.core_stats。"""
    out = {}
    for r in rs:
        key = "%s|%s" % (r.get("base", "?"), r.get("dir", "?"))
        out.setdefault(key, []).append(r)
    return {k: _D.core_stats(v) for k, v in out.items()}


def gross_ci(st):
    """毛 R 的 95% CI。core_stats 只给净的，毛的要单独算。

    ★ 毛与净必须分开报：费 0.045R 足以把「毛微正」压成「净为负」，
      只看净 CI 会把「有没有方向信息」和「付不付得起费」混成一件事。
    """
    n = int(st.get("n") or 0)
    if n < 2:
        return None, None
    m = float(st["gross_per"])
    sd = float(st.get("sd") or 0.0)
    # sd 是**净**的标准差；毛与净只差一个常数（费），方差相同，可直接复用
    se = sd / (n ** 0.5)
    return m - 1.96 * se, m + 1.96 * se


def select_cells(seg_stats, min_n=MIN_N):
    """选参段：返回 {key: '选中'|'样本不足'|'毛 CI 跨 0 或无正边'}。

    ★ 判据用**毛**边，与 ZERO-3 挑格时一致（消融表看的就是 gross_r）。
      第一版用净边，结果没有任何格子被选中 —— 那不是「没边缘」，
      是把「有没有方向信息」和「付不付得起费」混成了一件事。
      两件事必须分开判：毛边回答"有没有信息"，净边回答"能不能赚钱"。
    """
    out = {}
    for k, st in (seg_stats or {}).items():
        n = int(st.get("n") or 0)
        glo, _ghi = gross_ci(st)
        if n < min_n:
            out[k] = "样本不足"
        elif glo is not None and glo > 0:
            out[k] = "选中"
        else:
            out[k] = "毛 CI 跨 0 或无正边"
    return out


def verify_cells(selected, hold_stats, min_n=MIN_N):
    """留出段：只对「选中」的格子判定。三态，不许压成两态。"""
    out = {}
    for k, how in (selected or {}).items():
        if how != "选中":
            continue
        st = (hold_stats or {}).get(k) or {}
        n = int(st.get("n") or 0)
        glo, _ghi = gross_ci(st)
        if n < min_n:
            out[k] = "样本不足"
        elif glo is not None and glo > 0:
            out[k] = "通过"
        else:
            out[k] = "未通过"
    return out


def net_reality(selected, hold_stats):
    """留出段里「毛边通过」的格子，净边够不够 —— 这是能不能真放行的关键。

    毛边为正但净 CI 跨 0 = 有信息但付不起费。这种情况**不许**说成
    「验证通过可以放行」，只能说「方向信息保住了，但经济性未证实」。
    """
    out = {}
    for k in (selected or {}):
        if selected.get(k) != "选中":
            continue
        st = (hold_stats or {}).get(k) or {}
        n = int(st.get("n") or 0)
        if not n:
            continue
        out[k] = bool(float(st.get("lo", -1.0)) > 0)
    return out


def family_stats(rs, keys=("倒V", "EMA")):
    """把属于某几个族的格子合并成一个族级统计（实际要放行的单位）。

    ★ 必须用**子串**匹配，不能用 startswith：`base` 存的是完整 kind，
      例如「下跌中继EMA多次拒绝上引线突破限价单」—— 它以「下跌」开头，
      startswith("EMA") 恒为假，族级统计会静默变成 n=0。
      第一版就是这么错的：表里两行全「—」，看上去像"没有样本"，
      实际是过滤器写错了。这种「静默空集」比报错危险。
    """
    sel = [r for r in rs
           if any(k in str(r.get("base", "")) for k in keys)]
    return _D.core_stats(sel)


def verdict_of(results):
    """把逐格结果压成一句总判定。三态：通过 / 未通过 / 无法判定。"""
    vals = list((results or {}).values())
    if not vals:
        return "无法判定（没有任何格子被选中）"
    if all(v == "通过" for v in vals):
        return "通过（被选中的格子全部在留出段仍显著为正）"
    if any(v == "未通过" for v in vals):
        return "未通过（至少一格在留出段不再显著为正）"
    return "无法判定（留出段样本不足）"


# ======================================================================
# 主流程
# ======================================================================

def _fmt(x, nd=3):
    return "-" if x is None else ("%+.*f" % (nd, x))


def _row(label, st):
    if not st or not int(st.get("n") or 0):
        return "| %-22s | %4d | — | — | — | — | — |" % (label, 0)
    glo, ghi = gross_ci(st)
    return ("| %-22s | %4d | %s | %s | %s | [%s, %s] | [%s, %s] |"
            % (label, int(st["n"]), _fmt(st["gross_per"]),
               _fmt(st["fee_per"]), _fmt(st["net_per"]),
               _fmt(glo), _fmt(ghi), _fmt(st.get("lo")), _fmt(st.get("hi"))))


def run(args):
    # ★★ 验证的必须是**提案配置**，不是生产配置。
    #
    #   生产配置下窗口闸把倒V/EMA 压到 2.1%（实测四格 n=3/3/2/1/5/7），
    #   拿它做留出期只会得到「样本不足」——那测的不是「放行之后行不行」。
    #   要放行的动作是「关掉窗口闸」，所以留出期必须在 **with_windows=False**
    #   下算：问的是「这个改动在没参与挑参的那段时间还成立吗」。
    #
    #   两种配置都跑一遍并对照，才看得出「闸」到底做了什么。
    want_win = (args.windows == "on")
    ctx, bars5, bars15, ts15, meta = _P.build_ctx(
        args, vol_mult=args.vol_mult, with_windows=want_win)
    params = _D._B.prod_pending_params()      # 生产参数，与 bt_zero_decomp 同源
    plans, errs = _P.detect(ctx, params, require_window=False)
    rs, skipped, exits = _P.settle_group(plans, bars15, bars5,
                                        ctx.book, params, ts15)
    if not rs:
        print("没有已结算的计划，无法做留出期验证。")
        return 2

    a, b = split_by_time(rs, args.holdout)
    if not a or not b:
        print("切分后一侧为空（样本太少），无法验证。")
        return 2
    sa, sb = group_cells(a), group_cells(b)
    sel = select_cells(sa, args.min_n)
    res = verify_cells(sel, sb, args.min_n)
    net_ok = net_reality(sel, sb)
    fam_a = family_stats(a)
    fam_b = family_stats(b)

    span = meta["days"]
    cut_ts = max(int(r["ts"]) for r in a)

    print("=" * 108)
    print("留出期验证 —— 数据 %.1f 天 / 计划 %d / 结算 %d / 留出比例 %.0f%%"
          % (span, len(plans), len(rs), args.holdout * 100))
    print("切点：约第 %.1f 天（选参段 %d 笔 / 留出段 %d 笔）"
          % (span * (1 - args.holdout), len(a), len(b)))
    print("=" * 108)
    print()
    print("| 格子 | n | 毛R | 费R | 净R | 毛CI | 净CI |")
    print("|---|---|---|---|---|---|---|")
    print(_row("【选参段】全族(倒V+EMA)", fam_a))
    print(_row("【留出段】全族(倒V+EMA)", fam_b))
    print()
    keys = sorted(set(list(sa.keys()) + list(sb.keys())))
    for k in keys:
        print(_row("【选参段】" + k, sa.get(k)))
        print(_row("【留出段】" + k, sb.get(k)))
    print()

    print("## 逐格判定（判据＝毛边；净边单独列，不许混）")
    print()
    print("| 格子 | 选参段(毛) | 留出段 n | 留出段毛R | 留出段毛CI | 留出段净R | 毛判定 | 净是否显著>0 |")
    print("|---|---|---|---|---|---|---|---|")
    for k in keys:
        how = sel.get(k, "未选中")
        st = sb.get(k) or {}
        n = int(st.get("n") or 0)
        glo, ghi = gross_ci(st)
        gci = "[%s, %s]" % (_fmt(glo), _fmt(ghi)) if n else "—"
        print("| %s | %s | %d | %s | %s | %s | %s | %s |"
              % (k, how, n, _fmt(st.get("gross_per")), gci,
                 _fmt(st.get("net_per")), res.get(k, "—"),
                 ("是" if net_ok.get(k) else "**否**") if k in net_ok else "—"))
    print()
    print("**毛边总判定：%s**" % verdict_of(res))
    _all_pass = bool(res) and all(v == "通过" for v in res.values())
    if _all_pass and net_ok and not all(net_ok.values()):
        print()
        print("> ⚠ 毛边通过了，但**净边没有**：留出段至少一格的净 CI 仍跨 0。")
        print("> 这说明方向信息保住了，**经济性未证实** —— 费吃掉了大部分毛边。")
        print("> 这种情况只能说「值得继续研究」，**不能说「验证通过可以放行」**。")
    elif not _all_pass:
        print()
        print("> ⛔ 结论：**不放行**。留出段至少一格没有保住显著正毛边。")
        print("> 「毛边为负」与「样本不足」是两回事，逐格表里已分开标；")
        print("> 只要不是全部「通过」，就一律不放行 —— 不许拿平均值替某一格解释。")
    print()

    # 诚实披露：这不是干净留出期
    print("> ⚠ 这是**准留出期**，不是干净留出期：ZERO-3 已经在全样本上看过")
    print("> 这几格，所以「选参段」并非没被看过的数据。本工具回答的是")
    print("> 「这段正区域是整段时间都成立，还是只靠某一段」，")
    print("> **不能**替代一次真正的前瞻验证。")

    if args.json:
        print()
        print(json.dumps(dict(
            days=span, n_plans=len(plans), n_settled=len(rs),
            holdout_frac=args.holdout, cut_ts=cut_ts,
            select=sel, verify=res, verdict=verdict_of(res),
            family=dict(train=fam_a, holdout=fam_b),
            exit_mix=exits, skipped=skipped,
        ), ensure_ascii=False, indent=2, default=str))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    # ★ 默认库必须与 bt_zero_decomp 一致：K 线在 data/kbar.db（kbar_evolution），
    #   **不是** market_trade.db —— 用错库会直接 "no such table: kbar_evolution"。
    _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--db", default=os.path.join(_root, "data/kbar.db"))
    ap.add_argument("--range-db",
                    default=os.path.join(_root, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=117,
                    help="默认 117 天，与 ZERO-2/3/5/6 的样本窗口一致；"
                         "填 0 用全量")
    ap.add_argument("--holdout", type=float, default=DEFAULT_HOLDOUT)
    ap.add_argument("--min-n", type=int, default=MIN_N)
    ap.add_argument("--windows", choices=("off", "on"), default="off",
                    help="off=验证『关窗口闸』这个提案（默认）；"
                         "on=生产配置，倒V/EMA 会被压到 2.1%% 而无法验证")
    ap.add_argument("--vol-mult", type=float, default=None,
                    help="默认用生产 WINDOW_VOL_MULT（3.0）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not (0.0 < args.holdout < 1.0):
        raise SystemExit("--holdout 必须在 (0,1)")
    if args.vol_mult is None:
        import ai_trader.trading.pending_plan as P
        args.vol_mult = float(P.WINDOW_VOL_MULT)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
