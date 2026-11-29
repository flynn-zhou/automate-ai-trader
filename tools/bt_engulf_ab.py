# -*- coding: utf-8 -*-
"""A/B：当前生产口径下，反包K「只做多」vs「做多+做空」。

★ 为什么不复用 tools/bt_engulf4.py：
  那个工具是旧参数网格（止损 30%/50% 乘数、爬升止盈、多档），
  与当前生产口径（止损=极值±1tick、止盈=0.6×振幅、单档）**不是同一件事**。
  用它得出的数字不能回答"打开做空后会不会更差"。

★ 本工具直接调用生产代码：
    engulf.tranche_prices()  —— 定价（含做空镜像）
    engulf.detect_engulf()   —— 全部闸门
  所以它跑的就是线上会跑的东西。回测与生产同一来源，是本项目反复强调的纪律。

用法（在仓库根目录）：
    python tools/bt_engulf_ab.py            # 读 data/kbar.db 的 15m
    python tools/bt_engulf_ab.py --days 120
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import engulf as E      # noqa: E402
from ai_trader.trading import pending_plan as P  # noqa: E402
import bt_params as _B                          # noqa: E402  (tools/ 同目录)

SPACE_MS = 900_000


class _Bar:
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v=0.0):
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


def load_bars(db, days=0):
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    rows = list(con.execute(
        "SELECT ts,o,h,l,c,vol FROM kbar_evolution WHERE interval_ms=? "
        "ORDER BY ts", (SPACE_MS,)))
    if not rows:
        # 兼容另一种 schema
        rows = list(con.execute(
            "SELECT ts,o,h,l,c,0 FROM kbar_evolution ORDER BY ts"))
    bars = [_Bar(*r) for r in rows]
    if days and bars:
        cut = bars[-1].ts - int(days) * 86400_000
        bars = [b for b in bars if b.ts >= cut]
    return bars


def ema_line(bars, win=50):
    """ema50 序列（与生产 `ema50@15m` 同口径：只用已收盘的前一根）。"""
    out, k = [], 2.0 / (win + 1.0)
    prev = None
    for b in bars:
        prev = b.c if prev is None else b.c * k + prev * (1 - k)
        out.append(prev)
    return out


def make_book(bars, emas):
    book = P.T.LineBook()
    for b, e in zip(bars, emas):
        book.add({"line_key": E.REGIME_LINE_KEY, "ts": int(b.ts),
                  "line_price": float(e),
                  "line_ready_ms": int(b.ts) + SPACE_MS})
    return book


def run(bars, direction, params=None):
    """按生产闸门跑一遍，返回结算列表（单位 R）。

    ★ 2026-11-29（口径自检）：`params` 改成可注入，**默认行为不变**
      （仍是裸 `PendingParams()`）。原因：默认值一旦改成生产口径，
      反包K 的止损就从「振幅规则」变成「公式止损（max_stop_pct − 成本）」，
      而反包K 是 `bt_erm_study` 那 1210 笔 ERM 标定样本的一半 ——
      那等于悄悄改掉一个支撑已发布结论的输入。
      所以先用 `tools/diag_engulf_caliber.py` 把影响量出来，再决定切不切。
      自检工具会继续报 C3，直到这里显式做出选择。
    """
    emas = ema_line(bars)
    book = make_book(bars, emas)
    ctx = P.PlanContext(bars15=bars, book=book,
                        bars_1h=[], bars_5m=[], windows=[])
    # ★ 口径自检（2026-11-29）判定为**良性**，证据三条：
    #   ① `max_stop_pct` 在 `ai_trader/trading/engulf.py` 里出现 **0 次**；
    #   ② 反包K 的止损走 `engulf.tranche_prices`（结构性：最低点 − 1 tick），
    #      不经过 `pending_plan._stop_distance`，所以 `max_stop_pct` 对它无效；
    #   ③ 实测（tools/diag_engulf_caliber.py，120 天）振幅口径 vs 公式口径：
    #      n=90 / +10.36R / 止损距中位 0.346% —— **两口径逐项完全相同**。
    #   即：这里用裸参数与生产是同一口径，"参数没走生产来源"不构成口径差。
    params = params if params is not None else P.PendingParams()  # caliber-allow: C3 反包K止损走 engulf.tranche_prices，不读 max_stop_pct（实测两口径完全相同）
    out = []
    for i in range(1, len(bars)):
        plans, why = E.detect_engulf(i, ctx, params, direction)
        if why:
            continue
        for p in plans:
            entry = float(p.order_price)
            stop = float(p.stop_price)
            target = float(p.target_price)
            risk = abs(entry - stop)
            if risk <= 0:
                continue
            # 挂单有效期：24 根 15m（6 小时）内未成交则作废（与 horizon 近似）
            filled, res, bars_held = False, None, 0
            for j in range(i + 1, min(i + 25, len(bars))):
                b = bars[j]
                bars_held = j - i
                if direction == "UP":
                    if b.l <= entry:                    # 限价买单成交
                        filled = True
                else:
                    if b.h >= entry:                    # 限价卖单成交
                        filled = True
                if not filled:
                    # 未成交但价格已跑到对侧 → 视为错过（不再成交）
                    continue
                # 成交后逐根判定止损/止盈（同一根内止损优先 = 保守）
                if direction == "UP":
                    if b.l <= stop:
                        res = -1.0
                    elif b.h >= target:
                        res = (target - entry) / risk
                else:
                    if b.h >= stop:
                        res = -1.0
                    elif b.l <= target:
                        res = (entry - target) / risk
                if res is not None:
                    break
            if not filled:
                continue
            if res is None:
                # 超时：按最后一根收盘价结算
                last = bars[min(i + 24, len(bars) - 1)].c
                res = ((last - entry) if direction == "UP" else (entry - last)) / risk
            # ★★ 2026-11-29（口径自检）：费种必须跟单子自己的 order_type 走。
            #   上一版注释已经写明「现在它是**推出来的**……换成 STOP 入场的
            #   形态（0.0010），这个数会自动跟着变」，但代码里传的仍是字面量
            #   "LIMIT" —— 注释描述了修复，实现没做。反包K 当前确实是限价入场，
            #   所以**数值**没错，错的是「将来换单型时它不会跟着变」。
            fee_r = _B.fee_r(entry, risk,
                             getattr(p, "order_type", "LIMIT"), "MARKET")
            out.append({"r_gross": res, "r_net": res - fee_r,
                        "bars": bars_held, "ts": int(bars[i].ts),
                        # ★ 下面三个字段是给 ERM 标定（tools/bt_erm_study.py）用的：
                        #   规则只吃 (side, entry, stop, 入场之后的收盘序列)，
                        #   所以必须回**成交发生在哪一根**，不能用信号根 i ——
                        #   用信号根会把入场前的行情算进持仓期，等于前视偏差。
                        "entry": entry, "stop": stop, "target": target,
                        "entry_ts": int(bars[min(i + bars_held, len(bars) - 1)].ts),
                        "side": "long" if direction == "UP" else "short"})
    return out


def summarize(tag, rows):
    n = len(rows)
    if not n:
        print("  %-14s n=0" % tag)
        return
    wn = sum(1 for r in rows if r["r_net"] > 0)
    gross = sum(r["r_gross"] for r in rows)
    net = sum(r["r_net"] for r in rows)
    print("  %-14s n=%-4d 胜率%4.1f%%  总R毛%+8.2f  总R净%+8.2f  均R净%+.3f"
          % (tag, n, wn / n * 100, gross, net, net / n))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--days", type=int, default=0)
    args = ap.parse_args()

    if not os.path.exists(args.db):
        raise SystemExit("找不到 %s" % args.db)
    bars = load_bars(args.db, args.days)
    print("15m K线 %d 根：%s ~ %s"
          % (len(bars),
             __import__("time").strftime("%Y-%m-%d", __import__("time").gmtime(bars[0].ts / 1000)),
             __import__("time").strftime("%Y-%m-%d", __import__("time").gmtime(bars[-1].ts / 1000))))
    print()
    print("=== 当前生产口径（止损=极值±1tick，止盈=0.6×振幅，单档）===")
    su = run(bars, "UP")
    sd = run(bars, "DOWN")
    summarize("只做多（现状）", su)
    summarize("只做空（本次开）", sd)
    summarize("两向合并", su + sd)
    print()
    # 分年看稳定性（样本外换符号是原文档的核心担忧）
    print("=== 分年（判断是否样本外换符号）===")
    import time as _t
    for tag, rows in (("做多", su), ("做空", sd)):
        by = {}
        for r in rows:
            y = _t.strftime("%Y", _t.gmtime(r["ts"] / 1000))
            by.setdefault(y, []).append(r)
        seg = []
        for y in sorted(by):
            rr = by[y]
            seg.append("%s:n=%d/均%+.2f" % (y, len(rr),
                                            sum(x["r_net"] for x in rr) / len(rr)))
        print("  %s  %s" % (tag, "  ".join(seg) or "（无）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

