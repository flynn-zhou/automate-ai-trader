# -*- coding: utf-8 -*-
"""A/B：三引线「基准版（做多）」vs「镜像版（做空）」。

★ 为什么不直接用 `tools/calibrate_wicks_gate.py` 的结论：
  那个工具的口径是「三条形态全开 + 开仓窗口闸」，测的是**组合**。
  用户要的是「三引线开多和开空分别怎么样」，所以要拆开单看。

★ 本工具直接调用生产探测器 `pending_plan` 的 `DETECTORS`，
  再用 `engulf` 一致的结算口径（止损/止盈逐根判定，同一根止损优先）。
  背景（开仓窗口）**不施加** —— 与 `require_window=False` 同口径，
  这样样本量够看出方向性；要加上窗口闸需要 1h 区间数据，另说。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import pending_plan as P   # noqa: E402
import _bt_params as _B                            # noqa: E402  (tools/ 同目录)

# ★★ 2026-11-29（C 批）：挂单参数必须走生产口径。
#
#   原来 `scan()` 里传的是裸 `P.PendingParams()` —— `max_stop_pct` 默认 0，
#   止损**静默落回振幅规则**。而 `engine._pending_params()` 的 docstring
#   早就写明这么做的后果：「仓位被放大 10 倍以上」。
#
#   实测差 15 倍：升级前 up −0.716R(n=561) / down −0.767R(n=642)，
#   升级后 up −0.046R / down −0.059R。也就是说之前那个
#   「三引线数据很差、不能开」的结论，是建立在一个错了 15 倍的数上。
_PARAMS = _B.prod_pending_params()

SPACE_MS = 900_000
KIND = P.KIND_WICKS


class _Bar:
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v=0.0):
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


def load_bars(db, days=0, interval=SPACE_MS):
    """★ 三引线/倒V 扫的是 **5m** 序列（`pending_plan.BAR_SPACE`），
    不是 15m。只给 `bars15` 会让探测器一律返回 `no_bar` ——
    实测踩到：双向扫描 3999 根全部 no_bar，看着像"没形态"，
    实际是喂错了序列。"""
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    rows = list(con.execute(
        "SELECT ts,o,h,l,c,vol FROM kbar_evolution WHERE interval_ms=? "
        "ORDER BY ts", (interval,)))
    bars = [_Bar(*r) for r in rows]
    if days and bars:
        cut = bars[-1].ts - int(days) * 86400_000
        bars = [b for b in bars if b.ts >= cut]
    return bars


def aggregate(bars5, factor=3):
    """把 5m 聚合成 15m（算 ema20@15m 与 1h 用）。"""
    out = []
    for i in range(0, len(bars5) - factor + 1, factor):
        grp = bars5[i:i + factor]
        out.append(_Bar(grp[0].ts, grp[0].o,
                        max(b.h for b in grp), min(b.l for b in grp),
                        grp[-1].c, sum(b.v for b in grp)))
    return out


def aggregate_h1(bars5, factor=12):
    out = []
    for i in range(0, len(bars5) - factor + 1, factor):
        grp = bars5[i:i + factor]
        out.append(_Bar(grp[0].ts, grp[0].o,
                        max(b.h for b in grp), min(b.l for b in grp),
                        grp[-1].c, sum(b.v for b in grp)))
    return out


def ema_line(bars, win=20):
    out, k, prev = [], 2.0 / (win + 1.0), None
    for b in bars:
        prev = b.c if prev is None else b.c * k + prev * (1 - k)
        out.append(prev)
    return out


def make_ctx(bars, bars15=None, bars1h=None):
    """建 PlanContext。

    ★ `bars` 是**探测器实际扫的那条序列**（三引线=5m），
      而 `bars15` 只用于背景线、`bars1h` 用于区间线。
      给错序列的后果是探测器一律 `no_bar` —— 看着像"没形态"。

    ★★ 必须装**三条**线（实测踩到）：
      `ema20@15m` 趋势快线、`ema50@15m` 趋势慢线、`ema144@15m` 参考线。
      只装 ema20 时形态能匹配上，但全部死在 `no_trend_line`
      （34561 根 → 0 条计划），日志看着像"这几天没形态"。
      这正是项目纪律说的「沉默的失效比报错危险得多」。
    """
    book = P.T.LineBook()
    base15 = bars15 if bars15 is not None else aggregate(bars, 3)
    for key, win in (("ema20@15m", 20), ("ema50@15m", 50), ("ema144@15m", 144)):
        emas = ema_line(base15, win)
        for b, e in zip(base15, emas):
            book.add({"line_key": key, "ts": int(b.ts),
                      "line_price": float(e),
                      "line_ready_ms": int(b.ts) + SPACE_MS})
    return P.PlanContext(bars15=base15, book=book,
                         bars_1h=bars1h or [], bars_5m=bars, windows=None)


def settle(bars, plan, horizon=12):
    """按生产口径结算一个计划，返回净 R（含手续费折 R）。"""
    entry = float(plan.order_price)
    stop = float(plan.stop_price)
    target = float(plan.target_price)
    up = str(plan.direction).upper() != "DOWN"
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    # ★★ 2026-11-29（C 批）：手续费不再写死 0.0007。
    #   三引线是**限价**入场（maker 0.0002）+ 市价/止损出场（taker 0.0005）
    #   = 0.0007 —— 这个数碰巧对，但它是猜的：换成 STOP 入场的形态
    #   （倒V / EMA拒绝）实际是 0.0010，写死会系统性低估成本。
    _fee = _B.fee_r(entry, risk, "LIMIT", "MARKET")
    is_stop = str(plan.order_type).upper().endswith("STOP")
    filled = False
    start = int(plan.bar_index) + 1
    for j in range(start, min(start + horizon + 1, len(bars))):
        b = bars[j]
        # 触发/成交：STOP 单要穿过触发价，LIMIT 单要够到挂单价
        if is_stop:
            hit = (b.h >= entry) if up else (b.l <= entry)
        else:
            hit = (b.l <= entry) if up else (b.h >= entry)
        if hit:
            filled = True
        if not filled:
            continue
        if up:
            if b.l <= stop:
                return -1.0 - _fee
            if b.h >= target:
                return (target - entry) / risk - _fee
        else:
            if b.h >= stop:
                return -1.0 - _fee
            if b.l <= target:
                return (entry - target) / risk - _fee
    if not filled:
        return None
    last = bars[min(start + horizon, len(bars) - 1)].c
    r = ((last - entry) if up else (entry - last)) / risk
    return r - _fee


def scan(bars, ctx, direction):
    """扫全序列。★ 探测器返回**单个** `Optional[Plan]`（不是列表），
    第一个参数是"以第 i 根为最后一根"的下标语义。"""
    out = []
    for i in range(1, len(bars)):
        plan, why = P.DETECTORS[KIND](i, ctx, _PARAMS, direction)
        if plan is None:
            continue
        r = settle(bars, plan)
        if r is not None:
            out.append({"r": r, "ts": int(bars[i].ts)})
    return out


def summarize(tag, rows):
    n = len(rows)
    if not n:
        print("  %-16s n=0" % tag)
        return
    win = sum(1 for r in rows if r["r"] > 0)
    tot = sum(r["r"] for r in rows)
    print("  %-16s n=%-4d 胜率%4.1f%%  总R净%+8.2f  均R净%+.3f"
          % (tag, n, win / n * 100, tot, tot / n))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--days", type=int, default=0)
    args = ap.parse_args()
    if not os.path.exists(args.db):
        raise SystemExit("找不到 %s" % args.db)
    # ★ 三引线扫 5m 序列（`BAR_SPACE[KIND_WICKS] == "5m"`）
    bars = load_bars(args.db, args.days, interval=300_000)
    bars15 = aggregate(bars, 3)
    bars1h = aggregate_h1(bars, 12)
    import time as _t
    print("5m K线 %d 根 / 15m %d 根：%s ~ %s"
          % (len(bars), len(bars15),
             _t.strftime("%Y-%m-%d", _t.gmtime(bars[0].ts / 1000)),
             _t.strftime("%Y-%m-%d", _t.gmtime(bars[-1].ts / 1000))))
    ctx = make_ctx(bars, bars15=bars15, bars1h=bars1h)
    print()
    print("=== 三引线（KIND_WICKS）双向 ===")
    up = scan(bars, ctx, P.UP)
    dn = scan(bars, ctx, P.DOWN)
    summarize("基准版（做多）", up)
    summarize("镜像版（做空）", dn)
    summarize("两向合并", up + dn)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
