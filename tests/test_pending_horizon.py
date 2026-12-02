# -*- coding: utf-8 -*-
"""HORIZON-1（2026-12-02）：挂单存活时间闸，「同一字段两种时长」的修复。

## 缺陷

`horizon_bars` 是「挂单之后最多等几根」，但**根是哪个周期的根**取决于
挂在哪条时钟上：

    · 细周期路径（5m 挂单）  `(sb_ts - armed_at_sub_ts) // 300_000`
    · 粗周期路径（15m 挂单） `(ts - armed_bar_ts) // 900_000`

**同一个字段、同一个数字 12，得到 60 分钟和 180 分钟两个时长，差 3 倍，
而且两条都不报错。** 用户口径是「最多再等 **6 根 15m**」= **90 分钟**，
两条路径一条 60、一条 180，**全错**。

## 修法

判超期只比**时长（毫秒）**：`horizon_min × 60_000`。跟「哪条时钟」解耦。
老行（`horizon_min == 0`）退回根数，行为不变，下次重新挂单自然迁移。

★ 本文件只测 `_horizon_expired` / `_horizon_active` 这两个纯函数，
  **不在测试里重写一遍判据** —— 那只会证明测试自己算得对。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import thesis as T                   # noqa: E402

MIN = 60_000


def th(**kw):
    base = dict(thesis_id="t", kind="k", direction=T.DOWN,
                order_price=100.0, stop_price=105.0, target_price=90.0)
    base.update(kw)
    return T.Thesis(**base)


# ----------------------------------------------------------------------
# 一、同一笔预期，两条时钟必须给同一个「等多久」
# ----------------------------------------------------------------------

def test_the_same_horizon_gives_the_same_duration_on_both_clocks():
    """★ 核心：90 分钟就是 90 分钟，不管挂在 5m 还是 15m 上。

    这是整条缺陷的正脸 —— 修复前 5m 路径 12 根 = 60 分钟、
    15m 路径 12 根 = 180 分钟。
    """
    t = th(horizon_min=90)
    assert T._horizon_expired(t, 89 * MIN, 300_000) == (False, 89 * MIN)
    assert T._horizon_expired(t, 90 * MIN, 300_000) == (True, 90 * MIN)
    # 换一条时钟，结论必须**一模一样**
    assert T._horizon_expired(t, 89 * MIN, 900_000) == (False, 89 * MIN)
    assert T._horizon_expired(t, 90 * MIN, 900_000) == (True, 90 * MIN)


def test_horizon_min_wins_over_the_legacy_bar_count():
    """两个口径都在时，**分钟口径优先**（新行 `horizon_bars` 恒 0）。"""
    t = th(horizon_min=90, horizon_bars=12)
    # 12 根 5m 只有 60 分钟 —— 按旧口径早就该撤了，按新口径还没到。
    assert T._horizon_expired(t, 60 * MIN, 300_000)[0] is False


# ----------------------------------------------------------------------
# 二、老行：退回根数，行为不变（不能把历史数据判错）
# ----------------------------------------------------------------------

def test_legacy_rows_still_use_the_bar_count():
    """老行（`horizon_min=0`）保持历史行为：12 根 5m = 60 分钟撤。"""
    t = th(horizon_bars=12)
    assert T._horizon_expired(t, 11 * 300_000, 300_000)[0] is False
    assert T._horizon_expired(t, 12 * 300_000, 300_000)[0] is True
    # 15m 时钟下 12 根 = 180 分钟 —— 老语义本来就是两条路不同，
    # 这里**照实钉住**，不允许「顺手统一」把历史行改掉。
    assert T._horizon_expired(t, 12 * 900_000, 900_000)[0] is True
    assert T._horizon_expired(t, 179 * MIN, 900_000)[0] is False


def test_no_horizon_at_all_never_expires():
    """两个口径都是 0 → 不设时间闸（由失效判据兜）。"""
    t = th()
    assert T._horizon_active(t) is False
    assert T._horizon_expired(t, 10 ** 9, 300_000)[0] is False


def test_active_when_either_field_is_set():
    """★ 只看其中一个字段，老行就会**永不过期**（而那是静默的）。"""
    assert T._horizon_active(th(horizon_min=90)) is True
    assert T._horizon_active(th(horizon_bars=12)) is True
    assert T._horizon_active(th(horizon_min=0, horizon_bars=0)) is False


def test_negative_elapsed_cannot_trigger():
    """时钟回拨/乱序（elapsed < 0）不能当成「超期」。"""
    assert T._horizon_expired(th(horizon_min=90), -5 * MIN, 300_000)[0] is False


# ----------------------------------------------------------------------
# 三、生产参数：90 分钟
# ----------------------------------------------------------------------

def test_production_param_is_90_minutes():
    """用户 2026-12-02 口径：「最多再等 6 根 15m」= 90 分钟。"""
    from ai_trader.trading import pending_plan as P
    assert P.PendingParams().horizon_min == 90, (
        "挂单存活时间闸应为 90 分钟（6 根 15m）")


def test_pending_plan_no_longer_exposes_a_bar_count():
    """★ `PendingParams` 里不能再有 `horizon_bars` —— 那就是第二个来源。

    留着它，任何人写 `PendingParams(horizon_bars=12)` 都会以为改的是时长，
    而实际单位取决于哪条路径（这正是本缺陷的成因）。
    """
    from ai_trader.trading import pending_plan as P
    assert not hasattr(P.PendingParams(), "horizon_bars"), (
        "PendingParams 仍有 horizon_bars 字段 → 时长有两个来源")


def test_to_thesis_writes_the_minute_clock_and_clears_the_legacy_one():
    """落库时写分钟口径，并把根数口径清 0（否则两条闸同时生效）。"""
    from ai_trader.trading import pending_plan as P
    plan = P.Plan(kind="k", direction=T.DOWN, order_price=100.0,
                  stop_price=105.0, target_price=90.0,
                  bar_index=0, bar_ts=1_796_000_000_000,
                  order_type=T.ORDER_LIMIT, family=T.FAMILY_REVERSAL,
                  evidence={"stop_distance": 5.0})
    t = P.to_thesis(plan, P.PendingParams())
    assert t.horizon_min == 90
    assert t.horizon_bars == 0, "新行不该再写根数口径（两条闸会同时生效）"


# ----------------------------------------------------------------------
# 四、两条路径都真的接上了（防「纯函数改了、调用点没接线」）
# ----------------------------------------------------------------------

def test_both_step_paths_call_the_shared_helper():
    """★ 这是本项目栽过三次的坑：只改纯函数，调用点根本没接。

    两条超期路径分别在 `run()`（细 5m）和 `_armed_coarse_checks()`
    （粗 15m）里 —— **不在同一个函数里**，所以必须两边都查。
    """
    import inspect
    src_run = inspect.getsource(T.run)
    src_coarse = inspect.getsource(T._armed_coarse_checks)
    assert src_run.count("_horizon_expired(") == 1, (
        "run() 的细周期路径没接 _horizon_expired（%d 处）"
        % (src_run.count("_horizon_expired("),))
    assert src_coarse.count("_horizon_expired(") == 1, (
        "粗周期路径没接 _horizon_expired（%d 处）"
        % (src_coarse.count("_horizon_expired("),))
    for name, src in (("run", src_run), ("coarse", src_coarse)):
        assert ">= int(thesis.horizon_bars)" not in src, \
            "%s 里还有按根数直接比较的残留" % (name,)
        assert "// 900_000 >= " not in src, "%s 粗周期还按根数比" % (name,)
