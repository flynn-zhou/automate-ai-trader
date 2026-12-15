# -*- coding: utf-8 -*-
"""止损出场之后的**价格轨迹**统计 —— 「跌破通道止损之后，价格到底有没有回来？」

## 这个脚本在回答什么

用户假设：「15m 周期通道附近失效后止损，跌穿到 30m 甚至更大周期可能有机会」。

★ 这个观察有个陷阱，必须先拆掉：
    止损本来就设在「跌破通道」的地方，所以**止损之后价格继续跌是必然的** ——
    那只证明止损设对了，不证明大周期做多有机会。

真正要排除的问题只有一句话：

    **止损出场之后，价格到底有没有回来？**

    · 如果绝大多数「一跌不回头」，大周期上做多就是接飞刀；
    · 如果相当比例在 4~12 小时内回到入场价上方，才谈得上「有机会」。

## 口径（一个字都不自己发明）

· **候选**：`chan_pb_long.detect_long()` 全部信号里 `fill_i == confirm_i` 的 29 条
  —— 与 `plan_source._chan_pb_plans()` 的 `confirm_i == last` + 「成交根必须等于
  确认根」是同一个筛选。其余 26 条（`fill_i > confirm_i`）产单侧直接丢弃，
  不在候选里（这与交接里「26/55 产不出计划」是同一件事）。
· **出场**：**生产口径回放** —— `plan_source.plans()` 产单 → `pending_plan.to_thesis()`
  → `thesis.step()` 逐根推进 → 取 close 动作的 reason / price / 时刻。
  ★ 不用 `multipin_plan.exit_of()`：那是研究口径，两者实测不一致（见文末「发现的问题」）。
· **样本**：出场原因 ∈ {`stop`（结构止损）, `chan_break_low_stop`（破位当根最低价止损）}
  —— 即「止损类出场」。有效跌破（`chan_effective_break`）、48h 熔断
  （`chan_time_horizon`）、未成交都不进样本。
· **t0** = 出场时刻；**P0** = 出场价；**入场价** = 状态机实际成交价（不是计划价）。
· **观察窗口**：从「出场所在那根 15m 的**下一根**」起数 N 根 —— 出场那根里混着
  出场前的价格（尤其 low_stop 的 P0 就是那根的最低价），整根计入会高估回归率。

## 明确的不做

· 不产生任何交易规则、不做择时、**不用未来数据**判断「当时该不该止损」。
  这只是**事后轨迹描述**，用来评估大周期可行性。
· 样本量小（见文末实际笔数），只许看方向，**不许定参数**、不许给精细阈值。

## 防止选择偏差

样本是「**止损出场**的交易」，不是「所有交易」。用它算不了整体期望，
也回答不了「这条策略赚不赚钱」—— 只回答「止损之后价格怎么走」。

## 用法

    python tools/diag_post_stop_trajectory_1215.py
    python tools/diag_post_stop_trajectory_1215.py --cache tools/_post_stop_cache.json

★ 时间一律按 UTC+8 显示；库里存 UTC 毫秒。行情库只读打开，绝不写。
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.settings import SettingsStore                             # noqa: E402
from ai_trader.trading import chan_pb_long as CH                          # noqa: E402
from ai_trader.trading import pending_plan as P                           # noqa: E402
from ai_trader.trading import plan_source as PS                           # noqa: E402
from ai_trader.trading import thesis as T                                 # noqa: E402
from ai_trader.trading.engine import DecisionEngine                       # noqa: E402
from ai_trader.trading.multipin import Bar                                # noqa: E402

DB = os.path.join(ROOT, "data", "mp_klines.db")
SETTINGS_DB = os.path.join(ROOT, "data", "market_settings.db")
LOCAL = dt.timedelta(hours=8)

BAR_MS = 900_000
#: 回放窗口：成交后最多再看多少根 15m（48h 熔断 = 192 根，留余量）
REPLAY_BARS = 260
#: 每步喂给状态机的 5m 尾巴（生产喂的也是滚动缓冲，不是全历史）
SUB_WINDOW = 400
#: 轨迹观察上限 = 48 小时 = 192 根 15m
HORIZON = 192
#: 回归率要看的 N（根 15m）：1h / 2h / 4h / 8h / 24h / 48h
NS = (4, 8, 16, 32, 96, 192)
#: 大周期单根振幅：(名字, 由几根 15m 聚合)
TFS = (("30m", 2), ("1h", 4), ("2h", 8), ("4h", 16))

#: 止损类出场原因。左：结构止损（thesis.py:3030 的 reason="stop"）；
#: 右：破位当根最低价止损（thesis.CHAN_BREAK_STOP_REASON）。
STOP_REASONS = ("stop", T.CHAN_BREAK_STOP_REASON)
STOP_LABEL = {"stop": "结构止损(stop)",
              T.CHAN_BREAK_STOP_REASON: "破位最低价止损"}


# ══════════════════════════════════════════════════════════ 小工具

def fmt(ms):
    """UTC 毫秒 → UTC+8 的「YYYY-MM-DD HH:MM」。"""
    if not ms:
        return "-"
    return (dt.datetime.utcfromtimestamp(int(ms) / 1000.0)
            + LOCAL).strftime("%Y-%m-%d %H:%M")


def _dw(text):
    """显示宽度（CJK 占 2 列），只为了把中文表排齐。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def cell(text, width, right=False):
    s = str(text)
    gap = max(0, width - _dw(s))
    return (" " * gap + s) if right else (s + " " * gap)


def row(cells):
    """cells = [(文本, 宽度, 右对齐?)]"""
    return "  " + " ".join(cell(c[0], c[1], c[2]) for c in cells)


def head(title):
    print("")
    print("=" * 78)
    print(title)
    print("=" * 78)


def median(vals):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    n = len(v)
    m = n // 2
    return v[m] if n % 2 else (v[m - 1] + v[m]) / 2.0


def pctl(vals, q):
    """线性插值分位数（q 用 0~100）。样本少，不做任何平滑。"""
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    if len(v) == 1:
        return v[0]
    pos = (len(v) - 1) * q / 100.0
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(v) - 1)
    frac = pos - lo
    return v[lo] * (1.0 - frac) + v[hi] * frac


# ══════════════════════════════════════════════════════════ 数据

def load_klines(iv):
    """只读打开行情库，读某个周期的全部 K 线（按 open_time 升序）。"""
    uri = "file:%s?mode=ro" % DB.replace("\\", "/")
    con = sqlite3.connect(uri, uri=True)
    try:
        rows = con.execute(
            "select open_time,o,h,l,c,v from klines where interval=?"
            " order by open_time", (iv,)).fetchall()
    finally:
        con.close()
    return [Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                float(r[4]), float(r[5])) for r in rows]


def db_intervals():
    uri = "file:%s?mode=ro" % DB.replace("\\", "/")
    con = sqlite3.connect(uri, uri=True)
    try:
        rows = con.execute(
            "select interval, count(*), min(open_time), max(open_time)"
            " from klines group by interval").fetchall()
    finally:
        con.close()
    return rows


# ══════════════════════════════════════════════════════════ 生产口径回放

def pending_params(tmpdir):
    """复刻 engine._pending_params() 的组装方式（读 settings 库的止损上界）。"""
    local = os.path.join(tmpdir, "market_settings.db")
    shutil.copy2(SETTINGS_DB, local)
    st = SettingsStore(local)
    try:
        sz = st.sizing()
    finally:
        st.close()
    from ai_trader.trading.sizing import SizingConfig, derive
    cfg = SizingConfig(capital=float(sz["sizing.capital"]),
                       risk_pct=float(sz["sizing.risk_pct"]),
                       leverage=float(sz["sizing.leverage"]))
    return P.PendingParams.from_env(
        max_stop_pct=float(derive(cfg).max_stop_distance_pct))


def replay_one(b15, b5, ci, tmpdir):
    """生产口径回放一笔候选：产单 → to_thesis → thesis.step 逐根。

    ★ 与 tools/drill_chan_pb_1215.py 同一条链，区别只有一处：
      这里**不建临时 pending/trade 库**（那些只做记账，不回灌状态机），
      游标在内存里传下去。回放结论与此无关，速度从约 40s/笔降到约 1.5s/笔。

    Returns:
        dict(reason, exit_px, exit_ts, fill_ts, fill_px, plan_px, stop_px,
             state, err)
    """
    out = {"reason": "", "exit_px": 0.0, "exit_ts": 0, "fill_ts": 0,
           "fill_px": 0.0, "plan_px": 0.0, "stop_px": 0.0,
           "state": "", "err": ""}
    ctx = P.PlanContext(bars15=b15[:ci + 1], book=T.LineBook(),
                        bars_5m=b5, windows=[])
    plans, _stats = PS.PlanSource(trade_db="", shadow_db="").plans(ctx=ctx)
    chan = [p for p in plans if p.kind == CH.KIND]
    if len(chan) != 1:
        out["err"] = "本轮产单 %d 条（应为 1）" % len(chan)
        return out
    plan = chan[0]
    out["plan_px"] = float(plan.order_price)
    out["stop_px"] = float(plan.stop_price)
    prm = pending_params(tmpdir)
    tid = PS.PlanSource.plan_key(plan)
    th = P.to_thesis(plan, thesis_id=tid, params=prm)
    end = min(len(b15), ci + REPLAY_BARS)
    band_fn = DecisionEngine._pending_chan_band_fn(b15[:end])
    t5 = [b.ts for b in b5]
    prog = None
    broad = plan.bar_ts
    res = None
    for k in range(ci, end):
        prefix = b15[:k + 1]
        cur = DecisionEngine._resolve_pending_cursor(
            prefix, prog or {"state": T.EXPECTED, "next_index": 0}, broad)
        p2 = dict(prog or {})
        p2["next_index"] = int(cur["next_index"])
        hi = bisect.bisect_right(t5, int(b15[k].ts) + BAR_MS - 1)
        subs = b5[max(0, hi - SUB_WINDOW):hi]
        res, newp = T.step(th, prefix, T.LineBook(), progress=p2,
                           entry_bars=subs, chan_band=band_fn)
        if not out["fill_px"]:
            for t in res.transitions:
                if t.to_state == T.FILLED:
                    out["fill_ts"] = int(t.bar_ts)
                    out["fill_px"] = float(t.evidence.get("order_price") or 0.0)
                    break
        prog = dict(newp)
        if res.state in T.TERMINAL_STATES:
            break
    if res is None:
        out["err"] = "一根都没推进"
        return out
    out["state"] = res.state
    closes = [a for a in res.actions
              if str(getattr(a, "kind", "")) == "close"]
    term = [t for t in res.transitions if t.to_state in T.TERMINAL_STATES]
    if closes:
        out["reason"] = str(closes[0].reason or "")
        out["exit_px"] = float(closes[0].price or 0.0)
    out["exit_ts"] = int(term[-1].bar_ts) if term else 0
    if not out["fill_px"]:
        out["reason"] = ""
    return out


def build_sample(b15, b5):
    """跑全部 29 条候选，返回 (全部结局, 止损类样本)。"""
    sigs = [s for s in CH.detect_long(b15, fine5=b5) if s.fill_i == s.confirm_i]
    tmpdir = tempfile.mkdtemp(prefix="poststop_")
    recs = []
    t0 = time.time()
    try:
        for k, s in enumerate(sigs, 1):
            ci = int(s.confirm_i)
            r = replay_one(b15, b5, ci, tmpdir)
            r.update(idx=k, signal_ts=int(b15[ci].ts), confirm_i=ci,
                     research_entry=float(s.entry),
                     research_stop=float(s.stop),
                     risk_pct=float(s.risk_pct))
            recs.append(r)
            print("  回放 %2d/%d  %s  %-22s 成交 %s @ %-10s 出场 %s @ %-10s"
                  % (k, len(sigs), fmt(r["signal_ts"]),
                     r["reason"] or ("未成交" if not r["err"] else r["err"]),
                     fmt(r["fill_ts"]), "%.2f" % r["fill_px"],
                     fmt(r["exit_ts"]), "%.2f" % r["exit_px"]))
            sys.stdout.flush()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    print("  回放耗时 %.1fs（%d 笔）" % (time.time() - t0, len(sigs)))
    sample = [r for r in recs
              if r["reason"] in STOP_REASONS and r["fill_px"] > 0]
    return recs, sample


# ══════════════════════════════════════════════════════════ 轨迹

def window_after(b15, exit_ts, n=HORIZON):
    """出场之后的 15m 窗口。

    ★ 起点 = **出场所在那根 15m 的下一根**：
      出场发生在 15m 根内部（5m 粒度），那一根的 high/low 里混着**出场之前**的
      价格 —— 尤其 chan_break_low_stop 的 P0 就是那根的最低价，那根的最高价
      往往出现在跌到 P0 之前。把它整根计入，等于把「出场前的反弹」算成
      「出场后涨回来了」，会系统性高估回归率。
      所以只取**整根都在出场之后**的 K 线 —— 宁可少算一根，不许多算。
    """
    ts = [b.ts for b in b15]
    contain = (int(exit_ts) // BAR_MS) * BAR_MS     # 出场所在 15m 根的开盘时刻
    start = bisect.bisect_right(ts, contain)        # 第一根 open_time > 那根
    return list(range(start, min(start + n, len(b15)))), start


def agg_tf(b15, idxs, k):
    """把 15m 下标序列按 k 根聚合成大周期，只保留**完整**的桶。

    ★ 「只用已收盘桶」：桶内 15m 根数不足 k 的一律丢掉（窗口两端会出现），
      半个桶的 high/low 不是任何一根大周期 K 线的振幅。
    """
    out = []
    if not idxs:
        return out
    span = BAR_MS * k
    cur_key = None
    cur = []
    for i in idxs:
        b = b15[i]
        key = (int(b.ts) // span) * span
        if key != cur_key:
            if cur_key is not None and len(cur) == k:
                out.append((cur_key, max(x.h for x in cur),
                            min(x.l for x in cur)))
            cur_key, cur = key, []
        cur.append(b)
    if cur_key is not None and len(cur) == k:
        out.append((cur_key, max(x.h for x in cur), min(x.l for x in cur)))
    return out


def analyze(b15, rec):
    """一笔止损出场之后的全部轨迹量。"""
    P0 = float(rec["exit_px"])
    entry = float(rec["fill_px"])
    idxs, start = window_after(b15, rec["exit_ts"])
    bars = [b15[i] for i in idxs]
    n_avail = len(bars)
    a = {"n_avail": n_avail, "bars": bars, "idxs": idxs}

    # ---- 1/2 回到入场价（多少根内）
    ret_entry = None
    for j, b in enumerate(bars, 1):
        if float(b.h) >= entry:
            ret_entry = j
            break
    a["ret_entry"] = ret_entry
    # ---- 5 回到出场价 P0
    ret_p0 = None
    for j, b in enumerate(bars, 1):
        if float(b.h) >= P0:
            ret_p0 = j
            break
    a["ret_p0"] = ret_p0
    # ---- 回归率：各 N 是否回到入场价（数据不足单独记，不许当「没回来」）
    a["ret_by_N"] = {}
    a["short_by_N"] = {}
    for N in NS:
        if n_avail < N:
            a["ret_by_N"][N] = None
            a["short_by_N"][N] = True
        else:
            a["ret_by_N"][N] = any(float(b.h) >= entry for b in bars[:N])
            a["short_by_N"][N] = False
    # ---- 3 MFE / MAE：出场 →（回到入场价 或 N 根用完）这一段
    cut = ret_entry if ret_entry is not None else n_avail
    seg = bars[:cut]
    a["mfe_pct"] = ((max(float(b.h) for b in seg) / P0 - 1.0) * 100.0
                    if seg else None)
    a["mae_pct"] = ((min(float(b.l) for b in seg) / P0 - 1.0) * 100.0
                    if seg else None)
    a["mfe_bars"] = cut
    # 同口径但用满窗口（对照：不被「回到入场价」截断）
    a["mfe_full_pct"] = ((max(float(b.h) for b in bars) / P0 - 1.0) * 100.0
                         if bars else None)
    a["mae_full_pct"] = ((min(float(b.l) for b in bars) / P0 - 1.0) * 100.0
                         if bars else None)
    # ---- 5 跌穿深度（出场后最深跌 %，负数）
    a["deep_pct"] = a["mae_full_pct"]
    # ---- 4 大周期单根振幅（窗口内最大值 + 典型单根）
    a["tf_max"] = {}
    a["tf_med"] = {}
    for name, k in TFS:
        buckets = agg_tf(b15, idxs, k)
        if not buckets:
            a["tf_max"][name] = None
            a["tf_med"][name] = None
            continue
        rng = [hi - lo for _s, hi, lo in buckets]
        a["tf_max"][name] = (max(rng), max(rng) / P0 * 100.0, len(buckets))
        a["tf_med"][name] = (median(rng), median(rng) / P0 * 100.0)
    return a


def check_closed_buckets(b15, sample):
    """自检：由 15m 聚合出来的 1h，必须与库里原生的 1h 逐根一致。"""
    nat = {b.ts: b for b in load_klines("1h")}
    hits, same, worst = 0, 0, 0.0
    for rec in sample[:8]:
        idxs, _s = window_after(b15, rec["exit_ts"])
        for ts, hi, lo in agg_tf(b15, idxs, 4):
            b = nat.get(int(ts))
            if b is None:
                continue
            hits += 1
            d = max(abs(float(b.h) - hi), abs(float(b.l) - lo))
            worst = max(worst, d)
            if d < 1e-6:
                same += 1
    return hits, same, worst


# ══════════════════════════════════════════════════════════ 报表

def print_per_trade(rows_a):
    head("① 逐笔：止损出场之后走了什么")
    cols = [("#", 3, True), ("信号时刻", 16, False), ("入场价", 10, True),
            ("出场原因", 18, False), ("出场价", 10, True),
            ("出场已跌%", 9, True), ("之后最深跌%", 11, True),
            ("之后最高涨%", 11, True), ("回到入场价(根)", 13, True),
            ("回到出场价(根)", 13, True), ("可用根", 6, True)]
    print(row(cols))
    print("  " + "-" * 76)
    for rec, a in rows_a:
        entry, P0 = float(rec["fill_px"]), float(rec["exit_px"])
        cells = [
            (str(rec["idx"]), 3, True),
            (fmt(rec["signal_ts"]), 16, False),
            ("%.2f" % entry, 10, True),
            (STOP_LABEL.get(rec["reason"], rec["reason"]), 18, False),
            ("%.2f" % P0, 10, True),
            ("%+.2f" % ((P0 / entry - 1.0) * 100.0), 9, True),
            ("%+.2f" % a["mae_full_pct"], 11, True),
            ("%+.2f" % a["mfe_full_pct"], 11, True),
            (str(a["ret_entry"]) if a["ret_entry"] else "None", 13, True),
            (str(a["ret_p0"]) if a["ret_p0"] else "None", 13, True),
            (str(a["n_avail"]), 6, True),
        ]
        print(row(cells))
    print("")
    print("  说明：本表两列都用**满窗口**（出场后到 192 根或数据末尾），基准是出场价 P0，")
    print("        这样「最高涨」与「最深跌」是同一段区间，可以直接对比。")
    print("        ★ ③ 里的 MFE/MAE 按题面口径（截断到「回到入场价」），两者不同，别混。")
    print("        「回到入场价(根)」= 第几根 15m 的 high 首次 >= 入场价，")
    print("        None = 192 根内没回到。「可用根」< 192 = 数据到头（数据不足）。")


def print_per_trade_tf(rows_a):
    head("② 逐笔：同一窗口内 30m / 1h / 2h / 4h 的**单根振幅最大值**")
    print("  （这是「大周期止损要多宽才不被扫」的直接依据：窗口内最大那根有多宽）")
    cols = [("#", 3, True), ("信号时刻", 16, False)]
    for name, _k in TFS:
        cols += [("%s 点" % name, 9, True), ("%s %%" % name, 7, True)]
    cols += [("桶数(4h)", 8, True)]
    print(row(cols))
    print("  " + "-" * 76)
    for rec, a in rows_a:
        cells = [(str(rec["idx"]), 3, True), (fmt(rec["signal_ts"]), 16, False)]
        for name, _k in TFS:
            v = a["tf_max"][name]
            if v is None:
                cells += [("-", 9, True), ("-", 7, True)]
            else:
                cells += [("%.1f" % v[0], 9, True), ("%.2f" % v[1], 7, True)]
        nb = a["tf_max"]["4h"][2] if a["tf_max"]["4h"] else 0
        cells += [(str(nb), 8, True)]
        print(row(cells))


def _f(x):
    if x is None:
        return "-"
    return ("%.1f" % x) if abs(x - round(x)) > 1e-9 else ("%d" % round(x))


def print_summary(rows_a, sample):
    head("③ 汇总")
    all_a = [a for _r, a in rows_a]
    n = len(rows_a)

    print("  回归率（出场后 N 根 15m 内，high 是否 >= 原入场价）")
    print("  %-14s %-10s %-8s %s" % ("N", "回本笔数", "比例", "数据不足"))
    for N in NS:
        ok = [a for a in all_a if a["ret_by_N"][N] is True]
        short = [a for a in all_a if a["short_by_N"][N]]
        base = n - len(short)
        rate = ("%.1f%%" % (100.0 * len(ok) / base)) if base else "-"
        print("  %-14s %-10s %-8s %s"
              % ("%d 根 (%.0fh)" % (N, N * 0.25),
                 "%d/%d" % (len(ok), base), rate,
                 "%d 笔" % len(short) if short else "0"))

    rets = [a["ret_entry"] for a in all_a if a["ret_entry"]]
    print("")
    print("  回到入场价所需根数（只统计回来了的 %d 笔）" % len(rets))
    if rets:
        print("    中位 %s 根 ｜ Q1 %s ｜ Q3 %s ｜ 最短 %d ｜ 最长 %d"
              % (_f(median(rets)), _f(pctl(rets, 25)), _f(pctl(rets, 75)),
                 min(rets), max(rets)))
    else:
        print("    （一笔都没回来）")

    print("")
    print("  MFE / MAE（区间 = 出场 → 回到入场价 或 192 根用完，基准 P0）")
    for label, key, is_up in (("MFE 最高涨%", "mfe_pct", True),
                              ("MAE 最深跌%", "mae_pct", False)):
        v = [a[key] for a in all_a if a[key] is not None]
        # ★ MAE 是负数，「75 分位」会比中位更靠近 0，写出来会被读成「亏损更小」。
        #   MAE 一律给**更差的那一侧**（25 分位）。
        q = pctl(v, 75) if is_up else pctl(v, 25)
        print("    %-14s 中位 %+.2f%% ｜ %s %+.2f%% ｜ 极值 %+.2f%%"
              % (label, median(v), "75 分位" if is_up else "25 分位", q,
                 max(v) if is_up else min(v)))
    print("    对照（不截断，用满窗口）—— 上行与下行各自的尾部：")
    for label, key, is_up in (("MFE 最高涨%", "mfe_full_pct", True),
                              ("MAE 最深跌%", "mae_full_pct", False)):
        v = [a[key] for a in all_a if a[key] is not None]
        mid_q = pctl(v, 75) if is_up else pctl(v, 25)
        tail_q = pctl(v, 90) if is_up else pctl(v, 10)
        print("    %-14s 中位 %+.2f%% ｜ %s %+.2f%% ｜ %s %+.2f%% ｜ 极值 %+.2f%%"
              % (label, median(v),
                 "75 分位" if is_up else "25 分位", mid_q,
                 "90 分位" if is_up else "10 分位", tail_q,
                 max(v) if is_up else min(v)))

    print("")
    print("  大周期单根振幅（窗口内最大那根；15m 聚合，只用完整桶）")
    print("    %-6s %-20s %-20s %s"
          % ("周期", "点 中位/90分位", "% 中位/90分位", "逐笔单根中位%"))
    for name, _k in TFS:
        pts = [a["tf_max"][name][0] for a in all_a if a["tf_max"][name]]
        pcs = [a["tf_max"][name][1] for a in all_a if a["tf_max"][name]]
        meds = [a["tf_med"][name][1] for a in all_a if a["tf_med"][name]]
        if not pts:
            continue
        print("    %-6s %-20s %-20s %.2f"
              % (name,
                 "%.0f / %.0f" % (median(pts), pctl(pts, 90)),
                 "%.2f / %.2f" % (median(pcs), pctl(pcs, 90)),
                 median(meds)))

    print("")
    deep = [a["deep_pct"] for a in all_a if a["deep_pct"] is not None]
    print("  跌穿深度（出场后最深跌，相对 P0）")
    print("    中位 %+.2f%% ｜ 25 分位 %+.2f%% ｜ 最深 %+.2f%%"
          % (median(deep), pctl(deep, 25), min(deep)))
    back = [a for a in all_a if a["ret_p0"]]
    print("  回到**出场价** P0：%d/%d 笔回到过；所需根数中位 %s（只算回来了的）"
          % (len(back), n,
             _f(median([a["ret_p0"] for a in back])) if back else "-"))

    print("")
    print("  ★ 两个把上面的百分比放回尺度上的数：")
    bounce = [((float(r["fill_px"]) / float(r["exit_px"]) - 1.0) * 100.0)
              for r, _a in rows_a]
    print("    · 从出场价回到入场价只需反弹：中位 %+.2f%% ｜ 最大 %+.2f%%"
          % (median(bounce), max(bounce)))
    stops = [((float(r["fill_px"]) - float(r["stop_px"]))
              / float(r["fill_px"]) * 100.0)
             for r, _a in rows_a if float(r.get("stop_px") or 0.0) > 0]
    if stops:
        print("    · 本策略自己的止损距离：中位 %.2f%% ｜ 范围 %.2f%% ~ %.2f%%"
              % (median(stops), min(stops), max(stops)))
    tf4med = [a["tf_med"]["4h"][1] for _r, a in rows_a if a["tf_med"]["4h"]]
    if tf4med and stops:
        print("    · 对照：4h **典型单根**振幅中位 %.2f%% —— 是上面止损距离的约 %.1f 倍"
              % (median(tf4med),
                 median(tf4med) / median(stops) if median(stops) else 0.0))

    print("")
    print("  分类型（结构止损 vs 破位最低价止损）")
    for reason in STOP_REASONS:
        sub = [(r, a) for r, a in rows_a if r["reason"] == reason]
        if not sub:
            print("    %-18s 0 笔" % STOP_LABEL[reason])
            continue
        sa = [a for _r, a in sub]
        r32 = [a for a in sa if a["ret_by_N"][32] is True]
        r96 = [a for a in sa if a["ret_by_N"][96] is True]
        r192 = [a for a in sa if a["ret_by_N"][192] is True]
        mfe_e = median([a["mfe_full_pct"] for a in sa])
        mae_e = median([a["mae_full_pct"] for a in sa])
        print("    %-18s %d 笔 ｜ 8h内回本 %d ｜ 24h内 %d ｜ 48h内 %d"
              " ｜ 满窗口上行中位 %+.2f%% ｜ 下行中位 %+.2f%%"
              % (STOP_LABEL[reason], len(sa), len(r32), len(r96), len(r192),
                 mfe_e if mfe_e is not None else 0.0,
                 mae_e if mae_e is not None else 0.0))


def print_caveats(recs, sample):
    head("④ 样本量与口径限制（必读）")
    tally = {}
    for r in recs:
        k = STOP_LABEL.get(r["reason"],
                           r["reason"] or ("未成交" if not r["err"] else r["err"]))
        tally[k] = tally.get(k, 0) + 1
    print("  29 条候选的生产口径结局分布：")
    for k in sorted(tally, key=lambda x: (-tally[x], x)):
        print("    %-22s %d" % (k, tally[k]))
    print("")
    parts = ["%s %d" % (STOP_LABEL[r],
                        sum(1 for x in sample if x["reason"] == r))
             for r in STOP_REASONS]
    print("  ★ 样本 = 止损类出场的 %d 笔（%s）。" % (len(sample), " + ".join(parts)))
    print("  ★ 这不是「所有交易」的子样本，而是「**止损出场**」这一个条件样本：")
    print("    用它算不了整体期望，也回答不了「这条策略赚不赚钱」。")
    print("  ★ 样本量小（%d 笔）：只能看方向，**不能定参数**。"
          "本脚本不给任何精细阈值。" % len(sample))
    print("  ★ 事后轨迹描述，不产生交易规则，不用未来数据判断当时该不该止损。")
    print("  ★ 「数据不足」按实记录（可用根数见逐笔表最后一列），没有当成「没回来」。")


def print_findings(recs, sample, rows_a):
    head("⑤ 机器可核的发现")
    all_a = [a for _r, a in rows_a]
    n = len(rows_a)
    cnt = {}
    for N in NS:
        cnt[N] = len([a for a in all_a if a["ret_by_N"][N] is True])
    print("  · 回到入场价：4 根 %d/%d ｜ 8 根 %d/%d ｜ 16 根 %d/%d ｜ "
          "32 根 %d/%d ｜ 96 根 %d/%d ｜ 192 根 %d/%d"
          % (cnt[4], n, cnt[8], n, cnt[16], n, cnt[32], n, cnt[96], n,
             cnt[192], n))
    never = [a for a in all_a if a["ret_entry"] is None]
    print("  · 192 根内一次都没回到入场价：%d/%d 笔" % (len(never), n))
    # ★ 关键：回到入场价 ≠ 安全。有的就是「先给你解套，再砸下去」。
    backdrop = [a for a in all_a
                if a["ret_entry"] is not None
                and (a["mae_full_pct"] or 0.0) < -3.0]
    print("  · 回到了入场价、但之后仍然跌穿 -3%% 的：%d/%d 笔"
          "（回归率不能当成「做多有机会」）" % (len(backdrop), n))
    print("  · 出场后又创出更低的：%d/%d 笔（出场价即最低点的不算）"
          % (sum(1 for a in all_a
                 if a["deep_pct"] is not None and a["deep_pct"] < -0.05), n))
    up2 = [a for a in all_a if (a["mfe_full_pct"] or 0.0) >= 2.0]
    dn3 = [a for a in all_a if (a["mae_full_pct"] or 0.0) <= -3.0]
    print("  · 满窗口内反弹 >= 2%% 的：%d/%d 笔 ｜ 继续跌穿 -3%% 的：%d/%d 笔"
          % (len(up2), n, len(dn3), n))
    ratio = [abs(a["mfe_full_pct"] / a["mae_full_pct"]) for a in all_a
             if a["mae_full_pct"] not in (None, 0.0)]
    print("  · 逐笔「上行空间 / 下行空间」比值：中位 %.2f（>1 = 窗口内上行更大）"
          % median(ratio))
    tf4 = [a["tf_max"]["4h"][1] for a in all_a if a["tf_max"]["4h"]]
    tf1 = [a["tf_max"]["1h"][1] for a in all_a if a["tf_max"]["1h"]]
    if tf4:
        print("  · 窗口内 4h 单根振幅：中位 %.2f%% ｜ 90 分位 %.2f%%"
              % (median(tf4), pctl(tf4, 90)))
    if tf1:
        print("  · 窗口内 1h 单根振幅：中位 %.2f%% ｜ 90 分位 %.2f%%"
              % (median(tf1), pctl(tf1, 90)))
    unfilled = [r for r in recs if not r["reason"] and not r["err"]]
    if unfilled:
        print("  · 生产口径下 29 条候选里 %d 条**从未成交**"
              "（研究口径则在确认根那根就成交了）：" % len(unfilled))
        print("      %s" % "、".join(fmt(r["signal_ts"]) for r in unfilled))


# ══════════════════════════════════════════════════════════ 主流程

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="止损出场后的价格轨迹统计（只读行情库，不产生交易规则）")
    ap.add_argument("--cache", default="",
                    help="把回放结果缓存成 JSON（下次免跑 60 秒回放）")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    head("数据：data/mp_klines.db（只读）")
    for iv, cnt, lo, hi in db_intervals():
        print("  %-4s %7d 根 ｜ %s → %s" % (iv, cnt, fmt(lo), fmt(hi)))
    print("  ★ 2h 库里没有，由 15m 聚合（只用完整桶）；30m/1h/4h 也统一由 15m")
    print("    聚合，这样四个周期的振幅同源，不会出现「两个来源两个数」。")

    b15 = load_klines("15m")
    b5 = load_klines("5m")
    print("  ✓ 已载入 15m %d 根 / 5m %d 根" % (len(b15), len(b5)))

    head("0 候选：生产口径回放（plan_source → to_thesis → thesis.step）")
    print("  候选定义：detect_long() 信号里 fill_i == confirm_i 的 29 条")
    print("  （= plan_source._chan_pb_plans 的筛选；另外 26 条产单侧直接丢弃）")
    if a.cache and os.path.exists(a.cache):
        with open(a.cache, "r", encoding="utf-8") as f:
            recs = json.load(f)
        print("  （从缓存读入 %d 笔回放结果：%s）" % (len(recs), a.cache))
    else:
        recs, _ = build_sample(b15, b5)
        if a.cache:
            with open(a.cache, "w", encoding="utf-8") as f:
                json.dump(recs, f, ensure_ascii=False, indent=1)
            print("  （回放结果已缓存到 %s）" % a.cache)
    sample = [r for r in recs
              if r["reason"] in STOP_REASONS and r["fill_px"] > 0]

    head("样本：止损类出场")
    print("  结构止损 stop            %d 笔"
          % sum(1 for r in sample if r["reason"] == "stop"))
    print("  破位当根最低价止损      %d 笔"
          % sum(1 for r in sample if r["reason"] == T.CHAN_BREAK_STOP_REASON))
    print("  合计                    %d 笔" % len(sample))
    if not sample:
        print("  没有止损类出场 —— 后面的统计无从谈起。")
        return 1

    rows_a = [(r, analyze(b15, r)) for r in sample]

    hits, same, worst = check_closed_buckets(b15, sample)
    print("")
    print("  自检：15m 聚合出的 1h 与库里原生 1h 对照 %d 个桶，"
          "完全一致 %d 个，最大偏差 %.6f 点" % (hits, same, worst))
    if hits and same != hits:
        print("  ⚠ 聚合与原生 1h 不一致 —— 聚合口径有问题，"
              "下面的 1h/2h/4h 数字不可信")

    print_per_trade(rows_a)
    print_per_trade_tf(rows_a)
    print_summary(rows_a, sample)
    print_caveats(recs, sample)
    print_findings(recs, sample, rows_a)
    print("")
    print("=" * 78)
    print("完。结论请读报告：只做事后轨迹描述，不产生任何交易规则。")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
