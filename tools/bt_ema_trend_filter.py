# -*- coding: utf-8 -*-
"""1h 的 ema20/ema50 间距：同时当**方向**和**波动率门槛**。

用户 2026-12-11 的口径（原话）：

  「镜像方向是毒药可能现在是单边下跌，如果是单边上涨，那也是好形态，
    所以我倾向于 1h 的 ema20 位于 ema50 下方，就开 ema20 空方向，
    反之 ema20 位于 ema50 上方，就是镜像多方向，
    ema20 位于 ema50 价格至少要大 btc 行情的 1% 才生效！」

★ 为什么这个思路比「按 kind 免窗口闸」正确：
  上一轮实测 EMA 基准版（做空）n=86 均 +0.615R、镜像版（做多）n=36 均 -0.968R，
  但样本是 -37.2% 的单边暴跌 —— 做空赚钱是做空本身的 beta。
  用 1h 的 ema20/ema50 位置定方向，等于「只做与中期趋势同向的拒绝」，
  把 beta 变成**条件**而不是**漏洞**。

★ 间距同时是波动率门槛：EMA20/50 粘在一起 = 震荡市，拒绝形态没有意义。

本工具只测量，不碰生产。
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from ai_trader.trading import pending_plan as P        # noqa: E402
import bt_wicks_ab as W                                # noqa: E402
import bt_consec_run as C                              # noqa: E402

H1 = 3_600_000

#: |ema20-ema50| / 价格 的分桶（%）。用户举例 0.5 / 1.2，这里加密到 6 档。
BINS = ((0.0, 0.3), (0.3, 0.6), (0.6, 1.0), (1.0, 1.5), (1.5, 2.5), (2.5, 1e9))


def _bin(ap):
    for lo, hi in BINS:
        if lo <= ap < hi:
            return "[%.1f,%s)" % (lo, "inf" if hi > 1e8 else "%.1f" % hi)
    return "?"


def h1_gap(bars1h, e20, e50, close_ms):
    """决策时刻**已收盘**的最后一条 1h 线上的 (ema20, ema50, 收盘)。

    ★ 必须要求 `ts + 1h <= close_ms`（已收盘），否则就是用未来数据 ——
      这正是本轮审计一直在抓的前视。
    """
    lo, hi, idx = 0, len(bars1h) - 1, -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if int(bars1h[mid].ts) + H1 <= close_ms:
            idx, lo = mid, mid + 1
        else:
            hi = mid - 1
    if idx < 0:
        return None
    return float(e20[idx]), float(e50[idx]), float(bars1h[idx].c)


def main():
    bars5, src = W.load_bars_best(os.path.join(ROOT, "data/kbar.db"),
                                  os.path.join(ROOT, "data/market.db"), 300_000)
    if not bars5:
        raise SystemExit("K 线为空")
    bars15 = W.aggregate(bars5, 3)
    bars1h = W.aggregate_h1(bars5, 12)
    e20 = W.ema_line(bars1h, 20)
    e50 = W.ema_line(bars1h, 50)
    ctx = W.make_ctx(bars5, bars15=bars15, bars1h=bars1h)   # windows=None → 豁免
    import time as _t
    print("样本 %s ~ %s（%.1f 天）｜ 1h %d 根"
          % (_t.strftime("%m-%d", _t.localtime(bars5[0].ts / 1000)),
             _t.strftime("%m-%d", _t.localtime(bars5[-1].ts / 1000)),
             W.coverage_days(bars5), len(bars1h)))
    print("行情 %+.1f%% ｜ 间距 = |ema20-ema50| / 收盘价"
          % ((bars5[-1].c / bars5[0].c - 1) * 100))

    for kind in (P.KIND_EMA_REJECT, P.KIND_WICKS):
        space = P.BAR_SPACE.get(kind, "15m")
        seq = bars15 if space == "15m" else bars5
        print()
        print("=" * 78)
        print("=== %s（%s 序列，免窗口闸）===" % (kind, space))
        print("=" * 78)
        for d, label in W.sides(kind):
            rows = W.scan(seq, ctx, d, kind=kind,
                          settle_fn=W.settle_production)
            # 同向 = 与 1h 趋势同向（做空要求 ema20<ema50）
            same, against, no_data = [], [], 0
            for r in rows:
                g = h1_gap(bars1h, e20, e50, int(r["ts"]) + P._space_ms(space))
                if g is None:
                    no_data += 1
                    continue
                a, b, px = g
                ap = abs(a - b) / px * 100.0 if px else 0.0
                rr = dict(r)
                rr["ap"] = ap
                rr["gap"] = a - b
                (same if ((a < b) == (d == P.DOWN)) else against).append(rr)
            print()
            print("-- %s ｜ 同向 n=%d ｜ 逆向 n=%d ｜ 无 1h 数据 n=%d"
                  % (label, len(same), len(against), no_data))
            for nm, seg in (("同向", same), ("逆向", against)):
                print("   [%s] %-46s %6s %8s %7s %6s"
                      % (nm, "间距分桶", "n", "均R净", "t", "胜率"))
                for lo, hi in BINS:
                    sub = [r for r in seg if lo <= r["ap"] < hi]
                    st = C.stat(sub)
                    if st is None:
                        continue
                    print("        %-46s %6d %+8.3f %+7.2f %5.0f%%"
                          % (_bin(lo), st["n"], st["net"], st["t"],
                             st["win"] * 100))
            print()
            print("   [同向] 门槛梯度（用户口径：同向 且 间距 >= 门槛）")
            print("        %-20s %6s %8s %7s %6s" % ("门槛", "n", "均R净", "t", "胜率"))
            for thr in (0.0, 0.5, 0.8, 1.0, 1.2, 1.5, 2.0):
                sub = [r for r in same if r["ap"] >= thr]
                st = C.stat(sub)
                if st is None:
                    print("        %-20s %6d" % (">=%.1f%%" % thr, 0))
                    continue
                print("        %-20s %6d %+8.3f %+7.2f %5.0f%%"
                      % (">=%.1f%%" % thr, st["n"], st["net"], st["t"],
                         st["win"] * 100))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
