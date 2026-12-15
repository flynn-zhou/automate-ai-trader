# -*- coding: utf-8 -*-
"""「15m回调通道多」**全样本**重算（2026-12-15，成交锚点前视修复之后）。

一条命令把 55/47 条信号按**生产口径**跑完整条链，给出逐笔盈亏与汇总：

    信号（detect_long，口径由 --caliber 决定）
      -> 计划（与 plan_source._chan_pb_plans 同字段）
      -> pending 落库 -> thesis.step 逐根推进（5m 窗口 + engine 的通道取值回调）
      -> 成交 / 未成交 / 失效 -> chan_* 出场 -> 生产口径盈亏

## 两种口径（--caliber）

    new（默认）= **现役代码**：_fill_scan 从 ci + 1 起扫，判据是
                 thesis.fill_allowed()。这是修复后的口径。
    old        = **修复前**口径复现：本地复刻 range(ci, ...) 的旧 _fill_scan
                 （只用于与 29 条样本的历史数字对照，不是生产路径）。
    both       = 两种都跑（报告用）。

## 为什么用 thesis 而不是 multipin_plan.exit_of

出场分布要的是**产品侧那四条 reason**（结构止损 / chan_break_low_stop /
chan_effective_break / chan_time_horizon），它们只存在于 thesis.py。
研究侧 exit_of() 只给 stop/chan/horizon 三值，档位不同、不能混着比。
所以这里逐根调 thesis.step()（生产入口），与 tools/drill_chan_pb_1215.py
的 stage3_fill 同一套编排。

★ 本脚本**不改被测代码**（old 口径用 monkeypatch，跑完还原）。
★ 盈亏口径与 drill_chan_pb_1215.pnl_of **同一个函数**（capital=100U /
  risk=20% / cap=90x / 往返 0.07%，sizing.resolve_leverage，allow_shrink=True）。

用法：
    python tools/diag_chan_pb_full_1215.py                 # new 口径
    python tools/diag_chan_pb_full_1215.py --caliber both   # 与 old 对照
"""
from __future__ import annotations

import argparse
import bisect
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import drill_chan_pb_1215 as D                                       # noqa: E402

from ai_trader.trading import chan_pb_long as CH                     # noqa: E402
from ai_trader.trading import multipin_plan as MP                    # noqa: E402
from ai_trader.trading import pending_plan as P                      # noqa: E402
from ai_trader.trading import pending_thesis_store as PTS            # noqa: E402
from ai_trader.trading import plan_source as PS                      # noqa: E402
from ai_trader.trading import thesis as T                            # noqa: E402
from ai_trader.trading.engine import DecisionEngine                  # noqa: E402

BAR_MS = D.BAR_MS
SUB_WINDOW = D.SUB_WINDOW
MAX_BARS = D.MAX_BARS
COST_PCT = float(CH.production_params().cost_pct)


# ============================================== 旧口径复现（对照用）

def _fill_scan_old(bars, series, ci, side, params, armed_ts=None):
    """**修复前**的 _fill_scan，逐字复刻（range(ci, ...) + 自写 min/max）。

    ★ 2026-12-15：签名加上 `armed_ts=None`（忽略它）。生产侧现在会显式传这个
      锚点（确认那根 5m 的开盘），而本副本的判据是「自写 min/max、没有锚点闸」——
      这正是它与生产唯一的差别，所以**收下但不用**，不是悄悄用一半。

    ★ 只用于「与修复前 29 条的历史数字对照」。它不是生产路径 ——
      见 tests/test_fill_anchor_pair_1215.py 的 AST 不变量
      （multipin_plan.py 里 _fill_scan 的扫描起点必须 > ci）。
    """
    n = len(bars)
    for j in range(ci, min(ci + params.ttl, n)):
        line = MP.entry_line_at(series, j, side, params, bars)
        if line is None:
            continue
        if params.require_valid_buy_point and str(params.entry_mode) == "ema144":
            pe144 = series.e144[j - 1] if j - 1 >= 0 else None
            pe169 = series.e169[j - 1] if j - 1 >= 0 else None
            if pe144 is None or pe169 is None:
                continue
            blo = pe169 if pe144 > pe169 else pe144
            bhi = pe144 if pe144 > pe169 else pe169
            if side == MP.SIDE_UP and line < blo:
                continue
            if side == MP.SIDE_DOWN and line > bhi:
                continue
        b = bars[j]
        if side == MP.SIDE_UP and b.l <= line:
            return j, (line if params.fill_at_limit_price
                       else min(b.o, line)), line
        if side == MP.SIDE_DOWN and b.h >= line:
            return j, (line if params.fill_at_limit_price
                       else max(b.o, line)), line
    return None


def detect_sigs(b15, b5, caliber):
    """按口径取信号。old 口径额外按「成交根 == 确认根」过滤（= 修复前的生产样本）。"""
    orig = MP._fill_scan
    try:
        if caliber == "old":
            MP._fill_scan = _fill_scan_old
        sigs = CH.detect_long(b15, fine5=b5)
    finally:
        MP._fill_scan = orig
    if caliber == "old":
        sigs = [s for s in sigs if int(s.fill_i) == int(s.confirm_i)]
    return sigs


# ============================================== 单条全生命周期

def replay_one(b15, b5, t5, sig, params, tmpdir):
    """一条信号的完整生命周期。返回 record dict（不抛异常，失败进 rec）。"""
    ci = int(sig.confirm_i)
    prm = CH.production_params()
    rec = {"at": D.fmt(b15[ci].ts), "ci": ci, "off": int(sig.fill_i) - ci,
           "plan_px": float(sig.entry), "stop_px": float(sig.stop),
           "fill_px": 0.0, "fill_ts": 0, "fill_15m": 0, "exit_px": 0.0,
           "exit_ts": 0, "reason": "", "outcome": "", "held": 0, "state": ""}
    # ---- 计划：与 plan_source._chan_pb_plans 同字段（不重复发明口径）
    plan = P.Plan(
        kind=CH.KIND, direction=P.UP, order_type=T.ORDER_LIMIT,
        bar_index=ci, bar_ts=int(b15[ci].ts),
        order_price=float(sig.entry), stop_price=float(sig.stop),
        target_price=0.0, bar_space="15m",
        evidence=sig.evidence({
            "detector": "chan_pb_long.detect_long",
            "invalid_price": round(float(sig.invalid_price), 4),
            "band_lo": round(float(sig.band_lo), 4),
            "band_hi": round(float(sig.band_hi), 4),
            "chan_exit_mode": str(prm.chan_exit_mode),
            "chan_exit_be": str(prm.chan_exit_be),
            "exit_cross_mode": str(prm.exit_cross_mode),
            "break_confirm_bars": int(prm.break_confirm_bars),
            "break_confirm_ms": int(prm.break_confirm_ms),
            "horizon_bars": int(prm.horizon),
            "cost_pct": float(prm.cost_pct),
            "engine_exit_supported": False,
        }),
        claim_ts=int(b15[ci].ts), claim_on_entry=False, family=T.FAMILY_TREND)
    th = P.to_thesis(plan, thesis_id=PS.PlanSource.plan_key(plan), params=params)
    rec["stop_px"] = float(th.stop_price)
    tid = th.thesis_id
    store = PTS.PendingThesisStore(os.path.join(tmpdir, "p.db"))
    try:
        store.add_if_new(PTS.row_of(th, state=T.EXPECTED, next_index=0,
                                    bar_ts=int(plan.bar_ts)))
        end = min(len(b15), ci + MAX_BARS)
        band_fn = DecisionEngine._pending_chan_band_fn(b15[:end])
        broad = plan.bar_ts
        fill = None
        res = None
        for k in range(ci, end):
            prefix = b15[:k + 1]
            row = store.get(tid)
            if row is None:
                rec["outcome"] = "pending 行丢失"
                return rec
            th_k = PTS.thesis_of(row)
            prog = PTS.progress_of(row)
            cur = DecisionEngine._resolve_pending_cursor(prefix, prog, broad)
            prog = dict(prog)
            prog["next_index"] = int(cur["next_index"])
            hi = bisect.bisect_right(t5, int(b15[k].ts) + BAR_MS - 1)
            subs = b5[max(0, hi - SUB_WINDOW):hi]
            res, newp = T.step(th_k, prefix, T.LineBook(), progress=prog,
                               entry_bars=subs, chan_band=band_fn)
            nbt = DecisionEngine._pending_cursor_ts(
                prefix, int(newp["next_index"]), cur["persist_bar_ts"])
            store.upsert_thesis(PTS.row_of(
                th_k, state=newp["state"], next_index=int(newp["next_index"]),
                next_bar_ts=nbt,
                armed_at_bar=newp.get("armed_at_bar"),
                armed_at_sub_ts=newp.get("armed_at_sub_ts"),
                armed_bar_ts=newp.get("armed_bar_ts"),
                armed_ref_close=newp.get("armed_ref_close"),
                fill_bar_ts=int(newp.get("fill_bar_ts") or 0),
                chan_stop_price=float(newp.get("chan_stop_price") or 0.0),
                chan_break_ts=int(newp.get("chan_break_ts") or 0),
                chan_confirm_ts=int(newp.get("chan_confirm_ts") or 0),
                bar_ts=int(b15[k].ts)))
            if fill is None:
                ft = [t for t in res.transitions if t.to_state == T.FILLED]
                if ft:
                    fill = ft[0]
                    store.set_fill(tid, int(newp.get("fill_bar_ts") or 0),
                                   float(ft[0].evidence.get("order_price") or 0.0))
            if res.state in T.TERMINAL_STATES:
                break
        rec["state"] = str(getattr(res, "state", "") or "")
        if fill is not None:
            rec["fill_px"] = float(fill.evidence.get("order_price") or 0.0)
            rec["fill_15m"] = (int(fill.bar_ts) // BAR_MS) * BAR_MS
            rec["fill_ts"] = int(fill.bar_ts)
        # ---- 出场
        closes = [a for a in (res.actions if res is not None else [])
                  if str(getattr(a, "kind", "")) == "close"]
        if closes:
            rec["reason"] = str(closes[0].reason or "")
            rec["exit_px"] = float(closes[0].price)
            term = [t for t in res.transitions
                    if t.to_state in T.TERMINAL_STATES]
            if term:
                rec["exit_ts"] = int(term[-1].bar_ts)
        if rec["fill_px"] > 0:
            rec["outcome"] = rec["reason"] or "成交未出场"
            if rec["exit_ts"] and rec["fill_15m"]:
                rec["held"] = (rec["exit_ts"] - rec["fill_15m"]) // BAR_MS
        else:
            rec["outcome"] = {"EXPIRED": "未成交(挂单过期)",
                              "INVALIDATED": "未成交(预期失效)",
                              "CANCELLED": "未成交(撤单)"}.get(
                                  rec["state"], "未成交(%s)" % (rec["state"] or "?"))
        return rec
    finally:
        try:
            store.close()
        except Exception:
            pass


# ============================================== 报告

def run_caliber(caliber, b15, b5, limit=0):
    t5 = [b.ts for b in b5]
    sigs = detect_sigs(b15, b5, caliber)
    if limit:
        sigs = sigs[:int(limit)]
    tmpdir = tempfile.mkdtemp(prefix="full_%s_" % caliber)
    try:
        _sz, _cfg, _msp, params = D.pending_params(tmpdir)
        recs = []
        for n, s in enumerate(sigs, 1):
            d = os.path.join(tmpdir, "s%03d" % n)
            os.makedirs(d, exist_ok=True)
            rec = replay_one(b15, b5, t5, s, params, d)
            rec["idx"] = n
            recs.append(rec)
            print("  %2d/%d %s 偏移%+d  %-22s 成交 %s @ %.2f -> 出场 %s @ %.2f"
                  % (n, len(sigs), rec["at"], rec["off"], rec["outcome"],
                     D.fmt(rec["fill_ts"]) if rec["fill_px"] else "-",
                     rec["fill_px"] or 0.0,
                     D.fmt(rec["exit_ts"]) if rec["exit_px"] else "-",
                     rec["exit_px"] or 0.0))
        return sigs, recs
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def pnl_list(recs):
    """成交单的 (net, r, rec, p) 列表。未成交没有仓位，**不进**列表。"""
    out = []
    for r in recs:
        if r["fill_px"] > 0 and r["exit_px"] > 0:
            p = D.pnl_of(r["fill_px"], r["stop_px"], r["exit_px"], COST_PCT)
            if p["ok"]:
                out.append((p["net"], p["r"], r, p))
    return out


def report(title, sigs, recs):
    print("")
    print("=" * 78)
    print(title)
    print("=" * 78)
    filled = [r for r in recs if r["fill_px"] > 0]
    print("信号数 %d ｜ 成交 %d ｜ 成交率 %.1f%% ｜ 未成交 %d"
          % (len(recs), len(filled), 100.0 * len(filled) / max(1, len(recs)),
             len(recs) - len(filled)))
    print("")
    print("出场分布：")
    dist = {}
    for r in recs:
        dist[r["outcome"]] = dist.get(r["outcome"], 0) + 1
    for k in sorted(dist, key=lambda x: -dist[x]):
        print("  %-24s %d" % (k, dist[k]))
    print("")
    rows = pnl_list(recs)
    cols = [("#", 3, True), ("确认根", 16, False), ("偏移", 4, True),
            ("成交时刻", 16, False), ("入场", 10, True), ("止损", 10, True),
            ("止损%", 7, True), ("出场", 10, True), ("出场原因", 20, False),
            ("根", 4, True), ("R", 7, True), ("杠杆", 6, True),
            ("名义U", 9, True), ("净盈亏U", 10, True)]
    print("逐笔盈亏（入场 = **实际成交价**；口径见文件头）")
    print("  " + " ".join(D._cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for net, r_val, rec, p in rows:
        vals = [str(rec["idx"]), rec["at"], "%+d" % rec["off"],
                D.fmt(rec["fill_ts"]), "%.2f" % rec["fill_px"],
                "%.2f" % rec["stop_px"], "%.3f" % (100.0 * p["stop_frac"]),
                "%.2f" % rec["exit_px"], rec["reason"], str(rec["held"]),
                "%+.3f" % r_val, "%.1fx" % p["leverage"],
                "%.2f" % p["notional"], "%+.2f" % net]
        print("  " + " ".join(D._cell(v, c[1], c[2])
                              for v, c in zip(vals, cols)))
    print("")
    nets = [x[0] for x in rows]
    rs = [x[1] for x in rows]
    D._print_stats("全部成交单：", nets, rs)
    # ---- 按出场原因分档（报告的「出场分布 + 分项盈亏」用）
    print("")
    print("按出场原因分档：")
    for reason in (T.CHAN_BREAK_STOP_REASON, T.CHAN_BREAK_REASON,
                   T.CHAN_HORIZON_REASON, "stop"):
        sub = [x for x in rows if x[2]["reason"] == reason]
        if not sub:
            print("  %-22s 0 笔" % reason)
            continue
        sn = [x[0] for x in sub]
        sr = [x[1] for x in sub]
        n = len(sn)
        print("  %-22s %2d 笔 ｜ 合计 %+8.2f U ｜ 均值 %+7.2f U ｜ 胜 %d/%d"
              " ｜ 均值 %+0.3f R"
              % (reason, n, sum(sn), sum(sn) / n,
                 sum(1 for v in sn if v > 0), n, sum(sr) / n))
    unf = [r for r in recs if r["fill_px"] <= 0]
    print("  %-22s %2d 笔（没有仓位，金额不记 0）" % ("未成交", len(unf)))
    return nets, rs


def main(argv=None):
    ap = argparse.ArgumentParser(description="「15m回调通道多」全样本重算")
    ap.add_argument("--caliber", default="new", choices=("new", "old", "both"))
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 条（冒烟用）")
    ap.add_argument("--json-out", default="", help="把逐笔记录另存为 json（按口径加后缀）")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print("成本口径：往返 %.2f%%（maker 0.02 + taker 0.05）｜ 本金 %.0fU ｜ "
          "风险 %.0f%% ｜ 杠杆上限 %.0fx"
          % (COST_PCT, D.CAPITAL_USD, D.RISK_PCT, D.LEVERAGE_CAP))
    b15 = D.load_klines("15m")
    b5 = D.load_klines("5m")
    print("15m=%d 5m=%d" % (len(b15), len(b5)))
    out = {}
    for cal in (["new", "old"] if a.caliber == "both" else [a.caliber]):
        label = ("修复后（扫描起点 ci+1，thesis.fill_allowed）" if cal == "new"
                 else "修复前（扫描起点 ci，自写价格判据）")
        print("")
        print("#### 口径 %s ｜ %s" % (cal, label))
        sigs, recs = run_caliber(cal, b15, b5, a.limit)
        nets, rs = report(label, sigs, recs)
        out[cal] = (sigs, recs, nets, rs)
        if a.json_out:
            import json
            with open(a.json_out.replace(".json", "_%s.json" % cal),
                      "w", encoding="utf-8") as f:
                json.dump([{k: v for k, v in r.items()} for r in recs], f,
                          ensure_ascii=False, indent=1)
    if a.caliber == "both":
        print("")
        print("=" * 78)
        print("两口径对照")
        print("=" * 78)
        for cal in ("old", "new"):
            sigs, recs, nets, rs = out[cal]
            n = len(nets)
            total = sum(nets) if nets else 0.0
            print("  %-4s 信号 %d ｜ 成交 %d ｜ 合计 %+.2f U ｜ 均值 %+.2f U"
                  % (cal, len(recs), n, total,
                     (total / n if n else 0.0)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
