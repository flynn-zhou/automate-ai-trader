# -*- coding: utf-8 -*-
"""多针吞没（MPIN）· 回测（含参数敏感性 / 出场归因 / R 发散诊断）。

跑什么
------
把 ai_trader/trading/multipin.py 的事件集，按「同一时间只允许一单」串行成交，
在「入场 2 种 × 止损 3 种 × 止盈 3 种 × 无量阈值 4 档」上各跑一遍。

    入场 A  static  起涨点那根的开盘价（历史价，挂上去等）
    入场 B  mid     EMA144/169 中间价逐根跟随（被下穿即成交）

    止损 V1  ema200_3m          收盘跌破 3m EMA200 就走（用户 2026-12-12 指定口径）
    止损 V2  ema200_15m         同一套「收盘破线」，线换成 15m EMA200（更宽）

    ★★ 2026-12-14 用户裁决：原来还有一个 ema200_3m_minstop 变体（止损距离
       < 0.40% 的单直接不做）。那是「最小止损」这个概念的又一处分身，已随
       全系统的删除一起消失 —— 现在只剩两种止损口径，没有最小距离闸。

    止盈 T1  pin  最近一根针的极值
    止盈 T2  none 不设固定止盈，只跟移动止损（让赢家跑）
    止盈 T3  2r   入场 + 2×risk0

**为什么必须报 R 的发散**：EMA200 贴着入场价时 risk0 -> 0，R 会炸成 ±几十。
标准样本就是 risk0 = 41 点 = 0.09%（+6.77R 那笔）。同一个机制在反方向就是
−20R。所以本工具额外报「risk0% 分位」和「剔除 risk0<0.15% 之后」的数，
不允许只拿总 R 说话——这正是本仓「先分解、再结论」的规矩。

成本口径
--------
cost_pct = 0.09% 往返，按名义计价 -> 点数 = 成交价 × 0.0009，再用 risk0 换成 R。

防偷未来
--------
成交只用挂单之后的 bar；止损/止盈只读当根及以前的收盘；
15m 止损线走 align_closed，只取已收盘的那根。

用法
----
    python tools/bt_multipin.py                 # 主矩阵 + 归因
    python tools/bt_multipin.py --sweep         # 参数敏感性
    python tools/bt_multipin.py --trace 2026-12-12
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import os
import sqlite3
import sys
from typing import Dict, List, NamedTuple, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading.multipin import (  # noqa: E402
    Bar, Context, Params, Signal, detect,
)
# ★★ 2026-12-15：成交判定**不再有第二份实现**。
#   以前这里自己写了一套（`bars[j].l <= px` + `min(bars[j].o, px)`），
#   和 `thesis.run()` 里那套是两份可以各自漂开的判据 —— 而它确实漂了：
#   自己这份只判「价格走到没」，**没有挂单锚点闸**（挂单发生在确认根收盘
#   之后，那根及更早的 h/l 属于过去）。所以成交判定的口径只有
#   `thesis.fill_allowed()` 一份：锚点闸 + 方向触发 + 成交价全在里面。
from ai_trader.trading.thesis import (  # noqa: E402
    ORDER_LIMIT, fill_allowed, fill_anchor_ok, side_of_direction,
)

DB = os.path.join("data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)

EXIT_TP = "tp"
EXIT_STOP = "stop"
EXIT_TIME = "time"

DIR = {"up": 1, "down": -1}


class Trade(NamedTuple):
    side: str
    depth: int
    vol_ratio: float
    trend_pct: float
    confirm_ts: int
    fill_ts: int
    exit_ts: int
    entry: float
    exit: float
    risk0: float
    risk0_pct: float
    exit_reason: str
    r_gross: float
    r_net: float


def _ts(ms: int) -> str:
    return (dt.datetime.utcfromtimestamp(ms / 1000) + LOCAL).strftime("%Y-%m-%d %H:%M")


def load(iv: str) -> List[Bar]:
    con = sqlite3.connect("file:%s?mode=ro" % DB.replace("\\", "/"), uri=True)
    try:
        return [Bar(*r) for r in con.execute(
            "select open_time,o,h,l,c,v from klines where interval=? order by open_time", (iv,))]
    finally:
        con.close()


def simulate(bars: Sequence[Bar], ctx: Context, sigs: Sequence[Signal], p: Params,
             entry_mode: str, stop_mode: str, tp_mode: str = "pin",
             skip_reasons: Optional[Dict[str, int]] = None,
             side_filter: Optional[str] = None) -> List[Trade]:
    """串行模拟：同一时间只允许一单（挂单中或持仓中都算占用）。"""
    trades: List[Trade] = []
    n = len(bars)
    free_from = 0
    for s in sigs:
        if side_filter and s.side != side_filter:
            continue
        d = DIR[s.side]
        if s.order_from_i < free_from:
            if skip_reasons is not None:
                skip_reasons["busy"] = skip_reasons.get("busy", 0) + 1
            continue

        # ---- 挂单阶段 ----
        # ★★ 2026-12-15：判据从「这里自己写的那套」换成 `thesis.fill_allowed()`。
        #
        #   挂单**锚点** = 确认根的开盘时刻（`confirm_i` 那根）：出单发生在
        #   它的收盘之后，所以那根及更早的 h/l 属于过去，不许拿来判成交。
        #   `s.order_from_i` 目前恰好等于 `confirm_i + 1`（见 multipin.detect），
        #   也就是说这条闸在这份工具上**本来就成立** —— 但那是「检测器恰好
        #   这么实现」，不是判据；换个检测器（例如 `multipin_plan._fill_scan`
        #   从 `ci` 自己开始扫）就会当场变成偷未来。所以闸放在判据里，
        #   不放在「希望调用方起点是对的」里。
        armed_ts = int(bars[s.confirm_i].ts)
        fill_i = None
        fill_px = None
        for j in range(s.order_from_i, min(s.order_from_i + p.order_ttl_bars, n)):
            px = s.entry_static if entry_mode == "static" else ctx.band_mid[j - 1]
            if px is None:
                continue
            # 入场一律是**限价**单（static = 起涨点开盘价，mid = 通道中间价），
            # 方向由 Signal.side（= thesis 的 UP/DOWN 字面值）折成 buy/sell。
            got = fill_allowed(
                side_of_direction(s.side), ORDER_LIMIT, float(px),
                armed_ts, int(bars[j].ts),
                float(bars[j].o), float(bars[j].h), float(bars[j].l))
            if got is None:
                continue
            fill_i, fill_px = j, got
            break
        # ★★ 硬闸（不是 warning）：成交根必须**严格晚于**确认根。
        #
        #   偷未来在这个工具里的形状就是「用收盘之后才知道的挂单价，去成交
        #   收盘之前的价格」。这类错不会崩、不会报警，只会让回测多出几笔
        #   生产里永远进不来的单（实测：15m回调通道多 29 条候选里 10 条
        #   是这种，其中一笔 +1525U 是唯一的大赢家）。所以这里直接 raise ——
        #   宁可跑不完，也不要跑出一个偏乐观的曲线。
        if fill_i is not None and not fill_anchor_ok(armed_ts,
                                                    int(bars[fill_i].ts)):
            raise ValueError(
                "成交根必须严格晚于确认根，否则就是把收盘后才知道的挂单价，"
                "去成交收盘前的价格：fill_i=%d ts=%s <= confirm_i=%d ts=%s"
                "（side=%s entry_mode=%s px=%.4f）"
                % (fill_i, _ts(int(bars[fill_i].ts)), int(s.confirm_i),
                   _ts(armed_ts), s.side, entry_mode, float(fill_px or 0.0)))
        if fill_i is None:
            if skip_reasons is not None:
                skip_reasons["no_fill"] = skip_reasons.get("no_fill", 0) + 1
            free_from = min(s.order_from_i + p.order_ttl_bars, n)
            continue

        # ---- 初始风险（到移动止损线）----
        stop_line = ctx.m15_ema_trail[fill_i] if stop_mode == "ema200_15m" else ctx.ema_trail[fill_i]
        if stop_line is None:
            if skip_reasons is not None:
                skip_reasons["no_stop_line"] = skip_reasons.get("no_stop_line", 0) + 1
            free_from = fill_i + 1
            continue
        risk0 = (fill_px - stop_line) if s.side == "up" else (stop_line - fill_px)
        # ★ 2026-12-14：删除止损下限时这里丢了这个赋值（贸易记账用，不是定仓参数）。
        #   口径与 bt_mpin3.py:153 一致：初始风险占成交价的百分比。
        risk0_pct = risk0 / fill_px * 100.0 if fill_px else 0.0
        if risk0 <= 0:
            if skip_reasons is not None:
                skip_reasons["stop_wrong_side"] = skip_reasons.get("stop_wrong_side", 0) + 1
            free_from = fill_i + 1
            continue
        # ★★ 2026-12-14 用户裁决：原来的「止损距离 < 下限就跳过」
        #   （stop_too_tight 那一支）随「最小止损」概念一起删除。
        #   窄止损现在照常成交 —— 止损只由结构决定，杠杆 = 风险 ÷ 止损距离。

        # ---- 止盈价 ----
        if tp_mode == "pin":
            tp = s.tp
        elif tp_mode == "2r":
            tp = fill_px + d * 2.0 * risk0
        else:
            tp = None

        # ---- 持仓阶段 ----
        exit_i, exit_px, reason = None, None, None
        for j in range(fill_i, min(fill_i + p.max_hold_bars, n)):
            line = ctx.m15_ema_trail[j] if stop_mode == "ema200_15m" else ctx.ema_trail[j]
            # 保守：同一根里止损与止盈都成立时按止损算（不给自己挑好的那份）
            if line is not None and ((s.side == "up" and bars[j].c < line)
                                     or (s.side == "down" and bars[j].c > line)):
                exit_i, exit_px, reason = j, bars[j].c, EXIT_STOP
                break
            if tp is not None:
                if (s.side == "up" and bars[j].h >= tp) or (s.side == "down" and bars[j].l <= tp):
                    exit_i, exit_px, reason = j, tp, EXIT_TP
                    break
        if exit_i is None:
            j = min(fill_i + p.max_hold_bars, n) - 1
            exit_i, exit_px, reason = j, bars[j].c, EXIT_TIME

        gross_pts = (exit_px - fill_px) * d
        cost_pts = fill_px * p.cost_pct / 100.0
        trades.append(Trade(
            side=s.side, depth=s.depth, vol_ratio=s.vol_ratio, trend_pct=s.trend_pct,
            confirm_ts=bars[s.confirm_i].ts, fill_ts=bars[fill_i].ts, exit_ts=bars[exit_i].ts,
            entry=fill_px, exit=exit_px, risk0=risk0, risk0_pct=risk0_pct,
            exit_reason=reason,
            r_gross=gross_pts / risk0, r_net=(gross_pts - cost_pts) / risk0))
        free_from = exit_i + 1
    return trades


def stats(rs: Sequence[float]) -> Dict[str, float]:
    n = len(rs)
    if n == 0:
        return {"n": 0, "mean": 0.0, "t": 0.0, "total": 0.0, "win": 0.0, "ci_lo": 0.0, "ci_hi": 0.0}
    mean = sum(rs) / n
    total = sum(rs)
    win = sum(1 for r in rs if r > 0) / n * 100.0
    if n > 1:
        sd = math.sqrt(sum((r - mean) ** 2 for r in rs) / (n - 1))
        se = sd / math.sqrt(n) if sd else 0.0
        t = mean / se if se else 0.0
        ci = 1.96 * se
    else:
        t, ci = 0.0, 0.0
    return {"n": n, "mean": mean, "t": t, "total": total, "win": win,
            "ci_lo": mean - ci, "ci_hi": mean + ci}


def line(tag: str, rs: Sequence[float], width: int = 30) -> str:
    s = stats(rs)
    return ("%-*s n=%4d 均R净%+7.3f 总R净%+8.2f 胜率%5.1f%% t=%+5.2f CI[%+.3f,%+.3f]" % (
        width, tag, s["n"], s["mean"], s["total"], s["win"], s["t"], s["ci_lo"], s["ci_hi"]))


def pct(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return s[k]


def attribution(tr: Sequence[Trade]) -> None:
    """出场归因：每一种出场各多少笔、各贡献多少 R。"""
    by: Dict[str, List[float]] = {}
    for t in tr:
        by.setdefault(t.exit_reason, []).append(t.r_net)
    print("   出场归因（R 净合计 / 笔数 / 均R）:")
    for reason in sorted(by):
        rs = by[reason]
        print("     %-5s 合计%+8.2f  n=%4d  均%+7.3f" % (
            reason, sum(rs), len(rs), sum(rs) / len(rs)))


def forward_diag(bars: Sequence[Bar], ctx: Context, sigs: Sequence[Signal]) -> None:
    """信号之后价格往哪走（完全不依赖止损/止盈设计），并按「多针深度 / 无量程度」切分。

    为什么先做这个：变体矩阵全负，但负的原因可能有两个完全不同的来源——
    (a) 方向/前提本身不成立；(b) 前提成立、但出场设计把利润磨掉了。
    这个体检只用「信号那根收盘」之后 N 根的收盘价，能一次性分开两者。

    三种入场：
        market  信号收盘价立刻市价进（不等回踩）
        limit   等回到起涨点/起跌点再进（策略实际做法，只统计真的回到的）
    全部收益都乘了方向系数，所以「正 = 站在策略这一边是对的」。

    ★ 判据必须用「往返成本 0.09%」当尺：前向收益比成本小一个数量级时，
      讨论止损怎么放都没有意义。
    """
    horizons = (12, 48, 240)
    cost_pct = Params().cost_pct

    def market_ret(rows: Sequence[Signal], h: int) -> List[float]:
        out = []
        for s in rows:
            i = s.confirm_i
            if i + h < len(bars):
                out.append((bars[i + h].c / bars[i].c - 1.0) * 100.0 * DIR[s.side])
        return out

    def limit_ret(rows: Sequence[Signal], h: int) -> List[float]:
        out = []
        for s in rows:
            px = s.entry_static
            armed_ts = int(bars[s.confirm_i].ts)
            fill = None
            for j in range(s.order_from_i, min(s.order_from_i + 48, len(bars))):
                # ★ 同一份判据：成交判定只有 thesis.fill_allowed() 一处
                #   （这里以前也是自己写的一套价格判据，同样漏了锚点闸）。
                if fill_allowed(
                        side_of_direction(s.side), ORDER_LIMIT, float(px),
                        armed_ts, int(bars[j].ts), float(bars[j].o),
                        float(bars[j].h), float(bars[j].l)) is None:
                    continue
                if not fill_anchor_ok(armed_ts, int(bars[j].ts)):
                    raise ValueError(
                        "成交根必须严格晚于确认根，否则就是把收盘后才知道的"
                        "挂单价，去成交收盘前的价格：fill_i=%d <= confirm_i=%d"
                        % (j, int(s.confirm_i)))
                fill = j
                break
            if fill is not None and fill + h < len(bars):
                out.append((bars[fill + h].c / px - 1.0) * 100.0 * DIR[s.side])
        return out

    def row(tag: str, rows: Sequence[Signal]) -> None:
        if not rows:
            print("   %-22s n=0" % tag)
            return
        cells = []
        for h in horizons:
            m, l = market_ret(rows, h), limit_ret(rows, h)
            cells.append("h%-3d 市%+6.3f%% 限%+6.3f%%(n%d)" % (
                h, (sum(m) / len(m)) if m else 0.0,
                (sum(l) / len(l)) if l else 0.0, len(l)))
        print("   %-22s n=%4d  %s" % (tag, len(rows), "  ".join(cells)))

    print("\n== 信号之后的前向收益（已按方向翻转：正 = 策略方向对）==")
    print("   往返成本 = 0.09%%，所以「限价 +0.02%%」这种量级等于没有")
    row("全部", sigs)
    for side in ("up", "down"):
        row("方向=" + side, [s for s in sigs if s.side == side])
    print("   -- 按多针深度（depth=2 一对，3=连续三针…）")
    for dpt in (2, 3, 4):
        sel = [s for s in sigs if s.depth == dpt] if dpt < 4 else [s for s in sigs if s.depth >= 4]
        row("depth%s" % ("=2" if dpt == 2 else ("=3" if dpt == 3 else ">=4")), sel)
    print("   -- 按无量程度（vol_ratio = 近20根中位量/长期中位量，越小越无量）")
    for lo, hi, tag in ((0.0, 0.60, "<=0.60"), (0.60, 0.80, "0.60-0.80"),
                        (0.80, 0.90, "0.80-0.90")):
        row("vol_ratio " + tag, [s for s in sigs if lo < s.vol_ratio <= hi])
    print("   -- 基线（无条件漂移，用来区分「信号有信息」与「大盘在动」）")
    for h in horizons:
        base = [(bars[i + h].c / bars[i].c - 1.0) * 100.0
                for i in range(0, len(bars) - h, 12)]
        if base:
            print("   全样本 h=%-3d n=%5d 均%+7.3f%%" % (h, len(base), sum(base) / len(base)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="多针吞没回测")
    ap.add_argument("--fwd", action="store_true", help="只做前向收益体检")
    ap.add_argument("--sweep", action="store_true", help="参数敏感性")
    ap.add_argument("--trace", default=None, help="打印某一天的逐笔（YYYY-MM-DD，本地时区）")
    ap.add_argument("--vol-ratio", type=float, default=None)
    ap.add_argument("--base-days", type=int, default=None)
    a = ap.parse_args(argv)

    if not os.path.exists(DB):
        print("缺 %s，先跑 tools/mp_fetch_klines.py" % DB)
        return 2

    base = Params()
    p = base._replace(
        vol_ratio_max=a.vol_ratio if a.vol_ratio is not None else base.vol_ratio_max,
        vol_base_days=a.base_days if a.base_days is not None else base.vol_base_days,
    )
    b3, b15, b1 = load("3m"), load("15m"), load("1h")
    print("数据: 3m %d 根 %s -> %s" % (len(b3), _ts(b3[0].ts), _ts(b3[-1].ts)))
    print("主线参数: 无量阈值=%.2f(基准%d天) 突出>=%.0f点 TTL=%d根 超时=%d根 成本=%.2f%%" % (
        p.vol_ratio_max, p.vol_base_days, p.pin_min_protrude_pts,
        p.order_ttl_bars, p.max_hold_bars, p.cost_pct))

    ctx = Context(b3, b1, b15, p)
    drops: Dict[str, int] = {}
    sigs = detect(b3, ctx, p, drops)
    span_days = (b3[-1].ts - b3[0].ts) / 86_400_000
    print("\n== 事件生成 ==")
    print("出单事件 %d 个（%.2f/天）。被拒原因: %s" % (len(sigs), len(sigs) / span_days, drops))
    print("多针深度: %s" % {d: sum(1 for s in sigs if s.depth == d)
                            for d in sorted({s.depth for s in sigs})})
    print("方向: up=%d down=%d" % (sum(1 for s in sigs if s.side == "up"),
                                   sum(1 for s in sigs if s.side == "down")))

    if a.fwd:
        forward_diag(b3, ctx, sigs)
        return 0

    if a.sweep:
        print("\n== 参数敏感性（均R净 / n / t / 胜率）==")
        hdr = "%-9s %-7s %-6s" % ("入场", "止损", "止盈")
        vols = [0.70, 0.80, 0.90, None]
        print(hdr + "".join("%22s" % ("无量<%.2f" % v if v else "无量关") for v in vols))
        # 事件集按阈值缓存（detect 是慢的那一步）
        cache = {}
        for v in vols:
            pp = p._replace(vol_ratio_max=(v if v is not None else 9.99))
            cache[v] = detect(b3, ctx, pp, {})
        for entry_mode in ("static", "mid"):
            for stop_mode in ("ema200_3m", "ema200_15m"):
                for tp_mode in ("pin", "none", "2r"):
                    row = "%-9s %-7s %-6s" % (entry_mode, stop_mode.replace("ema200_", ""), tp_mode)
                    for v in vols:
                        pp = p._replace(vol_ratio_max=(v if v is not None else 9.99))
                        tr = simulate(b3, ctx, cache[v], pp, entry_mode, stop_mode, tp_mode)
                        s = stats([t.r_net for t in tr])
                        row += "%22s" % ("%+.3f n=%d t=%+.1f" % (s["mean"], s["n"], s["t"]))
                    print(row)
        return 0

    print("\n== 主矩阵 ==")
    results = {}
    for entry_mode in ("static", "mid"):
        for stop_mode in ("ema200_3m", "ema200_15m"):
            for tp_mode in ("pin", "none", "2r"):
                skip: Dict[str, int] = {}
                tr = simulate(b3, ctx, sigs, p, entry_mode, stop_mode, tp_mode, skip)
                key = (entry_mode, stop_mode, tp_mode)
                results[key] = tr
                print("\n-- 入场=%s 止损=%s 止盈=%s" % (entry_mode, stop_mode, tp_mode))
                print("   " + line("全部", [t.r_net for t in tr]))
                print("   跳过: %s" % skip)
                if tr:
                    rp = [t.risk0_pct for t in tr]
                    med_risk = pct(rp, 0.50)
                    cost_r = (p.cost_pct / med_risk) if med_risk else float("nan")
                    print("   risk0%%分位: p10=%.3f p50=%.3f p90=%.3f  成本R(按中位) = %.2fR" % (
                        pct(rp, 0.10), med_risk, pct(rp, 0.90), cost_r))
                    wide = [t.r_net for t in tr if t.risk0_pct >= 0.15]
                    if wide and len(wide) < len(tr):
                        print("   " + line("剔除 risk0<0.15%%", wide))
                attribution(tr)
                for side in ("up", "down"):
                    ss = [t.r_net for t in tr if t.side == side]
                    if ss:
                        print("   " + line("  " + side, ss))

    if a.trace:
        want = a.trace
        print("\n== %s 逐笔（本地时区）==" % want)
        for (entry_mode, stop_mode, tp_mode), tr in results.items():
            rows = [t for t in tr if _ts(t.confirm_ts).startswith(want)]
            if not rows:
                continue
            print("-- 入场=%s 止损=%s 止盈=%s" % (entry_mode, stop_mode, tp_mode))
            for t in rows:
                print("   %s %s 确认%s 成交%s@%.1f 出场%s@%.1f 风险%.1f点(%.3f%%) %s R净%+.2f" % (
                    t.side, "d%d" % t.depth, _ts(t.confirm_ts), _ts(t.fill_ts), t.entry,
                    _ts(t.exit_ts), t.exit, t.risk0, t.risk0_pct, t.exit_reason, t.r_net))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())