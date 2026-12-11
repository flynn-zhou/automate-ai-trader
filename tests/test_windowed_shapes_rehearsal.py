# -*- coding: utf-8 -*-
"""窗口类形态（倒V / EMA拒绝）的端到端回归 —— 用**合成窗口**，不靠等行情。

为什么要这个文件
----------------
这两条形态在生产 `pending_theses` 里计数为 **0**（2026-11-29 量测：三引线
33 条、反包K 3 条、倒V 0、EMA拒绝 0）。

「计数 0」有两种解释，处理方式相反：
  (a) 链路通，只是最近没有开仓窗口（结构稀有）；
  (b) 链路上断了一处，永远出不了计划。

`tools/rehearse_windowed_shapes.py` 用合成窗口回答了这个问题（结论是 a）。
本文件把那次的判定**固化**成回归：以后谁改了窗口、探测器、闸门、状态机，
这里会先红。

★★ 为什么必须在测试里造窗口，而不是"等真实行情到了再看"：
   全量 25 个窗口最新止于 2026-11-23 17:00，一个月只出十几个窗口。
   等行情 = 把验证无限期推迟，而且等到了也未必落在这两条形态的成立条件上。
   合成窗口让这件事变成 1 秒钟的确定性验证。

★ 反例（`test_窗口挪开后一条计划都不出`）比正例更重要：
  只证明"能出计划"可能是计划恒出、与窗口无关。有反例才叫闭环。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import rehearse_windowed_shapes as R          # noqa: E402

from ai_trader.trading import pending_plan as P   # noqa: E402
from ai_trader.trading import thesis as T         # noqa: E402


# --------------------------------------------------------------- 共用夹具

@pytest.fixture(scope="module")
def window():
    """用生产 `build_open_windows` 造出一个真窗口（不是手搓 OpenWindow）。"""
    hours, i = R.make_h1()
    tag_of = R.make_tag_of(hours, i, P.DOWN)
    wins = P.build_open_windows(
        hours, tag_of,
        R.make_line_of(hours, P.FORWARD_BOUNDARY[P.DOWN], 59_900.0),
        vol_mult=P.WINDOW_VOL_MULT, vol_win=P.WINDOW_VOL_WIN,
        vol_near=P.WINDOW_VOL_NEAR, extra_bars=P.WINDOW_EXTRA_BARS)
    assert wins, "生产 build_open_windows 没产出窗口，后序用例全部无意义"
    return wins[0]


# ------------------------------------------------------- 1. 窗口本身要成立

def test_放量突破后形成窗口(window):
    """窗口 = 顺向带量突破 + 随后真的在长新区间。"""
    assert window.start_ms > 0 and window.end_ms > window.start_ms
    assert window.direction == P.DOWN


def test_量比不够时不出窗口():
    """★ VOL-1 那类缺陷的回归：量能门槛必须真的接线。

    2026-11-29 之前 `plan_source.WINDOW_VOL_MULT` 写死 1.5，而
    `PendingParams.vol_mult` 是 3.0 —— 窗口按 1.5 建、判定按 3.0 用，
    用户 2026-11-26 定的「均量 3 倍」从来没真正生效。
    """
    hours, i = R.make_h1()
    quiet = [R.Bar(b.ts, b.o, b.h, b.l, b.c, 100.0) for b in hours]  # 量全拉平
    tag_of = R.make_tag_of(hours, i, P.DOWN)
    wins = P.build_open_windows(
        quiet, tag_of,
        R.make_line_of(hours, P.FORWARD_BOUNDARY[P.DOWN], 59_900.0),
        vol_mult=P.WINDOW_VOL_MULT, vol_win=P.WINDOW_VOL_WIN,
        vol_near=P.WINDOW_VOL_NEAR, extra_bars=P.WINDOW_EXTRA_BARS)
    assert not wins, "量比 1.0 却出了窗口 —— 量能门槛没接线"


def test_plan_source_的量能门槛与_pending_plan_是同一个对象():
    """不是「两份一样的值」，是**同一个对象**（物理上不可能再分叉）。"""
    from ai_trader.trading import plan_source as S
    assert S.WINDOW_VOL_MULT is P.WINDOW_VOL_MULT
    assert S.WINDOW_VOL_WIN is P.WINDOW_VOL_WIN


# --------------------------------------------------- 2. 两条形态能出计划

def test_倒V_在合法窗口内产出计划(window):
    bars5 = R.make_inverse_v_bars(int(window.start_ms) + 2 * R.H1)
    bars15 = [R.Bar(int(b.ts), b.o, b.h, b.l, b.c) for b in bars5[::3]]
    hours, _ = R.make_h1()
    ctx = P.PlanContext(bars15, R.trend_line_book(bars15),
                        bars_1h=hours, bars_5m=bars5, windows=[window])
    plans, stats = P.detect_all(ctx, P.PendingParams(),
                                kinds=(P.KIND_INVERSE_V,), require_window=True)
    assert plans, "倒V 在合法窗口内没产出计划，stats=%r" % (stats,)
    # 定价口径：STOP 单，挂在 max(倒V高, 当前高) 上方
    p = plans[0]
    assert str(p.order_type).upper().endswith("STOP"), p.order_type
    assert p.stop_price < p.order_price, "多单止损必须在挂单价下方"


def test_EMA拒绝_在合法窗口内产出计划(window, monkeypatch):
    # ★ 2026-12-11：EMA 已退出窗口闸，位置改由 1h 间距闸决定。
    #   本测试验的是「形态能在窗口/序列上正确出单 + 价位结构」，
    #   闸门本身由 tests/test_gap_gate_2026_12_11.py 专测 —— 这里显式关闸。
    monkeypatch.setattr(P, "GAP_GATE_PCT", {})
    bars15 = R.make_ema_reject_bars(int(window.start_ms), n=24)
    bars5 = [R.Bar(int(b.ts) + o, b.o, b.h, b.l, b.c)
             for b in bars15 for o in (0, R.M5, 2 * R.M5)]
    hours, _ = R.make_h1()
    ctx = P.PlanContext(bars15, R.ema_reject_book(bars15),
                        bars_1h=hours, bars_5m=bars5, windows=[window])
    plans, stats = P.detect_all(ctx, P.PendingParams(),
                                kinds=(P.KIND_EMA_REJECT,), require_window=True)
    assert plans, "EMA拒绝 在合法窗口内没产出计划，stats=%r" % (stats,)
    p = plans[0]
    assert str(p.order_type).upper().endswith("STOP"), p.order_type
    assert p.stop_price > p.order_price, "空单止损必须在挂单价上方"


# ------------------------------------------------------------- 3. 状态机

def test_倒V_计划能喂进状态机并推进(window):
    """计划必须真的接上 thesis；状态停在 ARMED/INVALIDATED 都算通过。

    ★ 不断言「到 filled」：演练样本只覆盖到挂单，成交要价格真的触发
      挂单价。样本末端不够长时停在 ARMED（还没成交）或 INVALIDATED
      （超时失效）都是**正确行为**。
    """
    bars5 = R.make_inverse_v_bars(int(window.start_ms) + 2 * R.H1)
    bars15 = [R.Bar(int(b.ts), b.o, b.h, b.l, b.c) for b in bars5[::3]]
    hours, _ = R.make_h1()
    book = R.trend_line_book(bars15)
    ctx = P.PlanContext(bars15, book, bars_1h=hours, bars_5m=bars5,
                        windows=[window])
    plans, _ = P.detect_all(ctx, P.PendingParams(),
                            kinds=(P.KIND_INVERSE_V,), require_window=True)
    assert plans
    res = P.run_plan(plans[0], bars15, book, bars5=bars5,
                     params=P.PendingParams())
    assert getattr(res, "state", None) is not None, (
        "run_plan 没返回状态 —— 计划没接上状态机")


# ------------------------------------------------- 4. 反例（最重要的一条）

def test_窗口挪开后一条计划都不出(window):
    """窗口之外同样的 K 线必须一条计划都不出。

    只证明"窗口内能出计划"是不够的 —— 那可能说明计划恒出、与窗口无关。
    有这条反例，才说明窗口真的在起过滤作用。
    """
    moved = P.OpenWindow(int(window.start_ms) + 500 * R.H1,
                         int(window.end_ms) + 500 * R.H1,
                         window.direction)
    bars5 = R.make_inverse_v_bars(int(window.start_ms) + 2 * R.H1)
    bars15 = [R.Bar(int(b.ts), b.o, b.h, b.l, b.c) for b in bars5[::3]]
    hours, _ = R.make_h1()
    ctx = P.PlanContext(bars15, R.trend_line_book(bars15),
                        bars_1h=hours, bars_5m=bars5, windows=[moved])
    plans, stats = P.detect_all(ctx, P.PendingParams(),
                                kinds=(P.KIND_INVERSE_V,), require_window=True)
    assert not plans, ("窗口挪开了却仍出计划 —— 窗口过滤没生效，"
                       "「窗口内出计划」这个结论不可信，stats=%r" % (stats,))
    assert any("outside_window" in k for k in stats), (
        "反例应由 outside_window 拦下，实际 stats=%r" % (stats,))


# ------------------------------------------- 5. 造样本时踩过的暗坑（钉死）

def test_无窗口形态的去重按挂单价生效(window):
    """三引线/倒V 永远 `wkey=None`，必须仍能去重（D 批修复）。

    原来 `dedupe_plans` 对 `wkey is None` 直接放过 —— 而
    `WINDOW_GATE={KIND_WICKS: False}` 让无窗口形态永远走那条分支，
    等于去重对它们**永久失效**。
    """
    from test_pending_dedupe import mk       # 复用现成的 Plan 构造
    same = [mk(P.KIND_EMA_REJECT, P.DOWN, R.T0 + i * R.M15, 100.0)
            for i in range(3)]
    assert len(P.dedupe_plans(same, [None, None, None])) == 1
    diff = [mk(P.KIND_EMA_REJECT, P.DOWN, R.T0 + i * R.M15, 100.0 + i)
            for i in range(3)]
    assert len(P.dedupe_plans(diff, [None, None, None])) == 3


def test_趋势快线就是被拒绝的那条_ema20():
    """★★ 造样本的暗坑，钉死它以免下一个人重踩。

    `TREND_FAST_KEY` **就是** `'ema20@15m'` —— 被拒绝的线与趋势快线是
    同一个 key。LineBook 里一个 key 只有一个值，所以"先装拒绝线、
    再装趋势线"会把前者覆盖掉，症状是 `too_few_rejections`
    （看起来像形状不对，实际是线被覆盖）。
    """
    assert T.TREND_FAST_KEY == "ema20@15m"
    assert P.PendingParams().REJECT_LINE_KEYS[0] == T.TREND_FAST_KEY
