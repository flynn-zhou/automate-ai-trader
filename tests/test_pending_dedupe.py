# -*- coding: utf-8 -*-
"""去重：同一窗口内、同形态同方向只保留第一条。

★ 这条规则的来历（实测，HANDOFF §23.19）：
  2026-08-04 那个窗口里「上涨EMA拒绝」连续出了 5 条，挂单价全是 64397.7。
  形态在连续几根上都成立，探测器就会连续出单 —— 实盘等于 5 倍仓位，
  统计上等于同一个 Setup 被数了 5 次。

★ 以及一个**必须靠测试盯住**的坑：
  记录窗口键必须发生在「判窗口的同一个地方」，不许事后用 `plan.bar_ts`
  反推 —— 实测 `plan.bar_ts` 与判窗口用的收盘时刻差一个周期，
  反推会让窗口边缘那条落到别的窗口，去重就漏了。
  外部表现是「UP 窗口 5 段，却出了 6 条上涨倒V」。
"""
import os
import sys
from dataclasses import dataclass

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ai_trader.trading import pending_plan as P    # noqa: E402
from ai_trader.trading import thesis as T          # noqa: E402

HOUR = 3_600_000
M15 = 900_000
T0 = 1_700_000_000_000 - (1_700_000_000_000 % HOUR)


def mk(kind, direction, bar_ts, price=100.0):
    return P.Plan(kind=kind, direction=direction,
                  order_type=T.ORDER_STOP, bar_index=0, bar_ts=bar_ts,
                  order_price=price, stop_price=price - 1,
                  target_price=price + 2)


# ---------------------------------------------------------------- 单元

def test_one_plan_per_kind_direction_window():
    """同窗口同形态同方向 3 条 → 只留第一条。"""
    plans = [mk(P.KIND_EMA_REJECT, P.DOWN, T0 + i * M15, 100.0 + i) for i in range(3)]
    keys = [(T0, T0 + 6 * HOUR)] * 3
    got = P.dedupe_plans(plans, keys)
    assert len(got) == 1
    assert got[0].bar_ts == T0, "必须留**第一条**（最早的），不是最后一条"


def test_different_windows_are_kept():
    """不同窗口各留一条。"""
    plans = [mk(P.KIND_EMA_REJECT, P.DOWN, T0 + i * 10 * HOUR) for i in range(3)]
    keys = [(T0 + i * 10 * HOUR, T0 + (i + 1) * 10 * HOUR) for i in range(3)]
    got = P.dedupe_plans(plans, keys)
    assert len(got) == 3


def test_different_kinds_are_kept():
    """同一窗口里不同形态各自留一条（它们是不同的交易逻辑）。"""
    plans = [mk(k, P.UP, T0 + i * M15) for i, k in enumerate(P.KINDS)]
    keys = [(T0, T0 + 6 * HOUR)] * 3
    got = P.dedupe_plans(plans, keys)
    assert len(got) == 3


def test_opposite_directions_are_kept():
    """同窗口里方向相反的两条都留（虽然生产上不该出现，去重不管这事）。"""
    plans = [mk(P.KIND_EMA_REJECT, P.DOWN, T0), mk(P.KIND_EMA_REJECT, P.UP, T0 + M15)]
    keys = [(T0, T0 + 6 * HOUR)] * 2
    assert len(P.dedupe_plans(plans, keys)) == 2


def test_plans_outside_any_window_are_still_deduped_by_price():
    """★★ 2026-11-29（D 批）行为变更：无窗口时按**挂单价**去重。

    原来这里是 `test_plans_outside_any_window_are_not_deduped`，
    断言「窗口键 None → 不去重」。理由是「丢了会表现成少了几条」。

    但 `WINDOW_GATE = {KIND_WICKS: False}` 让三引线**永远** `wkey=None`
    —— 于是那条断言的真实效果是：`dedupe_plans` 对三引线这条形态
    **永久失效**。而三引线正是「形态在连续几根上都成立、探测器连续
    出单」的那一类（2026-08-04 实测：同一套设置挂了 5 倍的仓，
    挂单价全部是 64397.7）。

    现在改成：无窗口时用**挂单价完全相同**做结构键 —— 二值判据，
    不发明任何容差阈值。担心的「静默丢计划」用留痕解决，
    见 `test_deduped_duplicates_are_counted_not_silently_dropped`。
    """
    # 同价 = 同一套设置被数了多次 → 只留第一条
    same = [mk(P.KIND_EMA_REJECT, P.DOWN, T0 + i * M15, 100.0) for i in range(3)]
    got = P.dedupe_plans(same, [None, None, None])
    assert len(got) == 1, "同价的三条是同一套设置，必须只留一条"
    assert got[0].bar_ts == T0, "留最早那条"

    # 不同价 = 不同的挂单设置 → 都要留（不能一刀切全去重）
    diff = [mk(P.KIND_EMA_REJECT, P.DOWN, T0 + i * M15, 100.0 + i)
            for i in range(3)]
    got2 = P.dedupe_plans(diff, [None, None, None])
    assert len(got2) == 3, (
        "挂单价不同的三条是不同的设置，不该被合并成一条：%r"
        % ([p.order_price for p in got2],))


def test_disabled_returns_everything():
    plans = [mk(P.KIND_EMA_REJECT, P.DOWN, T0 + i * M15) for i in range(3)]
    keys = [(T0, T0 + 6 * HOUR)] * 3
    assert len(P.dedupe_plans(plans, keys, one_per_window=False)) == 3


def test_length_mismatch_fails_loudly():
    """长度不一致必须硬报错 —— 对齐错了会静默丢计划。"""
    plans = [mk(P.KIND_EMA_REJECT, P.DOWN, T0)]
    with pytest.raises(ValueError, match="window_keys"):
        P.dedupe_plans(plans, [])


# ---------------------------------------------------------------- 集成

def _ctx_with_window(n_bars, window_bars):
    """造 n_bars 根 15m；窗口覆盖 [T0, T0+window_bars*M15)。

    ★ 右端不包含：bar 0 的**收盘**是 T0+M15，所以 window_bars=6
      恰好覆盖 bar 0..4 的收盘（5 根候选）。
    """
    @dataclass
    class B:
        ts: int
        o: float
        h: float
        l: float
        c: float
        v: float

    bars = [B(ts=T0 + i * M15, o=100.0, h=101.0, l=99.0, c=100.0, v=1.0)
            for i in range(n_bars)]
    win = P.OpenWindow(T0, T0 + window_bars * M15, P.DOWN)
    ctx = P.PlanContext(bars15=bars, book=None, windows=[win])
    return ctx, bars


def test_detect_all_dedupes_repeated_signals_in_one_window(monkeypatch):
    """★ 集成：探测器每根都出单，但同一窗口只许返回 1 条。

    这条同时盯住「窗口键必须在判窗口处记录」那个坑：
    用假的探测器返回 bar_ts = 序列里的 ts（不是收盘时刻），
    如果实现改成事后用 bar_ts 反推窗口，这里就会算出 2 条而不是 1 条。
    """
    monkeypatch.setattr(P, "GAP_GATE_PCT", {})   # ★ 间距闸与本文无关，显式关掉
    monkeypatch.setattr(P, "GAP_GATE_PCT", {})   # ★ 间距闸与本文无关，显式关掉
    # ★ 2026-12-11：EMA 已退出生产窗口闸；本文件验的是「窗口键 + 去重」，
    #   显式挂回闸，避免依赖生产当前配置。
    monkeypatch.setitem(P.WINDOW_GATE, P.KIND_EMA_REJECT, True)
    ctx, bars = _ctx_with_window(n_bars=8, window_bars=6)

    def always(i, ctx_, params, direction):
        return mk(P.KIND_EMA_REJECT, direction, int(bars[i].ts)), "ok"

    monkeypatch.setitem(P.DETECTORS, P.KIND_EMA_REJECT, always)
    # 只跑基准版（KIND_WICKS 基准方向 UP，背景 DOWN）；关镜像免得翻倍
    plans, stats = P.detect_all(ctx, kinds=(P.KIND_EMA_REJECT,),
                                require_window=True, include_mirror=False)
    # ★★ 2026-12-08：5 → 6。窗口末端改成闭区间后，收盘时刻恰好等于
    #   `end_ms` 的那根（i=5，收盘 = T0+90m）也算在窗口内了 —— 它本来就是
    #   这个窗口里的最后一根，旧口径是 off-by-one 把它漏掉了
    #   （见 `OpenWindow.contains` 的 A1 注释）。去重结论不变。
    assert len(plans) == 1, "同窗口里 6 根都出单，去重后应只剩 1 条"
    assert stats.get("%s:ok" % P._variant_name(P.KIND_EMA_REJECT, P.DOWN)) == 6, (
        "stats 必须记**去重前**的 6 次；禁止静默过滤")


def test_detect_all_dedupe_can_be_turned_off(monkeypatch):
    """关掉去重 → 6 条全在（用于对比测量，也证明去重真的是它干的）。

    ★ 2026-12-08：5 → 6，同上面那条 —— 窗口末端闭区间多含一根。
    """
    monkeypatch.setattr(P, "GAP_GATE_PCT", {})   # ★ 间距闸与本文无关，显式关掉
    monkeypatch.setattr(P, "GAP_GATE_PCT", {})   # ★ 间距闸与本文无关，显式关掉
    # ★ 2026-12-11：EMA 已退出生产窗口闸；本文件验的是「窗口键 + 去重」，
    #   显式挂回闸，避免依赖生产当前配置。
    monkeypatch.setitem(P.WINDOW_GATE, P.KIND_EMA_REJECT, True)
    ctx, bars = _ctx_with_window(n_bars=8, window_bars=6)

    def always(i, ctx_, params, direction):
        return mk(P.KIND_EMA_REJECT, direction, int(bars[i].ts)), "ok"

    monkeypatch.setitem(P.DETECTORS, P.KIND_EMA_REJECT, always)
    plans, _ = P.detect_all(ctx, kinds=(P.KIND_EMA_REJECT,), require_window=True,
                            include_mirror=False, dedupe=False)
    assert len(plans) == 6

# ---------------------------------------------------------------- 闸门开关
#
# ★ 2026-11-17：第③道闸（`guard_preconditions`）接进了 `_build` 的
#   生产路径。本文件测的是**形状 / 价位 / 时钟 / 家族**，
#   背景线（ema20@30m）在这些夹具里没有意义，也不该伪造一条来凑。
#   所以这里把闸关掉；闸本身的测试在
#   `tests/test_pending_gate.py`。
@dataclass(frozen=True)
class _NoGuardParams(P.PendingParams):
    apply_guard: bool = False


@pytest.fixture(autouse=True)
def _shapes_only(monkeypatch):
    monkeypatch.setattr(P, "PendingParams", _NoGuardParams)
    monkeypatch.setattr(P, "PendingParams", _NoGuardParams)
    yield