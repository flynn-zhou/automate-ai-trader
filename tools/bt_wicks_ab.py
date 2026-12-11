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
import bisect
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import pending_plan as P   # noqa: E402
import bt_params as _B                            # noqa: E402  (tools/ 同目录)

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


# ---------------------------------------------------------------- 数据源
#
# ★★ 2026-12-11（T226）：`load_bars` 读的是 `kbar_evolution`，而那张表的 5m
#   只有 **481 根 / 1.7 天**；建窗用的 `market_range.db.bars_1h` 却有 3077 根
#   / 128 天。于是所有「建窗 128 天、成交 1.7 天」的错配，让量能/窗口口径的
#   差异在成交层**完全不可分辨**（实测未修前全表恒为同一组 2 笔）。
#
#   `market.db.bars` 的原生 5m 有 8925 根 / 31 天 —— 这是本机 5m 的天花板
#   （1h 有 128 天，但探测器要的是 5m/15m）。

def load_bars_market(db, interval=SPACE_MS, symbol="BTCUSDT"):
    """从 `market.db.bars` 读某一周期的长历史（默认 5m）。"""
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        rows = list(con.execute(
            "SELECT open_time,o,h,l,c,v FROM bars WHERE symbol=? AND interval_ms=? "
            "ORDER BY open_time", (symbol, int(interval))))
    finally:
        con.close()
    return [_Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                 float(r[4]), float(r[5] or 0.0)) for r in rows]


def load_bars_best(kbar_db, market_db=None, interval=SPACE_MS,
                   symbol="BTCUSDT"):
    """优先 `market.db` 的长历史，退回 `kbar_evolution`。

    Returns: ``(bars, label)`` —— label 一定要打出来，否则「这份结论用的是
    哪条序列」又会变成一个没人知道的口径（本项目已经吃过一次同类事故）。
    """
    if market_db and os.path.exists(market_db):
        try:
            bars = load_bars_market(market_db, interval, symbol)
        except sqlite3.Error:
            bars = []
        if bars:
            return bars, "market.db " + str(market_db)
    return (load_bars(kbar_db, 0, interval=interval),
            "kbar_evolution " + str(kbar_db))


def coverage_days(bars):
    """序列覆盖天数；空序列返回 0。"""
    if not bars or len(bars) < 2:
        return 0.0
    return (int(bars[-1].ts) - int(bars[0].ts)) / 86400000.0


# ---------------------------------------------------------------- 窗口闸

def window_ok(ctx, kind, ts_close, bg):
    """**生产语义**的窗口闸判定 —— 全仓库回测工具的唯一实现。

    ★★ 2026-12-11（T226）修正：旧工具对**所有**形态都套 `window_at` 过滤，
      而生产只在 `window_gate_enabled(kind)` 为真时才查窗口
      （`pending_plan.detect_all` 的第 3393 行）。三引线 `WINDOW_GATE=False`，
      于是它 198 个信号被整批吞成 10 个 —— 那是**测量错误**，不是策略差异。

    Args:
        ctx: `make_ctx(...)` 出来的上下文；`ctx.windows is None` = 豁免。
        kind: **基准** kind（不是变体名）。
        ts_close: 该根 K 的**收盘**时刻（`ts + space_ms`），判定用这个。
        bg: `P.background_of(kind, d)`；None 表示不校验方向。
    """
    if getattr(ctx, "windows", None) is None:
        return True
    if not P.window_gate_enabled(kind):
        return True
    w = ctx.window_at(int(ts_close))
    if w is None:
        return False
    if bg is not None and w.direction != bg:
        return False
    return True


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


_TS_CACHE = {}


def _ts_list(bars):
    """`bars` 的 ts 列表（缓存）。settle 每条计划都要用，不建缓存是 O(n²)。"""
    key = id(bars)
    hit = _TS_CACHE.get(key)
    first = int(bars[0].ts) if bars else 0
    last = int(bars[-1].ts) if bars else 0
    if hit and hit[0] == len(bars) and hit[1] == first and hit[2] == last:
        return hit[3]
    ts = [int(b.ts) for b in bars]
    _TS_CACHE[key] = (len(bars), first, last, ts)
    return ts


def _start_index(bars, plan):
    """定位「信号之后第一根可成交的 K」—— **按绝对时间戳**，不用 bar_index。

    ★★ 为什么不能用 `bar_index`（2026-11-29 实测修掉的真 bug）：

      `bar_index` 属于 `plan.bar_space` 那条序列。而 settle 的 `bars`
      永远是 **5m**（执行网格）。三个形态不同源：

          三引线   bar_space="5m"   → 5m 下标，正好对齐
          倒V      bar_space="15m"  → 15m 下标，拿去索引 5m = 起点提前
          EMA拒绝  bar_space="15m"  → 同上

      实测（tools/diag_settle_clock.py）：三引线 728 条 0% 错位，
      倒V 215 条、EMA 266 条 **100% 错位**，起点早 2~15 小时。
      后果是拿**信号之前**的行情判成交和止盈 —— 标准前视偏差，
      表现为倒V/EMA「100% 胜率、均 +2.7R」这种一眼假的数。

      项目里其实早就写下过这条纪律（`pending_plan._b15_index_for_plan`
      按 bar_ts 换算；`plan_source.py` 写着「不要用 bar_index ——
      它属于某条序列的下标，序列一改就漂」），**是工具层没遵守**。

    起点怎么算
    ----------
    成交只能发生在「决策时刻之后」。决策时刻按形态不同：

      · 有 `claim_ts`（倒V：声明在那根 5m 自己的收盘）→ 决策 = claim_ts，
        执行网格是 5m，所以 cut = claim_ts + 5m。
        ★ 这里**不能**用 bar_ts + 15m：倒V 的 bar_ts 是包含信号的那根 15m
          的起点，等它收盘要多等 10 分钟，就是历史上 343/1053 条被判
          already_triggered 的原因。
      · 没有 claim_ts（三引线 on_entry=False / EMA拒绝）→ 决策 = 那根 K
        的收盘 = bar_ts + 该序列周期。

    这样三引线得到的结果与原来的 `bar_index + 1` 等价（实测 0% 错位），
    而倒V/EMA 回到正确的时点。
    """
    ts = _ts_list(bars)
    if not ts:
        return 0
    # ★ cut 的算法与 `_decision_cut()` **同源**（2026-12-03 抽出来），
    #   这样「第一个可成交下标」与「挂单生效时刻」不可能各算一份。
    cut = _decision_cut(plan)
    return bisect.bisect_left(ts, cut)


def settle(bars, plan, horizon=12):
    """按生产口径结算一个计划，返回净 R（含手续费折 R）。

    ⚠ 入场起点由 `_start_index()` 按**时间戳**定位，不用 `plan.bar_index`
    —— 原因见那个函数的 docstring（跨时钟索引会让结果整体失真）。
    """
    entry = float(plan.order_price)
    stop = float(plan.stop_price)
    target = float(plan.target_price)
    up = str(plan.direction).upper() != "DOWN"
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    is_stop = str(plan.order_type).upper().endswith("STOP")
    # ★★ 2026-11-29（二修）：费种必须跟 `order_type` 走。
    #   这里原来写死 "LIMIT"，而上一行注释已经写明「换成 STOP 入场的形态
    #   （倒V / EMA拒绝）实际是 0.0010，写死会系统性低估成本」——
    #   注释描述了要做的修复，代码没做。倒V/EMA 都是 STOP 入场。
    _fee = _B.fee_r(entry, risk, plan.order_type, "MARKET")
    filled = False
    start = _start_index(bars, plan)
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


def _decision_cut(plan):
    """决策时刻（ms）：挂单从这一刻起生效。

    · 有 `claim_ts`（倒V：声明在那根 5m 自己的收盘）→ 决策 = claim_ts，
      执行网格是 5m，所以 cut = claim_ts + 5m。
      ★ 这里**不能**用 bar_ts + 15m：倒V 的 bar_ts 是包含信号的那根 15m
        的起点，等它收盘要多等 10 分钟，就是历史上 343/1053 条被判
        already_triggered 的原因。
    · 没有 claim_ts（三引线 on_entry=False / EMA拒绝）→ 决策 = 那根 K
      的收盘 = bar_ts + 该序列周期。

    `_start_index()` 与本函数**同源**：两者算的是同一个 cut，
    所以「第一个可成交的下标」和「挂单生效时刻」永远对得上。
    """
    claim_ts = int(getattr(plan, "claim_ts", 0) or 0)
    if claim_ts > 0:
        return claim_ts + P._space_ms("5m")      # 5m 执行网格
    space = str(getattr(plan, "bar_space", "15m") or "15m")
    return int(plan.bar_ts) + P._space_ms(space)


def settle_production(bars, plan, pending_ms=None, hold_cap=None):
    """按**生产出场语义**结算一个计划，返回净 R（含手续费折 R）。

    ★★ 为什么必须有这个函数（2026-12-03）

      `settle()` 的 `horizon=12` 是「**整笔交易**最多 13 根」。而生产是：

        · 挂单有效期 `PendingParams.horizon_min = 90` **分钟**
          （`pending_plan.py:316`；与网格周期无关，5m 路径 18 根、
           15m 路径 6 根，都不是 12 根）
        · 成交之后**没有任何时间闸**：`max_hold_bars` 已按用户裁决删除
          （`pending_plan.py:317-324`：「不设持仓时间闸」），只认止损/止盈

      把这两件事混成一个 `horizon`，后果不是"少了几根"，而是**口径错**：
      1 小时视野的数被当成「生产期望」引用，符号都可能翻。

      实测（117 天，倒V 两向合并）：
          `settle()`  1 小时视野        −0.101 R/笔  CI [−0.158, −0.045]
          生产状态机（bt_zero_decomp）  +0.036 R/笔  CI [−0.116, +0.188]
      工具自己那行并排就写着「与生产口径差 +0.137 R/笔，
      正=生产更好，说明 1h 截断在砍赢家」。

    ★ 为什么**不改** `settle()`：仓库里多份报告的数字是按它的口径写的，
      `docs/REPORT-三形态-口径对账.md` 把它记成「事故三」，并明确
      「−0.048 / −0.073 / −0.028 是 1 小时视野期望，不是生产期望」。
      静默改掉会让那些数变成来源不明。要生产期望，用本函数。

    Args:
        pending_ms: 挂单有效期。默认取生产的 `PendingParams.horizon_min`。
        hold_cap: 持仓扫描的工程上限（根）；`None` = 直到样本末尾。
            只用于**性能**，不参与判定 —— 到末尾还没出场返回 ``None``
            （= 未平仓），与 `bt_zero_decomp` 的 `未平仓:holding` 同口径。

    Returns:
        净 R；`None` 表示「没成交」或「到样本末仍未出场」。
    """
    entry = float(plan.order_price)
    stop = float(plan.stop_price)
    target = float(plan.target_price)
    up = str(plan.direction).upper() != "DOWN"
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    is_stop = str(plan.order_type).upper().endswith("STOP")
    _fee = _B.fee_r(entry, risk, plan.order_type, "MARKET")
    start = _start_index(bars, plan)
    if start >= len(bars):
        return None
    _pend = int(pending_ms) if pending_ms is not None else int(
        getattr(_PARAMS, "horizon_min", 90) or 90) * 60_000
    expire_ms = int(_decision_cut(plan)) + _pend
    last_j = len(bars) - 1 if hold_cap is None else \
        min(len(bars) - 1, start + int(hold_cap))

    filled = False
    for j in range(start, last_j + 1):
        b = bars[j]
        if not filled:
            # ★ 挂单有效期：只约束「还没成交」这一段，成交后不再看时间。
            if int(b.ts) >= expire_ms:
                return None
            hit = ((b.h >= entry) if up else (b.l <= entry)) if is_stop \
                else ((b.l <= entry) if up else (b.h >= entry))
            if not hit:
                continue
            filled = True
        # ★ 成交后**只认止损/止盈**；同一根内止损优先 = 保守假设。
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
    # 到扫描末尾仍未出场 = 未平仓，**不冒充一个收益率**
    return None


def sides(kind):
    """返回 ``[(direction, 标签)]``，标签按**该形态自己的基准方向**定，不写死。

    ★★ 2026-12-03：这里踩过坑。两个工具（`bt_window_inside` /
      `bt_window_exempt`，都是我写的）都写死了

          ((P.UP, "镜像版"), (P.DOWN, "基准版"))

      这对 EMA拒绝（`PATTERN_SPEC` 基准方向 = DOWN）恰好是对的，
      但倒V 与三引线的基准方向是 **UP** —— 于是「基准版」这一行
      打印的其实是镜像，「镜像版」打印的才是基准。

      后果不是显示问题：标签一反，「做多亏、做空赚」会被读成
      「镜像亏、基准赚」，进而把"方向性亏损"误判成"形态无效"。
      本项目已经有过一次同类事故（`HORIZON-1`：同一字段两个语义）。
      所以这里**只从 PATTERN_SPEC 取基准方向**，一处定义。
    """
    base = P.PATTERN_SPEC[kind]["direction"]
    mirror = P.DOWN if base == P.UP else P.UP
    return [(base, "基准版"), (mirror, "镜像版")]


def scan(bars, ctx, direction, kind=None, params=None, settle_fn=None):
    """扫全序列。★ 探测器返回**单个** `Optional[Plan]`（不是列表），
    第一个参数是"以第 i 根为最后一根"的下标语义。

    `kind` / `params` 可覆盖（默认取模块级 `KIND` / `_PARAMS`）——
    其它工具（如 `bt_lev_ab` 改杠杆）必须**复用这个循环**，
    不许自己再写一份：同一判定两个来源是本项目反复吃亏的老毛病。
    """
    kind = KIND if kind is None else kind
    params = _PARAMS if params is None else params
    det = P.DETECTORS[kind]
    _settle = settle if settle_fn is None else settle_fn
    out = []
    for i in range(1, len(bars)):
        plan, why = det(i, ctx, params, direction)
        if plan is None:
            continue
        r = _settle(bars, plan)
        if r is not None:
            # ★ 2026-12-07：把这一笔的**手续费（折 R）**一起带出来。
            #   结算函数返回的是净 R，报告里要看「毛期望 / 净期望」两列时，
            #   毛 = 净 + fee。以前拿不到 fee 就只能报净，于是「这是策略不行
            #   还是费太贵」分不清 —— 而那正是 T148 / 跌破支撑第二轮里
            #   最容易被误读的一格。
            #   fee 的口径与 `settle`/`settle_production` **同一个函数**
            #   （`bt_params.fee_r`），不另算一遍，否则两处一漂就对不上。
            out.append({"r": r, "ts": int(bars[i].ts),
                        "fee": _B.fee_r(float(plan.order_price),
                                        abs(float(plan.order_price)
                                            - float(plan.stop_price)),
                                        plan.order_type, "MARKET")})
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

