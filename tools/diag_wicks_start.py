# -*- coding: utf-8 -*-
"""证据工具：`calibrate_wicks_gate.py` 的结算起点究竟落在哪里。

## 为什么需要这个工具

`tools/calibrate_wicks_gate.py` 是「停用三引线」这个决定的唯一数据来源
（`pending_plan.ENABLED_KINDS` 的注释原样引用了它的数字：
 V0 三条全开 n=767 均 R −0.487 / 窗口外 758 笔 −0.515）。

它的 `settle()` 第 47 行是：

    start = idx15.get(int(pl.effective_claim_ts), 0)

`idx15` 是 **15m** 序号表（键 = 15m 时间戳）。而 `pending_plan.BAR_SPACE`
写着三引线与倒V 是 **5m**、EMA拒绝是 **15m**。
于是 5m 形态的 `effective_claim_ts` 是 5m 时间戳，**不是** 15m 键。

`.get(..., 0)` 的默认值 0 意味着「从数据第一根 15m 开始跑状态机」——
状态机在计划诞生**很久之前**就开始推进，收盘价的取值不在入场之后。
这就是 `docs/CONVENTION-回测口径自检.md` 记的 C1 事故的同一个形状
（那次是 `plan.bar_index` 索引错序列，这次是 `.get()` 的默认值），
只是换了个位置，所以静态检查没抓到。

## 这个脚本只读两件事，不做结算

1. 每个形态的计划里，`effective_claim_ts` 是否真是 `idx15` 的键（命中率）；
2. 未命中时 `start` 会是多少（全是 0）。

★ 一个可证伪的预测：5m 时间戳**每 3 个才有 1 个**落在 15m 边界上
（900000 / 300000 = 3），所以命中率应当约 **1/3**，而不是 0。
混合分布比全错更危险 —— 它让胜率被拉到 14% 这种"像结论"的位置，
而不是干脆为 0。

用法（需要在服务器上跑，依赖 `replay_night`）：

    .venv/bin/python tools/diag_wicks_start.py
    .venv/bin/python tools/diag_wicks_start.py 2026-08-01T00:00 2026-11-26T08:00
"""
from __future__ import annotations

import os
import sys

BASE = os.environ.get("AI_TRADER_DATA", "/home/cryptobot/ai-trader")
#: 两个都要插：`replay_night` 在 `AI_TRADER_CODE`（历史上它只在 /tmp 里），
#: `ai_trader` 在仓库根。原脚本 `calibrate_wicks_gate.py` 只插前者，
#: 靠"从仓库根用 -m 跑"才 import 得到 `ai_trader` —— 依赖 cwd 不是好事。
sys.path.insert(0, BASE)
sys.path.insert(0, os.environ.get("AI_TRADER_CODE", BASE))

from replay_night import (M15, M5, M1H, load_evolution, load_1h, load_tags,  # noqa: E402
                          load_h1_vols, production_params, ro, KBAR_DB, parse_dt)
from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading import thesis as T         # noqa: E402

SYMBOL = "BTCUSDT"
VOL_MULT = 3.0
VOL_NEAR = 2


class _H1(object):
    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, b, v):
        self.ts, self.o, self.h, self.l = (int(b["ts"]), float(b["o"]),
                                           float(b["h"]), float(b["l"]))
        self.c = float(b["c"])
        self.v = float(v)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    t0 = parse_dt(argv[0]) if len(argv) > 0 else parse_dt("2026-08-01T00:00")
    t1 = parse_dt(argv[1]) if len(argv) > 1 else parse_dt("2026-11-26T08:00")

    b15, b5, b1h = load_evolution(M15), load_evolution(M5), load_1h()
    tags, vols = load_tags(), load_h1_vols()
    params = production_params()
    book = T.LineBook()
    con = ro(KBAR_DB)
    try:
        for r in con.execute(
                "select line_key, ts, line_price, line_ready_ms from kbar_line"
                " where symbol=? order by ts", (SYMBOL,)):
            book.add({"line_key": r[0], "ts": int(r[1]),
                      "line_price": float(r[2]), "line_ready_ms": int(r[3])})
    finally:
        con.close()

    hours = [_H1(b, vols.get(int(b["ts"]), 0.0)) for b in b1h]
    all15 = [P._Bar(x["ts"], x["o"], x["h"], x["l"], x["c"]) for x in b15]
    all5 = [P._Bar(x["ts"], x["o"], x["h"], x["l"], x["c"]) for x in b5]
    pk = [P._Bar(h.ts, h.o, h.h, h.l, h.c) for h in hours]
    #: 与 `calibrate_wicks_gate.py` **逐字一致**的序号表（这是被检对象）
    idx15 = {b.ts: i for i, b in enumerate(all15)}

    def tag_of(ts):
        v = tags.get((int(ts) // M1H) * M1H)
        return v if v else ("", "")

    def line_of(ts, key):
        pt = book.at(key, int(ts) + M1H)
        return None if pt is None else float(pt.price)

    wins = P.build_open_windows(hours, tag_of, line_of, vol_mult=VOL_MULT,
                                vol_win=P.WINDOW_VOL_WIN, vol_near=VOL_NEAR,
                                start_tags=P.WINDOW_START_TAGS,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    ctx = P.PlanContext(bars15=all15, book=book, bars_1h=pk, bars_5m=all5,
                        windows=wins)
    plans, _ = P.detect_all(ctx, params, kinds=list(P.KINDS),
                            require_window=True, include_mirror=True)

    print("窗口 %s .. %s" % (argv[0] if argv else "2026-08-01T00:00",
                             argv[1] if len(argv) > 1 else "2026-11-26T08:00"))
    print("15m 根数 %d / 5m 根数 %d / 开仓窗口 %d 个"
          % (len(all15), len(all5), len(wins)))
    print("M15=%d  M5=%d  → 5m 时间戳落在 15m 边界上的比例应为 1/3"
          % (M15, M5))
    print()
    print("%-12s %-6s %-12s %-10s %-10s %s"
          % ("形态", "n", "bar_space", "命中idx15", "落在15m边界", "start=0 的笔数"))
    print("-" * 84)

    by_kind = {}
    for pl in plans:
        cts = int(pl.effective_claim_ts)
        if cts < t0 or cts > t1:
            continue
        by_kind.setdefault(pl.kind, []).append(pl)

    total_miss = 0
    for kind in P.KINDS:
        group = by_kind.get(kind, [])
        if not group:
            print("%-12s %-6d %-12s %s" % (kind, 0, P.BAR_SPACE[kind], "无样本"))
            continue
        hit = aligned = 0
        zero_start = 0
        seen = set()
        n_unique = 0
        for pl in group:
            cts = int(pl.effective_claim_ts)
            key = (cts, round(float(pl.order_price), 2), pl.direction)
            if key in seen:
                continue
            seen.add(key)
            n_unique += 1
            if cts in idx15:
                hit += 1
            if cts % M15 == 0:
                aligned += 1
            # ★ 这就是被检的那一行：查不到 → 0
            if idx15.get(cts, 0) == 0:
                zero_start += 1
        total_miss += zero_start
        print("%-12s %-6d %-12s %-10s %-10s %d（%.0f%%）"
              % (kind, n_unique, P.BAR_SPACE[kind],
                 "%d（%.0f%%）" % (hit, 100.0 * hit / n_unique),
                 "%d（%.0f%%）" % (aligned, 100.0 * aligned / n_unique),
                 zero_start, 100.0 * zero_start / n_unique))

    print()
    print("=" * 84)
    print("判定")
    print("=" * 84)
    for kind in P.KINDS:
        group = by_kind.get(kind, [])
        if not group:
            continue
        space = P.BAR_SPACE[kind]
        seen, hit = set(), 0
        for pl in group:
            cts = int(pl.effective_claim_ts)
            key = (cts, round(float(pl.order_price), 2), pl.direction)
            if key in seen:
                continue
            seen.add(key)
            if idx15.get(cts, 0) != 0:
                hit += 1
        rate = hit / len(seen)
        if space == "15m":
            want = 1.0
        else:
            want = 1.0 / (M15 // M5)      # 5m 每 3 个才有 1 个落在 15m 边界
        ok = abs(rate - want) < 0.08
        print("  %-12s bar_space=%-4s 命中率 %.0f%%  理论 %.0f%%  %s"
              % (kind, space, 100 * rate, 100 * want,
                 "✅ 与理论一致" if ok else "⚠ 与理论不符，需另找原因"))
    print()
    print("  理论值怎么来的：5m 形态的 claim 是 5m 时间戳，只有落在 900000 的")
    print("  整数倍上才会成为 idx15 的键；900000/300000 = %d → 命中率 1/%d。"
          % (M15 // M5, M15 // M5))
    print("  命中之后 start 才是真实下标；未命中时 `.get(...,0)` 返回 0，")
    print("  状态机从**数据第一根**开始跑 —— 那是计划诞生之前很久的行情。")
    print()
    print("  合计 start=0 的笔数：%d" % total_miss)
    print("  → 这些笔的收盘价取自入场之前，与 C1 事故（bar_index 索引错序列）同形。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
