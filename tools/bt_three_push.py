# -*- coding: utf-8 -*-
"""带量三推的**可证伪检验**（THREEPUSH-1，2026-12-02）。

## 用户的口径（原话）

> 「多次指的是按照区间突破算或者每次带量都创新高新低，反复来几次，
>   这个多次带量突破来源于价格行为学的**带量三推**，特别是**最后那一次**，
>   极有可能是**抢购高潮**或者**卖恐慌**」

## 本工具回答什么

不是「三推出现了几次」，而是**三推之后的反弹是不是真的更强**。
用户的机制假设可以拆成两条**可证伪**的推论：

  推论 1（力竭）：三推之后的反弹幅度 > 单推之后
  推论 2（高潮）：**第三推**之后的反弹 > 第一、第二推之后

若两条都成立 → 机制在这批数据上成立，值得上闸。
若分层不单调 / 全在 0 附近 → 机制不成立，别上。
若三推事件只有个位数 → **无法判定**，需要更长历史。不许硬编。

## 纪律

- 反弹幅度的口径**不是本工具发明的**：用「从 decision 那根收盘起，
  往后 N 根 5m 内，向**交易方向**的最大有利偏移 / 风险距离」，
  跟 `bt_zero_decomp` 的 R 口径同源。
- 参数是**测量参数**，全部扫参，不拍脑袋定。
- 本工具**只读库**，不碰生产。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import statistics
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

BAR5_MS = 5 * 60 * 1000


# ---------------------------------------------------------------- 数据

def load_bars(db: str, interval_ms: int = BAR5_MS) -> List[Any]:
    """读 K 线（``interval_ms`` 决定周期：5m / 15m）。

    ★ 不自己写 SQL：转调 `bt_zero_decomp.load_evolution` —— 那个函数
      已经处理了 `symbol` / `interval_ms` / `vol` 为空这三个坑。
      本仓库为「同一份取数逻辑两处实现」吃过的亏够多了（口径自检
      `diag_caliber_audit.py` 就是专门抓这个的）。

    ★ 周期是**参数**（用户 2026-12-02：「看 5m 或 15m 的三推就行了」）：
      15m 上一根更粗，同样 N 小时回看的根数少 3 倍，三推的判定完全不同。
    """
    import bt_zero_decomp as ZD
    return ZD.load_evolution(db, int(interval_ms))


# ---------------------------------------------------------------- 统计

def _ci95(xs: Sequence[float]) -> Tuple[float, float]:
    """均值的 95% 置信区间（正态近似）。"""
    n = len(xs)
    if n < 2:
        return (float("nan"), float("nan"))
    m = statistics.fmean(xs)
    se = statistics.stdev(xs) / (n ** 0.5)
    return (m - 1.96 * se, m + 1.96 * se)


def _verdict(lo: float, hi: float) -> str:
    if lo != lo:                                  # NaN
        return "无样本"
    if lo > 0:
        return "可确认正"
    if hi < 0:
        return "可确认负"
    return "跨0·无法判定"


def settle_r(bars: Sequence[Any], idx: int, direction: str,
             horizon_bars: int, risk: float, rr: float = 2.0) -> Optional[float]:
    """从 ``idx`` 那根收盘起，往后 ``horizon_bars`` 根内的**先到先算**收益（R 计）。

    · ``direction == "down"``（空头力量推进完）→ 我们**买反弹**：
      止损 = 收盘 − risk，止盈 = 收盘 + rr×risk
    · ``direction == "up"``（多头力量推进完）→ 我们**做空**（镜像）
    · 到期两边都没碰到 → 按最后一根收盘结算（不做任何出场假设的兜底）

    ★★ 为什么不能取「窗口内最大有利偏移」：那是**单边最大值**，
      对任何随机游走都恒为正（最大回撤同理）。第一版就是这么错的 ——
      24 个格子全部「可确认正 +0.55~+0.79R」，连第 1 推都是，
      那不是机制，是统计量本身的正偏差。**判据里不能混进被判定对象。**

    ★ 同一根既碰到止损又碰到止盈 → **判不了**（OHLC 没有 bar 内顺序），
      记 0。这是保守处理，跟 `bt_zero_context` 的「同根歧义」同款。
    """
    n = len(bars)
    if idx + 1 >= n or risk <= 0:
        return None
    base = float(bars[idx].c)
    end = min(n, idx + 1 + int(horizon_bars))
    window = bars[idx + 1:end]
    if not window:
        return None
    # ★ 符号约定：`sign` 是**我们的盈利方向**。
    #   · 向下三推（空头力竭）→ 我们买反弹 → 盈利方向 +1
    #   · 向上三推（多头力竭）→ 我们做空   → 盈利方向 −1
    #   第一版把它写反了（down 给 −1），于是止损在止盈上方，
    #   每根 K 都同时「命中」两边 → 全部记 0，看起来像「没有期望」。
    sign = 1.0 if direction == "down" else -1.0
    stop = base - sign * risk
    target = base + sign * rr * risk
    for b in window:
        hi, lo = float(b.h), float(b.l)
        hit_stop = (lo <= stop) if sign > 0 else (hi >= stop)
        hit_tp = (hi >= target) if sign > 0 else (lo <= target)
        if hit_stop and hit_tp:
            return 0.0
        if hit_stop:
            return -1.0
        if hit_tp:
            return float(rr)
    return sign * (float(window[-1].c) - base) / risk


# ---------------------------------------------------------------- 主流程

def run(db: str, n_hours_list: Sequence[float], vol_mult_list: Sequence[float],
        horizon_bars: int, vol_win: int = 24,
        risk_frac: float = 0.005, rr: float = 2.0,
        pullback_frac: float = 0.5,
        interval_ms: int = BAR5_MS) -> int:
    from ai_trader.trading import three_push as TP

    bars = load_bars(db, interval_ms)
    if len(bars) < 100:
        print("样本太少（%d 根），无法评价。" % (len(bars),))
        return 2
    span_days = (bars[-1].ts - bars[0].ts) / 86_400_000.0
    print("=" * 92)
    print("带量三推 —— 可证伪检验（样本 %.1f 天 / %d 根 5m）"
          % (span_days, len(bars)))
    print("=" * 92)
    print()
    print("检验的机制（用户口径）：")
    print("  一推 = 创 N 小时新高/新低 且 放量（均量不含当根）")
    print("  三推 = 连续三次同向的一推，每一推都比上一推更极端")
    print("  第三推 = 力竭（抢购高潮 / 卖恐慌）→ 反转交易的时点")
    print()
    print("★ 结算口径：从该推那根收盘起，往后 %d 根 5m（%.1f 小时）内"
          % (horizon_bars, horizon_bars * 5 / 60.0))
    print("  **先到先算**：止盈 +%.1fR / 止损 −1R，到期按收盘结算。" % (rr,))
    print("  风险距离 = 收盘价 × %.2f%%（测量参数，非生产参数）。" % (risk_frac * 100,))
    print("  ★ 不取「窗口内最大有利偏移」—— 单边最大值对随机游走恒为正，")
    print("    那是统计量的偏，不是机制（第一版就错在这里）。")
    print()

    hdr = ("%-6s %-6s %5s" % ("N(小时)", "放量", "事件"))
    hdr += "".join("%10s" % ("第%d推" % k) for k in range(1, 5))
    print(hdr)
    print("-" * 92)

    best: List[Dict[str, Any]] = []
    for n_hours in n_hours_list:
        for vol_mult in vol_mult_list:
            pushes = TP.detect_pushes(bars, n_hours=n_hours,
                                      vol_mult=vol_mult, vol_win=vol_win,
                                      pullback_frac=pullback_frac)
            row = []
            for k in range(1, 5):
                group = [p for p in pushes if p["push_no"] == k]
                rs = []
                for p in group:
                    base = float(bars[p["idx"]].c)
                    r = settle_r(bars, p["idx"], p["direction"],
                                 horizon_bars, base * risk_frac, rr)
                    if r is not None:
                        rs.append(r)
                row.append((len(group), rs))
            line = "%-6.0f %-6.1f %5d" % (n_hours, vol_mult, len(pushes))
            line += "".join("%10s" % ("%d" % n if n else "—")
                            for n, _ in row)
            print(line)
            for k, (n, rs) in enumerate(row, 1):
                if n >= 2:
                    best.append({"n_hours": n_hours, "vol_mult": vol_mult,
                                 "push_no": k, "n": n,
                                 "mean_r": statistics.fmean(rs),
                                 "ci": _ci95(rs)})

    print()
    print("=" * 92)
    print("分层期望（只列 n≥2 的格；R 为**先到先算**的净收益）")
    print("=" * 92)
    print("%-8s %-6s %-6s %5s %10s  %-22s %s"
          % ("N(小时)", "放量", "第几推", "n", "净(R)", "95%CI", "判定"))
    print("-" * 92)
    for b in best:
        lo, hi = b["ci"]
        print("%-8.0f %-6.1f %-6d %5d %10.3f  [%+.3f, %+.3f]      %s"
              % (b["n_hours"], b["vol_mult"], b["push_no"], b["n"],
                 b["mean_r"], lo, hi, _verdict(lo, hi)))

    print()
    print("=" * 92)
    print("两条推论的判决")
    print("=" * 92)
    for n_hours in n_hours_list:
        for vol_mult in vol_mult_list:
            cell = {(b["push_no"]): b for b in best
                    if b["n_hours"] == n_hours and b["vol_mult"] == vol_mult}
            if 1 not in cell or 3 not in cell:
                continue
            d1 = cell[3]["mean_r"] - cell[1]["mean_r"]
            mono = all(cell[a]["mean_r"] <= cell[b]["mean_r"] + 1e-9
                       for a, b in ((1, 2), (2, 3)) if a in cell and b in cell)
            print("N=%2.0fh 放量%3.1fx：第3推−第1推 = %+.3fR　"
                  "1→2→3 单调 = %s　第3推 n=%d"
                  % (n_hours, vol_mult, d1, "✅" if mono else "❌",
                     cell[3]["n"]))
    print()
    print("★ 读法：")
    print("  · 推论 1（力竭）成立 ⇒ 第3推那格的点估计明显高于第1推，且 CI 不跨 0。")
    print("  · 推论 2（高潮）成立 ⇒ 1→2→3 单调上升。")
    print("  · 若第3推那格 n < 10 ⇒ **无法判定**，别拿它当结论（样本不够，")
    print("    需要更长历史或放宽 N/放量阈值）。")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="带量三推的可证伪检验")
    ap.add_argument("--db", default="data/kbar.db")
    ap.add_argument("--interval", default="5m", choices=("5m", "15m"),
                    help="K 线周期（用户口径：5m 或 15m 的三推）")
    ap.add_argument("--n-hours", default="4,8,24",
                    help="创新高/新低的回看小时数（逗号分隔，默认 4,8,24）")
    ap.add_argument("--vol-mult", default="2,3",
                    help="放量倍数（逗号分隔，默认 2,3）")
    ap.add_argument("--vol-win", type=int, default=24,
                    help="量能均值的回看根数（默认 24 根 5m = 2 小时）")
    ap.add_argument("--horizon-bars", type=int, default=12,
                    help="反弹观测窗：往后几根 5m（默认 12 = 1 小时）")
    ap.add_argument("--risk-frac", type=float, default=0.005,
                    help="风险距离占收盘价的比例（默认 0.5%%）")
    ap.add_argument("--rr", type=float, default=2.0,
                    help="止盈 R 倍数（默认 2R）")
    ap.add_argument("--pullback-frac", type=float, default=0.5,
                    help="两推之间必须回撤上一推幅度的几成（默认 0.5；"
                         "0 = 只判更极端，旧行为）")
    a = ap.parse_args(argv)
    iv = 5 * 60 * 1000 if a.interval == "5m" else 15 * 60 * 1000
    return run(a.db,
               [float(x) for x in a.n_hours.split(",")],
               [float(x) for x in a.vol_mult.split(",")],
               a.horizon_bars, a.vol_win, a.risk_frac, a.rr,
               a.pullback_frac, iv)


if __name__ == "__main__":
    raise SystemExit(main())
