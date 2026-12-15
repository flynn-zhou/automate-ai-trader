# -*- coding: utf-8 -*-
"""「限价挂 band60」 vs 「确认后市价进场」：参与率与肥尾研究（2026-12-15）。

## 这个脚本回答什么问题

「15m回调通道多」现在挂 band60 限价单，用当前正确口径（成交根**严格晚于**
确认根）统计：**391 个候选信号只有 47 个成交 = 参与率 12%**。88% 的信号
从未进场。本脚本用**同一批 391 个候选**、**同一套生产出场状态机**，
只换进场方式，量化「参与率 × 肥尾」这笔账。

## 变体（只有进场不同）

    V0  band60 限价，ttl=6 根 15m（现状/对照）
    V1  确认那根 5m 收盘直接市价（100% 参与）
    V2  市价 + 偏离上限：确认时价 − band60 ≤ 阈值才进（0.2/0.5/1.0/1.5%）
    V3  限价等 N 根 15m（N=1/2/3），未成交转市价

## 三条硬约束（违反则本脚本的结论无效）

1. **不前视**：进场只用确认根收盘及之前的数据；市价成交价 = 确认根 5m 的收盘。
   V2 的 band60 取 entry_line_at(series, ci+1)（确认根收盘后挂在簿上那一价），
   它只用到 e144/e169@ci 与 [ci-19, ci] 的振幅 —— 都在确认收盘那一刻已知。
2. **出场必须是生产状态机**：pending_plan.to_thesis() → thesis.step()，
   出场规则原样（结构止损 / 成交当根收盘破位→low_stop / 之后破位→3 根 5m
   确认 / 48h 熔断）。**不用** multipin_plan.exit_of()。
3. **成本逐笔按实际成交方式计费**：
       限价入 = maker 0.02% + taker 0.05% = 0.07%
       市价入 = taker 0.05% + taker 0.05% = 0.10%
   V3 若限价成交记 0.07%、转市价记 0.10%，不做一刀切。

## 止损口径（唯一一处，别在别处再写一遍）

生产：stop = entry − resolve_stop(atr, prev_extreme, channel)，止损距离 =
近 stop_range_n(10) 根**最大单根振幅**；47 笔成交信号 stop_src 全为 atr。
市价入场时**止损等量跟着抬**：入场价更高 → 止损价也更高，距离由**入场那根
之前**的 10 根最大振幅给出（与生产「窗口不含成交根」一致）。

★ 生产还有 prev_extreme（第二次买点极值）候选，它依赖探测器的跨信号状态
  （last_wick_i / last_fill_i），本脚本**不复现**它。已实测 47 笔成交信号
  100% 由 atr 决定、channel / prev_extreme 一次都没赢过 —— 所以对「已成交」
  那一半无影响；对 344 条从未成交的候选没有这个证据，报告里必须写明。

## 用法

    python tools/diag_market_entry_1215.py                 # 9 行汇总表
    python tools/diag_market_entry_1215.py --variant V1    # 单变体明细
    python tools/diag_market_entry_1215.py --variant V2 --dev 0.5%
    python tools/diag_market_entry_1215.py --variant V3 --n 2
    python tools/diag_market_entry_1215.py --variant V1 --cost 0.14
    python tools/diag_market_entry_1215.py --json out.json # 导出逐笔记录

★ 数据：data/mp_klines.db（只读）。不写任何生产库、不改任何生产代码。
★ 时间一律 UTC+8 显示。
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import os
import sqlite3
import sys
import warnings
from typing import Dict, List, Optional, Sequence, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import chan_pb_long as CH                       # noqa: E402
from ai_trader.trading import multipin_plan as MP                      # noqa: E402
from ai_trader.trading import pending_plan as P                        # noqa: E402
from ai_trader.trading import thesis as T                              # noqa: E402
from ai_trader.trading.engine import DecisionEngine                    # noqa: E402
from ai_trader.trading.multipin import Bar                             # noqa: E402
from ai_trader.trading.sizing import resolve_leverage                  # noqa: E402

DB = os.path.join(ROOT, "data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)

BAR15 = 900_000
BAR5 = 300_000
#: 推进窗口：48h 熔断 = 192 根 15m，留足余量。
MAX_BARS = 260

#: 生产口径的仓位/风险参数（2026-12-15 用户裁决：capital 100U / risk 20% / cap 90x）
CAPITAL_USD = 100.0
RISK_PCT = 20.0
LEVERAGE_CAP = 90.0

#: 往返成本（%）—— 按**实际成交方式**分开，不许一刀切。
COST_LIMIT_IN = 0.07     # maker 进 0.02 + taker 出 0.05
COST_MARKET_IN = 0.10    # taker 进 0.05 + taker 出 0.05

#: 探测器的 ttl（挂单存活根数）。参数照抄 production_params()，不在这里调。
TTL = int(CH.production_params().ttl)


# ═══════════════════════════════════════════════════════ 数据与小工具

def fmt(ms) -> str:
    """UTC+8 的「YYYY-MM-DD HH:MM」。"""
    if not ms:
        return "-"
    return (dt.datetime.utcfromtimestamp(int(ms) / 1000.0)
            + LOCAL).strftime("%Y-%m-%d %H:%M")


def load_klines(iv: str) -> List[Bar]:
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


def _disp_w(text) -> int:
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def _cell(text, width, right=False) -> str:
    s = str(text)
    gap = max(0, width - _disp_w(s))
    return (" " * gap + s) if right else (s + " " * gap)


def quantile(xs: Sequence[float], q: float) -> float:
    if not xs:
        return 0.0
    ys = sorted(float(x) for x in xs)
    k = (len(ys) - 1) * q
    f = int(k)
    c = min(f + 1, len(ys) - 1)
    return ys[f] + (ys[c] - ys[f]) * (k - f)


# ═══════════════════════════════════════════════════════ 上下文

class Ctx:
    """一份只读上下文：K 线、指标序列、通道回调、5m 分桶。"""

    def __init__(self) -> None:
        self.b15 = load_klines("15m")
        self.b5 = load_klines("5m")
        self.params = CH.production_params()
        self.series = MP.MpinSeries.build(self.b15, self.params)
        self.ts15 = [int(b.ts) for b in self.b15]
        self.i15 = {int(b.ts): i for i, b in enumerate(self.b15)}
        self.ts5 = [int(b.ts) for b in self.b5]
        #: 5m 按 15m 桶分组（桶 = 15m 的 open_time）
        self.subs = {}
        for b in self.b5:
            self.subs.setdefault(int(b.ts) // BAR15 * BAR15, []).append(b)
        self.band_fn = DecisionEngine._pending_chan_band_fn(self.b15)


def line_for(ctx: Ctx, k: int) -> Optional[float]:
    """第 k 根准备成交时**该挂**的 band60（= 用 k-1 根的通道算，与探测器同源）。

    直接调 multipin_plan.entry_line_at —— 挂单价的唯一实现，本脚本不另写一份。
    """
    if k < 0 or k > len(ctx.b15):
        return None
    return MP.entry_line_at(ctx.series, k, MP.SIDE_UP, ctx.params, ctx.b15)


def band_at(ctx: Ctx, k: int) -> Optional[Tuple[float, float, float]]:
    """第 k 根**收盘之后**的通道三值 (下沿, band60, 上沿)。k 越界返回 None。"""
    if k < 0 or k >= len(ctx.b15):
        return None
    return ctx.band_fn(int(ctx.b15[k].ts))


# ═══════════════════════════════════════════════════════ 候选枚举

def enumerate_candidates(ctx: Ctx):
    """用**探测器自己**枚举候选，不在这里重写形态判定。

    ★ 为什么给 _fill_scan 套一层：detect_long() 只返回**已成交**的信号，
      而「88% 没成交」的那 344 条正是本次研究的对象 —— 它们只以
      「_fill_scan 返回 None」的形式存在。套一层只**记录**入参/返回值，
      不改任何行为（跑完立刻还原）。

    Returns:
        (cands, by_ci, sigs)；cands = [(confirm_i, filled_bool), ...]
    """
    calls: List[Tuple[int, object]] = []
    orig = getattr(MP, "_fill_scan", None)
    if orig is None:
        raise RuntimeError(
            "multipin_plan._fill_scan 不见了 —— 候选枚举依赖它记录「尝试挂单"
            "但没成交」的那批。探测器的内部实现变了，请先把本脚本的枚举段"
            "改成新入口（报告里必须说明改了哪里）。")

    # ★ 宽松签名：探测器的 _fill_scan 在演进（2026-12-15 加了 armed_ts），
    #   这里只**记录**，签名必须跟着放通，否则研究脚本会替生产代码报 TypeError。
    def _wrap(*a, **kw):
        r = orig(*a, **kw)
        ci = int(a[2]) if len(a) > 2 else int(kw.get("ci") or 0)
        calls.append((ci, r))
        return r

    MP._fill_scan = _wrap
    try:
        sigs = CH.detect_long(ctx.b15, fine5=ctx.b5, params=ctx.params)
    finally:
        MP._fill_scan = orig
    by_ci = {int(s.confirm_i): s for s in sigs}
    cands = [(ci, hit is not None) for ci, hit in calls]
    return cands, by_ci, sigs


def limit_fill(ctx: Ctx, ci: int, n_bars: int):
    """按 band60 限价从第 ci+1 根起等 n_bars 根 15m，返回第一个成交。

    Returns:
        (fill_15m_i, fill_5m_ts, line) 或 None

    ★ 判据 = 「该桶里第一根 5m 的 low ≤ 当根挂单价」。与 _fill_scan 在 15m
      粒度上的判据等价（15m 的 low = 桶内 5m low 的最小值），但多给出
      **成交发生在哪根 5m** —— 生产状态机按 5m 判成交/止损，这一点决定
      「成交当根」以及成交之后的止损判据。
    """
    n = len(ctx.b15)
    for j in range(ci + 1, min(ci + 1 + int(n_bars), n)):
        line = line_for(ctx, j)
        if line is None:
            continue
        for sb in ctx.subs.get(int(ctx.b15[j].ts), ()):
            # 成交判据用 thesis.fill_allowed()（成交判定的**唯一实现**）：
            # 锚点闸 + 方向触发一次判完，这里不另写一份「low <= line」。
            px = T.fill_allowed("buy", T.ORDER_LIMIT, float(line),
                                int(ctx.b15[ci].ts), int(sb.ts),
                                float(sb.o), float(sb.h), float(sb.l))
            if px is not None:
                return j, int(sb.ts), float(line)
    return None


# ═══════════════════════════════════════════════════════ 止损与盈亏

def stop_of(ctx: Ctx, entry: float, entry_bar_i: int,
            mode: str = "atr") -> Tuple[float, str, float]:
    """入场那根给出的止损。**窗口与生产一致**（不含成交根）：

        生产：bars[fill_i-10 : fill_i] 的最大单根振幅
        这里：bars[entry_bar_i-10 : entry_bar_i]

    Args:
        mode:
          "atr"  = **只用 atr 候选**：stop = entry − 近 stop_range_n 根最大振幅。
                   ★ 主口径。为什么：47/47 成交信号的 stop_src 都是 atr，
                     用户口径是「抬价时止损**等量**跟着抬」—— 距离不变，
                     止损价随入场价一起上移。这样进场前后是**同一套止损距离**，
                     只换了进场，符合「只换进场」的实验设计。
          "prod" = 生产公式 resolve_stop() 取**最远**（atr / channel）。
                   ★ 只作敏感度：入场价抬高后，通道下沿离得更远，
                     通道候选会大量压过 atr，止损中位从 ~0.5% 撑到 ~1.4%。
                     那不是「同一套止损距离」，而是「同一套止损公式」的必然后果
                     —— 两者含义不同，必须分开报。

    Returns:
        (stop_price, stop_src, atr_dist)
    """
    seg = ctx.b15[max(0, entry_bar_i - int(ctx.params.stop_range_n)):entry_bar_i]
    atr = max((float(b.h) - float(b.l)) for b in seg) if seg else 0.0
    if mode == "atr":
        stop, src = MP.resolve_stop(entry, MP.SIDE_UP, atr, None, None)
        return float(stop), str(src), float(atr)
    band = band_at(ctx, entry_bar_i)
    chan = None
    if band is not None:
        lo = float(band[0])
        chan = lo - float(ctx.params.stop_channel_buffer) * atr
    stop, src = MP.resolve_stop(entry, MP.SIDE_UP, atr, None, chan)
    return float(stop), str(src), float(atr)


def pnl_of(entry: float, stop: float, exit_px: float,
           cost_pct: float) -> Dict[str, float]:
    """生产口径的一笔盈亏（与 tools/drill_chan_pb_1215.pnl_of 同式）。

        stop_frac = |entry − stop| / entry
        lp        = resolve_leverage(20U, stop_frac%, 100U, cap=90x, shrink)
        notional  = lp.risk_usd / stop_frac
        qty       = notional / entry
        net       = (exit − entry) × qty − notional × cost
        r         = (exit − entry) / |entry − stop|
    """
    out = {"ok": False, "why": "", "stop_frac": 0.0, "risk_usd": 0.0,
           "notional": 0.0, "qty": 0.0, "cost": 0.0, "net": 0.0, "r": 0.0}
    entry = float(entry or 0.0)
    stop = float(stop or 0.0)
    if entry <= 0 or stop <= 0:
        out["why"] = "没有成交价/止损价"
        return out
    stop_frac = abs(entry - stop) / entry
    out["stop_frac"] = stop_frac
    if stop_frac <= 0:
        out["why"] = "止损距离为 0"
        return out
    risk_usd = CAPITAL_USD * RISK_PCT / 100.0
    lp = resolve_leverage(risk_usd, stop_frac * 100.0, CAPITAL_USD,
                          cap=LEVERAGE_CAP, allow_shrink=True)
    if not lp.ok or float(lp.risk_usd or 0.0) <= 0:
        out["why"] = lp.reason or "定仓被拒"
        return out
    notional = float(lp.risk_usd) / stop_frac
    qty = notional / entry
    cost = notional * float(cost_pct) / 100.0
    out.update(ok=True, risk_usd=float(lp.risk_usd), notional=notional, qty=qty,
               cost=cost, net=(float(exit_px) - entry) * qty - cost,
               r=(float(exit_px) - entry) / abs(entry - stop),
               why=str(lp.reason or ""))
    return out


# ═══════════════════════════════════════════════════════ 出场回放

def build_thesis(ctx: Ctx, ci: int, entry: float, stop: float,
                 chan_level: float, tag: str) -> T.Thesis:
    """计划 → 预期：走生产唯一入口 pending_plan.to_thesis()。"""
    ev = {"invalid_price": float(chan_level),
          "band_lo": float(chan_level),
          "detector": "diag_market_entry_1215",
          "variant": str(tag)}
    plan = P.Plan(kind=CH.KIND, direction=P.UP, order_type=T.ORDER_LIMIT,
                  bar_index=int(ci), bar_ts=int(ctx.b15[ci].ts),
                  order_price=float(entry), stop_price=float(stop),
                  target_price=0.0, bar_space="15m",
                  evidence=ev, claim_ts=int(ctx.b15[ci].ts),
                  claim_on_entry=False, family=T.FAMILY_TREND)
    plan.validate(ref_price=None)
    return P.to_thesis(plan, thesis_id="diag-%d-%s" % (int(ci), str(tag)))


def simulate(ctx: Ctx, ci: int, seed: str, entry: float, stop: float,
             chan_level: float, fill5_ts: int = 0) -> Dict[str, object]:
    """用生产状态机把一笔仓位走到终态。

    Args:
        seed: "armed"（V0：先挂限价单，让状态机自己判成交）
              或 "filled"（V1/V2/V3：市价已成交，从成交那根起管出场）。
        entry/stop/chan_level: 计划价位（seed="armed" 时 = 探测器给的那组）。
        fill5_ts: seed="filled" 时**实际成交**那根 5m 的开盘时刻。

    Returns:
        dict(ok, state, reason, exit_px, exit_ts, fill5_ts, fill_px, held, why)
    """
    th = build_thesis(ctx, ci, entry, stop, chan_level, seed)
    end = min(len(ctx.b15), ci + MAX_BARS)
    bars = ctx.b15[ci:end]
    if len(bars) < 2:
        return {"ok": False, "why": "数据不足", "state": ""}
    end_ts = int(bars[-1].ts) + BAR15

    if seed == "filled":
        f15 = int(fill5_ts) // BAR15 * BAR15
        fi = ctx.i15.get(f15)
        if fi is None:
            return {"ok": False, "why": "成交那根 15m 不在序列里", "state": ""}
        start_ts = int(fill5_ts)
        # ★ 只喂「成交那根 5m 起」的细周期：成交之前的 5m 属于过去，
        #   不许拿来判这次持仓的止损（生产在成交那根判止损用的是**成交那根
        #   自己**的 low，与这里一致）。
        prog = {"state": T.FILLED, "next_index": int(fi - ci),
                "fill_bar_ts": int(fill5_ts),
                "armed_bar_ts": None, "armed_at_bar": None,
                "armed_ref_close": None, "armed_at_sub_ts": None,
                "best_favorable_px": float(entry),
                "chan_stop_price": 0.0, "chan_break_ts": 0,
                "chan_confirm_ts": 0}
        fill_bar_ts = int(fill5_ts)
    else:
        # V0：挂单发生在确认根**收盘之后** —— 状态机从 ci+1 开始走，
        #     成交判据、每根收盘重挂、买点失效作废全部由状态机负责。
        start_ts = int(ctx.b15[ci].ts)
        prog = {"state": T.ARMED, "next_index": 1,
                "armed_bar_ts": int(ctx.b15[ci].ts), "armed_at_bar": 0,
                "armed_ref_close": float(ctx.b15[ci].c),
                "armed_at_sub_ts": None, "best_favorable_px": None,
                "chan_stop_price": 0.0, "chan_break_ts": 0,
                "chan_confirm_ts": 0}
        fill_bar_ts = 0

    lo = bisect.bisect_left(ctx.ts5, int(start_ts))
    hi = bisect.bisect_right(ctx.ts5, int(end_ts))
    ebars = ctx.b5[lo:hi]

    res, _newp = T.step(th, bars, T.LineBook(), progress=prog,
                        entry_bars=ebars, chan_band=ctx.band_fn,
                        fill_bar_ts=fill_bar_ts)

    filled = [t for t in res.transitions if t.to_state == T.FILLED
              and "order_price" in dict(t.evidence or {})]
    out = {"ok": False, "state": res.state, "reason": "", "exit_px": 0.0,
           "exit_ts": 0, "fill5_ts": 0, "fill_px": 0.0, "held": 0,
           "why": ""}
    # 成交事实
    if seed == "filled":
        out["fill5_ts"] = int(fill5_ts)
        out["fill_px"] = float(entry)
    else:
        if not filled:
            out["why"] = "未成交（%s）" % (res.state,)
            return out
        ev = dict(filled[0].evidence or {})
        out["fill5_ts"] = int(filled[0].bar_ts)
        out["fill_px"] = float(ev.get("order_price") or 0.0)
    closes = [a for a in res.actions if str(getattr(a, "kind", "")) == "close"]
    term = [t for t in res.transitions if t.to_state in T.TERMINAL_STATES]
    if closes:
        act = closes[-1]
        out.update(ok=True, reason=str(act.reason or ""),
                   exit_px=float(act.price or 0.0),
                   exit_ts=int(term[-1].bar_ts) if term else 0)
        out["held"] = ((int(out["exit_ts"]) - int(out["fill5_ts"])) // BAR15
                       if out["exit_ts"] and out["fill5_ts"] else 0)
        return out
    out["why"] = "终态 %s 但没有平仓动作" % (res.state,)
    return out


# ═══════════════════════════════════════════════════════ 变体定义

def variant_specs(arg_variant: str, dev: float,
                  n: int) -> List[Dict[str, object]]:
    """返回要跑的变体清单。ALL = 9 行（V0 + V1 + 4×V2 + 3×V3）。"""
    if arg_variant == "ALL":
        out = [{"name": "V0", "mode": "limit", "label": "V0 限价band60/ttl6"}]
        out.append({"name": "V1", "mode": "market", "dev": None,
                    "label": "V1 纯市价"})
        for d in (0.2, 0.5, 1.0, 1.5):
            out.append({"name": "V2-%.1f%%" % d, "mode": "market_dev",
                        "dev": d, "label": "V2 市价 dev≤%.1f%%" % d})
        for k in (1, 2, 3):
            out.append({"name": "V3-N%d" % k, "mode": "limit_then_market",
                        "n": k, "label": "V3 限价%d根→市价" % k})
        return out
    if arg_variant == "V0":
        return [{"name": "V0", "mode": "limit", "label": "V0 限价band60/ttl6"}]
    if arg_variant == "V1":
        return [{"name": "V1", "mode": "market", "dev": None,
                 "label": "V1 纯市价"}]
    if arg_variant == "V2":
        return [{"name": "V2-%.2f%%" % dev, "mode": "market_dev", "dev": dev,
                 "label": "V2 市价 dev≤%.2f%%" % dev}]
    if arg_variant == "V3":
        return [{"name": "V3-N%d" % n, "mode": "limit_then_market", "n": n,
                 "label": "V3 限价%d根→市价" % n}]
    raise SystemExit("未知变体：%r" % (arg_variant,))


def trade_of(ctx: Ctx, cand, by_ci, spec, cost_limit: float,
             cost_market: float,
             stop_mode: str = "atr") -> Optional[Dict[str, object]]:
    """按变体口径决定「这一条候选到底怎么进、什么价、什么止损」。"""
    ci = int(cand[0])
    sig = by_ci.get(ci)
    mode = str(spec["mode"])

    if mode == "limit":
        # V0：计划价/止损全部取探测器的原值（生产就是这些数）
        if sig is None:
            return None
        if limit_fill(ctx, ci, TTL - 1) is None:
            return None
        entry = float(sig.entry)
        stop = float(sig.stop)
        chan = float(sig.invalid_price)
        res = simulate(ctx, ci, "armed", entry, stop, chan)
        if not res["ok"]:
            return {"traded": False, "name": spec["name"], "ci": ci,
                    "why": str(res.get("why") or ""),
                    "state": res.get("state") or ""}
        entry = float(res["fill_px"]) or entry
        stop_src = str(sig.stop_src)
        cost = cost_limit
        fill15 = int(res["fill5_ts"]) // BAR15 * BAR15
        # 成交价必须等于成交那根该挂的价（自检，不是假设）。
        # ★ 索引口径：状态机 _chan_work_price(bar_ts) 取的是「上一根 15m 收盘
        #   之后」的通道，而 entry_line_at(k) 用 e144[k-1] —— 两者都指向
        #   「成交那根的上一根」，所以这里传**成交那根**的下标（不是 +1）。
        want = line_for(ctx, ctx.i15.get(fill15, 0))
        if want is not None and abs(want - entry) > 1e-6:
            return {"traded": False, "name": spec["name"], "ci": ci,
                    "why": "成交价 %.2f != 成交根重算价 %.2f" % (entry, want),
                    "state": res.get("state") or ""}
    elif mode == "market":
        entry = float(ctx.b15[ci].c)
        fill5 = int(ctx.b15[ci].ts) + BAR5 * (BAR15 // BAR5 - 1)
        stop, stop_src, _ = stop_of(ctx, entry, ci, stop_mode)
        band = band_at(ctx, ci)
        chan = float(band[0]) if band else 0.0
        res = simulate(ctx, ci, "filled", entry, stop, chan, fill5_ts=fill5)
        cost = cost_market
    elif mode == "market_dev":
        band60 = line_for(ctx, ci + 1)
        if band60 is None or float(band60) <= 0:
            return {"traded": False, "name": spec["name"], "ci": ci,
                    "why": "算不出确认根的 band60", "state": ""}
        entry = float(ctx.b15[ci].c)
        # ★ 有符号偏离：(确认时价 − band60) / band60。
        #   低于 band60 的候选（dev < 0）自动通过 —— 它们不是「追高」，
        #   而是「价格已经在回踩位下方」，用阈值去拦它们没有意义。
        dev = (entry - float(band60)) / float(band60) * 100.0
        if dev > float(spec["dev"]) + 1e-12:
            return {"traded": False, "name": spec["name"], "ci": ci,
                    "why": "偏离 %.3f%% > %.2f%%" % (dev, spec["dev"]),
                    "state": "", "dev": dev}
        fill5 = int(ctx.b15[ci].ts) + BAR5 * (BAR15 // BAR5 - 1)
        stop, stop_src, _ = stop_of(ctx, entry, ci, stop_mode)
        band = band_at(ctx, ci)
        chan = float(band[0]) if band else 0.0
        res = simulate(ctx, ci, "filled", entry, stop, chan, fill5_ts=fill5)
        cost = cost_market
    else:  # limit_then_market
        n = int(spec["n"])
        h = limit_fill(ctx, ci, n)
        if h is not None:
            fj, fill5, line = h
            entry = float(line)
            if sig is not None and fj == int(sig.fill_i):
                stop = float(sig.stop)      # 生产原值（47 笔全为 atr）
                stop_src = str(sig.stop_src)
                chan = float(sig.invalid_price)
            else:
                stop, stop_src, _ = stop_of(ctx, entry, fj, stop_mode)
                band = band_at(ctx, fj)
                chan = float(band[0]) if band else 0.0
            res = simulate(ctx, ci, "filled", entry, stop, chan,
                           fill5_ts=fill5)
            cost = cost_limit
        else:
            j = min(ci + n, len(ctx.b15) - 1)
            entry = float(ctx.b15[j].c)
            fill5 = int(ctx.b15[j].ts) + BAR5 * (BAR15 // BAR5 - 1)
            stop, stop_src, _ = stop_of(ctx, entry, j, stop_mode)
            band = band_at(ctx, j)
            chan = float(band[0]) if band else 0.0
            res = simulate(ctx, ci, "filled", entry, stop, chan,
                           fill5_ts=fill5)
            cost = cost_market

    if not res["ok"]:
        return {"traded": False, "name": spec["name"], "ci": ci,
                "why": str(res.get("why") or res.get("state") or ""),
                "state": res.get("state") or ""}

    p = pnl_of(entry, stop, float(res["exit_px"]), cost)
    if not p["ok"]:
        return {"traded": False, "name": spec["name"], "ci": ci,
                "why": "定仓不可计算：%s" % (p["why"],),
                "state": res.get("state") or ""}

    exit_ts = int(res["exit_ts"])
    return {"traded": True, "name": spec["name"], "ci": ci,
            "at": fmt(int(ctx.b15[ci].ts)),
            "entry": float(entry), "stop": float(stop),
            "stop_frac": float(p["stop_frac"]), "stop_src": stop_src,
            "fill5_ts": int(res["fill5_ts"]), "exit_ts": exit_ts,
            "exit_px": float(res["exit_px"]), "reason": str(res["reason"]),
            "state": str(res["state"]), "held": int(res["held"]),
            "cost_pct": float(cost), "net": float(p["net"]),
            "r": float(p["r"]), "risk_usd": float(p["risk_usd"]),
            "same_bar_stop": bool(str(res["reason"]) == "stop"
                                  and exit_ts == int(res["fill5_ts"])),
            "why": ""}


# ═══════════════════════════════════════════════════════ 统计与打印

#: 出场原因 → 展示名（顺序即打印顺序）
REASON_LABEL = (
    ("stop", "停损(结构)"),
    (T.CHAN_BREAK_STOP_REASON, "low_stop"),
    (T.CHAN_BREAK_REASON, "effective_break"),
    (T.CHAN_HORIZON_REASON, "horizon(48h)"),
)


def summarize(spec_name: str, rows: List[Dict[str, object]],
              n_cand: int) -> Dict[str, object]:
    traded = [r for r in rows if r.get("traded")]
    skip = [r for r in rows if not r.get("traded")]
    nets = [float(r["net"]) for r in traded]
    rs = [float(r["r"]) for r in traded]
    stop_fr = [float(r["stop_frac"]) * 100.0 for r in traded]
    wins = sum(1 for v in nets if v > 0)
    total = sum(nets)
    srt = sorted(nets, reverse=True)

    def _drop(k):
        return sum(srt[k:]) if len(srt) > k else 0.0

    reasons: Dict[str, int] = {}
    for r in traded:
        reasons[str(r["reason"])] = reasons.get(str(r["reason"]), 0) + 1
    return {
        "name": spec_name,
        "cand": int(n_cand),
        "traded": len(traded),
        "part": (100.0 * len(traded) / n_cand if n_cand else 0.0),
        "wins": wins,
        "wr": (100.0 * wins / len(traded) if traded else 0.0),
        "nets": nets, "rs": rs, "stop_fracs": stop_fr,
        "total": total,
        "mean": (total / len(nets) if nets else 0.0),
        "drop1": _drop(1), "drop3": _drop(3),
        "r_mean": (sum(rs) / len(rs) if rs else 0.0),
        "r_med": quantile(rs, 0.5),
        "r_max": (max(rs) if rs else 0.0),
        "r_min": (min(rs) if rs else 0.0),
        "stop_med": quantile(stop_fr, 0.5),
        "stop_p10": quantile(stop_fr, 0.10),
        "stop_p90": quantile(stop_fr, 0.90),
        "same_bar": sum(1 for r in traded if r["same_bar_stop"]),
        "reasons": reasons,
        "skip": skip,
        "traded_rows": traded,
    }


def print_summary_table(rows: List[Dict[str, object]], n_cand: int) -> None:
    cols = [("变体", 12, False), ("参与率", 8, True), ("笔数", 5, True),
            ("胜率", 10, True), ("均R", 8, True), ("中位R", 8, True),
            ("最好R", 8, True), ("最差R", 9, True), ("净合计U", 11, True),
            ("均值U", 9, True), ("去top1 U", 11, True), ("去top3 U", 11, True),
            ("止损%中位", 10, True), ("成交即损", 9, True)]
    print("")
    print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for r in rows:
        vals = ["%s" % r["name"],
                "%.1f%%" % r["part"], "%d" % r["traded"],
                "%d/%d=%.0f%%" % (r["wins"], r["traded"], r["wr"]),
                "%+.3f" % r["r_mean"], "%+.3f" % r["r_med"],
                "%+.2f" % r["r_max"], "%+.2f" % r["r_min"],
                "%+.2f" % r["total"], "%+.3f" % r["mean"],
                "%+.2f" % r["drop1"], "%+.2f" % r["drop3"],
                "%.3f" % r["stop_med"], "%d" % r["same_bar"]]
        print("  " + " ".join(_cell(v, c[1], c[2])
                              for v, c in zip(vals, cols)))
    print("")
    print("  候选 %d 条（探测器 _fill_scan 的全部尝试 = 候选总数）" % n_cand)
    print("  成本：V0 限价入 %.2f%% ｜ V1/V2 市价入 %.2f%% ｜ V3 逐笔按实际成交方式"
          % (COST_LIMIT_IN, COST_MARKET_IN))
    print("  R = (出场 − 入场)/|入场 − 止损|（价格口径，未扣费，与记账 net_r 同式）")
    print("  净U = (出场 − 入场) × qty − 名义 × 成本；仓位 = resolve_leverage("
          "20U, 止损%, 100U, cap=90x, shrink)")


def print_detail(s: Dict[str, object], show_each: bool = True) -> None:
    print("")
    print("=" * 78)
    print("变体 %s ｜ 候选 %d ｜ 进场 %d = %.1f%%"
          % (s["name"], s["cand"], s["traded"], s["part"]))
    print("=" * 78)
    print("  笔数 %d ｜ 胜 %d = %.1f%%" % (s["traded"], s["wins"], s["wr"]))
    print("  单笔 R：均值 %+.3f ｜ 中位 %+.3f ｜ 最好 %+.2f ｜ 最差 %+.2f"
          % (s["r_mean"], s["r_med"], s["r_max"], s["r_min"]))
    print("  净盈亏：合计 %+.2f U ｜ 均值 %+.3f U ｜ 去掉最大一笔 %+.2f U ｜"
          " 去掉最大三笔 %+.2f U" % (s["total"], s["mean"], s["drop1"],
                                     s["drop3"]))
    print("  止损%%：中位 %.3f%% ｜ p10 %.3f%% ｜ p90 %.3f%% ｜ 成交即止损 %d 笔"
          % (s["stop_med"], s["stop_p10"], s["stop_p90"], s["same_bar"]))
    print("  出场分布：")
    for k, label in REASON_LABEL:
        if k in s["reasons"]:
            print("    %-18s %d" % (label, s["reasons"][k]))
    for k, v in sorted(s["reasons"].items()):
        if k not in [x[0] for x in REASON_LABEL]:
            print("    %-18s %d" % (k, v))
    skips: Dict[str, int] = {}
    for r in s["skip"]:
        why = str(r.get("why") or "").split("（")[0]
        skips[why] = skips.get(why, 0) + 1
    if skips:
        print("  未进场 %d 条：" % len(s["skip"]))
        for k in sorted(skips, key=lambda x: -skips[x])[:6]:
            print("    %-30s %d" % (k or "?", skips[k]))
    if show_each and s["traded_rows"]:
        print("  逐笔（按时间）：")
        cols = [("#", 3, True), ("确认根", 16, False), ("入场价", 10, True),
                ("止损价", 10, True), ("止损%", 7, True), ("源", 4, False),
                ("出场时刻", 16, False), ("出场价", 10, True),
                ("原因", 16, False), ("R", 7, True), ("净U", 9, True),
                ("费%", 5, True)]
        print("    " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
        for i, r in enumerate(s["traded_rows"], 1):
            vals = [str(i), r["at"], "%.2f" % r["entry"], "%.2f" % r["stop"],
                    "%.3f" % (r["stop_frac"] * 100.0), r["stop_src"],
                    fmt(r["exit_ts"]), "%.2f" % r["exit_px"],
                    ("成交即止损" if r["same_bar_stop"] else r["reason"]),
                    "%+.2f" % r["r"], "%+.2f" % r["net"],
                    "%.2f" % r["cost_pct"]]
            print("    " + " ".join(_cell(v, c[1], c[2])
                                    for v, c in zip(vals, cols)))


def serialize(ctx: Ctx, rows: List[Dict[str, object]]) -> List[Dict[str, object]]:
    """把逐笔按时间串起来：**同一时间只允许一笔在场**（仓库回测的既有约定）。

    ★ 为什么必须给这一版：391 条候选里最多有 10 笔同时在场，
      把每笔的 20U 风险直接相加，得到的「合计 U」不是任何账户能拿到的钱。
      串行口径 = 「前一笔平掉之前，后面的信号一律放弃」，与
      tools/bt_multipin.py::simulate 的 free_from 写法同义。

    Returns:
        被接受的逐笔行（顺序不变）。
    """
    out: List[Dict[str, object]] = []
    last_exit = 0
    for r in sorted(rows, key=lambda x: int(x["ci"])):
        if not r.get("traded"):
            continue
        decide_ts = int(ctx.b15[int(r["ci"])].ts)
        if decide_ts < last_exit:
            continue                      # 上一笔还持有 → 这条信号放弃
        out.append(r)
        last_exit = max(last_exit, int(r["exit_ts"]) + 1)
    return out


def eval_variant(ctx: Ctx, cands, by_ci, spec, cost_limit: float,
                 cost_market: float, stop_mode: str,
                 verbose: bool = False) -> Tuple[Dict[str, object],
                                                 List[Dict[str, object]]]:
    """把一个变体跑遍全部候选，返回 (汇总, 逐笔行)。"""
    rows: List[Dict[str, object]] = []
    for cand in cands:
        try:
            got = trade_of(ctx, cand, by_ci, spec, cost_limit, cost_market,
                           stop_mode)
        except Exception as e:                           # noqa: BLE001
            got = {"traded": False, "name": spec["name"], "ci": int(cand[0]),
                   "why": "异常：%s" % (str(e)[:90],), "state": ""}
            if verbose:
                import traceback
                traceback.print_exc()
        rows.append(got if got is not None else
                    {"traded": False, "name": spec["name"],
                     "ci": int(cand[0]), "why": "", "state": ""})
    return summarize(str(spec["name"]), rows, len(cands)), rows


def drift_reference(ctx: Ctx, cands, v1_rows=None,
                    cost_pct: float = COST_MARKET_IN) -> None:
    """对照：候选确认根的「买入并持 48h」漂移（**不是变体，是基准**）。

    ★ 为什么要这一行：V1 在 391 条上满仓做多，而这段样本是上涨行情。
      如果「随便买、持 48h」也是正的，那 V1 的利润里有多少是**行情**、
      多少是**形态**，必须有个数。它不参与任何变体的比较。
    """
    pcts = []
    for ci, _f in cands:
        j = ci + int(T.CHAN_HORIZON_BARS)
        if j >= len(ctx.b15):
            continue
        e = float(ctx.b15[ci].c)
        x = float(ctx.b15[j].c)
        if e > 0:
            pcts.append((x - e) / e * 100.0)
    if not pcts:
        return
    print("")
    print("=" * 78)
    print("基准（不是变体）：同样 391 条、「确认根收盘买入 → 48h 收盘卖」")
    print("=" * 78)
    print("  价格漂移：n=%d ｜ 均值 %+.3f%% ｜ 中位 %+.3f%% ｜ 正收益占比 %.1f%%"
          % (len(pcts), sum(pcts) / len(pcts), quantile(pcts, 0.5),
             100.0 * sum(1 for p in pcts if p > 0) / len(pcts)))
    # 同一套仓位口径（risk 20U / cap 90x / 市价入 0.10%）折算成 U
    nets = []
    for ci, _f in cands:
        j = ci + int(T.CHAN_HORIZON_BARS)
        if j >= len(ctx.b15):
            continue
        entry, stop, _src, _atr = (float(ctx.b15[ci].c), 0.0, "", 0.0)
        stop, _s, _a = stop_of(ctx, entry, ci, "atr")
        p = pnl_of(entry, stop, float(ctx.b15[j].c), cost_pct)
        if p["ok"]:
            nets.append(float(p["net"]))
    if nets:
        srt = sorted(nets, reverse=True)
        print("  同仓位口径：笔数 %d ｜ 合计 %+.2f U ｜ 均值 %+.3f U ｜"
              " 去top1 %+.2f U ｜ 去top3 %+.2f U"
              % (len(nets), sum(nets), sum(nets) / len(nets),
                 sum(srt[1:]), sum(srt[3:])))
    # ★★ 第二条、也是**更公平**的对照：按 V1 每笔的**实际持仓长度**取漂移。
    #   固定 192 根的对照把「暴露时间」也算进去了（V1 中位只持有 12 根），
    #   长度对齐之后，剩下的差才是「出场规则」的贡献。
    if v1_rows:
        nets2 = []
        for r in v1_rows:
            ci = int(r["ci"])
            j = ci + max(1, int(r["held"]))
            if j >= len(ctx.b15):
                continue
            entry = float(ctx.b15[ci].c)
            stop, _s, _a = stop_of(ctx, entry, ci, "atr")
            p = pnl_of(entry, stop, float(ctx.b15[j].c), cost_pct)
            if p["ok"]:
                nets2.append(float(p["net"]))
        if nets2:
            srt2 = sorted(nets2, reverse=True)
            print("  同持仓长度（按 V1 每笔实际持仓根数）：笔数 %d ｜ 合计 %+.2f U ｜"
                  " 均值 %+.3f U ｜ 去top1 %+.2f U ｜ 去top3 %+.2f U"
                  % (len(nets2), sum(nets2), sum(nets2) / len(nets2),
                     sum(srt2[1:]), sum(srt2[3:])))
            v1_net = sum(float(r["net"]) for r in v1_rows)
            print("  → V1 合计 %+.2f U 减去同长度漂移 = %+.2f U（这才是出场规则的贡献）"
                  % (v1_net, v1_net - sum(nets2)))
    print("  → 市价满仓做多的任何正收益，先扣掉这一层行情漂移再看有没有剩。")


# ═══════════════════════════════════════════════════════ 自检

def selfcheck(ctx: Ctx, cands, by_ci, sigs) -> None:
    """四条自检：候选可复现、限价成交可复现、市价入场价定义成立、偏离分布。"""
    print("")
    print("=" * 78)
    print("自检（结论成立的前提，不通过就不要读下面的表）")
    print("=" * 78)
    print("  探测器信号 %d 条 ｜ 候选尝试 %d 条 ｜ 其中成交 %d"
          % (len(sigs), len(cands), sum(1 for _, f in cands if f)))
    # ① 限价成交复现：本脚本的 5m 粒度扫描 vs 探测器 _fill_scan
    bad = 0
    for ci, filled in cands:
        h = limit_fill(ctx, ci, TTL - 1)
        sig = by_ci.get(ci)
        if filled != (h is not None):
            bad += 1
        elif sig is not None and h is not None:
            if (int(h[0]) != int(sig.fill_i)
                    or abs(float(h[2]) - float(sig.entry)) > 1e-6):
                bad += 1
    print("  ① 限价成交复现（5m 粒度 vs 探测器 _fill_scan）：不一致 %d 条 %s"
          % (bad, "OK" if bad == 0 else "★ 不一致，V0 与变体可比性受损"))
    # ② 确认根最后一根 5m 的收盘 == 确认根 15m 收盘（市价入场价的定义）
    bad2 = 0
    for ci, _f in cands:
        subs = ctx.subs.get(int(ctx.b15[ci].ts), [])
        if not subs:
            bad2 += 1
            continue
        if abs(float(subs[-1].c) - float(ctx.b15[ci].c)) > 1e-6:
            bad2 += 1
    print("  ② 确认根 5m 收盘 == 15m 收盘（V1/V2 入场价）：不一致 %d 条 %s"
          % (bad2, "OK" if bad2 == 0 else "★ 入场价定义不成立"))
    # ③ 止损源分布（探测器原值）
    src: Dict[str, int] = {}
    for s in sigs:
        src[str(s.stop_src)] = src.get(str(s.stop_src), 0) + 1
    print("  ③ 成交信号的止损来源（探测器）：%s"
          % "，".join("%s=%d" % (k, v) for k, v in sorted(src.items())))
    # ④ 偏离分布（V2 阈值的可解释性）
    devs = []
    for ci, _f in cands:
        b60 = line_for(ctx, ci + 1)
        if b60 and float(b60) > 0:
            devs.append((float(ctx.b15[ci].c) - float(b60)) / float(b60) * 100.0)
    if devs:
        print("  ④ 确认时价 − band60（全体候选）：中位 %+.3f%% ｜ p25 %+.3f%% ｜"
              " p75 %+.3f%% ｜ 最大 %+.3f%%"
              % (quantile(devs, 0.5), quantile(devs, 0.25),
                 quantile(devs, 0.75), max(devs)))
        for th in (0.2, 0.5, 1.0, 1.5):
            keep = sum(1 for d in devs if d <= th)
            print("     有符号偏离 ≤ %.1f%% 的候选：%d / %d = %.1f%%"
                  % (th, keep, len(devs), 100.0 * keep / len(devs)))
        neg = sum(1 for d in devs if d <= 0)
        print("     其中确认时价已 ≤ band60（根本不构成追高）：%d / %d = %.1f%%"
              % (neg, len(devs), 100.0 * neg / len(devs)))


# ═══════════════════════════════════════════════════════ 主体

def run(args) -> int:
    ctx = Ctx()
    print("=" * 78)
    print("「限价挂 band60」 vs 「确认后市价进场」 · 参与率与肥尾（2026-12-15）")
    print("=" * 78)
    print("  15m %d 根 ｜ %s → %s" % (len(ctx.b15), fmt(ctx.b15[0].ts),
                                      fmt(ctx.b15[-1].ts)))
    print("  5m  %d 根 ｜ %s → %s" % (len(ctx.b5), fmt(ctx.b5[0].ts),
                                      fmt(ctx.b5[-1].ts)))
    print("  策略：%s（参数照抄 production_params()，一个都不改）" % (CH.KIND,))
    print("  ttl=%d ｜ stop_range_n=%d ｜ cost_pct(限价往返)=%.2f%% ｜ "
          "48h 熔断=%d 根"
          % (TTL, ctx.params.stop_range_n, ctx.params.cost_pct,
             T.CHAN_HORIZON_BARS))

    cands, by_ci, sigs = enumerate_candidates(ctx)
    if len(cands) != 391:
        warnings.warn(
            "候选数从 391 变成了 %d —— 探测器行为变了（另一个子代理正在把"
            "确认层改到 5m 网格）。本脚本所有分母随之换成 %d，报告里必须注明。"
            % (len(cands), len(cands)))
        print("  ★ 候选数 %d != 391（探测器行为已变，分母按 %d 记）"
              % (len(cands), len(cands)))
    selfcheck(ctx, cands, by_ci, sigs)

    if args.limit:
        cands = cands[:args.limit]
        print("  ★ --limit %d：只跑前 %d 条候选（快速自测）"
              % (args.limit, args.limit))

    cost_limit = COST_LIMIT_IN
    cost_market = COST_MARKET_IN
    if args.cost is not None:
        cost_market = float(args.cost)
        print("  ★ --cost %.4f%%：市价腿成本被手动覆盖（成本敏感度用）"
              % cost_market)

    specs = variant_specs(args.variant, float(args.dev), int(args.n))
    table: List[Dict[str, object]] = []
    all_rows: Dict[str, List[Dict[str, object]]] = {}
    for spec in specs:
        s, rows = eval_variant(ctx, cands, by_ci, spec, cost_limit,
                               cost_market, args.stop, args.verbose)
        table.append(s)
        all_rows[str(s["name"])] = rows
        print("  ... %-14s 进场 %d/%d = %.1f%% ｜ 净合计 %+.2f U"
              % (s["name"], s["traded"], s["cand"], s["part"], s["total"]))
        if args.variant != "ALL":
            print_detail(s)

    print("")
    print("=" * 78)
    print("汇总表（9 行：V0 + V1 + 4×V2 + 3×V3）")
    print("=" * 78)
    print("  止损口径 = %s" % ("atr（stop = 入场 − 近10根最大振幅，距离不随入场价变）"
                              if args.stop == "atr" else
                              "prod（resolve_stop 取最远，含通道候选）"))
    print_summary_table(table, len(cands))

    # ---- 止损口径敏感度：入场价抬高后，通道候选会压过 atr（这不是调参，是换口径）
    if args.variant == "ALL" and args.stop == "atr" and not args.limit:
        print("")
        print("=" * 78)
        print("止损口径敏感度（同一批候选，止损改用生产公式取最远，含通道候选）")
        print("=" * 78)
        print("  为什么必须看：市价入场比 band60 高 ~1.2%，通道下沿离得更远，")
        print("  于是 resolve_stop 的 channel 候选会大量压过 atr —— 止损中位从")
        print("  ~0.5% 撑到 ~1.4%，出场分布与 R 分布整体改变。")
        sens = []
        for nm, mode_, dev_, n_ in (("V1", "market", None, 0),
                                    ("V2-0.5%", "market_dev", 0.5, 0),
                                    ("V3-N2", "limit_then_market", None, 2)):
            spec = {"name": nm + "/prod", "mode": mode_, "dev": dev_, "n": n_}
            s, rows = eval_variant(ctx, cands, by_ci, spec, cost_limit,
                                   cost_market, "prod", False)
            sens.append(s)
        print_summary_table(sens, len(cands))

    # ---- 成本敏感度：V1 同一批出场，只换成本
    if args.variant in ("ALL", "V1"):
        print("")
        print("=" * 78)
        print("成本敏感度（V1 纯市价，出场完全相同，只换往返成本）")
        print("=" * 78)
        v1 = [r for r in all_rows.get("V1", []) if r.get("traded")]
        if v1:
            ser = serialize(ctx, v1)
            print("  （串行口径 = 同一时间只持一笔，才是账户能拿到的；"
                  "非串行把重叠风险相加）")
            for c in (0.07, 0.10, 0.14):
                nets = []
                for r in v1:
                    p = pnl_of(float(r["entry"]), float(r["stop"]),
                               float(r["exit_px"]), c)
                    if p["ok"]:
                        nets.append(p["net"])
                if not nets:
                    continue
                srt = sorted(nets, reverse=True)
                wins = sum(1 for v in nets if v > 0)
                print("  成本 %.2f%% → 合计 %+.2f U ｜ 均值 %+.3f U ｜ 胜率 %.0f%%"
                      " ｜ 去top1 %+.2f U ｜ 去top3 %+.2f U"
                      % (c, sum(nets), sum(nets) / len(nets),
                         100.0 * wins / len(nets), sum(srt[1:]),
                         sum(srt[3:])))
                nets2 = []
                for r in ser:
                    p = pnl_of(float(r["entry"]), float(r["stop"]),
                               float(r["exit_px"]), c)
                    if p["ok"]:
                        nets2.append(p["net"])
                srt2 = sorted(nets2, reverse=True)
                print("       串行：笔数 %d ｜ 合计 %+.2f U ｜ 去top1 %+.2f U ｜"
                      " 去top3 %+.2f U"
                      % (len(nets2), sum(nets2), sum(srt2[1:]),
                         sum(srt2[3:])))

    if args.variant in ("ALL", "V1"):
        drift_reference(ctx, cands,
                        [r for r in all_rows.get("V1", []) if r.get("traded")],
                        cost_market)

    # ---- 出场分布（每一档都要报，缺一格就等于藏了一种结局）
    print("")
    print("=" * 78)
    print("出场分布（笔数；成交即止损 = 止损被打在**成交那根 5m** 上）")
    print("=" * 78)
    keys = [("stop", "停损"), (T.CHAN_BREAK_STOP_REASON, "low_stop"),
            (T.CHAN_BREAK_REASON, "有效跌破"), (T.CHAN_HORIZON_REASON, "48h熔断"),
            ("same_bar_stop", "└成交即损")]
    print("  %-12s %8s %8s %10s %10s %10s"
          % (("变体",) + tuple(k[1] for k in keys)))
    for s in table:
        vals = []
        for k, _l in keys:
            if k == "same_bar_stop":
                vals.append(str(s["same_bar"]))
            else:
                vals.append(str(s["reasons"].get(k, 0)))
        other = sum(v for k, v in s["reasons"].items()
                    if k not in [x[0] for x in keys])
        if other:
            vals[-1] = vals[-1] + " (+%d 其它)" % other
        print("  %-12s %8s %8s %10s %10s %10s" % tuple([s["name"]] + vals))

    # ---- 串行口径（同一时间只持一笔）—— 这才是账户能拿到的钱
    print("")
    print("=" * 78)
    print("串行口径（前一笔平掉之前，后面的信号一律放弃 = 仓库回测的既有约定）")
    print("=" * 78)
    print("  %-12s %8s %10s %10s %10s %10s" %
          ("变体", "串行笔数", "合计U", "均值U", "去top1", "去top3"))
    for s in table:
        ser = serialize(ctx, s["traded_rows"])
        nets = [float(r["net"]) for r in ser]
        srt = sorted(nets, reverse=True)
        print("  %-12s %8d %10.2f %10.3f %10.2f %10.2f"
              % (s["name"], len(nets), sum(nets),
                 sum(nets) / len(nets) if nets else 0.0,
                 sum(srt[1:]), sum(srt[3:])))
    print("  注：非串行的「合计U」把重叠持仓的风险相加，账户拿不到那么多；"
          "两者差多少 = 参与率的真实上限。")

    # ---- 止损距离与持仓长度
    print("")
    print("=" * 78)
    print("止损距离与持仓时长（市价入场把止损抬高了，这里量化）")
    print("=" * 78)
    print("  %-12s %10s %10s %10s %12s %10s" %
          ("变体", "止损%p10", "止损%中位", "止损%p90", "均持仓根", "中位持仓"))
    for s in table:
        hs = sorted(int(r["held"]) for r in s["traded_rows"])
        print("  %-12s %10.3f %10.3f %10.3f %12.1f %10d"
              % (s["name"], s["stop_p10"], s["stop_med"], s["stop_p90"],
                 (sum(hs) / len(hs)) if hs else 0.0,
                 hs[len(hs) // 2] if hs else 0))

    # ---- 肥尾集中度
    print("")
    print("=" * 78)
    print("肥尾集中度（用户判断标准：利润来自 1-2 笔就必须明写）")
    print("=" * 78)
    for s in table:
        nets = s["nets"]
        if not nets:
            continue
        srt = sorted(nets, reverse=True)
        total = s["total"]

        def share(x):
            return ("%.0f%%" % (100.0 * x / total)) if total > 0 else "n/a"

        print("  %-12s 合计 %+9.2f U ｜ top1 %+8.2f (%s) ｜ top2 %+8.2f (%s)"
              " ｜ top3 %+8.2f (%s) ｜ 去top1 %+.2f ｜ 去top3 %+.2f"
              % (s["name"], total, srt[0], share(srt[0]),
                 sum(srt[:2]), share(sum(srt[:2])),
                 sum(srt[:3]), share(sum(srt[:3])),
                 s["drop1"], s["drop3"]))

    if args.json:
        payload = {"candidates": [{"ci": ci, "filled": f} for ci, f in cands],
                   "stop_mode": args.stop, "variants": all_rows}
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
        print("\n  逐笔记录已写入：%s" % args.json)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="限价挂 band60 vs 确认后市价进场：参与率与肥尾")
    ap.add_argument("--variant", default="ALL",
                    choices=["ALL", "V0", "V1", "V2", "V3"],
                    help="ALL = 9 行汇总表（默认）")
    ap.add_argument("--dev", default="0.5%",
                    help="V2 的偏离上限，例如 0.5%% / 1.0%%")
    ap.add_argument("--n", type=int, default=2,
                    help="V3 限价等待根数（1/2/3）")
    ap.add_argument("--cost", default=None,
                    help="手动覆盖市价腿的往返成本（%%，成本敏感度用）")
    ap.add_argument("--limit", type=int, default=0,
                    help="只跑前 N 条候选（自测用，结论不完整）")
    ap.add_argument("--stop", default="atr", choices=["atr", "prod"],
                    help="止损口径：atr（默认，距离不随入场价变）/ "
                         "prod（生产公式取最远）")
    ap.add_argument("--json", default="", help="把逐笔记录写到这个文件")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    a.dev = float(str(a.dev).rstrip("%"))
    return run(a)


if __name__ == "__main__":
    sys.exit(main())