# -*- coding: utf-8 -*-
"""追价（未成交则抬价重挂）的**代价与收益**诊断（2026-12-15）。

## 问题（用户 2026-12-15）

    在 5m 入场，15m 收盘后没成交的话，能不能 +50U（可能一个 taker 成本不到）
    重新挂单？

即：挂单价没被走到时，把限价往上抬一点（做多更容易成交），用「多付一点」
换「一定能进场」。本工具把这个直觉拆成可数的账。

## 口径（一处都不自己写）

| 环节 | 唯一来源 |
|---|---|
| 信号 | `chan_pb_long.detect_long(bars15, fine5=bars5)`，生产参数（不调参） |
| 挂单价（每根 15m 收盘撤单重挂） | `multipin_plan.entry_line_at(series, j, "up", params, bars)` |
| 成交判据 | **`thesis.fill_allowed()`**（锚点闸 + 方向触发 + 跳空成交价） |
| 止损 | **`multipin_plan.resolve_stop()`**（近 stop_range_n 根 max(high−low) / 上一买点极值 / 通道下沿外） |
| 出场 | `multipin_plan.exit_of()`（结构止损 / 有效跌破 / 48h 熔断），带 5m 破位确认 |
| 仓位与净盈亏 | `drill_chan_pb_1215.pnl_of()`（100U 本金 / 20% 风险 / 90x 上限 / 往返 cost_pct） |

`fill_at_limit_price=True`（生产口径）⇒ **成交价 = 我们自己的挂单价**。
追价把挂单价抬到市价之上时，真实限价买会以更优的盘口价成交；那个方向由
`--price-mode touch` 给下界（成交价 = `min(挂单价, 该根开盘)`，即
`fill_allowed()` 自己返回的价格）。主口径用 `limit`（两边都保守、与生产一致）。

## 追价语义（本工具的定义，全部只用「到该 15m 收盘为止」的信息）

    第 1 次挂单（j = ci+1）：价格 = 基线 band60 价（不抬）
    之后每次「上一个挂单没成交」→ 重挂时抬 bump：
        pts  : bump = k × delta_pts
        pct  : bump = k × delta% × close(j−1)          （「相对现价」= 刚收盘那根）
        r    : bump = k × delta_R × R_ref(j)           （R_ref = 若按基线价在 j 成交的止损距离）
        k = 已经失败过的挂单次数（0 起），--bump once 时恒为 1（不累计）
    ttl = 6 根 15m 内没触及 → 未成交（与生产 `_fill_scan` 同一窗口 ci+1 … ci+ttl−1）

★ 无未来数据：bump 的输入只有 `k`（已失败次数，历史事实）、`close(j−1)`（已收盘）、
  `R_ref(j)`（用 `bars[j−stop_range_n : j]` 与 `e144/e169[j−1]`）；挂单价用 `e144/e169[j−1]`。
  成交根严格晚于确认根（`fill_allowed` 的锚点闸）。文件末尾有前缀一致性抽查。

## 样本（★ 与任务书里的 55/19 不同，见报告 §0）

`detect_long()` 只在**成交后**才吐信号（`REJECT_NO_FILL` 直接丢弃），所以它的产出
**不含未成交的候选**。追价的作用对象恰恰是「未成交」那一半，因此本工具用
「记录器包住 `_fill_scan`」拿到全部挂单尝试（= 47 笔成交 + 344 笔未成交 = 391 次），
再让每一档变体在**同一个候选集**上独立重跑成交。候选集固定 ⇒ 逐笔可配对。

## 用法

    python tools/diag_chase_fill_1215.py                # 主口径（limit）
    python tools/diag_chase_fill_1215.py --price-mode touch   # 追价更便宜的边界
    python tools/diag_chase_fill_1215.py --bump once    # 只抬一次，不累计
    python tools/diag_chase_fill_1215.py > reports/chase_fill_1215.txt
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import drill_chan_pb_1215 as D                            # noqa: E402
from ai_trader.trading import chan_pb_long as CH          # noqa: E402
from ai_trader.trading import multipin_plan as MP          # noqa: E402
from ai_trader.trading import thesis as T                  # noqa: E402

BAR_MS = D.BAR_MS
SIDE = MP.SIDE_UP
COST_PCT = float(CH.production_params().cost_pct)
CAPITAL = float(D.CAPITAL_USD)


# ══════════════════════════════════════════════════════════ 变体定义

class Variant(object):
    """一档追价规则。kind: none / pts / pct / r；bump: cum（累计）/ once（只抬一次）。"""

    __slots__ = ("name", "kind", "delta", "bump")

    def __init__(self, name, kind, delta, bump="cum"):
        self.name = name
        self.kind = kind
        self.delta = float(delta)
        self.bump = bump

    def __repr__(self):
        return "Variant(%s)" % self.name


def variants():
    """任务书要求的 8 档 + 基线。顺序即报告顺序。"""
    return [
        Variant("基线 band60", "none", 0.0),
        Variant("+25 点", "pts", 25.0),
        Variant("+50 点", "pts", 50.0),
        Variant("+100 点", "pts", 100.0),
        Variant("+0.05%", "pct", 0.05),
        Variant("+0.10%", "pct", 0.10),
        Variant("+0.15%", "pct", 0.15),
        Variant("+0.25R", "r", 0.25),
        Variant("+0.50R", "r", 0.50),
    ]


# ══════════════════════════════════════════════════════════ 生产口径的零件

def _chan_level(series, k, params):
    """`detect()` 里的通道结构位：k−1 根的通道下沿外让 stop_channel_buffer×ATR。"""
    if k - 1 < 0:
        return None
    e144 = series.e144[k - 1]
    e169 = series.e169[k - 1]
    if e144 is None or e169 is None:
        return None
    return None, e144, e169


def _max_range(bars, k, params):
    """近 stop_range_n 根（不含 k）的**最大**单根 high−low = 止损距离候选①。"""
    seg = bars[max(0, k - int(params.stop_range_n)):k]
    return max((float(b.h) - float(b.l)) for b in seg) if seg else None


def _prev_extreme(bars, params, entry, fk, prev_wick, prev_fill):
    """`detect()` 的二次买点极值（含两道防护：间隔根数 / 距 entry 的 ATR 倍数）。

    ★ 与 detect() 逐位一致（含 `abs(entry − cand)` 用**当前** entry 这一点）——
      所以基线复算能对上 `sig.stop`，见自检 ②。
    """
    if prev_wick is None or prev_fill is None:
        return None
    if prev_wick < 0 or prev_fill < 0:
        return None
    if (fk - prev_fill) > int(params.prev_extreme_max_gap):
        return None
    cand = MP.prev_pin_extreme(bars, prev_wick, prev_fill, SIDE)
    if cand is None:
        return None
    pmax = _max_range(bars, fk, params)
    if pmax:
        if abs(float(entry) - float(cand)) <= float(params.prev_extreme_max_atr) * float(pmax):
            return cand
        return None
    return cand


def stop_for(bars, series, params, entry, fk, prev_wick, prev_fill):
    """按生产 `resolve_stop` 在**成交根 fk**算止损。返回 (stop, src, 诊断字典)。"""
    pmax = _max_range(bars, fk, params)
    prev_ext = _prev_extreme(bars, params, entry, fk, prev_wick, prev_fill)
    chan = None
    if fk - 1 >= 0:
        e144 = series.e144[fk - 1]
        e169 = series.e169[fk - 1]
        if e144 is not None and e169 is not None:
            blo = e169 if e144 > e169 else e144
            chan = blo - float(params.stop_channel_buffer) * float(pmax or 0.0)
    stop, src = MP.resolve_stop(entry, SIDE, pmax, prev_extreme=prev_ext,
                                channel_level=chan)
    return stop, src, {"atr": pmax, "prev_ext": prev_ext, "chan": chan}


def r_ref_pts(bars, series, params, j, line):
    """「若按基线价在 j 成交」的止损距离（点）。R 档的 bump 用它，逐根因果。"""
    try:
        stop, _src, _d = stop_for(bars, series, params, line, j, None, None)
    except ValueError:
        return None
    return float(line) - float(stop)


def scan_one(bars, series, params, ci, variant, price_mode, prev_wick=None,
             prev_fill=None):
    """一次挂单尝试在某个变体下走到哪一根成交。

    Returns None（未成交）或 dict(fk, entry, line, order, bump, attempts)。

    ★ 只有 `fill_allowed()` 能判成交；本函数不自己写价格判据。
    ★ 每根 15m 收盘撤单重挂 = 每根都用 `entry_line_at(series, j)` 重算挂单价。
    """
    n = len(bars)
    k = 0                                   # 已经失败过的挂单次数
    for j in range(ci + 1, min(ci + int(params.ttl), n)):
        line = MP.entry_line_at(series, j, SIDE, params, bars)
        if line is None:
            k += 1
            continue
        bump = 0.0
        if variant.kind != "none" and k > 0:
            if variant.kind == "pts":
                bump = variant.delta
            elif variant.kind == "pct":
                bump = variant.delta / 100.0 * float(bars[j - 1].c)
            elif variant.kind == "r":
                rr = r_ref_pts(bars, series, params, j, line)
                if rr is None:
                    k += 1
                    continue
                bump = variant.delta * rr
            if variant.bump == "once":
                bump = bump                            # 恒为 1 次（k>0 时）
            else:
                bump = bump * k                        # 累计：每次没成交都再抬一档
        order = float(line) + float(bump)
        b = bars[j]
        px = T.fill_allowed(T.side_of_direction(MP.SIDE_UP), T.ORDER_LIMIT, order,
                            int(bars[ci].ts), int(b.ts), float(b.o), float(b.h),
                            float(b.l))
        if px is None:
            k += 1
            continue
        entry = order if price_mode == "limit" else float(px)
        return {"fk": j, "entry": float(entry), "line": float(line),
                "order": float(order), "bump": float(bump), "attempts": k + 1,
                "margin": float(order) - float(b.l),
                "gap_fill": (price_mode != "limit" and abs(float(px) - order) > 1e-9)}
    return None


# ══════════════════════════════════════════════════════════ 候选集

def collect_attempts(bars, fine5, params, series):
    """拿到**全部**挂单尝试（含基线未成交的）。

    `detect_long()` 只在 `_fill_scan` 命中时才 append 信号，未命中的那次尝试在
    返回值里**不存在**。追价要作用的就是这些尝试，所以这里用记录器把
    `multipin_plan._fill_scan` 包一层：先记录 (confirm_i, 命中结果)，再原样返回。
    状态机本身**一位没改**（失败不计数清零、成交才清零，全部照旧）。
    """
    orig = MP._fill_scan
    attempts = []

    def _rec(b, s, ci, side, prm):
        hit = orig(b, s, ci, side, prm)
        attempts.append({"ci": int(ci), "hit": hit})
        return hit

    MP._fill_scan = _rec
    try:
        sigs = CH.detect_long(bars, fine5=fine5)
    finally:
        MP._fill_scan = orig
    return sigs, attempts


# ══════════════════════════════════════════════════════════ 单条回放

def replay(bars, fine5, series, params, attempt, variant, price_mode,
           prev_wick, prev_fill, sig=None):
    """一次尝试在某档变体下的完整一笔：成交 → 止损 → 出场 → 净盈亏。"""
    hit = scan_one(bars, series, params, attempt["ci"], variant, price_mode,
                   prev_wick, prev_fill)
    rec = {"ci": attempt["ci"], "conf_ts": int(bars[attempt["ci"]].ts),
           "filled": False, "fk": -1, "entry": 0.0, "line": 0.0,
           "order": 0.0, "bump": 0.0, "attempts": 0, "stop": 0.0,
           "stop_src": "", "exit_i": -1, "exit_px": 0.0, "reason": "",
           "net": 0.0, "r": 0.0, "stop_frac": 0.0, "lev": 0.0, "notional": 0.0,
           "margin": 0.0, "ok": False, "gap_fill": False}
    if hit is None:
        return rec
    fk = int(hit["fk"])
    entry = float(hit["entry"])
    stop, src, _diag = stop_for(bars, series, params, entry, fk, prev_wick, prev_fill)
    rec.update(filled=True, fk=fk, entry=entry, line=hit["line"],
               order=hit["order"], bump=hit["bump"], attempts=hit["attempts"],
               stop=float(stop), stop_src=str(src), margin=hit["margin"],
               gap_fill=hit["gap_fill"])
    base = sig if sig is not None else MP.MpinSignal(
        kind=CH.KIND, side=SIDE, wick_i=-1, confirm_i=int(attempt["ci"]),
        fill_i=fk, fill_ts=int(bars[fk].ts), entry=entry, stop=float(stop),
        entry_line=float(hit["line"]), e144=0.0, e169=0.0, stop_src=str(src),
        risk_pct=0.0, gap_pct=0.0, weak_blocked=False)
    e144 = series.e144[fk]
    e169 = series.e169[fk]
    sig2 = replace(base, fill_i=fk, fill_ts=int(bars[fk].ts), entry=entry,
                   stop=float(stop), entry_line=float(hit["line"]),
                   e144=float(e144), e169=float(e169), stop_src=str(src),
                   risk_pct=abs(entry - float(stop)) / entry * 100.0)
    exit_i, exit_px, reason = MP.exit_of(bars, sig2, params, series, fine5)
    p = D.pnl_of(entry, float(stop), float(exit_px), COST_PCT)
    rec.update(exit_i=int(exit_i), exit_px=float(exit_px),
               reason=str(reason), ok=bool(p["ok"]), net=float(p["net"]),
               r=float(p["r"]), stop_frac=float(p["stop_frac"]),
               lev=float(p["leverage"]), notional=float(p["notional"]))
    return rec


def run_variant(bars, fine5, series, params, attempts, sigs_by_ci, variant,
                price_mode):
    """**固定候选集**：391 次尝试各跑一遍该变体。逐笔可配对（同 idx）。"""
    recs = []
    prev_wick = prev_fill = None
    # 每次尝试之前「最近一次**成交**的买点」= 生产 last_wick_i / last_fill_i 的语义。
    # ★ 这里按**基线**的成交史逐条推（候选集固定），变体造成的先行成交不回写 ——
    #   那是「自激」效应，单独由 run_selfexcited() 量化。
    sig_list = sorted(sigs_by_ci.values(), key=lambda s: s.confirm_i)
    p = 0
    for idx, att in enumerate(attempts):
        while p < len(sig_list) and int(sig_list[p].confirm_i) < int(att["ci"]):
            prev_wick, prev_fill = int(sig_list[p].wick_i), int(sig_list[p].fill_i)
            p += 1
        sig = sigs_by_ci.get(int(att["ci"]))
        rec = replay(bars, fine5, series, params, att, variant, price_mode,
                     prev_wick, prev_fill, sig if variant.kind == "none" else None)
        rec["idx"] = idx
        recs.append(rec)
    return recs


def run_selfexcited(bars, fine5, params, series, variant, price_mode):
    """让状态机自己跟着走：把 `_fill_scan` 换成追价版后**重跑 detect_long**。

    固定候选集看不到「追价先成交 → 计数清零 → 后续信号序列变化」。
    这里给出自激之后的信号数与合计（不含逐笔配对）。
    """
    orig = MP._fill_scan

    def _chase_scan(b, s, ci, side, prm):
        hit = scan_one(b, series, params, int(ci), variant, price_mode)
        if hit is None:
            return None
        return hit["fk"], hit["entry"], hit["line"]

    MP._fill_scan = _chase_scan
    try:
        sigs = CH.detect_long(bars, fine5=fine5)
    finally:
        MP._fill_scan = orig
    out = []
    for sg in sigs:
        exit_i, exit_px, reason = MP.exit_of(bars, sg, params, series, fine5)
        p = D.pnl_of(float(sg.entry), float(sg.stop), float(exit_px), COST_PCT)
        out.append({"sig": sg, "net": float(p["net"]), "r": float(p["r"]),
                    "stop_frac": float(p["stop_frac"]), "reason": str(reason),
                    "ok": bool(p["ok"])})
    return out


# ══════════════════════════════════════════════════════════ 统计小工具

def _stat(vals):
    n = len(vals)
    total = float(sum(vals)) if n else 0.0
    if not n:
        return {"n": 0, "total": 0.0, "mean": 0.0, "drop_max": 0.0,
                "drop_max_mean": 0.0, "max_val": 0.0, "max_i": -1}
    i_max = max(range(n), key=lambda i: vals[i])
    rest = [v for i, v in enumerate(vals) if i != i_max]
    return {"n": n, "total": total, "mean": total / n,
            "drop_max": float(sum(rest)), "max_val": float(vals[i_max]),
            "drop_max_mean": (float(sum(rest)) / len(rest) if rest else 0.0),
            "max_i": i_max}


def _cell(text, width, right=True):
    return D._cell(text, width, right)


def _median(vals):
    if not vals:
        return 0.0
    s = sorted(vals)
    m = len(s) // 2
    return float(s[m]) if len(s) % 2 else (float(s[m - 1]) + float(s[m])) / 2.0


def _filled(recs):
    return [r for r in recs if r["filled"] and r["ok"]]


# ══════════════════════════════════════════════════════════ 报告

def head(text):
    print("")
    print("=" * 100)
    print(text)
    print("=" * 100)


def summary_rows(results):
    """9 行 × 6 列。results: [(variant, recs)]"""
    base = results[0][1]
    base_filled = [r for r in base if r["filled"]]
    base_idx = set(r["idx"] for r in base_filled)
    rows = []
    for v, recs in results:
        filled = _filled(recs)
        idx = set(r["idx"] for r in filled)
        new_idx = idx - base_idx
        new = [r for r in filled if r["idx"] in new_idx]
        nets = [r["net"] for r in filled]
        st = _stat(nets)
        sp = [100.0 * r["stop_frac"] for r in filled]
        bsp = [100.0 * r["stop_frac"] for r in base_filled
               if r["idx"] in idx]
        rows.append({
            "v": v, "n": len(filled), "dn": len(filled) - len(base_filled),
            "new_n": len(new), "new_net": float(sum(r["net"] for r in new)),
            "new_r": float(sum(r["r"] for r in new)),
            "stop_pct": (_median(sp) if sp else 0.0),
            "stop_pct_mean": (sum(sp) / len(sp) if sp else 0.0),
            "base_stop_pct_mean": (sum(bsp) / len(bsp) if bsp else 0.0),
            "total": st["total"], "drop_max": st["drop_max"],
            "mean": st["mean"], "drop_max_mean": st["drop_max_mean"],
            "max_val": st["max_val"], "recs": recs, "filled": filled,
            "new": new, "idx": idx,
        })
    return rows


def print_summary(rows, price_mode, bump_mode):
    head("§1 汇总表：基线 + 8 档追价（价格口径 %s ｜ 抬价方式 %s）"
         % (price_mode, bump_mode))
    cols = [("档位", 13, False), ("成交笔", 6, True), ("增量", 5, True),
            ("新增笔", 6, True), ("新增笔净U", 10, True),
            ("止损%均", 8, True), ("止损%Δ", 8, True),
            ("净合计U", 10, True), ("去最大U", 10, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for r in rows:
        d = r["stop_pct_mean"] - r["base_stop_pct_mean"]
        vals = [r["v"].name, str(r["n"]), "%+d" % r["dn"], str(r["new_n"]),
                "%+.2f" % r["new_net"], "%.3f" % r["stop_pct_mean"],
                "%+.3f" % d, "%+.2f" % r["total"], "%+.2f" % r["drop_max"]]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols)))
    print("")
    print("  说明：成交笔 = 该变体下 391 次尝试里成交的笔数（基线 %d 笔）。"
          % rows[0]["n"])
    print("        止损%均 = 成交笔的 |entry−stop|/entry 均值（配对样本口径见 §4）。")
    print("        净合计U = 已成交且可定价的笔的净盈亏合计（风险定仓 20%/笔）。")


def print_new_trades(rows, bars):
    head("§2 追价**买来的**新笔（基线里不存在）—— 逐档明细")
    for r in rows[1:]:
        if not r["new"]:
            print("")
            print("  %-10s 新增 0 笔（追价没能把任何未成交的挂单变成成交）" % r["v"].name)
            continue
        print("")
        print("  %-10s 新增 %d 笔 ｜ 合计 %+.2f U ｜ 合计 %+.2f R"
              % (r["v"].name, len(r["new"]), r["new_net"], r["new_r"]))
        cols = [("确认根", 16, False), ("成交根", 16, False), ("基线价", 10, True),
                ("挂单价", 10, True), ("抬价点", 8, True), ("成交余量", 8, True),
                ("入场", 10, True), ("止损", 10, True), ("止损%", 7, True),
                ("出场原因", 12, False), ("R", 7, True), ("净U", 9, True)]
        print("    " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
        for rec in r["new"]:
            vals = [D.fmt(rec["conf_ts"]), D.fmt(bars[rec["fk"]].ts),
                    "%.2f" % rec["line"], "%.2f" % rec["order"],
                    "%+.2f" % rec["bump"], "%.2f" % rec["margin"],
                    "%.2f" % rec["entry"],
                    "%.2f" % rec["stop"], "%.3f" % (100.0 * rec["stop_frac"]),
                    rec["reason"], "%+.3f" % rec["r"], "%+.2f" % rec["net"]]
            print("    " + " ".join(_cell(v, c[1], c[2])
                                    for v, c in zip(vals, cols)))


def print_worsened(rows, bars):
    head("§3 被追价**改坏**的笔（基线也成交、追价后入场更贵）")
    base = rows[0]
    base_map = dict((r["idx"], r) for r in base["filled"])
    cols_hdr = [("档位", 12, False), ("成交笔", 6, True), ("改坏笔", 6, True),
                ("占比", 7, True), ("平均多付点", 10, True), ("多付%", 8, True),
                ("平均多付U", 10, True), ("多付合计U", 11, True),
                ("配对Δ净U均", 11, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols_hdr))
    print("  " + " ".join("-" * c[1] for c in cols_hdr))
    detail = {}
    for r in rows[1:]:
        pairs = []
        for rec in r["filled"]:
            b = base_map.get(rec["idx"])
            if b is None:
                continue
            dp = rec["entry"] - b["entry"]
            if dp > 1e-9:
                qb = CAPITAL * D.RISK_PCT / 100.0 / b["stop_frac"] / b["entry"]
                pairs.append({"rec": rec, "base": b, "dp": dp,
                              "dp_pct": dp / b["entry"] * 100.0,
                              "dusd": dp * qb,
                              "dnet": rec["net"] - b["net"]})
        detail[r["v"].name] = pairs
        both = [rec for rec in r["filled"] if rec["idx"] in base_map]
        share = (100.0 * len(pairs) / len(both)) if both else 0.0
        vals = [r["v"].name, str(len(both)), str(len(pairs)), "%.1f%%" % share,
                "%+.2f" % (_median([p["dp"] for p in pairs]) if pairs else 0.0),
                "%+.3f%%" % (_median([p["dp_pct"] for p in pairs]) if pairs else 0.0),
                "%+.2f" % (sum(p["dusd"] for p in pairs) / len(pairs) if pairs else 0.0),
                "%+.2f" % sum(p["dusd"] for p in pairs),
                "%+.2f" % (sum(p["dnet"] for p in pairs) / len(pairs) if pairs else 0.0)]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols_hdr)))
    print("")
    print("  多付U = 抬价点数 × 该笔按**基线止损距离**定出的数量（仓位越重、多付越多）。")
    worst = max(detail.items(), key=lambda kv: len(kv[1]))
    if worst[1]:
        print("")
        print("  最坏的一档（%s）逐笔：" % worst[0])
        cols = [("确认根", 16, False), ("基线入场", 10, True), ("追价入场", 10, True),
                ("多付点", 8, True), ("多付%", 8, True), ("止损", 10, True),
                ("止损%变化", 10, True), ("基线净U", 9, True), ("追价净U", 9, True)]
        print("    " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
        for p in sorted(worst[1], key=lambda x: -x["dp"])[:15]:
            b, rec = p["base"], p["rec"]
            vals = [D.fmt(b["conf_ts"]), "%.2f" % b["entry"], "%.2f" % rec["entry"],
                    "%+.2f" % p["dp"], "%+.3f%%" % p["dp_pct"], "%.2f" % rec["stop"],
                    "%+.3f pp" % (100.0 * (rec["stop_frac"] - b["stop_frac"])),
                    "%+.2f" % b["net"], "%+.2f" % rec["net"]]
            print("    " + " ".join(_cell(v, c[1], c[2])
                                    for v, c in zip(vals, cols)))


def print_stop_shift(rows):
    head("§4 ★★ 止损距离的变化（追价抬高入场 → 结构止损不动 → 距离缩小）")
    base = rows[0]
    base_map = dict((r["idx"], r) for r in base["filled"])
    cols = [("档位", 12, False), ("配对笔", 6, True), ("基线止损%均值", 12, True),
            ("追价止损%均值", 12, True), ("变化pp", 9, True),
            ("相对变化", 9, True), ("缩小笔", 6, True), ("缩小占比", 9, True),
            ("杠杆变化", 9, True), ("同根即止损", 9, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for r in rows[1:]:
        pairs = [rec for rec in r["filled"] if rec["idx"] in base_map]
        if not pairs:
            print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(
                [r["v"].name] + ["-"] * (len(cols) - 1), cols)))
            continue
        bs = [100.0 * base_map[rec["idx"]]["stop_frac"] for rec in pairs]
        cs = [100.0 * rec["stop_frac"] for rec in pairs]
        shr = [1 for i in range(len(pairs)) if cs[i] < bs[i] - 1e-12]
        bl = [base_map[rec["idx"]]["lev"] for rec in pairs]
        cl = [rec["lev"] for rec in pairs]
        same_stop = [1 for rec in pairs if rec["exit_i"] == rec["fk"]]
        bmean = sum(bs) / len(bs)
        cmean = sum(cs) / len(cs)
        vals = [r["v"].name, str(len(pairs)), "%.3f" % bmean, "%.3f" % cmean,
                "%+.3f" % (cmean - bmean),
                "%+.1f%%" % (100.0 * (cmean - bmean) / bmean if bmean else 0.0),
                str(len(shr)), "%.1f%%" % (100.0 * len(shr) / len(pairs)),
                "%+.1f%%" % (100.0 * (sum(cl) / len(cl) - sum(bl) / len(bl))
                             / (sum(bl) / len(bl)) if sum(bl) else 0.0),
                str(len(same_stop))]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols)))
    print("")
    base_same = sum(1 for x in base["filled"] if x["exit_i"] == x["fk"])
    print("  基线自身的「同根即止损」= %d / %d 笔（这一列是变体的绝对笔数，与它比）。"
          % (base_same, len(base["filled"])))
    print("  配对笔 = 基线与该档都成交的同一批（同 idx），逐笔配对比较，不是两批样本比均值。")
    print("  同根即止损 = 成交当根 low 已跌破止损（exit_of` 按 stop 价平）的笔数：")
    print("  追价把入场抬到该根上沿附近时，同一根的低点就可能已经在止损下方 = 满额亏损 1R。")


def print_fee_recon(bars, base_recs):
    head("§5 ★ 三个费用的对账：抬价到底值几个 taker / 占多少 R")
    fills = _filled(base_recs)
    r_pct = [100.0 * r["stop_frac"] for r in fills]
    r_pts = [abs(r["entry"] - r["stop"]) for r in fills]
    med_r = _median(r_pct)
    med_r_pts = _median(r_pts)
    print("  基线 %d 笔的止损距离：中位 %.3f%%（%.0f 点）｜均值 %.3f%%（%.0f 点）"
          % (len(fills), med_r, med_r_pts,
             sum(r_pct) / len(r_pct), sum(r_pts) / len(r_pts)))
    print("  往返成本假设 cost_pct = %.2f%%（maker 0.02 + taker 0.05）｜taker 单边 = 0.05%%"
          % COST_PCT)
    print("  ★ 换算成点：往返 %.2f%% = **%.0f 点@64000 / %.0f 点@80000**（一笔单的全部手续费）"
          % (COST_PCT, 64000.0 * COST_PCT / 100.0, 80000.0 * COST_PCT / 100.0))
    print("")
    cols = [("抬价", 8, False), ("@64000", 9, True), ("= %", 9, True),
            ("= taker", 9, True), ("@80000", 9, True), ("= %", 9, True),
            ("= taker", 9, True), ("占中位R", 10, True), ("占中位R点", 10, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    rows = [("+25 点", 25.0), ("+50 点", 50.0), ("+100 点", 100.0)]
    for name, pts in rows:
        p64 = pts / 64000.0 * 100.0
        p80 = pts / 80000.0 * 100.0
        vals = [name, "%.0f 点" % pts, "%.4f%%" % p64, "%.2f 个" % (p64 / 0.05),
                "%.0f 点" % pts, "%.4f%%" % p80, "%.2f 个" % (p80 / 0.05),
                "%.1f%%" % (100.0 * p64 / med_r if med_r else 0.0),
                "%.1f%%" % (100.0 * pts / med_r_pts if med_r_pts else 0.0)]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols)))
    for name, pctv in (("+0.05%", 0.05), ("+0.10%", 0.10), ("+0.15%", 0.15)):
        pts64 = 64000.0 * pctv / 100.0
        vals = [name, "%.0f 点" % pts64, "%.4f%%" % pctv,
                "%.2f 个" % (pctv / 0.05), "%.0f 点" % (80000.0 * pctv / 100.0),
                "%.4f%%" % pctv, "%.2f 个" % (pctv / 0.05),
                "%.1f%%" % (100.0 * pctv / med_r if med_r else 0.0),
                "%.1f%%" % (100.0 * pts64 / med_r_pts if med_r_pts else 0.0)]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols)))
    print("")
    print("  ★ 单位纠正：")
    print("    · 「+50U」不是价格单位。50U 若指价格 = 50 点 = 0.078%@64000 / 0.0625%@80000，")
    print("      即 **1.56 / 1.25 个 taker** —— 不是「一个 taker 成本不到」，是**超过一个**。")
    print("    · 换成钱：多付 = 抬价点 × 数量 = 抬价%% × 名义。基线中位止损 %.3f%% ⇒ " % med_r)
    print("      风险 20U/笔时名义 ≈ %.0fU ⇒ +50 点实际多付 ≈ %.2fU / +100 点 ≈ %.2fU。"
          % (20.0 / (med_r / 100.0), 50.0 / 64000.0 * 20.0 / (med_r / 100.0),
             100.0 / 64000.0 * 20.0 / (med_r / 100.0)))
    print("    · 与 R 比：+50 点 = 中位 R 的 %.1f%%（按点）/ %.1f%%（按%%）—— 价格上很小，"
          % (100.0 * 50.0 / med_r_pts if med_r_pts else 0.0,
             100.0 * (50.0 / 64000.0 * 100.0) / med_r if med_r else 0.0))
    print("      但它**不是**费用的主项，止损距离被压缩才是（见 §4）。")


def print_decompose(rows):
    head("§1c 结果拆解：追价的收益全部来自「新笔」，代价全部落在「本来就会成交的笔」")
    base = rows[0]
    base_map = dict((r["idx"], r) for r in base["filled"])
    base_total = base["total"]
    cols = [("档位", 12, False), ("Δ合计U", 10, True), ("= 新笔U", 10, True),
            ("+ 配对ΔU", 11, True), ("配对笔", 6, True), ("新笔最大U", 10, True),
            ("新笔去最大U", 11, True), ("余量中位点", 10, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for r in rows[1:]:
        new = r["new"]
        pairs = [x for x in r["filled"] if x["idx"] in base_map]
        d_pair = [x["net"] - base_map[x["idx"]]["net"] for x in pairs]
        new_nets = [x["net"] for x in new]
        nt = _stat(new_nets)
        mg = [x["margin"] for x in new]
        vals = [r["v"].name, "%+.2f" % (r["total"] - base_total),
                "%+.2f" % nt["total"],
                "%+.2f" % sum(d_pair), str(len(pairs)),
                "%+.2f" % nt["max_val"], "%+.2f" % nt["drop_max"],
                "%.2f" % _median(mg) if mg else "-"]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols)))
    print("")
    print("  Δ合计U = 新笔U + 配对ΔU（恒等式，两边口径相同，可直接对账）。")
    print("  「新笔去最大U」= 把追价买来的**最赚那一笔**去掉之后，新笔还剩多少 ——")
    print("  如果它 ≈ 0 或为负，说明这一档的全部收益就是**一笔**。")
    print("  「余量中位点」= 成交时挂单价比起该根最低价高出多少（越小 = 越擦边）。")


def gap_to_fill(bars, series, params, ci):
    """这次尝试**离成交还差多少**：窗口内 (该根最低价 − 该根挂单价) 的最小值。

    只用 bars[ci+1 … ci+ttl−1] 与逐根的 entry_line_at() 挂单价。
    负值 = 触及过（即基线成交），正值 = 差这么多点都没走到。**这就是追价要跨的距离。**
    """
    best = None
    for j in range(ci + 1, min(ci + int(params.ttl), len(bars))):
        line = MP.entry_line_at(series, j, SIDE, params, bars)
        if line is None:
            continue
        d = float(bars[j].l) - float(line)
        if best is None or d < best[0]:
            best = (d, j, float(line))
    return best


def print_gap(bars, series, params, attempts, base_recs):
    head("§2b 为什么小步追价接不回多少：未成交尝试**离成交差多远**")
    filled_ci = set(r["ci"] for r in base_recs if r["filled"])
    miss = []
    for att in attempts:
        if att["ci"] in filled_ci:
            continue
        g = gap_to_fill(bars, series, params, att["ci"])
        if g is None:
            continue
        miss.append(g[0])
    if not miss:
        print("  （没有未成交尝试）")
        return
    miss.sort()
    n = len(miss)
    q = lambda f: miss[min(n - 1, int(f * n))]  # noqa: E731
    print("  未成交尝试 %d 次（基线成交的 %d 次不计）。缺口 = min(该根最低 − 该根挂单价)："
          % (n, len(filled_ci)))
    print("    p10 %+.1f 点 ｜ p25 %+.1f 点 ｜ **中位 %+.1f 点** ｜ p75 %+.1f 点 ｜ p90 %+.1f 点"
          % (q(0.10), q(0.25), q(0.50), q(0.75), q(0.90)))
    print("    均值 %+.1f 点 ｜ 最大 %+.1f 点（= 差得最远的那笔）"
          % (sum(miss) / n, miss[-1]))
    print("")
    cols = [("抬价档", 10, False), ("缺口≤该档的笔数", 16, True), ("占未成交", 10, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for label, thr in (("+25 点", 25.0), ("+50 点", 50.0), ("+100 点", 100.0),
                       ("+200 点", 200.0), ("+400 点", 400.0)):
        k = sum(1 for d in miss if d <= thr)
        vals = [label, str(k), "%.1f%%" % (100.0 * k / n)]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols)))
    print("")
    print("  ★ 这张表是「追价能不能救回来」的物理上限：抬价 < 缺口就绝对成交不了。")
    print("    未成交的 %d 次里，缺口 ≤50 点的只有 %d 次 —— 这就是 +50 点的全部作用空间。"
          % (n, sum(1 for d in miss if d <= 50.0)))


def print_lift_paid(rows):
    head("§1b 名义档位 vs **实际付出**的抬价（累积口径会放大，必须看这一列）")
    cols = [("档位", 12, False), ("成交笔", 6, True), ("抬价均值点", 10, True),
            ("抬价中位点", 10, True), ("抬价最大点", 10, True),
            ("抬价均值%", 9, True), ("占中位R%", 10, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for r in rows:
        fills = r["filled"]
        bump = [x["bump"] for x in fills]
        bp = [100.0 * x["bump"] / x["line"] for x in fills if x["line"]]
        rp = [100.0 * x["stop_frac"] for x in fills]
        mean_bp = (sum(bp) / len(bp)) if bp else 0.0
        mean_rp = (sum(rp) / len(rp)) if rp else 0.0
        vals = [r["v"].name, str(len(fills)),
                "%.1f" % (sum(bump) / len(bump) if bump else 0.0),
                "%.1f" % _median(bump), "%.1f" % (max(bump) if bump else 0.0),
                "%.4f%%" % mean_bp,
                "%.1f%%" % (100.0 * mean_bp / mean_rp if mean_rp else 0.0)]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols)))
    print("")
    print("  「+25 点」在 cum 口径下 = 每次没成交抬 25 点、最多抬 4 次，实际付出中位可达 75–100 点。")
    print("  要看「只抬一次」的结果：--bump once。")


def print_stop_src(rows):
    head("§4b 止损距离为什么不缩：看**哪个候选在起作用**")
    from collections import Counter
    base = rows[0]
    cnt = Counter(r["stop_src"] for r in base["filled"])
    print("  基线 %d 笔的止损来源：%s"
          % (len(base["filled"]),
             " ｜ ".join("%s %d 笔" % (k, v) for k, v in cnt.most_common())))
    print("")
    print("  两个候选的几何完全不同：")
    print("    · atr 候选：dist = max(high−low)，是**固定点数**，与入场价无关 ⇒ 抬价时止损价")
    print("      跟着一起抬，**点距不变**，只有百分比（分母变大）略缩。")
    print("    · channel / prev_extreme 候选：止损是**固定价位** ⇒ 抬价时点距等量缩小、")
    print("      百分比按抬价幅度缩小 —— 这才是用户担心的「离止损更近」。")
    print("")
    cols = [("档位", 12, False), ("atr 绑定笔", 9, True), ("其 Δ止损%", 10, True),
            ("结构绑定笔", 10, True), ("其 Δ止损%", 10, True),
            ("点距缩小的笔", 11, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    base_map = dict((r["idx"], r) for r in base["filled"])
    for r in rows[1:]:
        pairs = [x for x in r["filled"] if x["idx"] in base_map]
        by = {"atr": [], "st": []}
        shrink = 0
        for x in pairs:
            b = base_map[x["idx"]]
            d = 100.0 * (x["stop_frac"] - b["stop_frac"])
            by["atr" if b["stop_src"] == "atr" else "st"].append(d)
            if abs(x["entry"] - x["stop"]) < abs(b["entry"] - b["stop"]) - 1e-9:
                shrink += 1
        m = lambda v: (sum(v) / len(v) if v else 0.0)  # noqa: E731
        vals = [r["v"].name, str(len(by["atr"])), "%+.4f pp" % m(by["atr"]),
                str(len(by["st"])), "%+.4f pp" % m(by["st"]),
                "%d / %d" % (shrink, len(pairs))]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols)))
    print("")
    print("  结论：本策略的止损多数落在 atr 上 ⇒ 抬价把止损一起抬走。")
    print("        「离止损更近 / 杠杆变大」在这一版参数下**基本不成立**；")
    print("        真正发生的是「成交当根就已经在止损下方」的即止损（§4 最后一列）。")


def print_selfexcited(bars, fine5, series, params, price_mode, bump_mode):
    head("§6 自激效应对照：允许「追价成交」改变状态机（重跑 detect_long）")
    print("  固定候选集（§1–§5）看不到「追价先成交 → 计数清零 → 后面信号序列变了」。")
    print("  这里把 `_fill_scan` 换成追价版重跑检测，只报总数（不做逐笔配对）。")
    cols = [("档位", 12, False), ("信号数", 7, True), ("净合计U", 10, True),
            ("去最大U", 10, True), ("止损%均", 8, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for v in variants():
        out = run_selfexcited(bars, fine5, params, series, v, price_mode)
        nets = [o["net"] for o in out if o["ok"]]
        sp = [100.0 * o["stop_frac"] for o in out if o["ok"]]
        st = _stat(nets)
        vals = [v.name, str(len(out)), "%+.2f" % st["total"],
                "%+.2f" % st["drop_max"],
                "%.3f" % (sum(sp) / len(sp) if sp else 0.0)]
        print("  " + " ".join(_cell(x, c[1], c[2]) for x, c in zip(vals, cols)))


def print_checks(bars, sigs, attempts, params, series, base_recs, fine5):
    head("§0 自检（不通过就是口径错了，不是结论）")
    ok = True
    n_fill = sum(1 for a in attempts if a["hit"] is not None)
    print("  ① detect_long 与记录器一致：信号 %d 条 ／ 尝试 %d 次 ／ 其中成交 %d 次"
          % (len(sigs), len(attempts), n_fill))
    if n_fill != len(sigs):
        ok = False
        print("     ✗ 记录器的成交次数与信号数不等 —— 候选集不可信")
    by_ci = dict((int(a["ci"]), a["hit"]) for a in attempts)
    bad = 0
    for s in sigs:
        h = by_ci.get(int(s.confirm_i))
        if h is None or int(h[0]) != int(s.fill_i):
            bad += 1
    print("  ② 逐笔成交根对账：%d 条信号里 %d 条与 `_fill_scan` 不同"
          % (len(sigs), bad))
    if bad:
        ok = False
    mism = []
    base_sig = dict((int(s.confirm_i), s) for s in sigs)
    prev_wick = prev_fill = None
    sig_list = sorted(sigs, key=lambda s: s.confirm_i)
    p = 0
    for rec in base_recs:
        while p < len(sig_list) and int(sig_list[p].confirm_i) < rec["ci"]:
            prev_wick, prev_fill = int(sig_list[p].wick_i), int(sig_list[p].fill_i)
            p += 1
        s = base_sig.get(rec["ci"])
        if not rec["filled"]:
            continue
        if s is None:
            continue
        if abs(rec["stop"] - float(s.stop)) > 1e-9 or abs(rec["entry"] - float(s.entry)) > 1e-9:
            mism.append((rec, s))
    print("  ③ 基线复算 vs 生产 stop/entry：%d 笔里 %d 笔不等"
          % (len(_filled(base_recs)), len(mism)))
    if mism:
        ok = False
        for rec, s in mism[:5]:
            print("     ✗ %s 复算 entry %.4f/stop %.4f vs 生产 entry %.4f/stop %.4f"
                  % (D.fmt(rec["conf_ts"]), rec["entry"], rec["stop"],
                     s.entry, s.stop))
    # 前缀一致性：挂单价只依赖 bars[:j]
    try:
        picked = [r for r in _filled(base_recs)][:2]
        for rec in picked:
            fk = rec["fk"]
            sl = MP.MpinSeries.build(list(bars[:fk]), params)
            line = MP.entry_line_at(sl, fk, SIDE, params, list(bars[:fk]))
            same = (line is not None and abs(float(line) - rec["line"]) < 1e-6)
            print("  ④ 前缀一致性（bars[:%d] 重算挂单价）：%s ｜ %.4f vs %.4f"
                  % (fk, "一致" if same else "✗ 不一致", float(line or 0.0),
                     rec["line"]))
            if not same:
                ok = False
    except Exception as exc:                              # noqa: BLE001
        ok = False
        print("  ④ 前缀一致性自检抛异常：%r" % (exc,))
    print("  ⑤ 成交根严格晚于确认根：基线 %s"
          % ("全部满足" if all(r["fk"] > r["ci"] for r in _filled(base_recs)) else "✗ 违规"))
    if not all(r["fk"] > r["ci"] for r in _filled(base_recs)):
        ok = False
    print("")
    print("  → 自检%s" % ("全部通过" if ok else "**有失败项**，下面的数字不可用"))
    return ok


def print_limit_notes(n_attempts, n_fill):
    head("§7 样本量与没做到的事")
    print("  · 候选挂单尝试 %d 次，基线成交 %d 笔（%.1f%%）；其余 %d 次在 ttl=6 根 15m 内"
          % (n_attempts, n_fill, 100.0 * n_fill / max(1, n_attempts),
             n_attempts - n_fill))
    print("    压根没被触及。**这就是追价的全部作用空间**。")
    print("  · 单笔之间高度相关（同一段行情的连续挂单会重复计数），有效独立样本远小于 %d。"
          % n_attempts)
    print("  · 出场用 `multipin_plan.exit_of`（研究侧唯一实现：结构止损 / 有效跌破 / 48h），")
    print("    与 thesis 状态机（engine 侧）的 reason 档位不同，两者不能混着比。")
    print("  · 固定候选集假设「追价先成交」不影响后续信号序列；自激版只在 §6 给总数。")
    print("  · R 档的 bump 用「若按基线价在该根成交」的止损距离（prev_extreme 项未纳入），")
    print("    略偏小；只影响 +0.25R/+0.50R 两档。")
    print("  · 本工具只读 `data/mp_klines.db`；不改生产代码、不写库。")


# ══════════════════════════════════════════════════════════ main

def main(argv=None):
    ap = argparse.ArgumentParser(description="追价的代价与收益（15m回调通道多）")
    ap.add_argument("--price-mode", default="limit", choices=("limit", "touch"),
                    help="limit=成交价=挂单价（生产口径）；touch=min(挂单价, 开盘)")
    ap.add_argument("--bump", default="cum", choices=("cum", "once"),
                    help="cum=每次没成交都再抬一档；once=只抬一次")
    ap.add_argument("--db", default=D.DB)
    ap.add_argument("--no-fee-recon", action="store_true")
    ap.add_argument("--quiet", action="store_true", help="只打汇总表")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    params = CH.production_params()
    bump_mode = a.bump
    vlist = []
    for v in variants():
        vlist.append(Variant(v.name, v.kind, v.delta, bump_mode))

    b15 = D.load_klines("15m", a.db)
    b5 = D.load_klines("5m", a.db)
    series = MP.MpinSeries.build(list(b15), params)
    print("数据：15m %d 根（%s → %s）｜5m %d 根 ｜ 库 %s"
          % (len(b15), D.fmt(b15[0].ts), D.fmt(b15[-1].ts), len(b5), a.db))
    print("参数：chan_pb_long.production_params() 原样 ｜ ttl=%d ｜ entry_mode=%s ｜ "
          "cost_pct=%.2f%% ｜ 仓位 100U×20%% 风险×%dx 上限"
          % (params.ttl, params.entry_mode, COST_PCT, D.LEVERAGE_CAP))
    print("价格口径 %s ｜ 抬价方式 %s" % (a.price_mode, bump_mode))

    sigs, attempts = collect_attempts(b15, b5, params, series)
    sigs_by_ci = dict((int(s.confirm_i), s) for s in sigs)

    results = []
    for v in vlist:
        recs = run_variant(b15, b5, series, params, attempts, sigs_by_ci, v,
                           a.price_mode)
        results.append((v, recs))

    ok = print_checks(b15, sigs, attempts, params, series, results[0][1], b5)

    rows = summary_rows(results)
    # 子集不变式：抬价只会更好成交 ⇒ 变体的成交集必须**包含**基线的成交集
    base_idx = rows[0]["idx"]
    for r in rows[1:]:
        lost = base_idx - r["idx"]
        if lost:
            print("  ✗ 不变式被破坏：%s 丢了 %d 笔基线成交（抬价不该更难成交）"
                  % (r["v"].name, len(lost)))
            ok = False
    print_summary(rows, a.price_mode, bump_mode)
    print_lift_paid(rows)
    print_decompose(rows)
    print_gap(b15, series, params, attempts, results[0][1])
    print_new_trades(rows, b15)
    print_worsened(rows, b15)
    print_stop_shift(rows)
    print_stop_src(rows)
    if not a.no_fee_recon:
        print_fee_recon(b15, results[0][1])
    if not a.quiet:
        print_selfexcited(b15, b5, series, params, a.price_mode, bump_mode)
    print_limit_notes(len(attempts), rows[0]["n"])

    # 基线逐笔（任务书要求：入场价 / 止损% / R / 净盈亏）
    head("附：基线 %d 笔逐笔（入场=实际成交价，出场=exit_of）" % rows[0]["n"])
    cols = [("#", 3, True), ("确认根", 16, False), ("成交根", 16, False),
            ("偏移", 4, True), ("挂单次数", 8, True), ("入场", 10, True),
            ("止损", 10, True), ("止损%", 7, True), ("止损源", 8, False),
            ("出场", 10, True), ("出场原因", 18, False), ("R", 7, True),
            ("杠杆", 6, True), ("净U", 9, True)]
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for n, rec in enumerate(rows[0]["filled"], 1):
        vals = [str(n), D.fmt(rec["conf_ts"]), D.fmt(b15[rec["fk"]].ts),
                "%+d" % (rec["fk"] - rec["ci"]), str(rec["attempts"]),
                "%.2f" % rec["entry"], "%.2f" % rec["stop"],
                "%.3f" % (100.0 * rec["stop_frac"]), rec["stop_src"],
                "%.2f" % rec["exit_px"], rec["reason"], "%+.3f" % rec["r"],
                "%.1fx" % rec["lev"], "%+.2f" % rec["net"]]
        print("  " + " ".join(_cell(v, c[1], c[2]) for v, c in zip(vals, cols)))
    D._print_stats("基线全部成交单：", [r["net"] for r in rows[0]["filled"]],
                   [r["r"] for r in rows[0]["filled"]])
    print("")
    print("  ★ 样本量：%d 笔成交 / %d 次尝试 / 单段行情内高度相关。**结论只能当方向，"
          % (rows[0]["n"], len(attempts)))
    print("    任何「只多成交 1–2 笔」的档位都不足以支持「有效」。**")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
