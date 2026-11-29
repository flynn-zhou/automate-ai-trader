# -*- coding: utf-8 -*-
"""SnR 吞没位 · **S1 频次扫描**（只看笔数，不测盈亏）。

对应 `docs/SPEC-SnR-吞没位.md` §5 的 S1 阶段：

    空档度量(2) × 空档阈值(4) × 守住根数(3) = 24 组
    固定 k=3、止盈 A（S1 不测盈亏）
    产出：每组笔数 + 过滤留存率
    通过条件：202 天合计 ≥ 30 笔的组进入 S2

## 为什么先只数笔数

如果两道强过滤（空档 + 5m 确认）叠加之后只剩十几笔，那么后面
"算均 R、比止盈口径、切前后半段"全是**在噪声上做选择**——
组数越多，挑出来的那组越好看，但那是多重检验的产物，不是边缘。

所以这一步的产出只有两个：**能不能测**，以及**哪道过滤最狠**。

## 纪律：漏斗不许是第二个口径来源

这个项目栽过 8 次「同一判定两个来源」（见
`docs/CONVENTION-回测口径自检.md`）。漏斗要逐层计数，天然会重写一遍
`scan()` 的判定顺序 —— 那就成了第二个真相。

对策不是"小心一点"，是**机器每次核对**：

    funnel() 的终值  ==  len(scan(params))

不一致就 `SystemExit`。这样漏斗要么和生产口径一致，要么当场报错，
不存在"慢慢漂开"的中间状态。

## 不测盈亏（本阶段刻意）

`risk` / `fee_over_r` 只用于报"费占 1R"这个**成本画像**，
不算任何净 R。S1 通过之后才进 S2（k 曲线）和 S3（止盈三候选）。

用法::

    python tools/bt_snr.py                      # 全量 24 组
    python tools/bt_snr.py --pivot-n 0          # 关掉 R2b 尖顶强度
    python tools/bt_snr.py --funnel-only        # 只打漏斗
    python tools/bt_snr.py --md                 # 出 markdown（贴报告用）
"""
from __future__ import annotations

import argparse
import random
import bisect
import os
import sqlite3
import statistics
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import snr_level as S  # noqa: E402

#: 两档周期的别名。**唯一来源是 `snr_level`**（它定义了 IV5/IV15 的含义），
#: 这里只是省掉每次写 `S.IV15`；不许各自硬编码数字。
IV15 = S.IV15
IV5 = S.IV5

#: 判定"能不能测"的样本门槛（规格 §5 / §6 P2）。
MIN_TRADES = 30


class Bar(object):
    """与 `bt_wicks_ab._Bar` 同形（ts/o/h/l/c/v），`snr_level._norm` 认这个。"""

    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts: int, o: float, h: float, l: float,
                 c: float, v: float = 0.0) -> None:
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


# ---------------------------------------------------------------- 数据

def load_bars(db: str, interval: int,
              lo: Optional[int] = None,
              hi: Optional[int] = None) -> List[Bar]:
    """从 `kbar_evolution` 读一个周期。**只读**打开，不写生产库。"""
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        sql = ("SELECT ts,o,h,l,c,vol FROM kbar_evolution "
               "WHERE interval_ms=?")
        args: List[Any] = [interval]
        if lo is not None:
            sql += " AND ts>=?"
            args.append(lo)
        if hi is not None:
            sql += " AND ts<=?"
            args.append(hi)
        sql += " ORDER BY ts"
        return [Bar(*r) for r in con.execute(sql, args)]
    finally:
        con.close()


def overlap_window(db: str, iv_a: int, iv_b: int) -> Tuple[int, int]:
    """两个周期的**重叠**区间。规格 §5 的样本就是 15m ∩ 5m。"""
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        def rng(iv):
            return con.execute(
                "SELECT MIN(ts), MAX(ts) FROM kbar_evolution "
                "WHERE interval_ms=?", (iv,)).fetchone()
        a, b = rng(iv_a), rng(iv_b)
    finally:
        con.close()
    if not a or not b or a[0] is None or b[0] is None:
        raise SystemExit("kbar_evolution 里缺 %d 或 %d 周期" % (iv_a, iv_b))
    return max(a[0], b[0]), min(a[1], b[1])


def _day(ms: int) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 漏斗

def funnel(bars15: Sequence[Any], bars5: Sequence[Any],
           p: S.ScanParams) -> Tuple[Dict[str, int], List[Dict[str, Any]]]:
    """逐层计数 + 复用 `scan()` 取信号。返回 (计数, 信号)。

    ★ 每一层的判据必须与 `snr_level.scan()` 逐字同源（同一批私有函数、
      同样的参数），最后再用 `len(scan(...))` 对账。见模块 docstring。
    """
    bs15 = S._norm_all(bars15)          # noqa: SLF001 —— 与 scan 同源
    bs5 = S._norm_all(bars5)            # noqa: SLF001
    ts5 = [b.ts for b in bs5]

    c = {"bars15": len(bs15), "bars5": len(bs5),
         "levels": 0, "touched": 0, "gap_ok": 0,
         "c1": 0, "flip": 0, "retest": 0, "c3": 0}

    for level in S.find_levels(bs15, pivot_n=p.pivot_n):
        c["levels"] += 1
        gap = S._gap_for(p, bs15, level)          # noqa: SLF001
        touch = S.first_touch(bs15, level, gap=gap, tolerance=p.tolerance,
                              max_wait_bars=p.max_wait_bars)
        if touch is None:
            continue
        c["touched"] += 1
        if not touch.gap_ok:
            continue
        c["gap_ok"] += 1

        # 情形一：逆着冲（做 level.side 那一侧）
        t1 = touch.ts + S.IV15
        c1 = S.confirm_fakeout(bs5, level.price, level.side,
                               start_ts=t1, window=p.window5,
                               tolerance=p.tolerance,
                               start_idx=bisect.bisect_left(ts5, t1))
        if c1 is not None:
            c["c1"] += 1

        # 情形三：位被翻过去，回踩，顺着翻后方向做
        fi = S.flip_index(bs15, level, touch.index, p.hold_n,
                          max_wait_bars=p.max_wait_bars)
        if fi is None:
            continue
        c["flip"] += 1
        ri = S.retest_index(bs15, level, fi, tolerance=p.tolerance,
                            max_wait_bars=p.max_wait_bars)
        if ri is None:
            continue
        c["retest"] += 1
        flipped = S.LONG if level.side == S.SHORT else S.SHORT
        t3 = bs15[ri].ts + S.IV15
        c3 = S.confirm_fakeout(bs5, level.price, flipped,
                               start_ts=t3, window=p.window5,
                               tolerance=p.tolerance,
                               start_idx=bisect.bisect_left(ts5, t3))
        if c3 is not None:
            c["c3"] += 1

    sigs = S.scan(bs15, bs5, p)
    c["signals"] = c["c1"] + c["c3"]

    # ★★ 对账：漏斗终值必须等于生产口径的输出，否则本工具就是第二个真相
    if c["signals"] != len(sigs):
        raise SystemExit(
            "漏斗与 scan() 不一致：漏斗 %d 条（情形一 %d + 情形三 %d），"
            "scan() %d 条。本工具与生产口径分叉了，先修工具再谈结论。"
            % (c["signals"], c["c1"], c["c3"], len(sigs)))
    return c, sigs


def split_setups(sigs: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    out = {S.SETUP_FAKEOUT: 0, S.SETUP_RECLAIM: 0, "conflict_dropped": 0}
    for s in sigs:
        out[s["setup"]] = out.get(s["setup"], 0) + 1
        if s.get("conflict_dropped"):
            out["conflict_dropped"] += 1
    return out


# ---------------------------------------------------------------- 报告

def _pct(a: int, b: int) -> str:
    if not b:
        return "—"
    return "%.1f%%" % (100.0 * a / b)


def print_funnel(c: Dict[str, int], sigs: Sequence[Dict[str, Any]],
                 md: bool = False) -> None:
    """逐层留存率表 —— 回答"哪道过滤最狠"。"""
    rows = [
        ("① 15m K 线", c["bars15"], "—"),
        ("② 5m K 线", c["bars5"], "—"),
        ("③ 吞没立位（R1+R2+R2b）", c["levels"], _pct(c["levels"], c["bars15"])),
        ("④ 位被回碰（R5）", c["touched"], _pct(c["touched"], c["levels"])),
        ("⑤ 空档通过（R4）", c["gap_ok"], _pct(c["gap_ok"], c["touched"])),
        ("⑥ 情形一 5m 确认（R6）", c["c1"], _pct(c["c1"], c["gap_ok"])),
        ("⑦ 情形三 翻位（R3）", c["flip"], _pct(c["flip"], c["gap_ok"])),
        ("⑧ 情形三 回踩（R5）", c["retest"], _pct(c["retest"], c["flip"])),
        ("⑨ 情形三 5m 确认（R6）", c["c3"], _pct(c["c3"], c["retest"])),
    ]
    if md:
        print("| 层 | 数量 | 相对上一层留存 |")
        print("|---|---|---|")
        for name, n, rate in rows:
            print("| %s | %d | %s |" % (name, n, rate))
        print("| **合计信号** | **%d** | %s |"
              % (c["signals"], _pct(c["signals"], c["levels"])))
    else:
        print("%-26s %10s %12s" % ("层", "数量", "相对上一层"))
        print("-" * 52)
        for name, n, rate in rows:
            print("%-26s %10d %12s" % (name, n, rate))
        print("-" * 52)
        print("%-26s %10d %12s" % ("合计信号", c["signals"],
                                   _pct(c["signals"], c["levels"])))

    sp = split_setups(sigs)
    if md:
        print()
        print("| 收法 | 笔数 |")
        print("|---|---|")
        print("| 情形一 假突破(%s) | %d |"
              % (S.SETUP_FAKEOUT, sp[S.SETUP_FAKEOUT]))
        print("| 情形三 翻位回踩(%s) | %d |"
              % (S.SETUP_RECLAIM, sp[S.SETUP_RECLAIM]))
        print("| 其中被情形一吃掉(conflict) | %d |"
              % sp["conflict_dropped"])
    else:
        print("情形一 假突破 %d 笔 / 情形三 翻位回踩 %d 笔（冲突被吃 %d）"
              % (sp[S.SETUP_FAKEOUT], sp[S.SETUP_RECLAIM],
                 sp["conflict_dropped"]))

    if sigs:
        risks = [s["risk_pct"] for s in sigs if s.get("risk_pct")]
        fees = [s["fee_over_r"] for s in sigs if s.get("fee_over_r")]
        if risks:
            print()
            print("成本画像（**不是盈亏**，S1 只报成本）:")
            print("  止损距中位 %.3f%%（最小 %.3f%% / 最大 %.3f%%）"
                  % (statistics.median(risks), min(risks), max(risks)))
            if fees:
                print("  费/1R 中位 %.3fR（>0.15R 即超出规格红线）"
                      % statistics.median(fees))


def s1_grid(bars15, bars5, pivot_n: int) -> List[Dict[str, Any]]:
    """规格 §5 的 S1：空档度量(2) × 阈值(4) × 守住根数(3) = 24 组。"""
    #: 空档阈值的 4 档。pct 用百分比、atr 用 AMP 倍数 —— 两者量纲不同，
    #: 所以各给一组，不是"同一个数换单位"。
    #: ★ 单位：`_gap_for` 里是 `gap_value * price`，所以 pct 模式下
    #: 0.001 = 0.1%。第一版这里写的是 [0.0, 0.1, 0.2, 0.3]，
    #: 等于要求「空档 10%」—— 899 个位全部被砍成 0 笔，看着像
    #: 「策略没信号」，实际是工具的量纲错了。这种错最危险的地方在于
    #: 结论是「不可测」，和真结论长得一样。所以 main() 里加了对账。
    grid = {
        "pct": [0.0, 0.001, 0.002, 0.003],
        "atr": [0.0, 0.25, 0.5, 1.0],
    }
    out: List[Dict[str, Any]] = []
    for mode, values in grid.items():
        for v in values:
            for hold_n in (2, 3, 4):
                p = S.ScanParams(gap_mode=mode, gap_value=v, hold_n=hold_n,
                                  k=3.0, window5=12, fee_rt=0.0010,
                                  max_wait_bars=480, pivot_n=pivot_n)
                c, sigs = funnel(bars15, bars5, p)
                sp = split_setups(sigs)
                out.append({
                    "mode": mode, "value": v, "hold_n": hold_n,
                    "counts": c, "setups": sp,
                    "total": c["signals"],
                })
    return out


def print_s1(rows: Sequence[Dict[str, Any]], days: float = 0.0,
             md: bool = False) -> None:
    if md:
        print("| 空档度量 | 阈值 | 守住根数 | 情形一 | 情形三 | 合计 | 达标 |")
        print("|---|---|---|---|---|---|---|")
    else:
        print("%-10s %-8s %-10s %-8s %-8s %-8s %s"
              % ("空档度量", "阈值", "守住根数", "情形一", "情形三", "合计", "≥30"))
        print("-" * 66)
    for r in rows:
        sp = r["setups"]
        ok = "✅" if r["total"] >= MIN_TRADES else "❌"
        if md:
            print("| %s | %s | %d | %d | %d | **%d** | %s |"
                  % (r["mode"], r["value"], r["hold_n"],
                     sp[S.SETUP_FAKEOUT], sp[S.SETUP_RECLAIM],
                     r["total"], ok))
        else:
            print("%-10s %-8s %-10d %-8d %-8d %-8d %s"
                  % (r["mode"], r["value"], r["hold_n"],
                     sp[S.SETUP_FAKEOUT], sp[S.SETUP_RECLAIM],
                     r["total"], ok))
    best = max(r["total"] for r in rows) if rows else 0
    passed = [r for r in rows if r["total"] >= MIN_TRADES]
    print()
    print("24 组里 ≥%d 笔的有 **%d** 组（最多的一组 %d 笔）。"
          % (MIN_TRADES, len(passed), best))
    if not passed:
        print("★ 结论：在 %.1f 天样本上**不可测**。不许拿均 R 说事 —— "
              "十几笔的均值是噪声。先定位哪道过滤最狠。" % days)


def pivot_curve(bars15, bars5, gap_mode: str, gap_value: float,
                hold_n: int) -> List[Tuple[int, int, int, int]]:
    """R2b 尖顶强度的频次曲线 —— §9.1 说它是最狠的那道闸。"""
    out = []
    for pv in (0, 3, 5, 8, 12):
        p = S.ScanParams(gap_mode=gap_mode, gap_value=gap_value,
                         hold_n=hold_n, k=3.0, window5=12, fee_rt=0.0010,
                         max_wait_bars=480, pivot_n=pv)
        c, sigs = funnel(bars15, bars5, p)
        sp = split_setups(sigs)
        out.append((pv, c["levels"], sp[S.SETUP_FAKEOUT],
                    sp[S.SETUP_RECLAIM]))
    return out


# ---------------------------------------------------------------- 结算（S2/S3）
#
# ★ 这是 SnR 这一支**唯一的结算定义**，没有第二处。改动必须同步测试。
#
# 六个必须写死的口径（每条都有理由，不是随便选的）：
#
# 1) **监控周期用 5m**。入场在 5m 确认那根收盘，止损极值取 5m 的 high/low，
#    所以出场也必须看同一周期同一批 K 线。用 15m 监控会出现
#    「止损在 5m 上被打掉、15m 收盘却没碰到」的自相矛盾。
#
# 2) **起点按时间戳定位，不用下标**（口径自检 C1）。入场时刻 = 确认那根的
#    收盘 = `entry_ts + IV5`，所以第一根可用的 5m 是 ts >= entry_ts + IV5。
#    那根**自己的 high/low 不能用来判断出场**：它的收盘就是入场瞬间。
#
# 3) **同一根同时碰到止损和止盈 → 先算止损**。5m 内先后不可知，
#    两个选择里挑对策略更不利的那个（保守），并在报告里说明。
#
# 4) **A 是触及成交，B/C 是收盘确认**（规格 R8 原文）。两者是不同口径，
#    分开报，不混在一张表里比。
#
# 5) **区间线必须"已就绪"**：`line_ready_ms <= 决策时刻`。kbar_line 里同一根
#    15m 会重复写多行，line_price 是当时的值；用未就绪的行 = 偷未来。
#    这个项目在 kbar/reaction.py 上栽过 17xx 次假触碰，就是这一类。
#
# 6) **净 R = 毛 R − fee_over_r**，费按信号自带的往返 0.10% 折算成 R。
#    C 分两次出场，但 taker 费按名义额收，两次半仓合计仍是一次往返的量，
#    所以总费用不随分批变化（这一点容易写错）。

#: 最近的反向位取自 1h 软区间线（规格 R8 指定 `range_soft_dn/up`）。
LINE_UP = "range_soft_up@1h"
LINE_DN = "range_soft_dn@1h"

#: 最长持有 5m 根数（7 天）。规格没给持有上限，但不设上界时一个永不触发的
#: 仓要走到序列末尾；7 天远超任何形态的合理持有期，超出的样本单独标
#: `exit_reason=timeout` 并计数，不静默丢。
MAX_HOLD_BARS = 2016


def load_lines(db: str,
               interval: int = IV15) -> Dict[str, Tuple[List[int], List[float]]]:
    """读 1h 软区间线的**就绪时刻**序列，供反查"某一刻的位在哪"。

    返回 {"up": (ready_ts 列表, 价格列表), "dn": (...)}，按 ready_ts 升序。
    用 `line_ready_ms` 而不是 `ts` 索引 —— 见口径 5。
    """
    out: Dict[str, Tuple[List[int], List[float]]] = {}
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        for key, side in ((LINE_UP, "up"), (LINE_DN, "dn")):
            rows = list(con.execute(
                "SELECT line_ready_ms, line_price FROM kbar_line "
                "WHERE interval_ms=? AND line_key=? AND line_price>0 "
                "ORDER BY line_ready_ms", (interval, key)))
            out[side] = ([int(r[0]) for r in rows], [float(r[1]) for r in rows])
    finally:
        con.close()
    return out


def line_at(series: Tuple[List[int], List[float]],
            ts: int) -> Optional[float]:
    """某一刻**已经就绪**的位价（没有就返回 None）。"""
    ready, prices = series
    i = bisect.bisect_right(ready, ts) - 1
    return prices[i] if i >= 0 else None


def _opposite_line(lines: Dict[str, Any],
                   sig: Dict[str, Any]) -> Optional[float]:
    """规格 R8：做多取上方最近的软上线、做空取下方最近的软下线。

    只接受**方向正确**的那条（做多要求 line > entry）。方向不对说明这个位
    已经被穿过去了；拿它当止盈目标会让第一根 K 线就"收不过去"平仓，
    等于给每笔单加一个假的立即出场。
    """
    ts = sig["entry_ts"]
    px = sig["entry"]
    if sig["side"] == S.LONG:
        v = line_at(lines["up"], ts)
        return v if v and v > px else None
    v = line_at(lines["dn"], ts)
    return v if v and v < px else None


def settle_one(sig: Dict[str, Any], bars5: Sequence[Any], tss: Sequence[int],
               lines: Dict[str, Any], mode: str = "A",
               max_hold: int = MAX_HOLD_BARS) -> Dict[str, Any]:
    """单笔结算。返回 gross_r / exit_reason / bars_held。

    永不触发的样本返回 exit_reason="open"，由调用方剔除而不是当成 0。
    """
    entry = sig["entry"]
    stop = sig["stop"]
    risk = abs(entry - stop)
    if risk <= 0:
        return dict(gross_r=0.0, exit_reason="bad_risk",
                    bars_held=0, half_r=None)
    up = sig["side"] == S.LONG
    sign = 1.0 if up else -1.0

    target_a = entry + sign * risk                 # +1R 触及成交
    target_c = entry + sign * 2.5 * risk           # C 的第一目标
    target_line = _opposite_line(lines, sig) if mode in ("B", "C") else None

    # ★ 口径 2：从入场那根**收盘之后**的第一根 5m 开始，按时间戳定位
    start = bisect.bisect_left(tss, int(sig["entry_ts"]) + IV5)
    idx = start
    end = min(len(bars5), start + max_hold)

    half_closed = False        # C 的前半段是否已平
    moved_stop = None          # C 保本后的止损
    first_r = 0.0

    while idx < end:
        b = bars5[idx]
        held = idx - start + 1

        # ---- 止损（触及）----
        cur_stop = moved_stop if moved_stop is not None else stop
        hit_stop = (b.l <= cur_stop) if up else (b.h >= cur_stop)
        if hit_stop:
            if half_closed:
                # 后半段在保本位被扫掉 = 这半段 0R
                return dict(gross_r=first_r, exit_reason="be_after_half",
                            bars_held=held, half_r=0.0)
            return dict(gross_r=-1.0, exit_reason="stop",
                        bars_held=held, half_r=None)

        # ---- C 的第一目标：+2.5R 平一半（触及成交）----
        if mode == "C" and not half_closed:
            hit_c = (b.h >= target_c) if up else (b.l <= target_c)
            if hit_c:
                half_closed = True
                first_r = 0.5 * 2.5
                moved_stop = entry            # 剩余止损移到保本
                idx += 1                      # 这根已经用掉了
                continue

        # ---- A：+1R 触及成交 ----
        if mode == "A":
            hit_a = (b.h >= target_a) if up else (b.l <= target_a)
            if hit_a:
                return dict(gross_r=1.0, exit_reason="target_1R",
                            bars_held=held, half_r=None)
        # ---- B/C：收盘收不过去（收盘确认）----
        elif target_line is not None:
            reached = (b.h >= target_line) if up else (b.l <= target_line)
            failed = (b.c < target_line) if up else (b.c > target_line)
            if reached and failed:
                r_here = sign * (b.c - entry) / risk
                if half_closed:
                    return dict(gross_r=first_r + 0.5 * r_here,
                                exit_reason="line_fail_after_half",
                                bars_held=held, half_r=r_here)
                return dict(gross_r=r_here, exit_reason="line_fail",
                            bars_held=held, half_r=None)

        idx += 1

    if idx >= len(bars5):
        return dict(gross_r=0.0, exit_reason="open",
                    bars_held=idx - start, half_r=None)
    last = bars5[min(idx, len(bars5)) - 1]
    r_end = sign * (last.c - entry) / risk
    if half_closed:
        return dict(gross_r=first_r + 0.5 * r_end, exit_reason="timeout",
                    bars_held=idx - start, half_r=r_end)
    return dict(gross_r=r_end, exit_reason="timeout",
                bars_held=idx - start, half_r=None)


def settle(sigs: Sequence[Dict[str, Any]], bars5: Sequence[Any],
           lines: Dict[str, Any], mode: str = "A") -> List[Dict[str, Any]]:
    """把信号列表结算成成交列表。**不做参数选择**，只报数。

    ★ B 有一半的单会"退化为 A"：入场时 1h 软区间线不在正确方向上
      （做多时上线已在入场价下方，说明那个位早被穿过去了）。
      这种样本按 A 的 +1R 结算，但单独标 `degraded=True`，
      报告里要看这个比例 —— 退化太多就说明 B 实际上没被测到。
    """
    tss = [b.ts for b in bars5]
    out = []
    for sig in sigs:
        r = settle_one(sig, bars5, tss, lines, mode=mode)
        if r["exit_reason"] in ("open", "bad_risk"):
            continue
        degraded = False
        if mode in ("B", "C") and _opposite_line(lines, sig) is None:
            degraded = True
            # 规格 R8「找不到则退化为 A」
            if mode == "B":
                r = settle_one(sig, bars5, tss, lines, mode="A")
        fee = float(sig.get("fee_over_r") or 0.0)
        out.append({
            "setup": sig["setup"], "side": sig["side"],
            "entry": sig["entry"], "risk_pct": sig["risk_pct"],
            "fee_r": fee,
            "gross_r": r["gross_r"],
            "net_r": r["gross_r"] - fee,
            "exit_reason": r["exit_reason"],
            "bars_held": r["bars_held"],
            "entry_ts": sig["entry_ts"],
            "degraded": degraded,
        })
    return out


def summarize(trades: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """一笔不漏地报：笔数 / 胜率 / 毛 R / 费 R / 净 R / 费占毛的比。"""
    n = len(trades)
    if not n:
        return dict(n=0, win=0.0, gross=0.0, fee=0.0, net=0.0, per=0.0,
                    fee_ratio=0.0, reasons={}, degraded=0)
    wins = sum(1 for t in trades if t["net_r"] > 0)
    gross = sum(t["gross_r"] for t in trades)
    fee = sum(t["fee_r"] for t in trades)
    net = sum(t["net_r"] for t in trades)
    reasons: Dict[str, int] = {}
    for t in trades:
        reasons[t["exit_reason"]] = reasons.get(t["exit_reason"], 0) + 1
    return dict(n=n, win=100.0 * wins / n,
                gross=gross, fee=fee, net=net, per=net / n,
                gross_per=gross / n,
                fee_ratio=(fee / abs(gross)) if gross else float("inf"),
                reasons=reasons,
                degraded=sum(1 for t in trades if t.get("degraded")))


def net_ci(trades: Sequence[Dict[str, Any]],
           z: float = 1.96) -> Dict[str, Any]:
    """净 R/笔 的 95% 置信区间，以及"这个样本最多能检出多大的边缘"。

    ★ 为什么必须报这个（规格 §6 的 P5 就是卡这一条）：
      212 笔、净/笔 −0.017R 看起来"接近零"，但单笔 R 的标准差约 1R，
      SE = 1/√212 ≈ 0.069R，95% CI ≈ [−0.15, +0.12] —— **跨 0**。
      也就是说这 205 天既不能证明有正期望，也不能证明是负期望。
      只报"净/笔 −0.017"会让人误以为"知道了，接近零"，其实**不知道**。
    """
    return mean_ci([t["net_r"] for t in trades], z=z)


def mean_ci(vals: Sequence[float], z: float = 1.96) -> Dict[str, Any]:
    """任意一组样本的均值 95% CI，以及"这个样本最多能检出多大的效应"。

    ★ 毛 R 和净 R **必须各算一次**，不能复用同一个数。第一版在安慰剂
      对照里把净 R 的区间当毛 R 的区间印出来了 —— 两个数看上去"完全一致"
      才被发现。区间印错比不印更糟：它看起来像证据。
    """
    n = len(vals)
    if n < 2:
        return dict(n=n, mean=0.0, sd=0.0, se=0.0, lo=0.0, hi=0.0, mde=None)
    mean = sum(vals) / n
    sd = (sum((v - mean) ** 2 for v in vals) / (n - 1)) ** 0.5
    se = sd / (n ** 0.5)
    return dict(n=n, mean=mean, sd=sd, se=se,
                lo=mean - z * se, hi=mean + z * se,
                #: 当前样本在 95% 水平上能检出的最小边缘
                mde=z * se)


def need_n_for(edge: float, sd: float, z: float = 1.96,
               power_z: float = 0.84) -> float:
    """检出 `edge` 需要多少笔（双尾 95% + 80% 功效）。"""
    return ((z + power_z) * sd / abs(edge)) ** 2 if edge else float("inf")


def print_ci(label: str, trades: Sequence[Dict[str, Any]],
             fee_per: Optional[float] = None) -> None:
    st = mean_ci([t["net_r"] for t in trades])
    if st["n"] < 2:
        print("  %s: 样本不足（n=%d）" % (label, st["n"]))
        return
    verdict = ("跨 0 → 只能写「未被证伪」" if st["lo"] <= 0 <= st["hi"]
               else ("区间全正 → 可写有正期望" if st["lo"] > 0
                     else "区间全负 → 可写为负"))
    print("  %-22s n=%-4d 净/笔 %+.3fR  95%%CI [%+.3f, %+.3f]  %s"
          % (label, st["n"], st["mean"], st["lo"], st["hi"], verdict))
    print("  %-22s 该样本能检出的最小边缘 %.3fR；单笔标准差 %.2fR"
          % ("", st["mde"], st["sd"]))
    if fee_per:
        need = need_n_for(fee_per, st["sd"])
        print("  %-22s 要检出「费 %.3fR」这么大的边缘，需 %.0f 笔"
              % ("", fee_per, need))


def _subset(trades: Sequence[Dict[str, Any]],
            lo: int, hi: int) -> List[Dict[str, Any]]:
    return [t for t in trades if lo <= t["entry_ts"] < hi]


def _fmt(x: float, nd: int = 2) -> str:
    return ("%.*f" % (nd, x)) if x == x else "—"


#: 规格 §4 自己推导出来的**可用止损窗口**：0.67% ~ 1.618%。
#:
#: 下界 0.67%：市价往返 0.10%，`费/1R = 0.0010 / stop_pct`，要 ≤0.15R
#:             就必须 stop_pct ≥ 0.67%。低于它的止损**开仓先欠三分之一 R**，
#:             算术上就赢不了 —— 这不是"保守"，是成本决定的。
#: 上界 1.618%：22x 杠杆爆仓距 = (1/22 − 0.005)×100 = 4.045%，
#:             安全倍数 2.5 把止损上限压到 1.618%。超过它就是"先爆后止"。
#:
#: ★ 为什么必须应用：
#:   本样本里有止损距 **0.009%** 的信号（约 6.7 个点），比 BTC 的 5m 噪声
#:   还小，开仓即被扫。这类样本的费/1R 高达几十 R，会把均值抬成一个既
#:   不代表任何真实交易、又足以让结论反转的数。
MIN_RISK_PCT = 0.67
MAX_RISK_PCT = 1.618


def filter_by_stop_window(sigs: Sequence[Dict[str, Any]],
                          lo: float = MIN_RISK_PCT,
                          hi: float = MAX_RISK_PCT,
                          ) -> List[Dict[str, Any]]:
    """只留止损落在规格 §4 可用窗口内的信号。

    这不是"调参"—— 窗口是从成本（0.10% 往返）和杠杆（22x 爆仓距）
    两项硬约束推出来的，换任何策略都是同一个窗口。
    """
    out = []
    for s in sigs:
        rp = float(s.get("risk_pct") or 0.0)
        if lo <= rp <= hi:
            out.append(s)
    return out


def print_split(label: str, trades: Sequence[Dict[str, Any]],
                split_ts: int, md: bool = False) -> None:
    """前段/后段分开报（规格 §5「前后半段各自一份」）。"""
    first = _subset(trades, 0, split_ts)
    second = _subset(trades, split_ts, 1 << 62)
    for name, tr in (("前段(选参)", first), ("后段(验证)", second)):
        st = summarize(tr)
        line = ("%-26s n=%-5d 胜率 %5.1f%%  毛 %8s  费 %6s  净 %8s  净/笔 %s"
                % ("%s %s" % (label, name), st["n"], st["win"],
                   _fmt(st["gross"]), _fmt(st["fee"]), _fmt(st["net"]),
                   _fmt(st["per"], 3)))
        print(line if not md else line.replace(" ", " "))


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="SnR 吞没位 S1 频次扫描")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--gap-mode", default="pct", choices=("pct", "atr"))
    ap.add_argument("--gap-value", type=float, default=0.001,
                    help="空档阈值。pct 模式是**分数**（0.001 = 0.1%%）；atr 模式是 AMP 倍数")
    ap.add_argument("--hold-n", type=int, default=2)
    ap.add_argument("--pivot-n", type=int, default=8,
                    help="R2b 尖顶强度（0=关闭）；默认 8 = §9.1 的推荐")
    ap.add_argument("--k", type=float, default=3.0)
    ap.add_argument("--stage", default="s1",
                    choices=("s1", "s2", "s3", "placebo", "ablation"),
                    help="s1=频次 / s2=k 曲线 / s3=止盈三候选 / "
                         "placebo=安慰剂对照 / ablation=部件消融")
    ap.add_argument("--funnel-only", action="store_true")
    ap.add_argument("--md", action="store_true", help="输出 markdown")
    args = ap.parse_args(list(argv) if argv is not None else None)

    if not os.path.exists(args.db):
        raise SystemExit("找不到 %s" % args.db)

    lo, hi = overlap_window(args.db, S.IV15, S.IV5)
    bars15 = load_bars(args.db, S.IV15, lo, hi)
    bars5 = load_bars(args.db, S.IV5, lo, hi)
    if not bars15 or not bars5:
        raise SystemExit("重叠区间内没有 K 线")
    days = (hi - lo) / 86400_000.0

    # ★ 量纲对账：pct 模式下 0.1 意味着「空档 10%」，BTC 上不可能有样本。
    # 这种错会让结论变成「0 笔 = 不可测」，与真结论无法区分，所以直接拦死。
    if args.gap_mode == "pct" and args.gap_value >= 0.1:
        raise SystemExit(
            "--gap-value=%r 在 pct 模式下是 %.0f%% 的空档。"
            "参数是**分数**（0.001 = 0.1%%），不是百分数。"
            % (args.gap_value, args.gap_value * 100.0))

    # S2/S3 走各自的分支（归一化只做一次，见 _norm_all 快路径说明）
    norm15, norm5 = S._norm_all(bars15), S._norm_all(bars5)
    if args.stage == "s2":
        print("=" * 70)
        print("SnR 吞没位 · S2 宽度扫描（k 曲线，出场 = A）")
        print("=" * 70)
        return run_s2(args, norm15, norm5, days)
    if args.stage == "ablation":
        print("=" * 70)
        print("SnR 吞没位 · 部件消融（哪个部件真的在提供信息）")
        print("=" * 70)
        return run_ablation(args, norm15, norm5, days)
    if args.stage == "placebo":
        print("=" * 70)
        print("SnR 吞没位 · 安慰剂对照（这个位到底有没有提供信息）")
        print("=" * 70)
        return run_placebo(args, norm15, norm5, days)
    if args.stage == "s3":
        print("=" * 70)
        print("SnR 吞没位 · S3 止盈三候选（A / B / C）")
        print("=" * 70)
        return run_s3(args, norm15, norm5, days)

    print("=" * 70)
    print("SnR 吞没位 · S1 频次扫描（只数笔数，不测盈亏）")
    print("=" * 70)
    print("样本: %s .. %s  (%.1f 天)" % (_day(lo), _day(hi), days))
    print("      15m %d 根 / 5m %d 根" % (len(bars15), len(bars5)))
    shown = ("%.3f%%" % (args.gap_value * 100.0)
             if args.gap_mode == "pct" else "%g x AMP" % args.gap_value)
    print("参数: gap_mode=%s gap_value=%s hold_n=%d pivot_n=%d k=%g"
          % (args.gap_mode, shown, args.hold_n, args.pivot_n, args.k))
    print()

    # ★ 量纲对账：pct 模式下 0.1 意味着「空档 10%」，BTC 上不可能有样本。
    # 这种错会让结论变成「0 笔 = 不可测」，与真结论无法区分，所以直接拦死。
    if args.gap_mode == "pct" and args.gap_value >= 0.1:
        raise SystemExit(
            "--gap-value=%r 在 pct 模式下是 %.0f%% 的空档。"
            "参数是**分数**（0.001 = 0.1%%），不是百分数。"
            % (args.gap_value, args.gap_value * 100.0))

    p = S.ScanParams(gap_mode=args.gap_mode, gap_value=args.gap_value,
                     hold_n=args.hold_n, k=args.k, window5=12,
                     fee_rt=0.0010, max_wait_bars=480,
                     pivot_n=args.pivot_n)
    print("--- ① 逐层漏斗（回答「哪道过滤最狠」）---")
    c, sigs = funnel(bars15, bars5, p)
    print_funnel(c, sigs, md=args.md)
    print()

    if not args.funnel_only:
        print("--- ② S1 网格：24 组（规格 §5）---")
        rows = s1_grid(bars15, bars5, args.pivot_n)
        print_s1(rows, days=days, md=args.md)
        print()

        print("--- ③ R2b 尖顶强度频次曲线（§9.1 说它最狠）---")
        print("%-10s %-10s %-10s %-10s" % ("pivot_n", "位数", "情形一", "情形三"))
        print("-" * 44)
        for pv, nlev, n1, n3 in pivot_curve(bars15, bars5, args.gap_mode,
                                            args.gap_value, args.hold_n):
            print("%-10d %-10d %-10d %-10d" % (pv, nlev, n1, n3))
        print()

        passed = [r for r in rows if r["total"] >= MIN_TRADES]
        print("=" * 70)
        if passed:
            print("结论：可进入 S2。达标 %d 组，最多的 %d 笔（%.1f 笔/天）。"
                  % (len(passed), max(r["total"] for r in rows),
                     max(r["total"] for r in rows) / days if days else 0))
            print("      注意：S1 只证明「笔数够」，**不证明有边缘**。")
        else:
            print("结论：在 %.1f 天样本上 **不可测**（24 组全部 <%d 笔）。"
                  % (days, MIN_TRADES))
            print("      不许拿均 R 说事 —— 十几笔的均值是噪声。")
            print("      下一步：先按上面①②③定位最狠的那道闸，再谈放宽。")
        print("=" * 70)
        print("下一步：先按上面①②③定位最狠的那道闸，再谈放宽。"
              if not passed else "")
        print("=" * 70)
    return 0


# ---------------------------------------------------------------- 安慰剂对照
#
# ★ 这是回答「这个位到底有没有边缘」的**唯一硬办法**。
#
# 只把净 R 和 0 比是不够的：净 R = 毛 R − 费，而费是已知常数 0.105R/笔。
# 于是「净 R 略小于 0」既可以解释成"策略没有边缘"，也可以解释成
# "策略有小边缘、只是不够付手续费" —— 两种说法在数据上完全一样。
#
# 要分开它们，必须有一个**已知答案为 0 的对照组**：
#   · 随机时刻 + 随机方向，赔付和成本与真实信号完全相同
#   · 它的毛 R 必须落在 0 附近（= 对称赔付下无信息）
#   · 若真实信号的毛 R 与它分不开，就说明"位"没有提供信息
#
# 反过来，若安慰剂的毛 R 明显不为 0，那是**测量本身坏了**的签名
# （比如出入场起点错、同根双触发算错、成本扣错），比任何策略结论都优先。

def placebo_signals(sigs: Sequence[Dict[str, Any]], bars5: Sequence[Any],
                    mode: str = "random_time", seed: int = 20261129,
                    shift_bars: int = 12) -> List[Dict[str, Any]]:
    """构造与真实信号**同赔付、同成本、同样本量**的对照组。

    三个模式回答三个不同的问题：

      `random_time`  —— 位**有没有提供择时信息**？
                        随机挑 5m 时刻，方向随机，止损距从真实信号的
                        经验分布里抽（保证成本结构一致）。
      `flip`        —— 位**方向判断对不对**？
                        时刻/入场价/止损距全部照抄，只把方向反过来。
                        若做空整体优于做多，flip 应该显著为负；
                        flip 与真实两边都≈−费 就说明方向也没信息。
      `shift`       —— 位**的精确时刻重不重要**？
                        整个信号往后挪 `shift_bars` 根（默认 12 根 = 1h），
                        入场价取挪后那根的收盘。若 shift 和真实一样好，
                        说明"位"只是提供了"随便找个时刻入场"。
    """
    rnd = random.Random(seed)
    closes = [b.c for b in bars5]
    tss = [b.ts for b in bars5]
    lo_i, hi_i = 0, len(bars5) - 1
    #: 用真实信号的止损距分布，保证对照组与真实组的成本结构完全一致
    risk_pcts = [float(s["risk_pct"]) for s in sigs] or [1.0]
    fee_rt = 0.0010

    out: List[Dict[str, Any]] = []

    def _mk(entry_ts, entry, side, risk_pct):
        risk = entry * risk_pct / 100.0
        if risk <= 0:
            return None
        stop = entry + risk if side == S.SHORT else entry - risk
        return dict(setup="placebo", side=side, entry=entry, stop=stop,
                    risk=risk, risk_pct=risk_pct, entry_ts=int(entry_ts),
                    fee_rt=fee_rt,
                    # 与 snr_level._signal 同一个公式，不许在这里另立一套
                    fee_over_r=fee_rt * entry / risk)

    for sig in sigs:
        side = sig["side"]
        risk_pct = float(sig["risk_pct"])

        if mode == "flip":
            rec = _mk(sig["entry_ts"], sig["entry"],
                      S.LONG if side == S.SHORT else S.SHORT, risk_pct)
        elif mode == "shift":
            idx = bisect.bisect_left(tss, int(sig["entry_ts"]) + shift_bars * IV5)
            if idx > hi_i:
                continue
            rec = _mk(tss[idx], closes[idx], side, risk_pct)
        elif mode == "random_time":
            idx = rnd.randint(lo_i, hi_i)
            side_r = S.SHORT if rnd.random() < 0.5 else S.LONG
            rec = _mk(tss[idx], closes[idx], side_r, rnd.choice(risk_pcts))
        else:
            raise ValueError("未知的安慰剂模式：%r" % (mode,))

        if rec is not None:
            out.append(rec)
    return out


def run_placebo(args, bars15, bars5, days) -> int:
    """安慰剂对照：真实信号 vs 三个对照组，同一结算、同一止损窗口。"""
    lines = load_lines(args.db)
    lo = min(b.ts for b in bars15)
    hi = max(b.ts for b in bars5)
    split_ts = lo + int(round(days / 2.0)) * 86400_000

    cfg = {"mode": args.gap_mode, "value": args.gap_value,
           "hold_n": 2, "pivot_n": args.pivot_n}
    k = args.k
    p = S.ScanParams(gap_mode=cfg["mode"], gap_value=cfg["value"],
                     hold_n=cfg["hold_n"], k=k, window5=12,
                     fee_rt=0.0010, max_wait_bars=480,
                     pivot_n=cfg["pivot_n"])
    sigs_raw = S.scan(bars15, bars5, p)
    sigs = filter_by_stop_window(sigs_raw)
    print("配置: %s %.3f%% / hold_n=2 / pivot_n=%d / k=%g"
          % (cfg["mode"], cfg["value"] * 100.0, cfg["pivot_n"], k))
    print("信号 %d → 窗口内 %d 笔（对照组用同样本量、同样止损距分布、同成本）"
          % (len(sigs_raw), len(sigs)))
    print()

    groups = [("真实信号", sigs)]
    for mode_name, label in (("random_time", "随机时刻+随机方向"),
                             ("flip", "同时刻反向"),
                             ("shift", "整体后挪 1h")):
        groups.append((label, placebo_signals(sigs, bars5, mode=mode_name)))

    rows = []
    for label, group in groups:
        trades = settle(group, bars5, lines, mode="A")
        st = summarize(trades)
        gci = mean_ci([t["gross_r"] for t in trades])
        nci = mean_ci([t["net_r"] for t in trades])
        rows.append((label, st, gci, nci, trades))
        print("%-18s n=%-4d 胜率 %5.1f%%  毛 %7.2fR (%+.3fR/笔)  "
              "费 %6.2fR  净 %+7.2fR (%+.3fR/笔)"
              % (label, st["n"], st["win"], st["gross"], st["gross_per"],
                 st["fee"], st["net"], st["per"]))
        print("%-18s 毛R/笔 95%%CI [%+.3f, %+.3f]  净R/笔 95%%CI [%+.3f, %+.3f]"
              % ("", gci["lo"], gci["hi"], nci["lo"], nci["hi"]))
        print()

    # ---- 判定：真实信号的毛 R 与安慰剂分不开 = 位没有信息 ----
    print("=" * 70)
    real = rows[0][1]
    print("★ 判定（比较毛 R，因为费是两组共有：都扣 0.105R/笔）")
    print("  真实信号 毛R/笔 %+.4f  95%%CI [%+.3f, %+.3f]"
          % (real["gross_per"], rows[0][2]["lo"], rows[0][2]["hi"]))
    for label, st, gci, _nci, _t in rows[1:]:
        delta = real["gross_per"] - st["gross_per"]
        se = (gci["sd"] ** 2 / max(real["n"], 1) + gci["sd"] ** 2
              / max(st["n"], 1)) ** 0.5
        t = delta / se if se else 0.0
        verdict = ("分不开" if abs(t) < 1.96 else
                   ("真实信号更好" if delta > 0 else "真实信号更差"))
        print("  vs %-16s 毛R/笔 %+.4f  差 %+.4f  t=%+.2f  → %s"
              % (label, st["gross_per"], delta, t, verdict))
    print()
    print("  安慰剂毛R≈0 是「测量没坏」的前提：若随机时刻都算出明显非零的毛R，")
    print("  先查结算（起点、同根双触发、成本），不要先解释策略。")
    print("=" * 70)
    return 0


def run_ablation(args, bars15, bars5, days) -> int:
    """消融：逐项关掉一个部件，看**毛 R/笔**是否变化。

    ★ 为什么看毛 R 不看净 R：费是常数 0.105R/笔，所有配置都一样扣。
      如果某个部件真的提供信息，关掉它应该让**毛 R**掉下来；
      毛 R 不动就说明这个部件在做无用功（它只是改变了留下哪些样本，
      而这些样本的毛收益期望与没有它时相同）。
    """
    lines = load_lines(args.db)
    lo = min(b.ts for b in bars15)
    hi = max(b.ts for b in bars5)
    split_ts = lo + int(round(days / 2.0)) * 86400_000
    k = args.k

    #: (标签, gap_mode, gap_value, pivot_n, hold_n)
    configs = [
        ("基线 gap0.2% pivot8 hold2", "pct", 0.002, 8, 2),
        ("关掉空档 gap0", "pct", 0.000, 8, 2),
        ("空档放宽到 0.3%", "pct", 0.003, 8, 2),
        ("关掉尖顶 pivot0", "pct", 0.002, 0, 2),
        ("尖顶收紧 pivot12", "pct", 0.002, 12, 2),
        ("守住根数 hold1", "pct", 0.002, 8, 1),
        ("守住根数 hold3", "pct", 0.002, 8, 3),
    ]

    print("配置: k=%g（固定），出场 A，止损窗口已应用，切分点 %s"
          % (k, _day(split_ts)))
    print()
    print("%-28s %-6s %-9s %-9s %-9s %s"
          % ("配置", "n", "胜率", "毛R/笔", "净R/笔", "毛R/笔 95%CI"))
    print("-" * 84)
    rows = []
    for label, gm, gv, pn, hn in configs:
        p = S.ScanParams(gap_mode=gm, gap_value=gv, hold_n=hn, k=k,
                         window5=12, fee_rt=0.0010, max_wait_bars=480,
                         pivot_n=pn)
        sigs_raw = S.scan(bars15, bars5, p)
        sigs = filter_by_stop_window(sigs_raw)
        trades = settle(sigs, bars5, lines, mode="A")
        st = summarize(trades)
        gci = mean_ci([t["gross_r"] for t in trades])
        nci = mean_ci([t["net_r"] for t in trades])
        rows.append((label, st, gci, nci))
        print("%-28s %-6d %5.1f%%   %+8.3f  %+8.3f  [%+.3f, %+.3f]"
              % (label, st["n"], st["win"], st["gross_per"], st["per"],
                 gci["lo"], gci["hi"]))
    print()
    base = rows[0][1]
    print("★ 判定：与基线比毛 R/笔，CI 跨 0 即「这个部件没有可测的贡献」")
    for label, st, gci, _n in rows[1:]:
        delta = st["gross_per"] - base["gross_per"]
        se = (gci["sd"] ** 2 / max(st["n"], 1)
              + rows[0][2]["sd"] ** 2 / max(base["n"], 1)) ** 0.5
        t = delta / se if se else 0.0
        print("  %-28s 差 %+.4f  t=%+.2f  %s"
              % (label, delta, t,
                 "分不开" if abs(t) < 1.96 else "有差别"))
    print()
    n_cross = sum(1 for _l, _s, g, _n in rows if g["lo"] <= 0 <= g["hi"])
    print("  %d/%d 个配置的毛 R/笔 CI 跨 0 —— 即谁都证明不了自己毛收益非零。"
          % (n_cross, len(rows)))
    return 0


def run_s2(args, bars15, bars5, days) -> int:
    """S2：净 R 随 k 的曲线。**看平台不看峰值**（规格 §5）。"""
    lines = load_lines(args.db)
    lo = min(b.ts for b in bars15)
    hi = max(b.ts for b in bars5)
    split_ts = lo + int(round(days / 2.0)) * 86400_000

    #: 从 S1 的 24 组里挑 ≤3 个配置。**按空档语义的合理性挑，不按笔数**：
    #: 笔数最多的那组等于 gap=0（关掉空档），而空档是 Q4/Q5 的真实语义。
    configs = [
        {"mode": "pct", "value": 0.001, "hold_n": 2, "pivot_n": 8},
        {"mode": "pct", "value": 0.002, "hold_n": 2, "pivot_n": 8},
        {"mode": "atr", "value": 0.25, "hold_n": 2, "pivot_n": 8},
    ]
    k_values = [3.0, 4.0, 5.0, 6.0, 8.0]

    print("样本: %.1f 天，切分点 %s（前段选参 / 后段只验证一次）"
          % (days, _day(split_ts)))
    print("配置: %d 个 × k=%s" % (len(configs), k_values))
    print("出场: A（+1R 全平，触及成交）—— S2 只测宽度，不换止盈口径")
    print()

    rows = []
    for cfg in configs:
        label = "%s %s" % (cfg["mode"], cfg["value"])
        for k in k_values:
            p = S.ScanParams(gap_mode=cfg["mode"], gap_value=cfg["value"],
                             hold_n=cfg["hold_n"], k=k, window5=12,
                             fee_rt=0.0010, max_wait_bars=480,
                             pivot_n=cfg["pivot_n"])
            sigs = S.scan(bars15, bars5, p)
            kept = filter_by_stop_window(sigs)
            trades = settle(kept, bars5, lines, mode="A")
            st = summarize(trades)
            rows.append(dict(label=label, cfg=cfg, k=k, n=len(kept),
                             n_raw=len(sigs), trades=trades, stat=st))
            print("%-16s k=%-4g 信号 %-5d 窗口内 %-4d 净R/笔 %7s  "
                  "费/毛 %5s 胜率 %5.1f%%"
                  % (label, k, len(sigs), len(kept), _fmt(st["per"], 3),
                     ("%.0f%%" % (100 * st["fee_ratio"]))
                     if st["fee_ratio"] != float("inf") else "—",
                     st["win"]))
    print()
    print("--- k 曲线（净 R/笔；小 k 两档是对照：费吃掉一切）---")
    for cfg in configs:
        label = "%s %s" % (cfg["mode"], cfg["value"])
        line = "%-16s" % label
        for k in k_values:
            r = next(x for x in rows
                     if x["label"] == label and x["k"] == k)
            line += " k=%g:%-7s" % (k, _fmt(r["stat"]["per"], 3))
        print(line)
    print()
    print("--- 统计判定（规格 §6 P5：均 R 的 95% CI 不跨 0 才可称有正期望）---")
    best = max(rows, key=lambda r: r["stat"]["per"])
    print("  [净/笔最高的配置] %s k=%g" % (best["label"], best["k"]))
    print_ci("全样本", best["trades"])
    print_ci("前段(选参)", _subset(best["trades"], 0, split_ts))
    print_ci("后段(验证)", _subset(best["trades"], split_ts, 1 << 62))
    print()
    print("--- 前后半段分开（规格不可协商）---")
    for r in rows:
        print_split("%s k=%g" % (r["label"], r["k"]), r["trades"], split_ts)
        print()
    return 0


def run_s3(args, bars15, bars5, days) -> int:
    """S3：A / B / C 并排（同一信号集，只变出场口径）。"""
    lines = load_lines(args.db)
    lo = min(b.ts for b in bars15)
    hi = max(b.ts for b in bars5)
    split_ts = lo + int(round(days / 2.0)) * 86400_000

    cfg = {"mode": args.gap_mode, "value": args.gap_value,
           "hold_n": 2, "pivot_n": args.pivot_n}
    k = args.k
    p = S.ScanParams(gap_mode=cfg["mode"], gap_value=cfg["value"],
                     hold_n=cfg["hold_n"], k=k, window5=12,
                     fee_rt=0.0010, max_wait_bars=480,
                     pivot_n=cfg["pivot_n"])
    sigs_raw = S.scan(bars15, bars5, p)
    sigs = filter_by_stop_window(sigs_raw)
    print("配置: %s %.3f%% / hold_n=2 / pivot_n=%d / k=%g"
          % (cfg["mode"], cfg["value"] * 100.0, cfg["pivot_n"], k))
    print("信号 %d 条 → 止损在 §4 可用窗口 [%.3f%%, %.3f%%] 内 %d 条"
          % (len(sigs_raw), MIN_RISK_PCT, MAX_RISK_PCT, len(sigs)))
    print()
    print("出场口径对比（★ A 是触及成交，B/C 是收盘确认 —— 口径不同，"
          "不混成一张表比）")
    # 对照：不加止损窗口（含 0.009% 那种噪声止损），只看差多少
    for mode in ("A",):
        st0 = summarize(settle(sigs_raw, bars5, lines, mode=mode))
        print("  [对照·不加窗口] %s n=%d 净/笔 %.3fR（仅用于说明窗口的必要性）"
              % (mode, st0["n"], st0["per"]))
    for mode in ("A", "B", "C"):
        trades = settle(sigs, bars5, lines, mode=mode)
        st = summarize(trades)
        print()
        print("[%s] n=%d 胜率 %.1f%% 毛 %.2fR 费 %.2fR 净 %.2fR 净/笔 %.3fR"
              % (mode, st["n"], st["win"], st["gross"], st["fee"],
                 st["net"], st["per"]))
        print("     出场原因: %s" % st["reasons"])
        if mode in ("B", "C"):
            print("     退化为A的样本: %d（%.1f%%）"
                  % (st["degraded"],
                     100.0 * st["degraded"] / st["n"] if st["n"] else 0.0))
        print_split(mode, trades, split_ts)
        print_ci(mode + " 全样本", trades,
                 fee_per=st["fee"] / st["n"] if st["n"] else None)
        print_ci(mode + " 前段", _subset(trades, 0, split_ts))
        print_ci(mode + " 后段", _subset(trades, split_ts, 1 << 62))
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
