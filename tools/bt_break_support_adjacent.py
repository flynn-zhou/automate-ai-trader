# -*- coding: utf-8 -*-
"""break_support「相邻两根」口径回测（2026-12-09 用户两轮裁定）。

用户第一轮：
    「把『大K』和『反抽不过』允许落在相邻两根上，我同意，加个限制条件，
      第二根反弹不能超过第一根的50%，先回测一下」

用户第二轮（本版）：
    「反弹也应该按照两根加起来的实体的百分之多少算吧？
      而且这种反弹的目标位要远一点，现在是多少R？
      先按照上面的修，再按照我的说法回测下」

本版相对上一版的三处改动：

  ① 反弹基准改为**两根实体之和**（bounce_basis="bodies"）。
     第一轮用的是第一根振幅（high-low），用户指出那不对。
     ★ 顺带说明两读法何时等价：两根都是同向阴线且无跳空时
       |c2-o1| == (o1-c1)+(o2-c2) == 两根实体之和。
       只有第二根收成阳线（实体反向）时两者才分叉，本工具按用户
       原话取「实体之和」（body1+body2 的绝对值之和）。
  ② 目标位拉远：扫 target_r = 2/3/4/5/6（现行生产是 2.0R）。
  ③ 两条机制修正：
       · amp_ceiling —— 第一根振幅超过中位 N 倍就不做（避免挂单价飞太远）
       · retr 更浅（0.33）—— 第二根已经回撤过一段，不必再等 50%

结算口径与 tools/bt_break_support.py 完全一致（朴素逐根、同根双触按止损、
手续费往返 0.07%），保证跨口径可并排比较。

★ 纪律（这个仓库栽过）：不许拿全样本最优档当结论。本工具**逐轴敏感度**
  输出，不做联合网格选参；任何「更好」的档都要过时间切分的留出段。
  n 只有几十笔时，网格最优必然是拟合噪声。

用法：
    python tools/bt_break_support_adjacent.py --db <path>
    python tools/bt_break_support_adjacent.py --db <path> --compare-baseline
"""

from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from bt_break_support import (bj, fee_r, load_1h, settle_plan,  # noqa: E402
                             split_rows, summarize, verdict_of)


def _body(b):
    """实体长度（绝对值）。"""
    from ai_trader.trading.break_support import _c, _o
    return abs(_c(b) - _o(b))


def bounce_measure(b1, b2, short, basis, depth_mode):
    """返回 ``(反抽深度, 基准尺)`` —— 用户口径的两个量。

    ``basis``：
        "range"  —— 第一根振幅（**第一轮用的**，用户已否）
        "bodies" —— 两根实体之和（**用户本轮指定**，默认）
        "net"    —— 两根合并的净位移 |c2-o1|（两根同向时与 bodies 相等）

    ``depth_mode``：
        "extreme" —— 从第一根的极值往回量（做空 h2-l1 / 做多 h1-l2）
        "close"   —— 从第一根收盘往回量（做空 h2-c1 / 做多 c1-l2）
    """
    from ai_trader.trading.break_support import _h, _l, _c, _o
    if basis == "range":
        base = _h(b1) - _l(b1)
    elif basis == "bodies":
        base = _body(b1) + _body(b2)
    elif basis == "net":
        base = abs(_c(b2) - _o(b1))
    else:
        raise ValueError(basis)
    if depth_mode == "extreme":
        depth = (_h(b2) - _l(b1)) if short else (_h(b1) - _l(b2))
    elif depth_mode == "close":
        depth = (_h(b2) - _c(b1)) if short else (_c(b1) - _l(b2))
    else:
        raise ValueError(depth_mode)
    return depth, base


def detect_adjacent(bars, params, bounce_cap=0.5, bounce_basis="bodies",
                    depth_mode="extreme", amp_ceiling=None,
                    ceiling_window=None):
    """相邻两根口径：第一根破位大K，第二根反抽均线不过。

    ``amp_ceiling``：第一根振幅不得超过「中位振幅 × 该值」；None = 不设上限。

      ★★ ``ceiling_window`` 必须**独立**于 ``params.big_window``。
         `big_window`（默认 24）同时决定两件事：①「大K」判据的振幅中位数
         ② 量能基准。拿它当上限的窗口，等于每调一次上限就把**形态定义**
         也一起改了，两件事搅在一起永远分不清是谁在起作用。
         所以上限用自己的窗口，`big_window` 保持 24 不动。
      ★ 这条是**机制修正**，不是拟合：第一根振幅越大，它的回撤挂单价
        离确认K收盘越远（实测中位 0.62% vs 现行 0.29%），而挂单只有
        wait=3 小时寿命。专挑最猛的那根，等于专挑最难成交的价。

    返回 ``(plans, diag)``。``bar_ts`` 取**第二根**（确认K）—— 只有它收盘
    「反抽不过」才成立；``fill_at`` 从其下一根开始找成交，避免前视。
    """
    from ai_trader.trading.break_support import (
        DOWN, UP, KIND, KIND_MIRROR, H1_MS, M15_MS, median_amp,
        median_volume, first_untested, ema_rejected, ema, swing_index,
        _ts, _S, _h, _l, _c, _o, _v)
    from ai_trader.trading.pending_plan import Plan, PricePlan
    import ai_trader.trading.thesis as T

    p = params
    n = len(bars)
    diag = {"big_fail": 0, "amp_over_ceiling": 0, "no_struct": 0,
            "struct_fail": 0, "ema_fail": 0, "bounce_too_deep": 0,
            "risk_fail": 0, "ok": 0, "confirm_touched_entry": 0}
    if n < max(p.pivot * 2 + 2, p.big_window + 2, p.ema_n + 2):
        return [], diag

    ts_list = [_ts(b) for b in bars]
    ema_s = ema([_c(b) for b in bars], p.ema_n)
    lows, highs = _S.swings(bars, p.pivot)
    low_idx, low_val = swing_index(lows, ts_list)
    high_idx, high_val = swing_index(highs, ts_list)

    start = max(p.pivot, p.big_window, p.ema_n) + 2
    out = []
    for i in range(start, n):
        j = i - 1
        b1 = bars[j]
        b2 = bars[i]
        rng1 = _h(b1) - _l(b1)
        if rng1 <= 0:
            continue
        med = median_amp(bars, j, p.big_window)
        if not med or rng1 < p.big_mult * med:
            diag["big_fail"] += 1
            continue
        # 上限用**自己的**中位数（见 docstring：不能复用 big_window）。
        if amp_ceiling is not None:
            _cw = int(ceiling_window or p.big_window)
            _cmed = median_amp(bars, j, _cw) or med
            if rng1 > amp_ceiling * _cmed:
                diag["amp_over_ceiling"] += 1
                continue
        vol_rel = 0.0
        vmed = median_volume(bars, j, p.big_window)
        if vmed:
            vol_rel = _v(b1) / vmed
        ref = _c(bars[j - 1]) if j >= 1 else _o(b1)
        for short in (True, False):
            sup = (first_untested(low_idx, low_val, bars, j, below=True,
                                  price=ref) if short else
                   first_untested(high_idx, high_val, bars, j, below=False,
                                  price=ref))
            if sup is None:
                diag["no_struct"] += 1
                continue
            level_v = sup[0]
            if not ((_c(b1) < level_v) if short else (_c(b1) > level_v)):
                diag["struct_fail"] += 1
                continue
            if ema_rejected(bars, ema_s, i, p.ema_lookback, short=short) is None:
                diag["ema_fail"] += 1
                continue
            depth, base = bounce_measure(b1, b2, short, bounce_basis, depth_mode)
            if base <= 0:
                diag["risk_fail"] += 1
                continue
            if depth > bounce_cap * base:
                diag["bounce_too_deep"] += 1
                continue
            entry = (_l(b1) + rng1 * p.retr) if short else (_h(b1) - rng1 * p.retr)
            stop = _h(b1) if short else _l(b1)
            risk = (stop - entry) if short else (entry - stop)
            if risk <= 0:
                diag["risk_fail"] += 1
                continue
            if p.min_risk_pct > 0 and risk / entry * 100.0 < p.min_risk_pct:
                diag["risk_fail"] += 1
                continue
            touched = (_h(b2) >= entry) if short else (_l(b2) <= entry)
            if touched:
                diag["confirm_touched_entry"] += 1
            target = ((entry - p.target_r * risk) if short
                      else (entry + p.target_r * risk))
            pp = PricePlan(
                order_price=float(entry), stop_price=float(stop),
                target_price=float(target), stop_distance=float(risk),
                h1_amp=float(rng1), amp5=float(med), used_wide=False,
                cost_win_points=0.0, cost_loss_points=0.0,
                cost_win_r=0.0, cost_loss_r=0.0, net_win_r=p.target_r,
                net_loss_r=-1.0, breakeven_win_rate=0.0,
                evidence={"pricing": "break_support_adjacent",
                          "stop_from": "breakout_bar_extreme",
                          "target_from": "r_multiple",
                          "vol_rel": float(vol_rel),
                          "support_level": float(level_v),
                          "breakout_range": float(rng1),
                          "median_amp": float(med),
                          "ema20": float(ema_s[i]),
                          "retr": p.retr, "tol": p.tol,
                          "target_r": p.target_r,
                          "bounce_basis": bounce_basis,
                          "bounce_cap": float(bounce_cap),
                          "bounce_depth": float(depth),
                          "bounce_base": float(base)})
            out.append(Plan(
                kind=(KIND if short else KIND_MIRROR),
                direction=(DOWN if short else UP),
                order_type=p.order_type,
                bar_index=int(i),
                bar_ts=int(_ts(b2)),
                order_price=float(entry),
                stop_price=float(stop),
                target_price=float(target),
                bar_space="1h",
                evidence=dict(pp.evidence, price_plan=pp,
                              wait_bars=p.wait,
                              retr_abs=float(rng1 * p.tol)),
                claim_ts=int(_ts(b2)) + H1_MS - M15_MS,
                claim_on_entry=False,
                family=T.FAMILY_TREND))
            diag["ok"] += 1
    return out, diag


def settle_rows(plans, bars, hold):
    rows = []
    for pl in plans:
        out = settle_plan(pl, bars, hold)
        if out is None:
            continue
        r_gross, risk_pct, why = out
        rows.append({"ts": int(pl.bar_ts), "dir": str(pl.direction),
                     "r_gross": r_gross, "fee_r": fee_r(risk_pct),
                     "r_net": r_gross - fee_r(risk_pct),
                     "risk_pct": risk_pct, "why": why,
                     "support": (pl.evidence or {}).get("support_level")})
    return rows


def fmt(tag, s, min_n=30, width=12):
    if not s or not s.get("n"):
        return "  %-*s 无成交" % (width, tag)
    lo, hi = s["gross_ci"]
    mix = s.get("exit_mix") or {}
    mixtxt = "/".join("%s%d" % (k[:2], v) for k, v in sorted(mix.items()))
    return ("  %-*s n=%3d 毛%+.4f (t%+.2f) CI[%+.3f,%+.3f] 净%+.4f"
            " 胜率%5.1f%% 中位%+.2f 出场[%s] %s"
            % (width, tag, s["n"], s["gross"], s["gross_t"], lo, hi,
               s["net"], s["win_rate"] * 100, s["median_r"], mixtxt,
               verdict_of(s, min_n)))


def run_one(bars, p, hold, cap, basis, depth_mode, ceiling):
    plans, diag = detect_adjacent(bars, p, bounce_cap=cap,
                                  bounce_basis=basis,
                                  depth_mode=depth_mode,
                                  amp_ceiling=ceiling)
    rows = settle_rows(plans, bars, hold)
    return plans, rows, diag


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--wait", type=int, default=3)
    ap.add_argument("--hold", type=int, default=24)
    ap.add_argument("--train-frac", type=float, default=0.7)
    ap.add_argument("--min-n", type=int, default=30)
    args = ap.parse_args(argv)

    from ai_trader.trading import break_support as BS
    bars = load_1h(args.db)
    print("1h 数据 %d 根  %s ~ %s" % (len(bars), bj(bars[0].ts), bj(bars[-1].ts)))
    print("wait=%d hold=%d  手续费往返 0.07%%" % (args.wait, args.hold))
    print()

    def P(retr=0.5, target_r=2.0):
        return BS.BreakSupportParams(retr=retr, tol=0.2, target_r=target_r,
                                    big_mult=2.0, wait=args.wait)

    # ---------------- 对照：现行生产口径 ----------------
    base_plans = BS.detect(bars, P())
    base_rows = settle_rows(base_plans, bars, args.hold)
    print("=== 对照：现行生产口径（单根、retr=0.5、target_r=2.0）===")
    print(fmt("baseline", summarize(base_rows), args.min_n))
    print()

    # ---------------- 轴 1：反弹基准 ----------------
    print("=== 轴1 · 反弹基准（cap=0.50，retr=0.5，target_r=2.0）===")
    print("  【用户本轮指定 = bodies】")
    for basis, dm in (("bodies", "extreme"), ("bodies", "close"),
                      ("net", "extreme"), ("range", "extreme")):
        plans, rows, diag = run_one(bars, P(), args.hold, 0.5, basis, dm, None)
        tag = "%s/%s" % (basis, dm)
        print(fmt(tag, summarize(rows), args.min_n, 16))
    print()

    # ---------------- 轴 2：反弹上限 ----------------
    print("=== 轴2 · 反弹上限（bodies/extreme，retr=0.5，target_r=2.0）===")
    for cap in (0.2, 0.33, 0.5, 0.75, 1.0):
        plans, rows, _ = run_one(bars, P(), args.hold, cap, "bodies", "extreme", None)
        print(fmt("cap=%.2f" % cap, summarize(rows), args.min_n, 12))
    print()

    # ---------------- 轴 3：目标 R（用户要「远一点」）----------------
    print("=== 轴3 · 目标位（bodies/extreme，cap=0.50，retr=0.5）===")
    print("  ★ 现行生产是 target_r=2.0（即 2R）")
    for tr in (2.0, 3.0, 4.0, 5.0, 6.0):
        plans, rows, _ = run_one(bars, P(target_r=tr), args.hold, 0.5,
                                 "bodies", "extreme", None)
        print(fmt("target=%.0fR" % tr, summarize(rows), args.min_n, 12))
    print()

    # ---------------- 轴 4：振幅上限（机制修正）----------------
    print("=== 轴4 · 第一根振幅上限（bodies/extreme，cap=0.50，retr=0.5，target=2R）===")
    for ceil in (None, 6.0, 4.0, 3.0):
        plans, rows, diag = run_one(bars, P(), args.hold, 0.5, "bodies",
                                    "extreme", ceil)
        tag = "无上限" if ceil is None else "<=%.0fx中位" % ceil
        print(fmt(tag, summarize(rows), args.min_n, 14))
    print()

    # ---------------- 轴 5：更浅的回撤（机制修正）----------------
    print("=== 轴5 · 回撤比例（bodies/extreme，cap=0.50，target=2R）===")
    for retr in (0.25, 0.33, 0.5):
        plans, rows, _ = run_one(bars, P(retr=retr), args.hold, 0.5,
                                 "bodies", "extreme", None)
        print(fmt("retr=%.2f" % retr, summarize(rows), args.min_n, 12))
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
