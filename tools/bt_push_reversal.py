# -*- coding: utf-8 -*-
"""带量三推 · 用户口径：一推 = **演化区间突破（含反包）**，不是 N 小时极值。

## 为什么重写

第一版（`bt_three_push.py`）把「一推」定义成「价格创 N 小时新高/新低 + 放量」。
用户 2026-12-02 指出：**「当我们的演化区间发送突破的时候，看 5m 或 15m 的三推
就行了」** —— 判据的锚是**区间边界**，不是价格极值。

两者在盘整行情里差别巨大：区间里价格几乎永远不创 24 小时新高，但**每天都在
突破区间边界**。实测：N 小时极值口径下三推只有 3~5 次（全时段扫描！）；
换成区间突破口径，≥3 推的段有 21 个。**不是样本太少，是判据选错了。**

## 一推的定义（用户原话逐条对应）

| 用户原话 | 本工具的实现 |
|---|---|
| 「按照区间突破算」 | `range_evolution.tag == '突破'` |
| 「特别是最后那一次…抢购高潮/卖恐慌」 | `tag == '反包'`（全名「突破失败·反包」）—— **假突破后回落正是力竭的单根形态** |
| 「每次带量都创新高新低」 | `tag == '反转'`（区间边界反向改写） |
| 「反复来几次」 | 连续同向的推，序号 1→2→3 |

## direction 的语义（**判反了结论会整个翻过来**）

`range/engine.py:272-286`：反包时 `restore(snap)` 把方向恢复成**活下来的旧区间**的
方向。所以：

· `突破` + DOWN = 向下突破区间下沿
· `反包` + DOWN = **向上**突破失败、价格落回 → 有效方向仍是 DOWN

即 `direction` 统一表示「市场实际走向」。所以**反转交易 = fade 它**：
DOWN 推完做多（等反弹），UP 推完做空（等回落）。这正是用户说的
「我们买的预期就是这个反弹」。

## 结算：先到先算的屏障（不是「窗口内最大有利偏移」）

第一版用「窗口内最大有利偏移」得到 24 个格子全部「可确认正」——
那是**单边最大值对随机游走恒为正**的假象，连第 1 推都是正的。
改用屏障：+2R 止盈 / −1R 止损 / 到期按收盘，同一根碰两边记 0（OHLC 无 bar 内顺序）。

## 对照组

单看「推之后做反转赚多少」没有意义 —— 必须跟「随便哪根做反转赚多少」比。
所以同时算**无条件基线**（全部 K 线同口径结算）。差别不显著 = 推没有信息。
"""
import bisect
import os
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import bt_three_push as BT                       # noqa: E402  复用结算与统计

BAR5_MS = BT.BAR5_MS
RANGE_DB = "data/market_range_rebuilt.db"

#: 「一推」的 tag 集合。用户口径的三种都算，但**必须能分别关掉**看敏感性
#: （哪一种是真正有信息的，是这次检验的核心问题）。
PUSH_TAGS = ("突破", "反转", "反包")


# ---------------------------------------------------------------- 数据

def load_push_tags(db: str = RANGE_DB) -> List[Tuple[int, str, str]]:
    """读 `range_evolution` 里带 tag 的行（按 ts 升序）。

    ★ 转调 `bt_zero_decomp.load_tags`，**不自己写 SQL**：tag / direction 由
      `range/engine.py` 生产，取数逻辑也只许有一处。自己再写一遍 select
      = 「同一事实两个来源」—— 口径自检 `diag_caliber_audit.py` 抓的正是这个。
    """
    import bt_zero_decomp as ZD
    tags = ZD.load_tags(db)
    return [(int(ts), str(v[0] or ""), str(v[1] or ""))
            for ts, v in sorted(tags.items()) if (v[0] or "")]


def map_to_bars(tags: Sequence[Tuple[int, str, str]],
                bars: Sequence[Any],
                known_lag_ms: int = 3_600_000) -> List[Tuple[int, int, str, str]]:
    """把 tag 事件对到 K 线下标：``[(bar_idx, ts, tag, direction)]``。

    ★★ **必须加一个小时的已知延迟**（`known_lag_ms`）。`range_evolution.ts`
      是「那根 1h K 线」的时刻，但它的状态是**那根收盘之后**才算出来的
      （`range/engine.py` 逐根处理，处理完才落 state）。按 `ts` 直接对齐
      等于「在 1h 开盘就知道这一小时会突破」—— **未来函数**。

      第一版就是这么错的，而且错得很像样：`反转` / `突破` 两组都给出
      +0.77~+0.81R 且 CI 不跨 0，而无条件基线是 −0.007R。看着像发现了
      圣杯，其实是拿这一小时的收盘结论去做这一小时开盘的决定。

    取**第一根 ts >= tag_ts + 延迟**的 K 线做入场位置，`settle_r` 用它的
    收盘价当入场价 —— 再往后 5 分钟，只会更保守，不会更激进。
    """
    if not bars:
        return []
    ts_list = [int(b.ts) for b in bars]
    out = []
    for ts, tag, d in tags:
        eff = int(ts) + int(known_lag_ms)
        # ★ 窗口起点之前的 tag 必须丢弃：bisect 会返回 0，把它挤到第 0 根，
        #   等于「在窗口开头同时发生一堆推」，凭空造出推序列（截窗分析必踩）。
        if eff < ts_list[0]:
            continue
        i = bisect.bisect_left(ts_list, eff)
        if i >= len(bars):
            continue
        out.append((i, int(ts), tag, d))
    return out


# ---------------------------------------------------------------- 推的序号

def number_pushes(events: Sequence[Tuple[int, int, str, str]],
                  push_tags: Sequence[str]) -> List[Dict[str, Any]]:
    """给每推标上序号。

    ★ 「连续同向」的判据：只看**推事件之间**的方向，非推事件（formation
      等）不打断计数 —— 用户说的是「反复来几次」，中间长几根 K 线不矛盾。
      方向一变就重新从 1 数。
    ★ 与第一版的关键差别：**不做「完全回撤作废」**。区间突破的每一次
      都是新事实（区间边界变了），不像价格极值那样会被一个简单反弹抹掉。
    """
    wanted = tuple(push_tags)
    out = []
    cur_dir: Optional[str] = None
    cur_no = 0
    for idx, ts, tag, d in events:
        if tag not in wanted:
            continue
        if d != cur_dir:
            cur_dir, cur_no = d, 1
        else:
            cur_no += 1
        out.append({"idx": idx, "ts": ts, "tag": tag,
                    "direction": d, "push_no": cur_no})
    return out


# ---------------------------------------------------------------- 检验

def run(db: str, range_db: str, interval_ms: int, horizon_min: int,
        risk_frac: float, rr: float,
        push_tags: Sequence[str] = PUSH_TAGS,
        follow: bool = False,
        vol_mult: float = 0.0,
        vol_win: int = 0,
        fee_bps: float = 4.0,
        slip_bps: float = 1.0,
        symbol: str = "",
        last_days: float = 0.0,
        risk_mode: str = "pct",
        atr_mult: float = 1.0,
        atr_win: int = 14) -> int:
    # ★ 跨品种：`bt_zero_decomp` 的取数 SQL 用模块常量 `SYMBOL` 过滤。
    #   这里**在取数之前**改它，而不是另写一份 SQL —— 取数逻辑只许有一处。
    if symbol:
        import bt_zero_decomp as _ZD
        _ZD.SYMBOL = symbol
    bars = BT.load_bars(db, interval_ms)
    if last_days > 0 and bars:
        cut = int(bars[-1].ts) - int(last_days * 86_400_000)
        bars = [b for b in bars if int(b.ts) >= cut]
    if len(bars) < 200:
        print("样本太少（%d 根），无法评价。" % len(bars))
        return 1
    tags = load_push_tags(range_db)
    if not tags:
        print("没有 range_evolution tag 数据：%s" % range_db)
        return 1

    span_days = (bars[-1].ts - bars[0].ts) / 86_400_000.0
    iv_name = "5m" if interval_ms == BAR5_MS else "15m"
    hz_bars = max(1, int(round(float(horizon_min) * 60_000.0 / interval_ms)))

    # ★ **净期望**：1R = 价格的 risk_frac，所以把费率换成 R 就是
    #     cost_r = 2 × (fee + slip) / 10000 / risk_frac
    #   这一步不做，报出来的 +0.35R 就是假的 —— 0.5% 的风险下，
    #   往返 8bp 手续费 + 2bp 滑点 = 0.20R，能吃掉大半。
    #   ★ 入场按 **taker** 算：突破延续策略必须用市价/止损单进场，
    #     挂单（maker）虽然便宜但会错过突破。用 maker 费率是自欺。
    cost_r = (2.0 * (float(fee_bps) + float(slip_bps)) / 10000.0
              / float(risk_frac)) if risk_frac > 0 else 0.0

    print("=" * 88)
    print("带量三推 · 区间突破口径（含反包）")
    print("=" * 88)
    print("样本 %.1f 天 / %d 根 %s ｜ 存活 %.0f 分钟 = %d 根 ｜ 风险 %.2f%% ｜ "
          "止盈 %.1fR" % (span_days, len(bars), iv_name, horizon_min,
                          hz_bars, risk_frac * 100, rr))
    if risk_mode == "atr":
        # ★ 这一行是「跨品种可比」的关键：固定 0.5% 等于多少个 ATR。
        #   ATR% 越小 → 0.5% 相当于越宽的止损 → 同样的行情在 R 上被压得越小。
        pcts = [atr_pct(bars, i, atr_win)
                for i in range(atr_win, len(bars), max(1, len(bars) // 400))]
        pcts = [x for x in pcts if x > 0]
        ap = (sorted(pcts)[len(pcts) // 2]) if pcts else 0.0
        print("风险口径：**ATR 归一** 1R = %.2f × ATR(%d)｜ATR 中位数 %.3f%% "
              "｜固定 0.5%% 相当于 %.2f 个 ATR"
              % (atr_mult, atr_win, ap * 100.0,
                 (risk_frac / ap) if ap > 0 else float("nan")))
        print("成本：往返 %.1fbp + %.1fbp 滑点，按每笔各自的 1R 折算（不再是常数）"
              % (2 * fee_bps, 2 * slip_bps))
    else:
        print("成本：往返 %.1f bp 手续费 + %.1f bp 滑点 = **%.3fR**/笔"
              % (1.0 * (2 * fee_bps), 1.0 * (2 * slip_bps), cost_r))
    print("一推 = tag ∈ %r ｜ direction = 市场实际走向 ｜ 交易 = %s"
          % (tuple(push_tags),
             "**顺着推**（突破延续）" if follow else "fade（力竭反转）"))
    print()

    events = map_to_bars(tags, bars)
    pushes = number_pushes(events, push_tags)
    if not pushes:
        print("没有匹配到任何推事件。")
        return 1

    # ---- 带量过滤（用户口径「**带量**三推」的「带量」）----
    #   `vol_mult <= 0` = 不过滤（方便对比「带量」到底贡献了多少）。
    n_before = len(pushes)
    if vol_mult > 0:
        if vol_win <= 0:
            vol_win = max(6, int(round(2 * 3_600_000.0 / interval_ms)))
        kept = []
        for p in pushes:
            vr = vol_ratio(bars, p["idx"], vol_win)
            p["vol_ratio"] = vr
            if vr >= float(vol_mult):
                kept.append(p)
        pushes = kept
        print("带量过滤：量 ≥ %.1f × 前 %d 根均量 → %d / %d 推保留"
              % (vol_mult, vol_win, len(pushes), n_before))
        if not pushes:
            print("没有推通过带量条件 —— 无法评价。")
            return 1
        print()

    # 每一推同口径结算。★ `settle_r` 的 `direction` 参数语义是「哪边力量
    #   推进完了」，它内部**已经**做 fade（"down" → 买反弹，"up" → 做空）。
    #   所以这里只做**大小写归一**，不能再套一层反转 ——
    #   套一层就变成「顺着推做」，那是追趋势，跑出来 +0.77R 的假圣杯
    #   （第一版就是这么错的，而且 CI 还漂亮地不跨 0）。
    #   ★ 库里的值是 "UP"/"DOWN" 大写，`settle_r` 比的是小写 "down"；
    #     不归一的话会全部落进 else 分支 = 一律做空，两个方向混在一起。
    #   `follow=True` 时**顺着推做**（突破延续），当作对照：如果 fade 显著
    #   为负、follow 显著为正，那结论就是「突破延续」而不是「力竭反转」。
    #   ★ **净期望**：毛 R 减掉「往返手续费 + 两侧滑点」（`cost_r` 在头部算好，
    #     一处定义 —— 上方那段注释讲的就是它，不要再算第二遍）。
    for p in pushes:
        d = str(p["direction"]).lower()
        if follow:
            d = "up" if d == "down" else "down"
        p["trade_dir"] = d
        # ★ 风险口径二选一：固定百分比 / ATR 倍数（波动率归一）。
        #   ATR 模式下场笔成本不再是常数 —— 1R 的点数变了，同样的费率
        #   折算成 R 就变了。这就是跨品种「毛 R」差异的来源，必须一起算。
        entry = float(getattr(bars[p["idx"]], "c", 0.0) or 0.0)
        if risk_mode == "atr":
            rk = num_risk_atr(bars, p["idx"], atr_mult, atr_win)
            if rk is None:
                p["r_gross"] = p["r"] = None
                p["cost_r"] = None
                continue
        else:
            rk = num_risk(bars, p["idx"], risk_frac)
        cr = (2.0 * (float(fee_bps) + float(slip_bps)) / 10000.0
              * entry / rk) if rk > 0 else 0.0
        p["cost_r"] = cr
        g = BT.settle_r(bars, p["idx"], d, hz_bars, rk, rr=rr)
        p["r_gross"] = g
        p["r"] = None if g is None else (g - cr)

    def bucket(no):
        return [p["r"] for p in pushes if p["push_no"] == no
                and p["r"] is not None]

    print("-" * 88)
    print("按第几推分组（净 R，先到先算）")
    print("-" * 88)
    print("%-8s %6s %10s %10s  %-24s %s"
          % ("第几推", "n", "毛(R)", "净(R)", "95%CI", "判定"))
    rows = {}
    for no in sorted(set(p["push_no"] for p in pushes)):
        if no > 5:
            continue
        rs = bucket(no)
        rows[no] = rs
        if not rs:
            continue
        m, lo, hi = mean_ci(rs)
        gm = gross_mean([p for p in pushes if p["push_no"] == no])
        print("%-8d %6d %10.3f %10.3f  [%+.3f, %+.3f]%s  %s"
              % (no, len(rs), gm, m, lo, hi, "", BT._verdict(lo, hi)))

    # ---- 滑点归零点（★ 决定能不能实盘的那一列）----
    print()
    print("-" * 88)
    print("滑点归零点（每边可承受多少 bp 滑点；超过就净亏损）")
    print("-" * 88)
    print("%-16s %8s %10s %10s  %s"
          % ("分组", "n", "毛(R)", "均值归零(bp)", "读法"))
    groups = [("全部推", lambda p: True)]
    for no in (1, 2, 3, 4):
        groups.append(("第%d推" % no, lambda p, _n=no: p["push_no"] == _n))
    groups.append(("3推及以上", lambda p: p["push_no"] >= 3))
    #   ★ ATR 模式下「每边可承受滑点」不能用单一 risk_frac 换算，
    #     改用平均 1R/价格 的比例（等价于平均 risk_frac）。
    avg_frac = risk_frac
    if risk_mode == "atr":
        fr = []
        for p in pushes:
            e = float(getattr(bars[p["idx"]], "c", 0.0) or 0.0)
            a = atr_at(bars, p["idx"], atr_win)
            if e > 0 and a > 0:
                fr.append(atr_mult * a / e)
        avg_frac = (sum(fr) / len(fr)) if fr else risk_frac
    for label, sel in groups:
        sub = [p for p in pushes if sel(p)]
        g = gross_mean(sub)
        if g != g:
            continue
        bep = bep_slip_bps(g, avg_frac, fee_bps)
        if bep != bep:
            read = "毛期望≤0，谈不了滑点"
        elif bep < 1.0:
            read = "❌ 太薄，实盘吃不住"
        elif bep < 3.0:
            read = "⚠ 边缘，只在低滑点环境成立"
        else:
            read = "✅ 有余量"
        print("%-16s %8d %10.3f %10.1f  %s"
              % (label, len([p for p in sub if p["r"] is not None]),
                 g, bep, read))
    print("  （当前假设：手续费 %.1fbp/边、滑点 %.1fbp/边）"
          % (fee_bps, slip_bps))

    # ★ 两个阈值必须分开报：均值归零 ≠ 显著性归零。
    #   每笔 R 都被同一个常数 cost_r 减掉，所以 CI 整体平移 Δlo = −Δcost，
    #   于是「CI 下界归零」的滑点 = slip + lo × risk_frac × 1e4 / 2。
    #   均值还是正的、但 CI 跨 0，等于「看着赚，分不清是机制还是运气」。
    print()
    print("-" * 88)
    print("显著性归零点（95%CI 下界归零的滑点；**这才是能不能做决策的门槛**）")
    print("-" * 88)
    # 簇的划分口径在这里就要用，所以提前定义（下面「簇稳健」节复用同一个值，
    # 不许两处各算一遍 —— 那就是「同一事实两个来源」）。
    hz_span = hz_bars * interval_ms
    cluster_gap = max(hz_span * 2, 6 * 3_600_000)
    print("%-16s %6s %10s %14s  %s"
          % ("分组", "簇数", "净(R)", "CI下界", "显著性可容忍滑点"))
    for no in (3, 4):
        nk, m, lo, hi = cluster_ci(pushes, cluster_gap,
                                   lambda p, _n=no: p["push_no"] == _n)
        if nk <= 0 or lo != lo:
            continue
        sig_slip = slip_bps + lo * avg_frac * 10000.0 / 2.0
        note = ("仍在 %.1fbp 以内 → 站得住" % sig_slip) if sig_slip >= slip_bps \
            else "**已跨 0，靠滑点解释不掉**"
        print("%-16s %6d %10.3f %14.3f  %s"
              % ("第%d推" % no, nk, m, lo, note))
        print("%-16s %6s %10s %14s  → 滑点超过 **%.1fbp/边** 就失去显著性"
              % ("", "", "", "", sig_slip))
    nk, m, lo, hi = cluster_ci(pushes, cluster_gap, lambda p: p["push_no"] >= 3)
    if nk > 0 and lo == lo:
        sig_slip = slip_bps + lo * avg_frac * 10000.0 / 2.0
        print("%-16s %6d %10.3f %14.3f  → 显著性最多容忍 **%.1fbp/边**"
              % ("3推及以上", nk, m, lo, sig_slip))

    # ---- 无条件基线：**分方向** ----
    #   ★ 这是最关键的一道控制：如果「随便哪根做多」也有 +0.34R，那
    #     「顺着突破做多」的 +0.34R 就**不是突破的信息**，而是这段行情的
    #     漂移（drift）。把 beta 当 alpha 是回测里最常见的自欺，而且
    #     它给出的数字非常像样。
    base = {"up": [], "down": []}
    step = max(1, len(bars) // 4000)          # 抽样上限 4000，避免跑太久
    for i in range(0, len(bars) - hz_bars - 1, step):
        for trade_dir in ("up", "down"):
            r = BT.settle_r(bars, i, trade_dir, hz_bars,
                            num_risk(bars, i, risk_frac), rr=rr)
            if r is not None:
                base[trade_dir].append(r)
    base_all = base["up"] + base["down"]
    if base_all:
        print()
        print("无条件基线（每 %d 根取一根，**分方向**）：" % step)
        for lbl, key in (("做多", "up"), ("做空", "down"), ("双向混合", None)):
            xs = base_all if key is None else base[key]
            if not xs:
                continue
            bm, blo, bhi = mean_ci(xs)
            print("  %-8s n=%-5d 净 %+.3fR  [%+.3f, %+.3f]"
                  % (lbl, len(xs), bm, blo, bhi))
        # 方向匹配基线 = 按推的方向取对应方向的基线均值
        ups = len([p for p in pushes if p["trade_dir"] == "up"])
        dns = len([p for p in pushes if p["trade_dir"] == "down"])
        mc = None
        if (ups or dns) and base["up"] and base["down"]:
            mu = sum(base["up"]) / len(base["up"])
            md = sum(base["down"]) / len(base["down"])
            mc = (mu * ups + md * dns) / float(ups + dns)
        if mc is not None:
            print("  → 方向匹配基线（按推的多空比例加权）= %+.3fR" % mc)
            allp = [p["r"] for p in pushes if p["r"] is not None]
            if len(allp) >= 3:
                am = sum(allp) / len(allp)
                gross = [p["r_gross"] for p in pushes
                         if p["r_gross"] is not None]
                gm = (sum(gross) / len(gross)) if gross else float("nan")
                print("  → 推的实际均值：毛 %+.3fR ｜ 净 %+.3fR ｜ **净 − 漂移 = %+.3fR**"
                      % (gm, am, am - mc))
                print("  ★ 只有扣掉漂移后仍显著为正，才能说「突破有信息」。")

    # ---- 簇稳健版（★ 这一节才是能下结论的）----
    #   `hz_span` / `cluster_gap` 在「显著性归零点」节已经定义过，这里**复用**，
    #   不重算 —— 两处各算一遍就是「同一事实两个来源」，改一处忘另一处必错。
    print()
    print("-" * 88)
    print("簇稳健（相邻推间隔 > %.1fh 才算独立事件；推的结算窗口会重叠）"
          % (cluster_gap / 3_600_000.0))
    print("-" * 88)
    print("%-10s %8s %6s %10s  %-24s %s"
          % ("分组", "簇数", "推数", "簇均(R)", "95%CI", "判定"))
    crows = {}
    for no in sorted(set(p["push_no"] for p in pushes)):
        if no > 5:
            continue
        nk, m, lo, hi = cluster_ci(pushes, cluster_gap,
                                   lambda p, _n=no: p["push_no"] == _n)
        crows[no] = (nk, m, lo, hi)
        if nk <= 0:
            continue
        cnt = len(bucket(no))
        print("%-10s %8d %6d %10.3f  [%+.3f, %+.3f]  %s"
              % ("第%d推" % no, nk, cnt, m, lo, hi,
                 cluster_verdict(nk, lo, hi)))
    nk3, m3, lo3, hi3 = cluster_ci(pushes, cluster_gap,
                                   lambda p: p["push_no"] >= 3)
    print("%-10s %8d %6d %10.3f  [%+.3f, %+.3f]  %s"
          % ("3推及以上", nk3,
             len([p for p in pushes if p["push_no"] >= 3 and p["r"] is not None]),
             m3, lo3, hi3, cluster_verdict(nk3, lo3, hi3)))

    # ---- 样本二分（★ 最强的防自欺检验）----
    #   同一套参数在**前后两段独立行情**里都成立才算数。只在半段成立 =
    #   等于在这段历史上挑参数（多重比较），不是机制。
    tss = sorted(int(p["ts"]) for p in pushes)
    if len(tss) >= 20:
        mid = tss[len(tss) // 2]
        print()
        print("-" * 88)
        print("样本二分（按中位时间切）")
        print("-" * 88)
        print("%-24s %6s %6s %10s  %-24s %s"
              % ("区间", "簇数", "推数", "簇均(R)", "95%CI", "判定"))
        for label, sel in (("前半", lambda p: int(p["ts"]) < mid),
                           ("后半", lambda p: int(p["ts"]) >= mid)):
            nk, m, lo, hi = cluster_ci(pushes, cluster_gap,
                                       lambda p, _s=sel: _s(p))
            cnt = len([p for p in pushes if sel(p) and p["r"] is not None])
            print("%-24s %6d %6d %10.3f  [%+.3f, %+.3f]  %s"
                  % (label, nk, cnt, m, lo, hi,
                     cluster_verdict(nk, lo, hi)))

    # ---- 因果准入检验（防「品种门槛」事后拟合）----
    #   ★ 如果你打算写「毛 R 达到某个门槛才做这个品种」，那个门槛几乎一定
    #     是在全样本上回头挑的。正确做法：**只用前半段**（因果可得）算毛 R，
    #     跟**成本 0.200R**（测量值，不是拟合值）比，决定做不做；
    #     再用**后半段**的净 R 检验这个决定对不对。
    ok = [p for p in pushes if p["r"] is not None]
    if len(ok) >= 40:
        tmin = min(int(p["ts"]) for p in ok)
        tmax = max(int(p["ts"]) for p in ok)
        mid = (tmin + tmax) // 2
        a1 = [p for p in ok if int(p["ts"]) <= mid]
        a2 = [p for p in ok if int(p["ts"]) > mid]
        g1 = gross_mean(a1)
        c1 = (sum(p["cost_r"] for p in a1) / len(a1)) if a1 else 0.0
        n2 = [p["r"] for p in a2]
        print()
        print("-" * 88)
        print("因果准入检验（前半段定决策 → 后半段验收）")
        print("-" * 88)
        print("前半段：n=%d  毛 R = %+.3f ｜ 成本 = %.3fR  →  %s"
              % (len(a1), g1, c1,
                 "✅ 准入（毛 R 高于成本）" if g1 > c1 else
                 "❌ 不准入（毛 R 不高于成本）"))
        if n2:
            m2, lo2, hi2 = mean_ci(n2)
            print("后半段（样本外）：n=%d  净 R = %+.3f  [%+.3f, %+.3f]  →  %s"
                  % (len(n2), m2, lo2, hi2, BT._verdict(lo2, hi2)))
        print("★ 读法：准入了但后半段跨 0 = 门槛没用；不准入且后半段确实不行")
        print("   = 门槛有用。**这才叫「用前半段决定、后半段验收」。**")

    # ---- 两条推论 ----
    print()
    print("-" * 88)
    print("两条推论的判决")
    print("-" * 88)

    # 推论 1：力竭 —— 第 3 推之后的反转 > 第 1 推之后
    r1, r3 = bucket(1), bucket(3)
    if len(r1) >= 3 and len(r3) >= 3:
        m1 = sum(r1) / len(r1)
        m3 = sum(r3) / len(r3)
        diff, dlo, dhi = diff_ci(r3, r1)
        print("推论 1（力竭）：第3推 − 第1推 = %+.3fR [%+.3f, %+.3f]  "
              "（n=%d vs %d）→ %s"
              % (diff, dlo, dhi, len(r3), len(r1),
                 "成立" if dlo > 0 else ("反向" if dhi < 0 else "无法判定")))
    else:
        print("推论 1（力竭）：第1推 n=%d / 第3推 n=%d —— 两侧至少各需 3 个，"
              "**无法判定**" % (len(r1), len(r3)))

    # 推论 2：单调 1 < 2 < 3
    seq = []
    ok_seq = True
    for no in (1, 2, 3):
        rs = bucket(no)
        if len(rs) < 3:
            ok_seq = False
            break
        seq.append(sum(rs) / len(rs))
    if ok_seq:
        mono = seq[0] < seq[1] < seq[2]
        print("推论 2（高潮）：第1/2/3推 = %.3f / %.3f / %.3f → %s"
              % (seq[0], seq[1], seq[2],
                 "✅ 单调上升" if mono else "❌ 不单调"))
    else:
        print("推论 2（高潮）：三格中有 n<3 的 → **无法判定**")

    # ---- 三推 vs 基线 ----
    #   ★ 这里要用 `base_all`（双向混合的**列表**）。`base` 早先改成了
    #     `{"up": [], "down": []}` 的分方向字典，拿它当列表传给 diff_ci
    #     会崩 —— 而且 `if base:` 对非空 dict 恒为真，连短路都挡不住。
    all3 = bucket(3) + bucket(4) + bucket(5)
    if len(all3) >= 3 and base_all:
        diff, dlo, dhi = diff_ci(all3, base_all)
        print()
        print("三推（3/4/5 推合并 n=%d）− 无条件基线 = %+.3fR [%+.3f, %+.3f] → %s"
              % (len(all3), diff, dlo, dhi,
                 "有信息" if dlo > 0 else ("反向信息" if dhi < 0 else "无信息")))

    # ---- tag 构成 ----
    print()
    print("-" * 88)
    print("推的 tag 构成（哪一种是真正有信息的）")
    print("-" * 88)
    kinds = sorted(set(p["tag"] for p in pushes))
    for k in kinds:
        rs = [p["r"] for p in pushes if p["tag"] == k and p["r"] is not None]
        if not rs:
            continue
        m, lo, hi = mean_ci(rs)
        print("%-8s n=%-5d 净 %+.3fR  [%+.3f, %+.3f]  %s"
              % (k, len(rs), m, lo, hi, BT._verdict(lo, hi)))

    print()
    print("★ 读法：")
    print("  · 「无法判定」= n 不够，不是「没效应」；别把它当成结论。")
    print("  · 一定要看**无条件基线**：推之后的净 R 跟基线差不多 = 推没有信息。")
    print("  · 同一根同时碰止盈止损记 0（OHLC 没有 bar 内顺序）。")
    return 0




def vol_ratio(bars, i, vol_win):
    """第 ``i`` 根的量 / 之前 ``vol_win`` 根的均量（**不含当根**）。

    ★ 含当根的话，一根天量会把均值抬高，正好把「放量」自己稀释掉 ——
      分子分母同时变大。这是「判据里混进被判定对象」的同一种病。
    ★ 历史不足或均量为 0 → 返回 0.0（**不返回 1.0 假装正常**）。
    """
    lo = max(0, int(i) - int(vol_win))
    if lo >= int(i):
        return 0.0
    prior = [float(getattr(b, "v", 0.0) or 0.0) for b in bars[lo:int(i)]]
    if len(prior) < 2:
        return 0.0
    m = sum(prior) / len(prior)
    if m <= 0:
        return 0.0
    return float(getattr(bars[i], "v", 0.0) or 0.0) / m


def cluster_ids(pushes, gap_ms):
    """把推按「时间相邻」分簇：相邻两推间隔 > gap 就开新簇。

    ★ 返回 ``{push_index: cluster_id}``。簇内共享行情，只能当**一个**观测。
    """
    ids = {}
    cid = 0
    prev_ts = None
    for k, p in enumerate(pushes):
        ts = int(p["ts"])
        if prev_ts is not None and (ts - prev_ts) <= int(gap_ms):
            pass
        else:
            cid += 1
        ids[k] = cid
        prev_ts = ts
    return ids


def cluster_ci(pushes, gap_ms, pick=None):
    """簇稳健的均值与 95%CI：**先算每簇均值，再在簇之间算统计量**。

    Args:
        pick: 只取哪些推（``lambda p: p["push_no"] == 3`` 之类）。
    """
    import math
    ids = cluster_ids(pushes, gap_ms)
    buckets = {}
    for k, p in enumerate(pushes):
        if pick is not None and not pick(p):
            continue
        r = p.get("r")
        if r is None:
            continue
        buckets.setdefault(ids[k], []).append(float(r))
    if not buckets:
        return 0, 0.0, float("nan"), float("nan")
    means = [sum(v) / len(v) for v in buckets.values()]
    nk = len(means)
    m = sum(means) / nk
    if nk < 2:
        return nk, m, float("nan"), float("nan")
    var = sum((x - m) ** 2 for x in means) / (nk - 1)
    se = math.sqrt(var / nk)
    return nk, m, m - 1.96 * se, m + 1.96 * se


def cluster_verdict(nk, lo, hi):
    if nk < 3 or lo != lo:
        return "簇数不足·无法判定"
    if lo > 0:
        return "可确认正（簇稳健）"
    if hi < 0:
        return "可确认负（簇稳健）"
    return "跨0·无法判定"



def gross_mean(sub):
    """一组推的**毛** R 均值（扣成本之前）。"""
    xs = [p["r_gross"] for p in sub if p.get("r_gross") is not None]
    return (sum(xs) / len(xs)) if xs else float("nan")


def bep_slip_bps(gross, risk_frac, fee_bps):
    """**每边**可承受的滑点（bp），使净期望恰好归零。

    net = gross − 2(fee + slip)/1e4/risk_frac = 0
      ⇒ slip = gross × risk_frac × 1e4 / 2 − fee
    返回 ``nan`` 表示毛期望 ≤ 0（不是滑点的问题，是根本没钱赚）。
    """
    if gross != gross or risk_frac <= 0:            # NaN
        return float("nan")
    v = gross * risk_frac * 10000.0 / 2.0 - float(fee_bps)
    return v if gross > 0 else float("nan")



def atr_at(bars, i, n):
    """入场那根**之前** n 根的平均真实波幅（价格单位）。

    ★ 不含当根：当根的高低价是入场时刻已知的，但用它会把止损距离和
      「这笔交易本身的结果」耦合起来（结果好 → 波动大 → 止损宽）。
      用之前 n 根是纯历史信息，没有这个问题。
    """
    lo = max(0, int(i) - int(n))
    if lo >= int(i):
        return 0.0
    trs = []
    for k in range(lo, int(i)):
        h = float(getattr(bars[k], "h", 0.0) or 0.0)
        l = float(getattr(bars[k], "l", 0.0) or 0.0)
        pc = float(getattr(bars[k - 1], "c", bars[k].c) or bars[k].c) if k > 0 \
            else l
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return (sum(trs) / len(trs)) if trs else 0.0


def atr_pct(bars, i, n):
    """ATR 占价格的比例 —— 用来判断「固定 0.5% 对不同品种意味着多少 ATR」。"""
    a = atr_at(bars, i, n)
    p = float(getattr(bars[i], "c", 0.0) or 0.0)
    return (a / p) if p > 0 else 0.0


def num_risk(bars, i, frac):
    """风险 = 入场价 × frac（1R 的点数）。"""
    entry = float(getattr(bars[i], "c", 0.0) or 0.0)
    return max(1e-9, abs(entry) * float(frac))


def num_risk_atr(bars, i, mult, win):
    """风险 = mult × ATR（波动率归一模式）。ATR 为 0 时返回 None（丢弃该笔）。

    ★ 为什么必须做这一步：跨品种比较时 1R 一直取「固定 0.5%」，但四个品种的
      15m ATR% 差一倍（0.278% BTC vs 0.505% SOL）—— 同一个 0.5% 对低波动品种
      是 1.8 个 ATR（宽止损、2R 目标更远），对高波动品种只有 1.0 个 ATR。
      于是「毛 R」的品种差异会**混进止损距离的差异**，把波动率当成信号强度。
    """
    a = atr_at(bars, i, win)
    if a <= 0:
        return None
    return max(1e-9, float(mult) * a)


def mean_ci(xs):
    n = len(xs)
    m = sum(xs) / n
    lo, hi = BT._ci95(xs)
    return m, lo, hi


def diff_ci(a, b):
    """两独立样本均值差的 95%CI（Welch 近似）。"""
    import math
    na, nb = len(a), len(b)
    ma, mb = sum(a) / na, sum(b) / nb
    va, vb = _var(a, ma), _var(b, mb)
    se = math.sqrt(va / na + vb / nb) if (va or vb) else 0.0
    d = ma - mb
    return d, d - 1.96 * se, d + 1.96 * se


def _var(xs, m):
    if len(xs) < 2:
        return 0.0
    return sum((x - m) ** 2 for x in xs) / (len(xs) - 1)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="带量三推（区间突破口径）")
    ap.add_argument("--risk-mode", default="pct", choices=("pct", "atr"),
                    help="pct = 固定百分比 1R；atr = 波动率归一 1R")
    ap.add_argument("--atr-mult", type=float, default=1.0,
                    help="ATR 模式下 1R = N × ATR")
    ap.add_argument("--atr-win", type=int, default=14,
                    help="ATR 回看根数（不含入场那根）")
    ap.add_argument("--last-days", type=float, default=0.0,
                    help="只分析最近 N 天（0 = 全样本）；用于重叠窗口核对")
    ap.add_argument("--symbol", default="",
                    help="品种（留空 = 用 bt_zero_decomp 默认值）")
    ap.add_argument("--db", default="data/kbar.db")
    ap.add_argument("--range-db", default=RANGE_DB)
    ap.add_argument("--interval", default="5m", choices=("5m", "15m"))
    ap.add_argument("--horizon-min", type=float, default=90.0,
                    help="存活分钟（用户口径 90 分钟 = 6 根 15m）")
    ap.add_argument("--risk-frac", type=float, default=0.005)
    ap.add_argument("--rr", type=float, default=2.0)
    ap.add_argument("--vol-mult", type=float, default=0.0,
                    help="带量门槛：推那根的量 ≥ N × 前 vol_win 根均量"
                         "（0 = 不过滤，用于对比）")
    ap.add_argument("--vol-win", type=int, default=0,
                    help="均量回看根数（0 = 按 2 小时换算）")
    ap.add_argument("--fee-bps", type=float, default=4.0,
                    help="单边手续费（bp），默认 4 = 币安永续 taker VIP0")
    ap.add_argument("--slip-bps", type=float, default=1.0,
                    help="单边滑点（bp）")
    ap.add_argument("--follow", action="store_true",
                    help="顺着推做（突破延续）而不是 fade")
    ap.add_argument("--push-tags", default="突破,反转,反包",
                    help="逗号分隔：突破 / 反转 / 反包 的组合")
    a = ap.parse_args(argv)
    iv = 5 * 60 * 1000 if a.interval == "5m" else 15 * 60 * 1000
    tags = tuple(x.strip() for x in a.push_tags.split(",") if x.strip())
    return run(a.db, a.range_db, iv, a.horizon_min, a.risk_frac, a.rr, tags,
               a.follow, a.vol_mult, a.vol_win, a.fee_bps, a.slip_bps,
               a.symbol, a.last_days, a.risk_mode, a.atr_mult,
               a.atr_win)


if __name__ == "__main__":
    sys.exit(main())
