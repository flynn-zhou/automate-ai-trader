# -*- coding: utf-8 -*-
"""ERM-C：「三次警惕」出场规则的历史回测。

要回答的问题
------------
用户 2026-11-27 那单（#41 空 0.035）浮盈做到 +1.08R，最后被止损打成
-1.02R，回吐 2.10R。他的判断是：**看到价格站不回、反向成立时就该认输
出场，而不是死等止损**。这个判断对不对、阈值取多少，必须用历史数据说话，
不能凭感觉写死 0.8R。

规则（用户 2026-11-27 裁决，已定案）
----------------------------------
三项「警惕」，全部用**收盘价**判定（插针不算）：

  ① 向下突破失败  收盘自极值反抽 >= 0.5R
  ② 回到入场价    收盘越过入场价
  ③ 突破之前边界  收盘越过入场前的结构边界（N 根 15m 的极值）

约束：
  · 同一根 K 最多计一次，三项按 ①②③ 优先级取一条；
  · 「站回」用收盘价，且**不要求是下一根** —— 允许后续连续 N 根组合确认；
  · 三项齐备 → 全平。

回测维度
--------
  MFE 激活阈值 ∈ {0.5, 0.8, 1.0} R   浮盈没到这条线，规则不启动
  站回确认窗口 N ∈ {1, 2, 3} 根      防止插针误触

输出「实际 R 总和 vs 规则 R 总和」，据此决定 B 是否上线、参数取哪一组。

用法
----
    python tools/bt_erm.py                    # 全量扫参
    python tools/bt_erm.py --csv out.csv      # 另存逐笔明细
    python tools/bt_erm.py --lookback 32      # 边界回看窗口（15m 根数）
"""
from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys
import time
from typing import Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.market import official as _off           # noqa: E402

DEFAULT_DB = os.path.join(ROOT, "data", "market_trade.db")
M1 = 60_000
M15 = 15 * M1

# 反抽判定：自极值回吐的比例（R 的倍数）
RETRACE_R = 0.5


# --------------------------------------------------------------------------
# 行情
# --------------------------------------------------------------------------
def load_1m(symbol: str, start_ms: int, end_ms: int) -> List[tuple]:
    """拉官方 1m K 线，返回 [(ts, o, h, l, c), ...]。"""
    now = int(time.time() * 1000)
    raw = _off.fetch_range(_off.DEFAULT_FAPI, symbol, "1m",
                           start_ms, end_ms=end_ms) or []
    out = []
    for x in raw:
        b = _off.parse_ohlcv(x, M1, now_ms=now)
        if b is None:
            continue
        out.append((int(b[0]), float(b[1]), float(b[2]), float(b[3]),
                    float(b[4])))
    out.sort(key=lambda z: z[0])
    return out


def to_15m(bars_1m: List[tuple]) -> List[tuple]:
    """1m 聚合 15m：[(ts, o, h, l, c), ...]。"""
    buckets: Dict[int, list] = {}
    for ts, o, h, l, c in bars_1m:
        k = ts - (ts % M15)
        b = buckets.get(k)
        if b is None:
            buckets[k] = [o, h, l, c]
        else:
            b[1] = max(b[1], h)
            b[2] = min(b[2], l)
            b[3] = c
    return [(k, v[0], v[1], v[2], v[3]) for k, v in sorted(buckets.items())]


def structure_boundary(bars_15m: List[tuple], entry_ts: int,
                       side: str, lookback: int) -> Optional[float]:
    """入场前那一段的结构边界。

    空单 = 最近 `lookback` 根 15m 的最高价（三引线/反包的上影线顶点）；
    多单 = 最低价。

    ★ 只取**整根收完**在入场时刻之前的 15m（`k + 15m <= entry_ts`）。
      若把「包含入场的那根」也算进来，它的最高/最低可能来自入场**之后**
      的走势 —— 那是未来函数，回测会系统性偏乐观。
      实测 #41：入场 13:34，含入场那根 13:30 的 15m 高点是入场后的价格，
      而真正的结构边界是 10:15/10:30 那组三引线的 61858。
    """
    prior = [b for b in bars_15m if b[0] + M15 <= entry_ts][-lookback:]
    if not prior:
        return None
    # ★★ 2026-11-29（C 批）：不再自己算边界，直接调产品代码。
    #
    #   原来这里是 `max(high) if side == "short" else min(low)` ——
    #   与 `expectation.boundary_from_bars` 的**方向正好相反**，而
    #   本文件第 123 行起又明写着「回测直接调用产品代码，规则本体只此一份」。
    #   于是规则本体是一份、它的输入边界是两份：回测说 A、线上跑 B，
    #   而且这种漂移**任何测试都发现不了**（两边各自都"自洽"）。
    #
    #   实测差异极大：同一批仓，③ 按回测口径命中 5.0%、
    #   按线上的（反向）口径命中 94.6% —— 19 倍。
    #
    #   现在边界只剩一个来源。方向语义见 `boundary_from_bars` 的注释：
    #   多单跌破前低、空单涨破前高。
    from ai_trader.trading import expectation as _ex
    _b = _ex.boundary_from_bars(bars_15m, side=side, lookback=lookback,
                               before_ts=entry_ts)
    return float(_b) if _b else None


# --------------------------------------------------------------------------
# 规则本体
# --------------------------------------------------------------------------
def simulate(bars: List[tuple], side: str, entry: float, r_dist: float,
             boundary: Optional[float], mfe_thr: float, n_win: int,
             exit_ts: int) -> Optional[dict]:
    """在给定参数下回放一笔仓，返回规则出场结果。

    返回 None 表示规则**从未触发**（这笔仓按原样走完，等同于实际）。

    ★ 2026-11-27：改成**直接调用产品代码** `ai_trader.trading.expectation`。
      以前这里有一份独立实现，等于「同一个判定两个来源」——
      回测说 A、线上跑 B，而 B 漂移了回测根本发现不了。
      现在回测参数（mfe_thr / n_win）通过临时改写模块常量注入，
      规则本体只此一份。
    """
    from ai_trader.trading import expectation as _ex

    _save = (_ex.MFE_ACTIVATE_R, _ex.STAND_BACK_N)
    _ex.MFE_ACTIVATE_R = float(mfe_thr)
    _ex.STAND_BACK_N = int(n_win)
    try:
        d = -1.0 if side == "short" else 1.0
        # R 距离由调用方给（|入场 - 止损|），转成等效止损价喂给 evaluate
        stop = entry + r_dist if side == "short" else entry - r_dist
        ext = entry
        closes: List[float] = []
        best_r = 0.0
        state: dict = {}

        for ts, _o, hi, lo, cl in bars:
            if ts > exit_ts:
                break
            closes.append(float(cl))
            # 运行极值：空单看最低、多单看最高
            ext = min(ext, float(lo)) if side == "short" else max(ext, float(hi))
            # 浮盈一律用收盘价算（插针不算）—— 用户定案
            fav = (entry - cl) if side == "short" else (cl - entry)
            r_now = fav / r_dist if r_dist else 0.0
            if r_now > best_r:
                best_r = r_now

            res = _ex.evaluate(closes, side=side, entry=entry, stop=stop,
                               boundary=float(boundary or 0.0), extreme=ext,
                               mfe_r=best_r, state=state)
            state = {"warned": res["warned"]}
            if res["fire"]:
                return {"exit": float(cl), "ts": ts,
                        "r": ((cl - entry) * d) / r_dist if r_dist else 0.0,
                        "best_r": best_r}
        return None
    finally:
        _ex.MFE_ACTIVATE_R, _ex.STAND_BACK_N = _save


# --------------------------------------------------------------------------
# 主力
# --------------------------------------------------------------------------
def load_trades(con, symbol: str) -> List[dict]:
    """取可回测的已平仓记录。

    有效性判据（不满足就跳过，别拿脏数据凑样本）：
      · 已平仓、入场/出场价 > 0
      · 止损在正确一侧（空单止损 > 入场，多单 < 入场）
      · R 距离 > 0
      · **R 距离占入场价的比例合理**（0.05% ~ 5%）
      · **出场价 != 入场价**（占位记录，盈亏恒 0，评不了）
      · close_reason 不含「占位」

    ★ 前三条远远不够。实测 27 笔里只有 4 笔能用于 R 分析：
      #19~#31 的 stop_price 是历史脏值，|R| 算出 17332/15418/14030 点，
      这类样本浮盈永远够不到 0.5R 阈值 → 规则「从不触发」，
      扫描结果会退化成「改规则没用」的假象。
      #22/#25/#26/#28/#29/#31~#39 出场价 = 入场价，是占位记录，
      实际 R 恒 0，同样不能进样本。
    """
    out: List[dict] = []
    skipped: List[Tuple[int, str]] = []
    # ★ 必须按 symbol 过滤：行情只拉 BTCUSDT，混进 ETH 的单会被
    #   拿 BTC 的价格回测 —— 结论全是噪声。
    for r in con.execute(
            "SELECT id, side, qty, entry_ts, entry_price, exit_ts, exit_price,"
            " stop_price, COALESCE(close_reason,'') FROM trades"
            " WHERE symbol = ? AND exit_ts IS NOT NULL AND entry_ts IS NOT NULL"
            "   AND entry_price > 0 AND exit_price > 0 AND stop_price > 0"
            "   AND exit_ts > entry_ts ORDER BY id", (symbol,)):
        tid, side, qty, e_ts, entry, x_ts, xp, stop, why = r
        tid = int(tid)
        side = str(side or "").lower()
        if side not in ("long", "short"):
            skipped.append((tid, "方向不明"))
            continue
        entry, xp, stop = float(entry), float(xp), float(stop)
        if side == "short" and not stop > entry:
            skipped.append((tid, "止损不在亏损侧"))
            continue
        if side == "long" and not stop < entry:
            skipped.append((tid, "止损不在亏损侧"))
            continue
        r_dist = abs(entry - stop)
        if r_dist <= 0:
            skipped.append((tid, "R 距离为 0"))
            continue
        pct = r_dist / entry
        if not (0.0005 <= pct <= 0.05):
            skipped.append((tid, "R 距离离谱 %.2f%%（止损记错）" % (pct * 100)))
            continue
        if abs(xp - entry) < 1e-9:
            skipped.append((tid, "出场价=入场价（占位）"))
            continue
        if "占位" in why and "补记" not in why:
            # ★ 只拒「仍然是占位」的记录。
            #   已补记的 close_reason 是「…按交易所成交流水补记（原按入场价
            #   占位）」，里面同样含「占位」二字 —— 用裸子串判会把刚刚修好的
            #   #40/#41 一起拒掉，而那两笔恰恰是全库最可信的样本。
            skipped.append((tid, "占位记录（未补记）"))
            continue
        out.append({"id": tid, "side": side, "qty": abs(float(qty or 0)),
                    "entry_ts": int(e_ts), "entry": entry,
                    "exit_ts": int(x_ts), "exit": xp, "stop": stop,
                    "r_dist": r_dist,
                    "actual_r": ((xp - entry) * (-1.0 if side == "short" else 1.0))
                    / r_dist})
    if skipped:
        print("=== 剔除不可信样本 %d 笔 ===" % len(skipped))
        for tid, why in skipped:
            print("  #%-4d %s" % (tid, why))
        print()
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="三次警惕 · 历史回测")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--lookback", type=int, default=16,
                    help="结构边界回看的 15m 根数（默认 16 = 4 小时）")
    ap.add_argument("--csv", default="", help="逐笔明细存成 CSV")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        raise SystemExit("库不存在：%s" % args.db)
    con = sqlite3.connect(args.db)
    trades = load_trades(con, args.symbol)
    con.close()
    print("=== 可回测样本：%d 笔 ===" % len(trades))
    if not trades:
        return 0
    if len(trades) < 10:
        print("\n⚠ 样本只有 %d 笔，统计上**不足以定参数**。" % len(trades))
        print("  下面的扫描结果只能当「机制能不能省 R」的方向验证，")
        print("  不能拿它决定 B 的阈值。要继续积累样本再跑一次。\n")

    # 一次性把行情拉齐（每笔单独拉会很慢）
    lo = min(t["entry_ts"] for t in trades) - args.lookback * M15
    hi = max(t["exit_ts"] for t in trades) + M1
    print("拉行情 %s ~ %s ..."
          % (time.strftime("%m-%d %H:%M", time.gmtime(lo / 1000 + 8 * 3600)),
             time.strftime("%m-%d %H:%M", time.gmtime(hi / 1000 + 8 * 3600))))
    bars_all = load_1m(args.symbol, lo, hi)
    print("  1m K 线 %d 根\n" % len(bars_all))
    if not bars_all:
        raise SystemExit("没有行情，无法回测")

    b15_all = to_15m(bars_all)
    actual_total = sum(t["actual_r"] for t in trades)

    rows = []
    for t in trades:
        bars = [b for b in bars_all
                if t["entry_ts"] <= b[0] <= t["exit_ts"]]
        bnd = structure_boundary(b15_all, t["entry_ts"], t["side"],
                                 args.lookback)
        t["bars"] = bars
        t["boundary"] = bnd
        rows.append(t)

    print("=== 逐笔：实际出场 ===")
    for t in rows:
        print("  #%-4d %-5s 入 %.2f 出 %.2f |R|=%.1f 实际 %+.2fR  边界=%s"
              % (t["id"], t["side"], t["entry"], t["exit"], t["r_dist"],
                 t["actual_r"],
                 "%.2f" % t["boundary"] if t["boundary"] else "n/a"))

    # ---- 扫参 ----
    print("\n=== 参数扫描（实际 R 总和 = %+.2fR）===" % actual_total)
    print("  %-8s %-4s %-8s %-9s %-9s %-9s %-7s %s"
          % ("MFE阈", "N", "触发笔数", "规则R和", "对比实际", "改善笔数",
             "恶化笔数", "均R"))
    results = []
    for thr in (0.5, 0.8, 1.0):
        for n_win in (1, 2, 3):
            rule_total = 0.0
            fired = 0
            better = worse = 0
            detail = []
            for t in rows:
                got = simulate(t["bars"], t["side"], t["entry"], t["r_dist"],
                               t["boundary"], thr, n_win, t["exit_ts"])
                r = got["r"] if got else t["actual_r"]
                if got:
                    fired += 1
                if r > t["actual_r"] + 1e-9:
                    better += 1
                elif r < t["actual_r"] - 1e-9:
                    worse += 1
                rule_total += r
                detail.append({"id": t["id"], "side": t["side"],
                               "entry": t["entry"], "exit": t["exit"],
                               "actual": t["actual_r"], "rule": r,
                               "fired": bool(got)})
            delta = rule_total - actual_total
            avg = rule_total / len(rows) if rows else 0.0
            results.append({"thr": thr, "n": n_win, "fired": fired,
                            "rule": rule_total, "delta": delta,
                            "better": better, "worse": worse, "avg": avg,
                            "detail": detail})
            print("  %-8.1f %-4d %-8d %+-9.2f %+-9.2f %-9d %-7d %+.3f"
                  % (thr, n_win, fired, rule_total, delta, better, worse, avg))

    # ---- 逐笔 × 阈值（N=1）----
    # 这张表是结论的关键：阈值的唯一作用就是决定「多触发哪几笔」。
    # 实测只有 #3 和 #41 会触发；#3 的 MFE 从没到 1.0R，1.0R 闸门
    # 自然把它挡在外面，而它恰恰是唯一被规则弄坏的一笔。
    print("\n=== 逐笔 × MFE 阈值（N=1）===")
    print("  %-6s %-9s %-9s %-9s %-9s" % ("id", "实际R", "0.5R", "0.8R", "1.0R"))
    harm = {}
    for t in rows:
        cells = []
        for thr in (0.5, 0.8, 1.0):
            got = simulate(t["bars"], t["side"], t["entry"], t["r_dist"],
                           t["boundary"], thr, 1, t["exit_ts"])
            if got is None:
                cells.append("—")
            else:
                cells.append("%+.2f" % got["r"])
                if got["r"] < t["actual_r"] - 1e-9:
                    harm[thr] = harm.get(thr, 0) + 1
        print("  #%-5d %+8.2f %-9s %-9s %-9s"
              % (t["id"], t["actual_r"], *cells))
    print("\n  各阈值「把原本更好的单弄坏」的笔数：%s"
          % "  ".join("%.1fR=%d" % (k, harm.get(k, 0))
                      for k in (0.5, 0.8, 1.0)))

    if results:
        best = max(results, key=lambda z: z["rule"])
        print("\n=== 最优组合（规则 R 总和最大）===")
        print("  MFE 阈值 %.1fR × 站回窗口 %d 根 → 规则 R %+.2f"
              "（实际 %+.2f，%+.2fR）"
              % (best["thr"], best["n"], best["rule"], actual_total,
                 best["delta"]))
        print("  触发 %d/%d 笔，改善 %d 笔，恶化 %d 笔"
              % (best["fired"], len(rows), best["better"], best["worse"]))
        print("\n  逐笔对比：")
        for d_ in best["detail"]:
            if d_["fired"] or abs(d_["rule"] - d_["actual"]) > 1e-9:
                print("    #%-4d 实际 %+.2fR → 规则 %+.2fR  (%+.2fR)%s"
                      % (d_["id"], d_["actual"], d_["rule"],
                         d_["rule"] - d_["actual"],
                         "" if d_["fired"] else "  [未触发]"))

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["trade_id", "side", "entry", "exit", "actual_R",
                        "mfe_thr", "n_win", "rule_R", "delta_R", "fired"])
            for res in results:
                for d_ in res["detail"]:
                    w.writerow([d_["id"], d_["side"], "%.2f" % d_["entry"],
                                "%.2f" % d_["exit"], "%.4f" % d_["actual"],
                                res["thr"], res["n"], "%.4f" % d_["rule"],
                                "%.4f" % (d_["rule"] - d_["actual"]),
                                int(d_["fired"])])
        print("\n明细已存 %s" % args.csv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

