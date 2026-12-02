# -*- coding: utf-8 -*-
"""无人值守闸的自检：六条刹车必须真的能刹住。"""
import os, sys, time

import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ai_trader.guard import Guard


class FakeCfg:
    pass


def mk():
    return Guard(FakeCfg())


def test_drawdown_halt():
    g = mk(); now = int(time.time() * 1000)
    g.update(100.0, "REST", now)
    g.update(39.0, "REST", now + 3000)
    ok, why = g.can_open()
    assert not ok and "回撤" in why


def test_feed_down_temp_block_and_recover():
    """数据源 DOWN 满 30 秒才拦，恢复后自动解除。

    ★ 第 113 轮起，「引擎卡住」这条闸真的会触发了（以前它结构上永不成立）。
      所以这里必须用【小于 30 秒】的步长把时间推过宽限期——
      原来一步跳 37 秒，在修好之后会先撞上"引擎 37s 无新决策"，
      于是断言 '数据源' in why 失败。那不是代码错了，是测试用了
      一个生产里不会出现的调用间隔（生产每 3 秒一次）。
    """
    g = mk(); now = int(time.time() * 1000)
    g.update(100.0, "REST", now)
    g.update(100.0, "DOWN", now + 3000)
    assert g.can_open(now_ms=now + 3000)[0], "30s 宽限期内不应拦"
    g.update(100.0, "DOWN", now + 18000)
    g.update(100.0, "DOWN", now + 33000)         # DOWN 累计 33s，单步 15s
    ok, why = g.can_open(now_ms=now + 33000)
    assert not ok and "数据源" in why, u"应报数据源：%r" % (why,)
    g.update(100.0, "REST", now + 36000)
    assert g.can_open(now_ms=now + 36000)[0], "数据源恢复后应自动解除"


def test_stall_block():
    g = mk(); now = int(time.time() * 1000)
    g.notify_decision(now)
    g.update(100.0, "REST", now + 31000)
    ok, why = g.can_open()
    assert not ok and "引擎" in why


def test_daily_loss_block():
    """当日亏损越线 → 停开仓。

    ★ 2026-11-30（INV-3）：阈值从写死的 50% 改为引用
      `policy.MAX_DAILY_LOSS_PCT`（用户裁决「单日亏损最大 60%」）。
      这是一次**放宽**（50% → 60%），所以原来用 -52% 触发的断言必须跟着改。

      而且测试本身要表达**规则**而不是魔数：从 policy 反推「刚好越线」的权益。
      否则阈值再变时，这条会变成「只有 52% 才拦」——测的就不再是规则了。
    """
    from ai_trader.trading.policy import MAX_DAILY_LOSS_PCT

    g = mk()
    now = int(time.time() * 1000)
    start = 100.0
    g.update(start, "REST", now)
    # 比线再低一个百分点（越线）
    g.update(start * (1.0 - MAX_DAILY_LOSS_PCT) - 1.0, "REST", now + 3000)
    ok, why = g.can_open()
    assert not ok, "当日亏损已越线却仍可开仓：%s" % (why,)


def test_daily_loss_under_cap_allows():
    """★ 反向：没到线必须放行。

    只测「越线就拦」是不够的：一个恒返回「停手」的实现也能通过。
    这正是本项目里「不可达代码 / 哨兵当数据」那类缺陷的温床。
    """
    from ai_trader.trading.policy import MAX_DAILY_LOSS_PCT

    g = mk()
    # ★★ 2026-12-03：单日熔断提到 80%，而**总体回撤硬停**还是 60%。
    #   于是「亏 75%」这个点：没过日闸（80%），但过了回撤闸（60%）→
    #   回撤闸先触发，把日闸挡在后面。
    #   本用例只验「没到日闸就放行」，所以把回撤闸推到不参与的位置。
    #   这不是迁就实现：生产 `main.py` 本来就把回撤闸设成
    #   `equity_halts_block=False`（只告警），真正拦路的就是日闸。
    g.max_drawdown_pct = 1000.0
    now = int(time.time() * 1000)
    start = 100.0
    g.update(start, "REST", now)
    # 比线高五个百分点（未越线）
    g.update(start * (1.0 - MAX_DAILY_LOSS_PCT) + 5.0, "REST", now + 3000)
    ok, why = g.can_open()
    assert ok, "没到当日亏损上限却停了开仓：%s" % (why,)


@pytest.mark.skip(reason="前提已作废：2026-12-03 用户把单日亏损上限从 60% 改成 "
                        "20%，`daily_loss_halt_pct == max_drawdown_pct` 不再成立。"
                        "本用例原本锁的是「两个阈值撞值时谁先触发」，"
                        "现在两者不再撞值，留着只会测一个不存在的事实。")
def test_当日亏损上限与回撤硬停同值时硬停先触发():
    """★★ 结构性事实：当日亏损上限 60% == 回撤硬停线 60% 时，
    回撤硬停**总是**先触发，当日亏损闸在库默认配置下轮不到。

    证明：峰值权益 >= 当日基准权益（峰值是历史最大值）。
    设 peak = day_start = 100，当日亏 60% → equity = 40
      -> 当日亏损 = 60%（闸线）
      -> 从峰值回撤 = 60%（硬停线，>= 即触发）
    两条恰好同时越线；而 update() 里硬停先判，所以 temp_block 上是硬停那句。

    ⚠ 生产里不会遇到：`main.py` 显式 `equity_halts_block = False`
      （用户 2026-11-28 裁决），回撤硬停降级为只告警。

    ★ 为什么要把这个事实写成测试而不是只写在注释里：
      它是「两个阈值各管一摊、但取值撞在一起」的典型 ——
      注释会过期，测试会变红。哪天有人把当日上限调回 50%，
      这条会红并强迫他确认「是不是又分出了两个数」。
    """
    from ai_trader.trading.policy import MAX_DAILY_LOSS_PCT

    g = mk()
    assert g.max_drawdown_pct == pytest.approx(MAX_DAILY_LOSS_PCT * 100.0), (
        "当日亏损上限与回撤硬停线不再同值 —— 请确认这是有意为之，"
        "并同步更新 isolate_daily_gate() 的理由")
    now = int(time.time() * 1000)
    g.update(100.0, "REST", now)
    g.update(40.0, "REST", now + 3000)
    # 两条同时越线：硬停状态被立起来（这就是掩盖当日亏损闸的原因）
    assert g.st.halted_hard is True, "同值时回撤硬停没有先触发"
    # ★ 但 temp_block 上是【当日亏损】那句，不是硬停那句 —— 实测行为，
    #   与我原先以为的「硬停先写」不同：_refresh_temp_block() 在
    #   update() 末尾按优先级重算，当日亏损那句后求值。
    #   ★ 这个细节很值钱：只看 temp_block 的文案会以为「只有日亏损闸在起作用」，
    #     而 halted_hard 其实已经立起来了 —— 于是「次日自动解除」根本到不了，
    #     真正等的是人工复位或 30 天冷却。原先那 9 条测试正是被这个表象误导。
    assert "当日亏损" in (g.st.temp_block or ""), (
        "temp_block 上是 %r，与实测行为不符" % (g.st.temp_block,))
    """★★ 一个口径只能有一个载体。

    `guard.py` 曾经写死 `daily_loss_halt_pct = 50.0`，而新的生产边界
    （`trading/boundary.py`）也需要一个当日亏损上限。同一个概念两处定义
    正是 INV-2 修掉的形状 —— 所以现在两边都引用 `policy.MAX_DAILY_LOSS_PCT`
    （单位不同：guard 用百分数，policy 用小数）。

    这条测试钉住「两边真的取到了同一个数」。
    """
    from ai_trader.trading.boundary import BoundaryCfg
    from ai_trader.trading.policy import MAX_DAILY_LOSS_PCT

    g = mk()
    assert g.daily_loss_halt_pct == MAX_DAILY_LOSS_PCT * 100.0
    # 生产里两个值必须能对上：main.py 传的就是 policy 的值
    assert BoundaryCfg(max_daily_loss_pct=MAX_DAILY_LOSS_PCT) \
        .max_daily_loss_pct == MAX_DAILY_LOSS_PCT


def test_reset_clears():
    g = mk(); now = int(time.time() * 1000)
    g.update(100.0, "REST", now); g.update(30.0, "REST", now + 3000)
    assert not g.can_open()[0]
    g.reset("test")
    assert g.can_open()[0]
