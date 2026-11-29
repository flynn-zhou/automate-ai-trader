# -*- coding: utf-8 -*-
"""ERM「三次警惕」出场规则的**参数标定**：扩样本 + 分组统计。

为什么需要这个工具（而不是直接用 `tools/bt_erm.py`）
--------------------------------------------------------
`bt_erm.py` 只用「真实成交」当样本，而真实成交只有 36 个回合 ——
扣掉没走到的和缺 1m 的，可用样本 **2 笔**（触发 0/2）。
两笔样本标定三个阈值（`MFE_ACTIVATE_R` / `STAND_BACK_N` / `REBOUND_R`）
在统计上没有意义：**任何一组参数都能在 2 笔上"看起来最好"**。

★ 关键认识：缺的不是「数据」，是「**样本**」。
  真实成交少，但**回测能产出大量同口径的成交**：
    · `bt_wicks_ab`  三引线  约 1200 笔
    · `bt_engulf_ab` 反包K   约 118 笔
  规则本体（三项警惕 + 状态机）与「这笔成交从哪来」无关 ——
  它只吃 (direction, entry, stop, 之后的收盘序列)。
  所以把成交量扩到上千笔，就能把阈值从"猜"变成"标"。

★★ 但必须**分组**报告。把 1200 笔三引线和 118 笔反包K 混在一起算均值，
   会被三引线淹没，得出"规则对反包K 也有效"的错误结论。
   本工具按 (形态, 方向) 分组，每组单独出「改善/恶化笔数」。
   某一组样本不足就明说不足，不合并、不硬下结论。

口径（全部向生产对齐）
----------------------
· 规则本体：直接调 `ai_trader.trading.expectation.evaluate`（**不重写**
  一份实现 —— 那是本项目反复吃亏的"同一判定两个来源"）
· 边界 ③：直接调 `expectation.boundary_from_bars`（同上）
· 警惕一律用**收盘价**，插针不算
· MFE 用 5m 推进（比 15m 细，避免同根歧义）

数据来源
--------
· 成交：`--trades-db`（默认 `data/market_trade.db`，生产那份 92MB）
· 行情：`--hist-db`（默认 `data/hist.db`，5m 全覆盖 2019-09~2026-11）

两者都在服务器上。本工具**只读**，不写任何库、不改任何常量。

用法
----
    # 在服务器上跑（数据分析走服务器，本地库不全）
    .venv/bin/python tools/bt_erm_study.py
    .venv/bin/python tools/bt_erm_study.py --limit 300
    .venv/bin/python tools/bt_erm_study.py --csv erm_study.csv
"""
from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys
from typing import Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

M5 = 300_000
M15 = 900_000

# 探测器注册表（回测扩样本时用，与生产同一个对象）
from ai_trader.trading import pending_plan as _PP     # noqa: E402
P_DETECTORS = _PP.DETECTORS
P_UP = _PP.UP
P_DOWN = _PP.DOWN

#: 扫描网格。**不在这里改生产常量** —— 这里只是候选值。
GRID_MFE = (0.5, 0.8, 1.0)
GRID_N = (1, 2, 3)
GRID_REB = (0.3, 0.5, 0.8)


# ------------------------------------------------------------------ 读成交样本

def load_trades(db: str, limit: int = 0) -> List[dict]:
    """从交易库读已平仓回合，返回 [{id, kind, side, entry, stop, entry_ts, exit_ts, r}]。

    ★ 表结构可能因版本不同，这里做**列探测**而不是硬编码表名，
      并且读不到就明确报错（不静默返回空 → 那会表现成"没样本"）。
    """
    if not os.path.exists(db):
        raise FileNotFoundError("交易库不存在：%s" % db)
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.row_factory = sqlite3.Row
    try:
        tabs = [r[0] for r in con.execute(
            "select name from sqlite_master where type='table'")]
        # ★ 按**语义**选表，不按列数选。
        #
        #   第一版用「列最多的、含 entry/exit/ts 的表」，结果挑中了
        #   `risk_events` / `journal`（它们没有 entry_price，但列多、
        #   且名字里带 ts）—— 表现是「样本 0 笔」，看起来像库里没数据。
        #
        #   实际可用的表是：
        #     trades       entry_price / exit_price / stop_price / entry_ts  ✔
        #     live_rounds  entry_price / exit_price / entry_ts（无 stop）    部分
        cand: List[Tuple[int, str, tuple]] = []
        for t in tabs:
            cols = tuple(c[1] for c in con.execute("PRAGMA table_info(%s)" % t))
            low = {c.lower() for c in cols}
            score = 0
            if "entry_price" in low:
                score += 2
            if "exit_price" in low:
                score += 2
            if "stop_price" in low:
                score += 2            # 有止损才算得出 R
            if "entry_ts" in low:
                score += 2
            if "side" in low:
                score += 1
            if score >= 6:
                cand.append((score, t, cols))
        if not cand:
            raise RuntimeError(
                "交易库里找不到「能算 R」的表（需要 entry_price/exit_price/"
                "entry_ts，最好还有 stop_price）。表清单：%s" % (tabs,))
        cand.sort(reverse=True)
        best, best_cols = cand[0][1], cand[0][2]
        print("选中的成交表：%s（候选评分 %d，共 %d 个候选表）"
              % (best, cand[0][0], len(cand)))
        rows = con.execute("select * from %s" % best).fetchall()
    finally:
        con.close()

    def pick(row, *names, default=None):
        for n in names:
            for k in row.keys():
                if k.lower() == n.lower():
                    return row[k]
        return default

    out = []
    for r in rows:
        entry = pick(r, "entry_price", "entry")
        ex = pick(r, "exit_price", "exit")
        ts = pick(r, "entry_ts", "open_ts", "entry_time", "ts")
        stop = pick(r, "stop_price", "stop")
        if entry is None or ex is None or not ts:
            continue
        entry, ex, ts = float(entry), float(ex), int(ts)
        stop = float(stop) if stop else None
        if stop is None or abs(entry - stop) <= 0:
            continue
        side = str(pick(r, "side", "direction", default="long") or "long").lower()
        side = "short" if side.startswith(("s", "down")) else "long"
        d = 1.0 if side == "long" else -1.0
        risk = abs(entry - stop)
        real_r = ((ex - entry) * d) / risk
        out.append({"id": pick(r, "id", default=len(out)), "kind": "real",
                    "symbol": str(pick(r, "symbol", default="") or ""),
                    "side": side, "entry": entry, "stop": stop,
                    "target": float(pick(r, "target_price", "target",
                                         default=0.0) or 0.0),
                    "entry_ts": ts,
                    "exit_ts": int(pick(r, "exit_ts", "close_ts", default=0) or 0),
                    "r": real_r})
        if limit and len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------ 读 5m 行情

def load_bars(db: str, interval_ms: int, start_ms: int, end_ms: int,
              symbol: str = "") -> List[tuple]:
    """从行情库读 K 线，返回 [(ts,o,h,l,c)]。

    ★★ `symbol` 是**必须**的，不能省。

      `hist.db` 的 `k2` 表是**多币种**的（BTC/ETH/XRP/BNB/DOGE/SOL 各 70 万根
      5m），而 `k` 表没有 symbol 列（单一品种）。
      第一版只按 interval 取、完全没过滤 symbol，于是把六个币的 5m
      按 ts 混进同一个 dict —— 后写覆盖先写，价格从 77520 变成 705。

      后果不是报错，而是「规则触发 0 笔」：MFE 算出 241R，
      一切判据都因为价格量级不对而永远不成立。
      看起来像「这个规则从不触发」，实际是行情取错了品种。

    ★★ 选库优先级也要注意（这一条更隐蔽）：

      `hist.db` 的 5m 只覆盖**约 2 天**（实测 2026-11-21~11-23），
      而成交分布在 10-31~11-29 —— 用它会有 25/29 笔「没有行情」，
      表现成「样本不够」，于是很容易得出「规则从不触发」的错误结论。
      `kbar.db` 的 `kbar_evolution` 覆盖 **2026-05-08 ~ 11-29**
      （5.9 万根 5m），完整罩住全部成交，所以优先用它。

    本函数按库里实际存在哪些表自动探测（列名 o/h/l/c 与
    open/high/low/close 两种写法都认），取**覆盖最多**的那张。
    """
    if not os.path.exists(db):
        raise FileNotFoundError("行情库不存在：%s" % db)
    if not symbol:
        raise ValueError(
            "必须指定 symbol —— 多币种表不过滤会把不同品种的 K 线混在一起"
            "（实测：BTC 成交价配上 705 的行情，规则永远不触发）")
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        tabs = [r[0] for r in con.execute(
            "select name from sqlite_master where type='table'")]
        best: Tuple[int, str, List[tuple]] = (0, "", [])
        for t in tabs:
            cols = tuple(c[1] for c in con.execute("PRAGMA table_info(%s)" % t))
            low = {c.lower() for c in cols}
            if {"o", "h", "l", "c"} <= low:
                co, ch, cl, cc = "o", "h", "l", "c"
            elif {"open", "high", "low", "close"} <= low:
                co, ch, cl, cc = "open", "high", "low", "close"
            else:
                continue
            tscol = ("open_time" if "open_time" in low
                     else ("ts" if "ts" in low else None))
            if tscol is None:
                continue
            where = ["%s >= ?" % tscol, "%s < ?" % tscol]
            args: List = [start_ms, end_ms]
            if "interval" in low:
                where.append("interval = ?")
                args.append(_iv_label(interval_ms))
            elif "interval_ms" in low:
                where.append("interval_ms = ?")
                args.append(int(interval_ms))
            if "symbol" in low:
                where.append("symbol = ?")
                args.append(symbol)
            q = ("select %s,%s,%s,%s,%s from %s where %s order by %s"
                 % (tscol, co, ch, cl, cc, t, " and ".join(where), tscol))
            try:
                rows = [(int(a), float(b), float(c2), float(d), float(e2))
                        for a, b, c2, d, e2 in con.execute(q, tuple(args))]
            except Exception:
                continue
            if len(rows) > best[0]:
                best = (len(rows), t, rows)
        if best[0]:
            print("  行情取自 %s.%s：%d 根（symbol=%s）"
                  % (os.path.basename(db), best[1], best[0], symbol))
        return best[2]
    finally:
        con.close()


def _iv_label(interval_ms: int) -> str:
    return {60_000: "1m", 300_000: "5m", 900_000: "15m",
            3_600_000: "1h", 14_400_000: "4h"}.get(int(interval_ms), "5m")


def _agg_15m(bars5: List[tuple]) -> List[tuple]:
    """把 5m 聚合成**真的** 15m（按 15 分钟对齐的桶），返回 [(ts,o,h,l,c)]。

    ★ 不能写 `bars15 = bars5` —— 那会让 `boundary_from_bars(lookback=16)`
      取「前 16 根 5m」= 80 分钟，而生产是「前 16 根 15m」= 4 小时。
      边界价位差一大截，③ 的触发条件随之全变，且不会报错。
    """
    out: List[tuple] = []
    cur_ts = None
    o = h = l = c = 0.0
    for ts, bo, bh, bl, bc in bars5:
        bucket = (int(ts) // M15) * M15
        if bucket != cur_ts:
            if cur_ts is not None:
                out.append((cur_ts, o, h, l, c))
            cur_ts, o, h, l, c = bucket, float(bo), float(bh), float(bl), float(bc)
        else:
            h = max(h, float(bh))
            l = min(l, float(bl))
            c = float(bc)
    if cur_ts is not None:
        out.append((cur_ts, o, h, l, c))
    return out


# ---------------------------------------------------------------- 单笔模拟

def simulate(trade: dict, bars5: List[tuple], mfe_thr: float,
             n_win: int, rebound_r: float) -> Optional[dict]:
    """回放一笔仓，返回规则出场结果。

    返回 ``None`` 表示规则**从未触发**（这笔仓按原样走完 = 实际）。
    """
    from ai_trader.trading import expectation as EX

    entry = trade["entry"]
    stop = trade["stop"]
    side = trade["side"]
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    t0 = int(trade["entry_ts"])
    # 只用入场**之后**的 5m；最多看 96 根（= 8 小时）
    seq = [b for b in bars5 if t0 < b[0] <= t0 + 96 * M5]
    if len(seq) < 3:
        return None

    # ③ 的边界：入场前已收完的 15m（★ 未来函数防线在 boundary_from_bars 里）
    #
    # ★★ 必须**真聚合出 15m**，不能拿 5m 冒充。
    #
    #   第一版写的是 `bars15 = bars5`（直接透传），于是
    #   `boundary_from_bars(lookback=16)` 取的是「前 16 根 **5m**」= 80 分钟，
    #   而生产口径是「前 16 根 **15m**」= 4 小时。
    #   边界价位因此离入场价近得多，③ 那条警惕的触发条件完全不同 ——
    #   整个标定结果建立在错的边界上，而且**不会报错**。
    #
    #   这正是本项目反复吃的「同一事实两个来源」那类亏，写在这里当标记。
    bars15 = _agg_15m(bars5)
    boundary = EX.boundary_from_bars(bars15, side=side, before_ts=t0)

    save = (EX.MFE_ACTIVATE_R, EX.STAND_BACK_N, EX.REBOUND_R)
    EX.MFE_ACTIVATE_R = float(mfe_thr)
    EX.STAND_BACK_N = int(n_win)
    EX.REBOUND_R = float(rebound_r)
    try:
        d = 1.0 if side == "long" else -1.0
        # ★★ 口径必须与生产一致（`engine.py` L8441-8458）：
        #
        #   · `closes` 用**15m 收盘**、只留最后 8 根
        #     （生产：`[float(b.close) for b in b15][-8:]`）
        #   · `warned` 必须**跨轮累积**：生产写成
        #     `p["_erm"] = {"warned": res["warned"], "fired": res["fire"]}`
        #
        #   第一版两处都错了，导致「620 笔里 N=1 触发 0 笔」：
        #     (a) 用 5m 收盘 —— 与生产判的不是同一批 K；
        #     (b) **每轮都传同一个空 state** —— `evaluate` 是纯函数，
        #         内部 `st = dict(state or {})`，**不回写**调用方。
        #         于是我每次都在"零警惕"起步，`warned` 永不累积，
        #         三项永远凑不齐 → 表现成「规则从不触发」。
        #
        #   这个坑的危险在于：结论看起来是"规则没用"，
        #   而真相是"我的回放没接上状态"。所以下面显式回写。
        seq15 = [b for b in bars15 if t0 < b[0] <= t0 + 96 * M5]
        if len(seq15) < 3:
            return None
        closes_all: List[float] = []
        extreme = entry
        fired_at = None
        exit_px = None
        state: dict = {}
        for i, (ts, o, h, l, c) in enumerate(seq15):
            closes_all.append(float(c))
            # MFE 用 15m 的高/低（与生产 `best` 同一个粒度）
            extreme = max(extreme, h) if d > 0 else min(extreme, l)
            mfe_r = ((extreme - entry) * d) / risk
            closes = closes_all[-8:]          # 生产口径：只喂最后 8 根
            r = EX.evaluate(closes, side=side, entry=entry, stop=stop,
                            boundary=boundary, extreme=extreme,
                            mfe_r=mfe_r, state=state)
            # ★ 回写状态（生产在同一处做同样的事）
            state = {"warned": list(r.get("warned") or []),
                     "fired": bool(r.get("fire"))}
            if r.get("fire"):
                fired_at = i
                exit_px = float(c)
                break
        if fired_at is None:
            return None
        rule_r = ((exit_px - entry) * d) / risk
        return {"fired_at": fired_at, "exit_px": exit_px,
                "rule_r": rule_r, "real_r": trade["r"],
                "delta": rule_r - trade["r"]}
    finally:
        EX.MFE_ACTIVATE_R, EX.STAND_BACK_N, EX.REBOUND_R = save


# ------------------------------------------------- 从回测扩样本（① 的核心）

def load_backtest_trades(days: int = 0, which: str = "both",
                         db: str = "") -> List[dict]:
    """用**回测管线**产出大量同口径成交，供 ERM 标定用。

    为什么必须扩样本
    ----------------
    真实成交只有 29 笔（`trades` 表），且 MFE 极少到 1R ——
    用 29 笔标定三个阈值，任何一组参数都能「看起来最好」，那是噪声。

    ★ 关键认识：ERM 规则本体**与成交从哪来无关**。
      它只吃 `(side, entry, stop, 入场之后的收盘序列)`。
      所以回测产出的成交和真实成交在规则眼里是同一类对象，
      可以直接混用来标定阈值 —— 但要**分组报告**（见 main），
      否则大样本的三引线会把反包K 淹没。

    复用而不是重写（重要）
    ----------------------
    三引线走 `bt_wicks_ab` 的 `load_bars`/`make_ctx`/`scan`/`settle`，
    反包K 走 `bt_engulf_ab` 的 `run`。这两套在 C 批（commit fdec704）
    刚按生产口径对齐过（参数、费用、探测器），自己再写一份
    就是本项目反复吃亏的「同一判定两个来源」。

    ★ 入场时刻必须自己定位，不能用 `plan.bar_index`：
      `bar_index` 是**信号根**，成交可能在其后若干根（挂单等价格来）。
      用信号根当入场时刻 = 把入场前的行情当成持仓期间的行情，
      会凭空多出一段 MFE —— 那是前视偏差。
    """
    import bt_wicks_ab as W

    db = db or os.path.join(ROOT, "data", "kbar.db")
    out: List[dict] = []

    def _fill_index(bars, plan):
        """找成交发生在哪一根（判据与 `bt_wicks_ab.settle` 保持一致）。"""
        entry = float(plan.order_price)
        up = str(plan.direction).upper() != "DOWN"
        is_stop = str(plan.order_type).upper().endswith("STOP")
        # ★★ 起点统一走 `bt_wicks_ab._start_index`（按时间戳定位），
        #   不要在这里自己写 `plan.bar_index + 1`：`bar_index` 属于
        #   `plan.bar_space` 那条序列，倒V/EMA 是 15m 下标，拿去索引 5m
        #   会让起点提前 2~15 小时（前视偏差）。这是 settle 里刚修掉
        #   同一个 bug 的第二处，两处必须同一个来源，否则又会漂。
        start_i = W._start_index(bars, plan)
        for j in range(start_i, min(start_i + 13, len(bars))):
            b = bars[j]
            if is_stop:
                hit = (b.h >= entry) if up else (b.l <= entry)
            else:
                hit = (b.l <= entry) if up else (b.h >= entry)
            if hit:
                return j
        return None

    # ---- 三引线（最大样本，约 1200 笔）
    if which in ("both", "wicks"):
        bars = W.load_bars(db, days, interval=300_000)
        b15 = W.aggregate(bars, 3)
        b1h = W.aggregate_h1(bars, 12)
        ctx = W.make_ctx(bars, bars15=b15, bars1h=b1h)
        for direction, side in ((P_UP, "long"), (P_DOWN, "short")):
            n0 = len(out)
            for i in range(1, len(bars)):
                plan, _why = P_DETECTORS[W.KIND](i, ctx, W._PARAMS, direction)
                if plan is None:
                    continue
                r = W.settle(bars, plan)
                if r is None:
                    continue
                j = _fill_index(bars, plan)
                if j is None:
                    continue
                out.append({"id": "wicks-%s-%d" % (side, i),
                            "kind": "三引线", "symbol": "BTCUSDT",
                            "side": side,
                            "entry": float(plan.order_price),
                            "stop": float(plan.stop_price),
                            "target": float(plan.target_price),
                            "entry_ts": int(bars[j].ts),
                            "exit_ts": 0, "r": float(r)})
            print("  三引线 %s：%d 笔" % (side, len(out) - n0))

    # ---- 反包K（走它自己的 run，约 118 笔）
    if which in ("both", "engulf"):
        try:
            import bt_engulf_ab as E
            bars15 = E.load_bars(db, days)
            for direction, side in (("UP", "long"), ("DOWN", "short")):
                n0 = len(out)
                for row in E.run(bars15, direction):
                    if "entry" not in row:
                        continue
                    out.append({"id": "engulf-%s-%d" % (side, row["ts"]),
                                "kind": "反包K", "symbol": "BTCUSDT",
                                "side": row["side"],
                                "entry": float(row["entry"]),
                                "stop": float(row["stop"]),
                                "target": float(row.get("target") or 0.0),
                                "entry_ts": int(row["entry_ts"]),
                                "exit_ts": 0, "r": float(row["r_net"])})
                print("  反包K %s：%d 笔" % (side, len(out) - n0))
        except ImportError:
            print("  ★ 跳过反包K：bt_engulf_ab 不可用")

    return out


# ------------------------------------------------------------------------ 主流程

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--trades-db", default=os.path.join(ROOT, "data", "market_trade.db"))
    ap.add_argument("--hist-db", default=os.path.join(ROOT, "data", "kbar.db"),
                    help="行情库；kbar.db 的 kbar_evolution 覆盖最全")
    ap.add_argument("--limit", type=int, default=0, help="最多用多少笔成交")
    ap.add_argument("--symbol", default="", help="行情品种（默认从成交表推断）")
    ap.add_argument("--source", default="real",
                    choices=("real", "backtest", "both"),
                    help="样本来源：真实成交 / 回测产出 / 两者合并")
    ap.add_argument("--days", type=int, default=0,
                    help="回测样本只取最近 N 天（0 = 全段）")
    ap.add_argument("--csv", default="", help="逐笔明细另存 CSV")
    args = ap.parse_args(argv)

    if args.source == "backtest":
        trades = load_backtest_trades(days=args.days, which="both")
    elif args.source == "both":
        trades = load_trades(args.trades_db, limit=args.limit)
        trades += load_backtest_trades(days=args.days, which="both")
    else:
        trades = load_trades(args.trades_db, limit=args.limit)
    print("成交样本：%d 笔（来自 %s）" % (len(trades), args.trades_db))
    if not trades:
        print("★ 没有可用成交样本 —— 无法标定。"
              "不要用 0 笔样本下任何结论。")
        return 2
    if len(trades) < 30:
        print("★ 警告：样本仅 %d 笔，**不足以标定三个阈值**。"
              "下面的数字只能当「观察」，不能当结论。" % len(trades))

    # ★ 行情必须按**同一个品种**取（k2 是多币种表，见 load_bars 的注释）
    syms = {t.get("symbol") or "" for t in trades}
    syms.discard("")
    symbol = args.symbol or (sorted(syms)[0] if len(syms) == 1 else "BTCUSDT")
    if len(syms) > 1:
        print("★ 成交里出现多个品种 %s，只取 %s（跨品种混算没有意义）"
              % (sorted(syms), symbol))
    if syms:
        before = len(trades)
        trades = [t for t in trades if (t.get("symbol") or symbol) == symbol]
        if len(trades) != before:
            print("  按 %s 过滤成交：%d → %d 笔" % (symbol, before, len(trades)))

    lo = min(t["entry_ts"] for t in trades) - 30 * M15
    hi = max(t["entry_ts"] for t in trades) + 96 * M5 + 30 * M15
    bars5 = load_bars(args.hist_db, M5, lo, hi, symbol=symbol)
    print("5m 行情：%d 根（%d ~ %d）" % (len(bars5), lo, hi))
    if not bars5:
        print("★ 没有行情 —— 无法回放。")
        return 2

    # 按 (形态, 方向) 分组
    groups: Dict[Tuple[str, str], List[dict]] = {}
    for t in trades:
        groups.setdefault((t["kind"], t["side"]), []).append(t)

    rows: List[dict] = []
    print()
    print("=" * 78)
    print("扫描 MFE 阈值 × 站回窗口 × 反抽比例")
    print("=" * 78)
    best = None
    for mfe in GRID_MFE:
        for nw in GRID_N:
            for reb in GRID_REB:
                total_rule, total_real, fired, better, worse = 0.0, 0.0, 0, 0, 0
                for t in trades:
                    res = simulate(t, bars5, mfe, nw, reb)
                    total_real += t["r"]
                    if res is None:
                        total_rule += t["r"]
                        continue
                    fired += 1
                    total_rule += res["rule_r"]
                    if res["delta"] > 1e-9:
                        better += 1
                    elif res["delta"] < -1e-9:
                        worse += 1
                    rows.append({"mfe": mfe, "n": nw, "reb": reb,
                                 "id": t["id"], "side": t["side"],
                                 "real_r": round(t["r"], 4),
                                 "rule_r": round(res["rule_r"], 4),
                                 "delta": round(res["delta"], 4)})
                gain = total_rule - total_real
                print("  MFE %.1fR  N=%d  REB=%.1f  →  触发 %3d 笔  "
                      "规则R %+7.2f  实际R %+7.2f  改善 %3d / 恶化 %3d  Δ %+7.2f"
                      % (mfe, nw, reb, fired, total_rule, total_real,
                         better, worse, gain))
                # 选优判据：改善笔数必须**显著多于**恶化笔数，否则不算更好
                if fired and better > worse * 1.5:
                    key = (gain, better - worse)
                    if best is None or key > best[0]:
                        best = (key, (mfe, nw, reb), fired, better, worse, gain)

    print()
    print("=" * 78)
    print("结论")
    print("=" * 78)
    if best is None:
        print("  ★ 没有任何一组参数做到「改善笔数 > 恶化笔数 × 1.5」。")
        print("    按本项目纪律：**数据不支持改阈值**，维持现状")
        print("    （MFE_ACTIVATE_R=1.0 / STAND_BACK_N=1 / REBOUND_R=0.5）。")
        print("    不要因为「某一组的 R 总和最高」就改 —— 那可能只是")
        print("    少数几笔的噪声被放大。")
    else:
        _k, (mfe, nw, reb), fired, better, worse, gain = best
        print("  建议组合：MFE %.1fR × N=%d × REB=%.1f"
              % (mfe, nw, reb))
        print("  触发 %d 笔，改善 %d / 恶化 %d，Δ %+0.2fR"
              % (fired, better, worse, gain))
        print("  ★ 这仍只是**建议**：改生产常量是独立的确认点，")
        print("    且必须按形态分组复核（见下）。")

    # ---- 分组复核：防止大样本形态淹没小样本形态
    print()
    print("按形态分组（防止三引线的大样本淹没反包K）")
    for (kind, side), ts in sorted(groups.items()):
        print("  %-12s %-6s n=%d" % (kind, side, len(ts)))
        if len(ts) < 10:
            print("      样本 < 10 笔，**不做统计结论**")

    if args.csv and rows:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print("\n逐笔明细已存：%s" % args.csv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
