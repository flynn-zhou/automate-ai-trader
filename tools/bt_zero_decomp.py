# -*- coding: utf-8 -*-
"""三形态零期望：毛/费/净三分解 + 尾部结构 + CI/MDE。

## 为什么要新写一个，而不是复用现有的

`docs/REPORT-三形态-口径对账.md`（ZERO-1）量出三处口径缺陷，每一处都足以
让结论反向或夸大 10 倍，而且**没有一个现有工具同时具备三件正确的事**：

| 口径 | 起点 | 出场 | 总体 | 能回答什么 |
|---|---|---|---|---|
| `tools/calibrate_wicks_gate.py` | ✗ `.get(ts,0)`，5m 形态 69% 从数据第一根开跑 | 生产状态机 | 生产 | 什么都不能 |
| `tools/bt_wicks_ab.py` / `bt_lev_ab.py` | ✓ 时间戳 | **1 小时强制平**（horizon=12） | 三引线一致；倒V/EMA **不施加窗口闸** | 三引线的 1 小时视野期望 |
| 生产 | ✓ | 状态机不限时 | — | 没有对应工具 |

本工具补上第四行：**起点按时间戳、出场跑生产状态机、总体按 `WINDOW_GATE` 走**，
并且把「1 小时强制平」作为**并排的第二栏**报出来（两者差异本身是信息）。

## 四条不许违反的规矩（ZERO-1 §6 的规格）

1. **起点按时间戳 `bisect` 定位，默认值不许是 0。**
   查不到就**抛错**——「查不到」必须是一个可见事件，不能退化成一个合法但错误的值。
   （`calibrate_wicks_gate` 就是死在 `.get(key, 0)` 上。）
2. **出场跑生产状态机**（`P.to_thesis` + `thesis.run`），同时并排报 1 小时视野。
3. **总体由 `WINDOW_GATE.get(kind, True)` 决定**，不写死：
   三引线免闸、倒V/EMA 受闸。`detect_all(require_window=True)` 内部就是这条规则，
   所以不另立判断。
4. **毛/费/净三分**，费按 `bt_params.fee_r(..., plan.order_type, "MARKET")`
   跟单子自己的类型走（C2），参数走 `bt_params.prod_pending_params()`（C3）。

## 自包含

不依赖任何 `/tmp` 下的临时脚本（ZERO-1 §7.1：`calibrate_wicks_gate` 依赖的
`replay_night` 只在服务器 `/tmp`，导致那批数无人能重跑）。这里的数据读取、
ctx 构建、结算全部在仓库内。

## 用法

    .venv/bin/python tools/bt_zero_decomp.py                  # 117 天
    .venv/bin/python tools/bt_zero_decomp.py --days 60
"""
from __future__ import annotations

import argparse
import bisect
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_params as _B                    # noqa: E402
import bt_wicks_ab as W                   # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading import thesis as T         # noqa: E402

SYMBOL = "BTCUSDT"
M15 = 900_000
M5 = 300_000
M1H = 3_600_000

#: 「1 小时强制平」那一栏的持有上限（根 5m），与 `bt_wicks_ab.settle` 一致。
HORIZON_1H = 12

KIND_MAP = {
    "wicks": P.KIND_WICKS,
    "inverse_v": P.KIND_INVERSE_V,
    "ema_reject": P.KIND_EMA_REJECT,
}
KIND_LABEL = {
    P.KIND_WICKS: "三引线",
    P.KIND_INVERSE_V: "倒V",
    P.KIND_EMA_REJECT: "EMA拒绝",
}


# ---------------------------------------------------------------- 数据（自包含）

def _ro(path):
    if not os.path.exists(path):
        raise SystemExit("找不到 %s" % path)
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True)


def load_evolution(db, iv):
    """5m / 15m K 线。"""
    con = _ro(db)
    try:
        rows = con.execute(
            "select ts,o,h,l,c,vol from kbar_evolution"
            " where symbol=? and interval_ms=? order by ts",
            (SYMBOL, iv)).fetchall()
    finally:
        con.close()
    return [W._Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                   float(r[4]), float(r[5] or 0.0)) for r in rows]


def load_1h(range_db):
    """1h K 线（`market_range.db` 的 `bars_1h`）。"""
    con = _ro(range_db)
    try:
        rows = con.execute(
            "select ts,open,high,low,close,volume from bars_1h"
            " where symbol=? order by ts", (SYMBOL,)).fetchall()
    finally:
        con.close()
    return [W._Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                   float(r[4]), float(r[5] or 0.0)) for r in rows]


def load_tags(range_db):
    """`range_evolution` 的 (tag, direction)，建窗口起点用。"""
    con = _ro(range_db)
    try:
        rows = con.execute(
            "select ts,tag,direction from range_evolution"
            " where symbol=? order by ts", (SYMBOL,)).fetchall()
    finally:
        con.close()
    return {int(r[0]): ((r[1] or ""), (r[2] or "")) for r in rows}


def load_h1_vols(db):
    """每小时成交量（15m 的 vol 按小时求和）—— 量能闸用它。"""
    con = _ro(db)
    try:
        rows = con.execute(
            "select (ts/3600000)*3600000 as h, sum(vol) from kbar_evolution"
            " where symbol=? and interval_ms=? group by h",
            (SYMBOL, M15)).fetchall()
    finally:
        con.close()
    return {int(r[0]): float(r[1] or 0.0) for r in rows}


def load_book(db):
    """kbar_line → `thesis.LineBook`（状态机查位用）。"""
    book = T.LineBook()
    con = _ro(db)
    try:
        for r in con.execute(
                "select line_key, ts, line_price, line_ready_ms from kbar_line"
                " where symbol=? order by ts", (SYMBOL,)):
            book.add({"line_key": r[0], "ts": int(r[1]),
                      "line_price": float(r[2]),
                      "line_ready_ms": int(r[3])})
    finally:
        con.close()
    return book


# ---------------------------------------------------------------- 起点定位（★）

def resolve_start(ts_list, plan, grid_space="15m"):
    """定位状态机的起始下标 —— **按时间戳 bisect，查不到就抛错**。

    ★ 这里是整个 ZERO 系列的核心修复点。`calibrate_wicks_gate.py` 的写法是

        start = idx15.get(int(pl.effective_claim_ts), 0)

    而 5m 形态的 `claim_ts` 是 5m 时间戳，不是 15m 序号表的键 → `.get` 返回 0
    → 状态机从**数据第一根**开始跑（实测 69% 的计划中招），入场价来自信号时、
    收盘价来自几个月前，R 与策略无关。ZERO-1 量出它让三引线 −0.048 变成 −0.487。

    这里的写法保证三件事：
      1. 永不返回「默认值」—— 时间戳一律参与比较；
      2. 跨周期安全（5m 的 claim 在 15m 网格上自动取**下一根**）；
      3. 越界就是越界，抛 `ValueError` 而不是静默给 0。

    `cut` 的算法与 `bt_wicks_ab._start_index` 同源：
      · 有 `claim_ts` → 决策时刻是那根自己的收盘 → `cut = claim_ts + 5m`
      · 没有 → 决策是那根 K 的收盘 → `cut = bar_ts + 该序列周期`
    然后取网格上 **ts >= cut** 的第一根。
    """
    if not ts_list:
        raise ValueError("空序列，无法定位起点")
    claim_ts = int(getattr(plan, "claim_ts", 0) or 0)
    if claim_ts > 0:
        cut = claim_ts + P._space_ms("5m")
    else:
        space = str(getattr(plan, "bar_space", grid_space) or grid_space)
        cut = int(plan.bar_ts) + P._space_ms(space)
    i = bisect.bisect_left(ts_list, cut)
    if i >= len(ts_list):
        raise ValueError(
            "起点越界：cut=%d 晚于序列末根 %d（plan bar_ts=%d claim_ts=%d）"
            % (cut, ts_list[-1], int(plan.bar_ts), claim_ts))
    return i


# ---------------------------------------------------------------- 两种结算

def settle_production(plan, all15, all5, book, params, ts15):
    """生产口径：`thesis.run` 状态机，不限时。

    返回 (gross_r, fee_r, why) 或 (None, 0.0, 原因)。
    """
    entry = float(plan.order_price)
    stop = float(plan.stop_price)
    risk = abs(entry - stop)
    if risk <= 0:
        return None, 0.0, "risk<=0"
    fee = _B.fee_r(entry, risk, plan.order_type, "MARKET")   # C2：跟单型走
    try:
        start = resolve_start(ts15, plan, "15m")
        th = P.to_thesis(plan, params=params)
        res = T.run(th, all15, book, start_at=start, entry_bars=all5,
                    claim_on_entry=bool(getattr(plan, "claim_on_entry", False)))
    except Exception as exc:                       # noqa: BLE001
        return None, fee, "err:%s" % str(exc)[:28]
    close = why = None
    for a in res.actions:
        if a.kind == "close" and a.price is not None:
            close, why = float(a.price), (a.reason or "")
    if close is None:
        return None, fee, "未平仓:%s" % (res.state or "")
    sign = 1.0 if str(plan.direction).upper() in (T.UP, "UP") else -1.0
    return (close - entry) * sign / risk, fee, (why or res.state or "")


def settle_1h(plan, bars5, params=None):
    """1 小时视野（复用 `bt_wicks_ab.settle`，C4 不许自己重写）。

    返回 (gross_r, fee_r) 或 (None, 0.0)。`bt_wicks_ab.settle` 返回的已是
    **净 R**（含费），所以这里反解出毛 R 以便与生产口径同表对比。
    """
    entry = float(plan.order_price)
    risk = abs(entry - float(plan.stop_price))
    if risk <= 0:
        return None, 0.0
    net = W.settle(bars5, plan)
    if net is None:
        return None, 0.0
    fee = _B.fee_r(entry, risk, plan.order_type, "MARKET")
    return net + fee, fee


# ---------------------------------------------------------------- 统计

def variant_map(kinds):
    """`{任何 kind 名: (基准 kind, direction)}` —— 把镜像版归回基准形态。

    ★ 为什么要这个：`detect_all(include_mirror=True)` 产生的镜像计划**不是**
      同样一个 `kind`，名字由 `_variant_name()` 按基准方向生成：

          三引线    基准方向 UP → 基准版「下跌三引线…」/ 镜像版「上涨三引线…」
          倒V       基准方向 UP → 同上
          EMA拒绝   基准方向 DOWN → 基准版「下跌中继EMA…」/ 镜像版「上涨…」

      于是「按 `pl.kind` 分组、只报 `kinds` 里那三个名字」会把**镜像方向
      整批丢掉**，而且不报错 —— 第一版正是这么丢掉的（ZERO-2 表里的
      三引线 n=448 其实只有做多，做空完全没进表）。
      这正是「同一判定两个来源」的典型：以为 `kinds` 枚举了全部计划。

      映射必须走 `_variant_name`（唯一来源），不许自己拼字符串。
    """
    out = {}
    for base in kinds:
        for d in (P.UP, P.DOWN):
            out[P._variant_name(base, d)] = (base, d)
    return out


def quantile(vals, q):
    """线性插值分位数（0<=q<=1）。空列表返回 None。"""
    if not vals:
        return None
    v = sorted(vals)
    if len(v) == 1:
        return float(v[0])
    pos = q * (len(v) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(v) - 1)
    frac = pos - lo
    return float(v[lo] * (1 - frac) + v[hi] * frac)


def core_stats(rs):
    """净 R 序列的核心统计：笔数/胜率/毛/费/净/标准差/CI/MDE。"""
    n = len(rs)
    if not n:
        return dict(n=0)
    gross = sum(r["gross_r"] for r in rs)
    fee = sum(r["fee_r"] for r in rs)
    net = sum(r["net_r"] for r in rs)
    vals = [r["net_r"] for r in rs]
    mean = net / n
    sd = ((sum((v - mean) ** 2 for v in vals) / (n - 1)) ** 0.5) if n > 1 else 0.0
    se = sd / (n ** 0.5) if n else 0.0
    return dict(
        n=n,
        win=100.0 * sum(1 for v in vals if v > 0) / n,
        #: 毛胜率与净胜率必须分开报：费 0.045R 会把「毛 R 微正」的单压成净亏，
        #: 只看净胜率会把一个毛 50% 的形态看成 21% 的形态，误判方向。
        win_gross=100.0 * sum(1 for r in rs if r["gross_r"] > 0) / n,
        gross=gross, gross_per=gross / n,
        fee=fee, fee_per=fee / n,
        net=net, net_per=mean,
        sd=sd, se=se,
        lo=mean - 1.96 * se, hi=mean + 1.96 * se,
        mde=1.96 * se,
        #: 毛收入能覆盖手续费吗（<1 表示连费都不够）
        fee_over_gross=(fee / abs(gross)) if gross else float("inf"),
    )


def tail_stats(rs):
    """尾部结构：回答「是不是被少数巨亏单拖累」。

    · `max_loss`：最大单笔亏损（R）
    · `top5_loss_share`：最亏的 5% 笔数占总亏损的比例 —— 接近 1 说明
      「亏在少数几笔」，此时改止损/改过滤比调参数有用
    · `payoff`：平均盈利 R / 平均亏损 R|  —— 胜率 37% 而均 R 不深负的形态，
      靠的是这里 >1
    """
    if not rs:
        return dict(n=0)
    vals = sorted(r["net_r"] for r in rs)
    losses = [v for v in vals if v < 0]
    wins = [v for v in vals if v > 0]
    total_loss = -sum(losses) if losses else 0.0
    k = max(1, int(round(0.05 * len(vals))))
    worst = vals[:k]
    top_loss = -sum(worst) if worst else 0.0
    win_avg = (sum(wins) / len(wins)) if wins else 0.0
    loss_avg = (-sum(losses) / len(losses)) if losses else 0.0
    return dict(
        n=len(vals),
        max_loss=vals[0] if vals else 0.0,
        max_win=vals[-1] if vals else 0.0,
        loss_total=total_loss,
        top5_loss_share=(top_loss / total_loss) if total_loss else 0.0,
        largest_loss_share=((-vals[0]) / total_loss) if (total_loss and vals) else 0.0,
        win_avg=win_avg, loss_avg=loss_avg,
        payoff=(win_avg / loss_avg) if loss_avg else float("inf"),
        median=quantile(vals, 0.5),
        p05=quantile(vals, 0.05),
        p95=quantile(vals, 0.95),
    )


def have_cross_ci(st):
    """CI 是否跨 0（跨 0 就不能声称任何方向）。"""
    return st.get("n", 0) > 0 and st["lo"] <= 0 <= st["hi"]


def need_n_for(edge, sd, z=1.96, power_z=0.84):
    """要检出 `edge` 这么大的效应需要多少笔（双尾 95% + 80% 功效）。"""
    if not edge or not sd:
        return float("inf")
    return ((z + power_z) * sd / abs(edge)) ** 2


# ---------------------------------------------------------------- 报告

def _fmt(x, nd=3):
    if x is None:
        return "—"
    if x == float("inf"):
        return "∞"
    return "%.*f" % (nd, x)


def print_kind(label, rs, rs_1h, days, ts_lo, ts_span):
    st = core_stats(rs)
    if not st.get("n"):
        print("  %s：0 笔（无可结算样本）" % label)
        return
    print("  ── %s ── n=%d  毛胜率 %.1f%% / 净胜率 %.1f%%"
          % (label, st["n"], st["win_gross"], st["win"]))
    print("     毛 R 合计 %+8.2f（%+.3f/笔）  费 R %7.2f（%.3f/笔）"
          % (st["gross"], st["gross_per"], st["fee"], st["fee_per"]))
    print("     净 R 合计 %+8.2f（%+.3f/笔）  95%% CI [%+.3f, %+.3f]  MDE %.3f"
          % (st["net"], st["net_per"], st["lo"], st["hi"], st["mde"]))
    print("     费/毛 %s   %s"
          % (("%.0f%%" % (100 * st["fee_over_gross"]))
             if st["fee_over_gross"] != float("inf") else "—",
             "★ CI 跨 0 → 不能声称有正期望，也不能声称负期望"
             if have_cross_ci(st) else
             ("★ CI 全正 → 可写有正期望" if st["lo"] > 0 else
              "★ CI 全负 → 可写为负")))
    fee_r = [r["fee_r"] for r in rs]
    over = sum(1 for f in fee_r if f > 0.15)
    print("     费/1R：中位 %.3f  p90 %.3f  超 0.15 红线的 %d 笔（%.1f%%）"
          % (quantile(fee_r, 0.5) or 0.0, quantile(fee_r, 0.9) or 0.0,
             over, 100.0 * over / st["n"]))
    tl = tail_stats(rs)
    print("     尾部：最差单笔 %+.2fR  最好 %+.2fR  p05 %s  p95 %s"
          % (tl["max_loss"], tl["max_win"], _fmt(tl["p05"], 2),
             _fmt(tl["p95"], 2)))
    print("     最亏 5%% 的单占总亏损 %.0f%%  最大单笔占 %.1f%%"
          % (100 * tl["top5_loss_share"], 100 * tl["largest_loss_share"]))
    print("     赢家均值 %+.2fR  输家均值 %+.2fR  盈亏比 %s"
          % (tl["win_avg"], -tl["loss_avg"], _fmt(tl["payoff"], 2)))
    if rs_1h:
        s1 = core_stats(rs_1h)
        print("     [并排] 1 小时视野 n=%d 净 %+.3f/笔  CI [%+.3f, %+.3f]"
              % (s1["n"], s1["net_per"], s1["lo"], s1["hi"]))
        print("            与生产口径差 %+.3f R/笔（正=生产更好，说明 1h 截断在砍赢家）"
              % (st["net_per"] - s1["net_per"]))
    # 前后半段
    mid = ts_lo + ts_span // 2
    for name, lo_, hi_ in (("前段", -1 << 62, mid), ("后段", mid, 1 << 62)):
        part = [r for r in rs if lo_ <= r["ts"] < hi_]
        ps = core_stats(part)
        if not ps.get("n"):
            print("     %s：0 笔" % name)
            continue
        print("     %s n=%-4d 净 %+.3f/笔  CI [%+.3f, %+.3f]%s"
              % (name, ps["n"], ps["net_per"], ps["lo"], ps["hi"],
                 "  符号与另一半相反" if (
                     ps["net_per"] * (core_stats(
                         [r for r in rs if not (lo_ <= r["ts"] < hi_)]
                     ).get("net_per") or 0) < 0) else ""))
    need = need_n_for(abs(st["fee_per"]), st["sd"])
    print("     要检出「费 %s/笔」这么大的边缘需 %.0f 笔；按 %.1f 天 %d 笔推算"
          % (_fmt(st["fee_per"], 3), need, days, st["n"]))
    if st["n"] and days:
        print("       ≈ %.1f 年数据" % (need / (st["n"] / days) / 365.0
                                       if st["n"] else 0.0))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="三形态零期望：毛/费/净三分解")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--range-db",
                    default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=117)
    ap.add_argument("--kinds", default="all",
                    help="all / wicks / inverse_v / ema_reject")
    args = ap.parse_args(argv)

    params = _B.prod_pending_params()      # C3
    print("=" * 78)
    print("三形态零期望 · 毛/费/净三分解（ZERO-2）")
    print("=" * 78)
    print("挂单参数：max_stop_pct=%.4f%%（来自生产 sizing，不写死）"
          % float(getattr(params, "max_stop_pct", 0.0)))
    print("出场：生产状态机（不限时）为主，1 小时视野并排报")
    print("总体：由 WINDOW_GATE.get(kind, True) 决定 —— "
          "三引线免闸、倒V/EMA 受闸")
    print()

    bars5 = load_evolution(args.db, M5)
    bars15 = load_evolution(args.db, M15)
    bars1h = load_1h(args.range_db)
    tags = load_tags(args.range_db)
    vols = load_h1_vols(args.db)
    book = load_book(args.db)

    if not bars5 or not bars15 or not bars1h:
        raise SystemExit("K 线不足：5m=%d 15m=%d 1h=%d"
                         % (len(bars5), len(bars15), len(bars1h)))

    if args.days:
        cut = bars5[-1].ts - int(args.days) * 86400_000
        bars5 = [b for b in bars5 if b.ts >= cut]
        bars15 = [b for b in bars15 if b.ts >= cut]
        bars1h = [b for b in bars1h if b.ts >= cut]

    ts15 = [int(b.ts) for b in bars15]
    ts_lo, ts_hi = ts15[0], ts15[-1]
    ts_span = ts_hi - ts_lo
    days = (ts_hi - ts_lo) / 86400_000

    # 1h 上挂成交量（量能闸用它）
    hours = []
    for b in bars1h:
        h = W._Bar(b.ts, b.o, b.h, b.l, b.c, vols.get(int(b.ts) // M1H * M1H, 0.0))
        hours.append(h)

    def tag_of(ts):
        v = tags.get((int(ts) // M1H) * M1H)
        return v if v else ("", "")

    def line_of(ts, key):
        pt = book.at(key, int(ts) + M1H)
        return None if pt is None else float(pt.price)

    wins = P.build_open_windows(hours, tag_of, line_of,
                                vol_mult=P.WINDOW_VOL_MULT,
                                vol_win=P.WINDOW_VOL_WIN,
                                vol_near=P.WINDOW_VOL_NEAR,
                                start_tags=P.WINDOW_START_TAGS,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    ctx = P.PlanContext(bars15=bars15, book=book, bars_1h=hours,
                        bars_5m=bars5, windows=wins)
    print("样本 %.1f 天  5m %d 根 / 15m %d 根 / 1h %d 根 / 开仓窗口 %d 个"
          % (days, len(bars5), len(bars15), len(bars1h), len(wins)))
    print()

    kinds = (list(KIND_MAP.values()) if args.kinds == "all"
             else [KIND_MAP[args.kinds]])
    plans, errs = P.detect_all(ctx, params, kinds=kinds, require_window=True,
                              include_mirror=True)
    #: `detect_all` 的第二个返回值是**统计字典**（`{原因: 次数}`），不是列表。
    #: 第一版按列表切片，直接 TypeError —— 顺手记下来：返回值类型别猜。
    if errs:
        pairs = list(errs.items()) if isinstance(errs, dict) else []
        if pairs:
            print("⚠ detect_all 统计（前 6 项）：")
            for k, v in pairs[:6]:
                print("   %-28s %s" % (k, v))
        else:
            print("⚠ detect_all 追加信息：%s" % (list(errs)[:3],))
        print()

    # 去重：同一 (kind, direction, claim_ts, 挂单价) 只算一次
    seen, uniq = set(), []
    for pl in plans:
        key = (pl.kind, str(pl.direction), int(pl.effective_claim_ts),
               round(float(pl.order_price), 2))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(pl)
    print("计划：detect_all 出 %d 条 → 去重后 %d 条" % (len(plans), len(uniq)))
    print("（`require_window=True` 会按 WINDOW_GATE 放行：三引线免闸、"
          "倒V/EMA 只留窗口内）")
    print()

    by_kind = {}
    vmap = variant_map(kinds)
    unmapped = 0
    for pl in uniq:
        base, d = vmap.get(pl.kind)
        if base is None:
            # 没在 map 里 = 出现了预期外的形态名。不静默丢弃，计数并报出来。
            unmapped += 1
            continue
        by_kind.setdefault(base, {}).setdefault(d, []).append(pl)
    for k in kinds:
        per = by_kind.get(k, {})
        print("  %-10s 合计 %-4d（%s）"
              % (KIND_LABEL.get(k, k), sum(len(v) for v in per.values()),
                 "  ".join("%s %d" % (d, len(per.get(d, [])))
                           for d in (P.UP, P.DOWN))))
    if unmapped:
        print("  ⚠ 无法归类的计划 %d 条（形态名不在 variant_map 里）" % unmapped)
    print()

    print("=" * 78)
    print("逐形态三分解")
    print("=" * 78)
    all_rs = []
    for k in kinds:
        per = by_kind.get(k, {})
        rs, rs_1h, skipped = [], [], {}
        per_dir = {}
        for d, group in per.items():
            rows_d = []
            for pl in group:
                g, f, why = settle_production(pl, bars15, bars5, book, params,
                                              ts15)
                if g is None:
                    # ★ 保留完整原因（含状态机 state）：`未平仓:waiting`（没成交）
                    #   与 `未平仓:holding`（成交了但到样本末还没平）是两件事，
                    #   第一版按冒号前聚合，把两者混成一个数，等于把信息丢了。
                    skipped[why] = skipped.get(why, 0) + 1
                    continue
                rows_d.append(dict(gross_r=g, fee_r=f, net_r=g - f,
                                   ts=int(pl.effective_claim_ts),
                                   side=str(pl.direction), why=why))
                g1, f1 = settle_1h(pl, bars5)
                if g1 is not None:
                    rs_1h.append(dict(gross_r=g1, fee_r=f1, net_r=g1 - f1,
                                      ts=int(pl.effective_claim_ts), why="1h"))
            per_dir[d] = rows_d
            rs.extend(rows_d)
        # ★ 做多/做空必须分开各一行：合并值会把方向性差异抹平，
        #   而「顺趋势做多」和「逆趋势做空」本来就不该是同一个数。
        for d in (P.UP, P.DOWN):
            st_d = core_stats(per_dir.get(d, []))
            if st_d.get("n"):
                print("     %-5s n=%-4d 毛%+.3f 费%.3f 净%+.3f  CI [%+.3f, %+.3f]%s"
                      % (d, st_d["n"], st_d["gross_per"], st_d["fee_per"],
                         st_d["net_per"], st_d["lo"], st_d["hi"],
                         "  跨0" if have_cross_ci(st_d) else ""))
        print_kind(KIND_LABEL.get(k, k), rs, rs_1h, days, ts_lo, ts_span)
        if skipped:
            top = sorted(skipped.items(), key=lambda kv: -kv[1])[:4]
            print("     未结算 %d 笔：%s"
                  % (sum(skipped.values()),
                     "  ".join("%s×%d" % kv for kv in top)))
        print()
        all_rs.extend(rs)

    print("=" * 78)
    print("合计")
    print("=" * 78)
    st = core_stats(all_rs)
    if st.get("n"):
        print("  n=%d 胜率 %.1f%%  毛 %+.2f（%+.3f/笔）费 %.2f（%.3f/笔）"
              "净 %+.2f（%+.3f/笔）"
              % (st["n"], st["win"], st["gross"], st["gross_per"],
                 st["fee"], st["fee_per"], st["net"], st["net_per"]))
        print("  95%% CI [%+.3f, %+.3f]  MDE %.3f  → %s"
              % (st["lo"], st["hi"], st["mde"],
                 "跨 0，不能声称任何方向" if have_cross_ci(st)
                 else ("可写有正期望" if st["lo"] > 0 else "可写为负")))
    else:
        print("  0 笔")
    print()
    print("结论措辞纪律（照 docs/REPORT-SnR-回测.md）：")
    print("  · CI 跨 0 ⇒ 只能写「未被证伪」/「无法判定」，不许写「负期望」；")
    print("  · 「不成立」是决策结论，「无法判定」是统计结论，两者分开写；")
    print("  · MDE 大于真实效应时，样本量不足本身就是结论的一部分。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
