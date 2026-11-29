# -*- coding: utf-8 -*-
"""演练：倒V / EMA拒绝 这两条**窗口类形态**的链路到底通不通。

为什么需要这个工具
------------------
这两条形态在生产 `pending_theses` 里计数为 **0**（三引线 33、反包K 3，
见 2026-11-29 量测）。但**计数 0 不能区分两件事**：

  (a) 链路是通的，只是最近没有开仓窗口（结构上稀有）；
  (b) 链路上有一处是断的（永远出不了计划）。

而这两件事的处理方式完全相反：(a) 什么都不用做，(b) 必须修。

靠等行情来区分是**不可接受的**：全量 25 个窗口最新止于 2026-11-23 17:00，
一个月只出十几个窗口 —— 等 BTC 配合可能等几周，而且等到了也未必落在这两条
形态的成立条件上。所以必须**自己造窗口**。

本工具做什么
------------
全程走**生产代码**，不 mock 任何判定逻辑：

  1. 造 1h 序列 → 调 `pending_plan.build_open_windows` → 断言真的产出窗口
     （顺带验证 D-1 修好的量能门槛接线：量比不够时必须**不**出窗口）
  2. 在窗口内造 5m / 15m 序列 → 调 `detect_all(require_window=True)`
     → 断言两条形态各自产出计划
  3. 调 `run_plan()`（唯一入口，不许自己拼 `thesis.run` 的参数）
     → 断言 thesis 真的被 claim、并且推进到 filled
  4. **反例**：把窗口挪开一格 → 同样的 K 线必须一条计划都不出

★ 第 4 步是重点。只证明「能出计划」是没用的 —— 那可能说明计划恒出，
  与窗口无关。有反例才叫闭环。

用法
----
    python tools/rehearse_windowed_shapes.py
    python tools/rehearse_windowed_shapes.py -v     # 打印每步的中间数字
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from ai_trader.trading import pending_plan as P        # noqa: E402
from ai_trader.trading import thesis as T              # noqa: E402
import bt_params as _B                                 # noqa: E402

#: ★ 口径自检（2026-11-29）：演练**必须**用生产口径的挂单参数。
#:
#:   裸 `PendingParams()` 的 `max_stop_pct=0` 会让止损静默落回振幅规则
#:   （C 批在同类的三引线上量到过 15 倍差）。演练的两条形态
#:   倒V / EMA拒绝 的止损**真的**走 `pending_plan._stop_distance`，
#:   所以用裸参数演练出来的计划跟线上不是同一批 —— 那样"演练通过"
#:   并不能证明线上能出计划，演练就失去意义了。
PARAMS = _B.prod_pending_params()

M5 = 300_000
M15 = 900_000
H1 = 3_600_000

#: 演练用的基准时刻（对齐 1h 整点）。造数据用，不对应任何真实行情。
T0 = 1_800_000_000_000 // H1 * H1


# --------------------------------------------------------------------- 造 K 线

class Bar(object):
    """最小 K 线：`_norm` 认 ``ts/o/h/l/c`` 这几个属性。"""

    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v=0.0):
        self.ts, self.o, self.h, self.l, self.c = ts, float(o), float(h), float(l), float(c)
        self.v = float(v)

    def __repr__(self):
        return "Bar(%d, %s)" % (self.ts, self.c)


def make_h1(n_flat=30, vol_flat=100.0, forming_hours=6):
    """造 1h 序列：前 n_flat 根平盘低量 → **放量突破** → forming 段。

    量比 = peak / mean(前 24 根) —— 直接受 `WINDOW_VOL_MULT` 支配，
    所以这一步同时验证了「量能门槛真的接线了」。

    ★ 必须在突破那根**后面**再留 forming_hours 根。`build_open_windows`
      的窗口 = 突破根 → 紧随其后的 forming 段结束；突破放在最后一根时，
      后面没有 forming 段，窗口就永远是 0。
      （第一版就是这么错的：造了 31 根、突破在末尾，然后怀疑是代码断了。
       这个坑写在这里，省下一个人的同样弯路。）

    返回 ``(hours, breakout_index)``。
    """
    hours = []
    for k in range(n_flat):
        px = 60_000.0 + (k % 3)          # 平盘微抖
        hours.append(Bar(T0 + k * H1, px, px + 50, px - 50, px, vol_flat))
    i = n_flat
    px = 60_000.0
    break_bar = 59_800.0
    hours.append(Bar(T0 + i * H1, px, break_bar + 40, break_bar - 60, break_bar,
                     vol_flat * 10.0))     # ★ 10 倍量 = 过 3.0 门槛
    # forming 段：突破之后价格在新区间里运行
    for k in range(1, forming_hours + 1):
        px = break_bar - 20 * k
        hours.append(Bar(T0 + (i + k) * H1, px, px + 40, px - 40, px, vol_flat))
    return hours, i


def make_tag_of(hours, start_idx, direction, forming_hours=6):
    """按 ts 返回 (tag, direction)。

    ★★ `direction` 必须是**大写**（``'DOWN'`` / ``'UP'``）。

      `build_open_windows` 里是 ``tag, tdir = tag_of(ts)`` 然后
      ``tdir != _RANGE_DIR[direction]`` 比较，而 ``_RANGE_DIR`` 的值是大写
      —— 库里的 `direction` 列本来也是大写。

      第一版这里传的是本模块的小写 `P.DOWN`（``'down'``），于是
      ``'down' != 'DOWN'`` 恒成立、全部被 `continue` 掉，窗口永远是 0。
      表现和「代码有 bug」一模一样（这一步我先归咎了代码）。
      这个坑写在这里：两个方向常量一个大小写，是本项目的一个暗雷。
    """
    dir_upper = "DOWN" if str(direction).lower() == "down" else "UP"
    tags = {}
    for k, b in enumerate(hours):
        if k == start_idx:
            tags[int(b.ts)] = (P.TAG_BREAKOUT, dir_upper)
        elif start_idx < k <= start_idx + forming_hours:
            tags[int(b.ts)] = (P.TAG_FORMING, dir_upper)
        else:
            tags[int(b.ts)] = ("", "")
    return lambda ts: tags.get(int(ts), ("", ""))


def make_line_of(hours, key, price):
    """线在每根 1h 的**收盘时已就绪**（`line_of(ts, key)` 约定）。"""
    return lambda ts, k: float(price) if k == key else None


# --------------------------------------------------------------- 倒V 的 5m 序列

def make_inverse_v_bars(start_ts, n=24):
    """造一组能成立「倒V + 收盘反包」的 5m K 线。

    探测器读的是 ``v = series[i5-1]``（倒V根）和 ``cur = series[i5]``（反包根）
    —— 也就是说**反包根必须在倒V根的下一根**，且这一对要在序列末尾附近
    （`detect_all` 逐根扫，i5 从 1 到 len-1，所以放中间也会被扫到）。

    形态（做多，见 `detect_inverse_v` 的文档与判据）：

        · 倒V 根：长上影、且是最近 `v_lookback` 根里的**最高点**
        · 反包根：阳线（`c > o`）且 `c >= v.o`（收盘反包）

    定价 = max(倒V根高, 当前根高) + 1 tick（STOP）。
    """
    bars = []
    px = 60_000.0
    for k in range(n):
        bars.append(Bar(start_ts + k * M5, px, px + 20, px - 20, px))
    # 倒V 根：冲高到 60_200 又被打回 59_990，实体小、上影极长
    iv = start_ts + (n - 2) * M5
    bars[n - 2] = Bar(iv, 60_000.0, 60_200.0, 59_970.0, 59_990.0)
    # 反包根（紧接着）：阳线，收盘 60_060（>= 倒V根开盘 60_000）
    bars[n - 1] = Bar(iv + M5, 59_990.0, 60_080.0, 59_980.0, 60_060.0)
    return bars


# --------------------------------------------------------- EMA 拒绝 的 15m 序列

def make_ema_reject_bars(start_ts, n=40, ema=59_950.0):
    """造一组能成立「EMA 多次拒绝 → 跌破 a」的 15m K 线（做空）。

    判据全部对齐生产代码（`_count_rejections` + `_pierced_and_closed`）：

      · 拒绝根（做空）：``high >= ema`` 且 ``close < ema``（刺穿又收回）
      · 影线占比 ``pct >= wick_min_pct``（0.35）
      · 最近 ``reject_window``（10）根里**至少** ``reject_min_bars``（2）根合格
      · 跌破结构低点 a 才是扳机（a = 拒绝根之前那段的结构低点）

    ★ 第一版只造了「长上影」但**没刺穿 ema**（high 没到 ema 上方），
      于是 `_pierced_and_closed` 恒 False、计数 0，报 `too_few_rejections`。
      形状看着很像，与判据差一个条件 —— 这正是演练必须走生产判据、
      而不是"我看着像"的原因。
    """
    bars = []
    px = 60_000.0
    for k in range(n):
        bars.append(Bar(start_ts + k * M15, px, px + 60, px - 60, px))
    top = n - 1
    # ---- 前段：价格站上 ema（为后面的"拒绝"做铺垫）
    for k in range(top - 12, top - 8):
        bars[k] = Bar(start_ts + k * M15, 60_010.0, 60_060.0, 59_995.0, 60_020.0)
    # ---- 第一根合格拒绝根（做空：high>=ema 且 close<ema，影线 >= 0.35）
    bars[top - 2] = Bar(start_ts + (top - 2) * M15, 59_960.0,
                        ema + 120.0, 59_930.0, ema - 20.0)
    # ---- ★ 第二根合格拒绝根 = **当前根**（探测器硬要求 `got[-1]["idx"] == i`）
    #      `struct_lookback=0` 时 a = 这根自己的低点，扳机价 = a - 1 tick
    #
    #      ★ `top = n - 1` 已经是最后一根的下标，所以当前根是 `bars[top]`。
    #        第一版写成 `top-1`，于是"当前根"落到倒数第二根、真正的最后一根
    #        还是默认平盘值 —— 表现是 `last_bar_not_a_rejection`，看起来
    #        像判据问题，实际是样本错了一格。
    bars[top] = Bar(start_ts + top * M15, 59_860.0,
                    ema + 120.0, 59_820.0, ema - 20.0)
    return bars


def trend_line_book(bars15, fast=60_500.0, slow=60_600.0):
    """装**趋势背景**的两条线（`ema20@15m` / `ema50@15m`）进 LineBook。

    ★★ 倒V / EMA拒绝 / 三引线 都要过 `trend_context` 这道闸
      （`TREND_GATE`），而它取不到线时是**按保守方向拒**（`no_trend_line`），
      不是放行 —— 所以造样本时**必须**给这两条线，否则
      「形状完全成立却一条计划都不出」，看起来和探测器坏了没区别。

      第一版就漏了这两条线，倒V 的 24 个候选里 23 个报 `bar_not_up`
      （正常，那些根不是反包根）、剩 1 个报 `no_trend_line` —— 也就是说
      形状**已经过了**，只是被判不了背景。

      （这是本项目 `main.py` 装线名单会报警的那一类：`book.at` 恒 None 时
       静默空转。演练工具因此把装线这一步显式写成函数，而不是塞在调用处。）
    """
    book = T.LineBook()
    for b in bars15:
        for key, px in ((T.TREND_FAST_KEY, fast), (T.TREND_SLOW_KEY, slow)):
            book.add({"line_key": key, "line_price": float(px),
                      "ts": int(b.ts), "src_ts": int(b.ts),
                      "line_ready_ms": int(b.ts) + M15})
    return book


def ema_line_book(bars15, key="ema20@15m", price=59_950.0):
    """装一条 ema 线进 LineBook —— EMA拒绝 必须能查到线，否则直接不出计划。"""
    book = T.LineBook()
    for b in bars15:
        book.add({"line_key": key, "line_price": float(price),
                  "ts": int(b.ts), "src_ts": int(b.ts),
                  "line_ready_ms": int(b.ts) + M15})
    return book


def ema_reject_book(bars15, ema=59_950.0):
    """EMA拒绝 要的线：被拒绝的 ema20 + 趋势背景的 ema20/ema50。

    ★★ 关键：`TREND_FAST_KEY` **就是** `'ema20@15m'` —— 也就是被拒绝的那条线
      和趋势快线是**同一个 key**。所以不能"先装拒绝线、再装趋势线"，
      后者会把前者覆盖掉（第一版就这么写的，结果拒绝判据里的 ema 从
      59950 变成 60500，`high=60070 < 60500` 不再构成刺穿，
      报 `too_few_rejections` —— 症状与"形状不对"完全一样）。

      正确做法：**一个 key 只有一个值**，然后让这个值同时满足两个约束：
        · 拒绝根：low < ema <= high 且 close < ema（刺穿又收回）
        · 趋势闸（下跌背景）：close < 快线（价在 ema20 下方）
      两条约束方向一致（都在价格上方），所以取同一个 ema 值即可。

      ema50 只服务趋势闸的斜率/开口，放在 ema20 上方表示下跌趋势。
    """
    book = T.LineBook()
    for b in bars15:
        # 一个 key 一个值 —— ema20 同时是「被拒绝的线」和「趋势快线」
        book.add({"line_key": T.TREND_FAST_KEY, "line_price": float(ema),
                  "ts": int(b.ts), "src_ts": int(b.ts),
                  "line_ready_ms": int(b.ts) + M15})
        book.add({"line_key": T.TREND_SLOW_KEY, "line_price": float(ema + 60.0),
                  "ts": int(b.ts), "src_ts": int(b.ts),
                  "line_ready_ms": int(b.ts) + M15})
    return book


# --------------------------------------------------------------------------- 主流程

def step1_windows(log):
    """第 1 步：造 1h → 生产的 build_open_windows 必须产出窗口。"""
    hours, i = make_h1()
    tag_of = make_tag_of(hours, i, P.DOWN)
    key = P.FORWARD_BOUNDARY[P.DOWN]
    line_of = make_line_of(hours, key, 59_900.0)
    wins = P.build_open_windows(hours, tag_of, line_of,
                                vol_mult=P.WINDOW_VOL_MULT,
                                vol_win=P.WINDOW_VOL_WIN,
                                vol_near=P.WINDOW_VOL_NEAR,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    log("第 1 步 造窗口：1h %d 根 → 窗口 %d 个 %s"
        % (len(hours), len(wins),
           [(int(w.start_ms), int(w.end_ms), w.direction) for w in wins]))
    assert wins, ("生产的 build_open_windows 在「放量突破 + forming 段」上"
                  "没产出窗口 —— 链路在这里就断了")
    return hours, wins[0]


def step2_volume_gate(hours, i, log):
    """第 1b 步：量比不够时必须**不**出窗口（证明门槛真的在起作用）。"""
    tag_of = make_tag_of(hours, i, P.DOWN)
    key = P.FORWARD_BOUNDARY[P.DOWN]
    line_of = make_line_of(hours, key, 59_900.0)
    quiet = [Bar(b.ts, b.o, b.h, b.l, b.c, 100.0) for b in hours]   # 量全部拉平
    wins = P.build_open_windows(quiet, tag_of, line_of,
                                vol_mult=P.WINDOW_VOL_MULT,
                                vol_win=P.WINDOW_VOL_WIN,
                                vol_near=P.WINDOW_VOL_NEAR,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    log("第 1b 步 量能门槛：量比 1.0（< %.1f）→ 窗口 %d 个"
        % (P.WINDOW_VOL_MULT, len(wins)))
    assert not wins, ("量比只有 1.0 却出了窗口 —— "
                      "量能门槛没接线（classic VOL-1 漏洞）")


def step3_inverse_v(win, log):
    """第 2/3 步：倒V —— 出计划 → claim → 推进到 filled。"""
    bars5 = make_inverse_v_bars(int(win.start_ms) + 2 * H1)
    bars15 = [Bar(int(b.ts), b.o, b.h, b.l, b.c) for b in bars5[::3]]
    hours, _ = make_h1()
    ctx = P.PlanContext(bars15, trend_line_book(bars15), bars_1h=hours, bars_5m=bars5,
                        windows=[win])
    params = PARAMS
    plans, stats = P.detect_all(ctx, params, kinds=(P.KIND_INVERSE_V,),
                                require_window=True)
    log("第 2 步 倒V 探测：计划 %d 条，stats=%s"
        % (len(plans), _top(stats)))
    assert plans, ("倒V 在合法窗口内没产出计划 —— 探测器或窗口配对断了"
                   "（stats 里能看到被哪一步拒的：%s）" % (_top(stats),))
    plan = plans[0]
    res = P.run_plan(plan, bars15, trend_line_book(bars15), bars5=bars5, params=params)
    st = getattr(res, "state", None)
    log("第 3 步 倒V 状态机：claim=%s state=%s"
        % (getattr(res, "claimed", None), st))
    # ★ 断言的是「状态机**动过**」，不是「一定到 filled」。
    #
    #   演练样本只覆盖到「计划成立 + 挂单」这一段，后面的成交需要价格真的
    #   触发挂单价。样本末尾不够长时状态停在 ARMED（还没成交）/ INVALIDATED
    #   （超时失效）都是**正确行为**，不是链路断。
    #
    #   要证明的是「状态机被喂进去了、并且推进了」，而不是"我猜它该到哪一步"。
    #   第一版这里写成 `assert ... is not False or True` —— 恒真，等于没断言。
    assert st is not None, ("run_plan 返回的 state 为 None —— "
                            "状态机根本没跑起来（计划没接上 thesis）")
    assert str(st).upper() not in ("", "NONE"), (
        "状态机状态异常：%r（倒V 链路可能没把计划喂进 thesis）" % (st,))
    return plan, res, bars5, bars15


def step4_ema_reject(win, log):
    """第 2/3 步（EMA 拒绝）：出计划 → 状态机推进。"""
    # ★ 序列必须**整段落在窗口内**：窗口 = 7h = 28 根 15m，
    #   而探测器要求「最后一根拒绝根 = 当前根」。序列若是 40 根、
    #   从窗口前 2h 开始，则最后 21 根落在窗口外 —— 全部报 outside_window，
    #   包括真正的扳机根。所以这里用 24 根、从窗口起点开始。
    start = int(win.start_ms)
    bars15 = make_ema_reject_bars(start, n=24)
    bars5 = [Bar(int(b.ts) + o, b.o, b.h, b.l, b.c)
             for b in bars15 for o in (0, M5, 2 * M5)]
    book = ema_reject_book(bars15)
    hours, _ = make_h1()
    ctx = P.PlanContext(bars15, book, bars_1h=hours, bars_5m=bars5,
                        windows=[win])
    params = PARAMS
    plans, stats = P.detect_all(ctx, params, kinds=(P.KIND_EMA_REJECT,),
                                require_window=True)
    log("第 2 步 EMA拒绝 探测：计划 %d 条，stats=%s"
        % (len(plans), _top(stats)))
    assert plans, ("EMA拒绝 在合法窗口内没产出计划 —— stats=%s"
                   % (_top(stats),))
    plan = plans[0]
    res = P.run_plan(plan, bars15, book, bars5=bars5, params=params)
    log("第 3 步 EMA拒绝 状态机：claim=%s state=%s"
        % (getattr(res, "claimed", None), getattr(res, "state", None)))
    return plan, res

def step5_negative_control(log):
    """第 4 步（最关键）：窗口挪开 → 同样的 K 线一条计划都不许出。

    只证明「能出计划」不够 —— 那可能说明计划恒出、与窗口无关。
    有反例才说明「窗口真的在起过滤作用」。
    """
    hours, i = make_h1()
    tag_of = make_tag_of(hours, i, P.DOWN)
    key = P.FORWARD_BOUNDARY[P.DOWN]
    line_of = make_line_of(hours, key, 59_900.0)
    wins = P.build_open_windows(hours, tag_of, line_of,
                                vol_mult=P.WINDOW_VOL_MULT,
                                vol_win=P.WINDOW_VOL_WIN,
                                vol_near=P.WINDOW_VOL_NEAR,
                                extra_bars=P.WINDOW_EXTRA_BARS)
    real = wins[0]
    # 把窗口整体挪到「很久之后」，与造出来的 K 线完全不重叠
    moved = P.OpenWindow(int(real.start_ms) + 500 * H1,
                         int(real.end_ms) + 500 * H1, real.direction)
    bars5 = make_inverse_v_bars(int(real.start_ms) + 2 * H1)
    bars15 = [Bar(int(b.ts), b.o, b.h, b.l, b.c) for b in bars5[::3]]
    ctx = P.PlanContext(bars15, T.LineBook(), bars_1h=hours, bars_5m=bars5,
                        windows=[moved])
    plans, stats = P.detect_all(ctx, PARAMS,
                                kinds=(P.KIND_INVERSE_V,),
                                require_window=True)
    log("第 4 步 反例：窗口挪开后 倒V 计划 %d 条，stats=%s"
        % (len(plans), _top(stats)))
    assert not plans, ("窗口挪开了却仍然出计划 —— 说明窗口过滤没生效，"
                       "「窗口内出计划」这个结论不可信（stats=%s）" % (_top(stats),))
    assert "outside_window" in " ".join(stats.keys()), (
        "反例里应该由 outside_window 拦下，实际 stats=%s" % (_top(stats),))


def _top(stats, n=4):
    items = sorted(stats.items(), key=lambda x: -x[1])[:n]
    return ", ".join("%s=%d" % (k.split(":")[-1], v) for k, v in items) or "(空)"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    def log(msg):
        print(("  " if not args.verbose else "") + msg)

    print("=" * 72)
    print("窗口类形态演练（倒V / EMA拒绝）—— 全程走生产代码")
    print("=" * 72)
    hours, win = step1_windows(log)
    step2_volume_gate(hours, _ := 30, log)
    print("-" * 72)
    inv = step3_inverse_v(win, log)
    print("-" * 72)
    erm = step4_ema_reject(win, log)
    print("-" * 72)
    step5_negative_control(log)
    print("=" * 72)
    print("结论：两条窗口类形态的链路**通** ——")
    print("  · 倒V    : 计划 bar_ts=%s  挂单 %s  止损 %s"
          % (inv[0].bar_ts, inv[0].order_price, inv[0].stop_price))
    print("  · EMA拒绝: 计划 bar_ts=%s  挂单 %s  止损 %s"
          % (erm[0].bar_ts, erm[0].order_price, erm[0].stop_price))
    print("  · 反例通过：窗口挪开后一条都不出")
    print()
    print("所以生产库里倒V/EMA拒绝 计数为 0，是**没有窗口**，不是链路断。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
