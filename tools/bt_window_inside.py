# -*- coding: utf-8 -*-
"""倒V / EMA拒绝 在**真实开仓窗口内**的期望值。

## 上一版为什么错

第一版从 `range_evolution.soft_up/soft_dn` 取区间线，结果 84 个窗口起点
**全部** `soft_*` 为空（突破根上这些列都是 NULL，只有 `v11_key` 有值），
于是得到「0 个窗口」—— 那是**取材错了**，不是真的没有窗口。

生产 `main.py` 的 `line_of` 用的是 `LineBook`，键是
`range_soft_dn@1h` / `range_soft_up@1h`，数据在 `kbar.db / kbar_line`
（42598 / 42325 行）。本版改正。

## 口径

* 窗口：`pending_plan.build_open_windows`（生产同源）
* 线：`LineBook.at(key, ts + 1h)` —— 与 `make_ctx` 同一个取法
* 闸门：照抄 `detect_all` 第 2341-2347 行
* 参数/结算：`bt_params.pending_params()` + `bt_wicks_ab.settle()`
"""
import os
import sqlite3
import sys
import time as _t

ROOT = "/home/cryptobot/ai-trader"
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ai_trader.trading.pending_plan as P          # noqa: E402
from tools import bt_wicks_ab as W                  # noqa: E402

RANGE_DB = os.path.join(ROOT, "data/market_range.db")
KBAR_DB = os.path.join(ROOT, "data/kbar.db")
MARKET_DB = os.path.join(ROOT, "data/market.db")   # ★ T226：长历史 5m 来源
HOUR = 3_600_000


class Bar1h:
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v):
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


def load_range():
    con = sqlite3.connect("file:%s?mode=ro" % RANGE_DB, uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT ts, tag, direction FROM range_evolution "
        "WHERE symbol='BTCUSDT' ORDER BY ts").fetchall()
    con.close()
    return {int(r["ts"]): (str(r["tag"] or ""), str(r["direction"] or ""))
            for r in rows}


def load_h1():
    con = sqlite3.connect("file:%s?mode=ro" % RANGE_DB, uri=True)
    con.row_factory = sqlite3.Row
    out = [Bar1h(int(d["ts"]), d["open"], d["high"], d["low"],
                 d["close"], d["volume"])
           for d in (dict(r) for r in con.execute(
               "SELECT * FROM bars_1h ORDER BY ts"))]
    con.close()
    return out


def load_line_book():
    """★ 生产同源：range_soft_dn@1h / range_soft_up@1h 来自 kbar_line。"""
    con = sqlite3.connect("file:%s?mode=ro" % KBAR_DB, uri=True)
    con.row_factory = sqlite3.Row
    book = P.T.LineBook()
    n = 0
    for r in con.execute(
            "SELECT line_key, ts, line_price, line_ready_ms FROM kbar_line "
            "WHERE symbol='BTCUSDT' AND line_key IN "
            "('range_soft_dn@1h','range_soft_up@1h')"):
        book.add({"line_key": str(r["line_key"]), "ts": int(r["ts"]),
                   "line_price": float(r["line_price"]),
                   "line_ready_ms": int(r["line_ready_ms"] or 0)})
        n += 1
    con.close()
    print("LineBook 装入 %d 行（range_soft_dn/up@1h）" % n)
    return book


def main():
    tag_of = load_range()
    h1 = load_h1()
    book = load_line_book()
    print("range 行 %d / 1h K %d" % (len(tag_of), len(h1)))
    if not h1:
        return 1

    def line_of(ts, key):
        # ★ `LineBook.at()` 返回的是 LinePoint（带 price/ready_ms 等），
        #   不是裸 float —— `build_open_windows` 会直接 float() 它。
        #   第一版漏了这一步，报 TypeError。
        pt = book.at(key, int(ts) + HOUR)
        if pt is None:
            return None
        return float(getattr(pt, "price", pt))

    wins = P.build_open_windows(h1, lambda ts: tag_of.get(int(ts), ("", "")),
                                line_of)
    cover = sum(int(w.end_ms) - int(w.start_ms) for w in wins) / HOUR
    span = (h1[-1].ts - h1[0].ts) / HOUR if len(h1) > 1 else 0
    print("\n=== 真实开仓窗口 ===")
    print("  窗口数 %d ｜ 覆盖 %.1f 小时 ｜ 样本跨度 %.0f 小时（%.2f%%）"
          % (len(wins), cover, span, (cover / span * 100) if span else 0))
    for w in wins[:10]:
        print("   %s ~ %s  dir=%s"
              % (_t.strftime("%m-%d %H:%M", _t.localtime(w.start_ms / 1000)),
                 _t.strftime("%m-%d %H:%M", _t.localtime(w.end_ms / 1000)),
                 w.direction))
    if not wins:
        print("\n!! 真实窗口为 0 → 这两条形态不可能出计划")
        return 0

    # ★★ T226：取长历史 5m（kbar_evolution 只有 1.7 天，建窗却有上百天）
    bars5, _src5 = W.load_bars_best(KBAR_DB, MARKET_DB, 300_000)
    bars15 = W.aggregate(bars5, 3)
    bars1h = W.aggregate_h1(bars5, 12)
    print("\n成交序列 %s ｜ 5m %d 根 %.1f 天 / 15m %d 根"
          % (_src5, len(bars5), W.coverage_days(bars5), len(bars15)))

    print("\n=== 窗口内的计划（照抄 detect_all 闸门） ===")
    for kind in (P.KIND_INVERSE_V, P.KIND_EMA_REJECT):
        space = P.BAR_SPACE.get(kind, "15m")
        seq = bars5 if space == "5m" else bars15
        ctx = W.make_ctx(seq, bars15=bars15, bars1h=bars1h)
        ctx.windows = list(wins)
        total = []
        # ★ 2026-12-03：标签改由 `W.sides(kind)` 给（基准方向从 PATTERN_SPEC 取），
        #   不许再写死 `((P.UP,"镜像版"),(P.DOWN,"基准版"))` —— 倒V/三引线的
        #   基准方向是 UP，写死会把基准叫成镜像。
        #   结算改用 `settle_production`（挂单 90 分钟 + 成交后无时间闸）；
        #   1 小时视野保留并排，因为它与生产口径的差值本身就是信息。
        for d, label in W.sides(kind):
            bg = P.background_of(kind, d)
            for cal, sfn in (("生产", W.settle_production), ("1h", W.settle)):
                raw = W.scan(seq, ctx, d, kind=kind, settle_fn=sfn)
                kept = []
                for r in raw:
                    # ★★ T226：走 W.window_ok（生产语义）。这两个形态都是
                    #   `window_gate_enabled=True`，所以结果与旧 blanket 相同；
                    #   改成唯一实现是为了以后加形态时不会静默错。
                    if not W.window_ok(ctx, kind,
                                       int(r["ts"]) + P._space_ms(space), bg):
                        continue
                    kept.append(r)
                W.summarize("%s/%s/%s" % (kind[:8], label, cal), kept)
                if cal == "生产":
                    total += kept
        W.summarize("%s 生产/合并" % kind[:8], total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
