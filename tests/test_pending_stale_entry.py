# -*- coding: utf-8 -*-
"""僵尸计划：价位失效 / 重试超限时，**先判死，绝不先撤用户的手工单**。

来源（用户原话，2026-12-03）：

    「我最低点 50985 的挂单怎么又被撤单了，是有信号出来才撤单我的吗？
      没信号系统干嘛撤我单子？……如果是因为要开单撤我的单那没问题」

查下去发现撤单本身是**授权过的**（腾保证金开仓），但两次撤单之后都失败了：

    20:00:20  撤用户的单 → 20:00:21  挂单 -2019 Margin is insufficient
    20:15:05  撤用户的单 → 20:15:06  挂单 -4016 Limit price can't be higher…

也就是说：用户的单白没了，什么也没换来。真正的病根是**顺序**——
撤单排在下单之前，而"这单到底挂不挂得出去"要等交易所校验才知道；
更根本的是那张计划的入场价（53478.10）早已被现价（51727）跨过去了，
它挂出去也不再是当初设计的那笔交易。

所以这里钉三件事：
  1. 价位失效的判据本身（方向/类型 → 成交侧，走唯一那份实现）；
  2. 查不到标记价时**不判死**（接口抖动不能杀掉好计划）；
  3. **顺序**：失效判定必须排在 `_reclaim_margin` 之前 —— 这条用源码顺序钉，
     因为它是本次事故的直接成因，且任何"重构后调换顺序"都不会报错。
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from ai_trader.trading.engine import DecisionEngine


def _engine_with_ref(ref):
    """只带 `ex.mark_price()` 的最小引擎。"""
    class _Ex:
        async def mark_price(self_inner):
            if isinstance(ref, Exception):
                raise ref
            return ref
    return SimpleNamespace(ex=_Ex())


def _intent(entry, side, order_type="LIMIT"):
    return SimpleNamespace(entry=entry, side=side, order_type=order_type)


# ------------------------------------------------------------------ 判据

@pytest.mark.asyncio
async def test_limit_buy_above_price_is_stale():
    """LIMIT 买是「往下成交」：入场价已经在现价上方 → 提交会立即按市价成交。"""
    eng = _engine_with_ref(51727.30)
    why = await DecisionEngine._stale_entry_reason(
        eng, "t1", _intent(53478.10, "LONG", "LIMIT"))
    assert why, "入场价高于现价却判成没失效 —— 这张单会被当成市价单打出去"
    assert "53478.10" in why and "51727.30" in why


@pytest.mark.asyncio
async def test_limit_buy_below_price_is_fine():
    """正常形态：LIMIT 买挂在现价下方，等价格跌下来 —— 不算失效。"""
    eng = _engine_with_ref(51727.30)
    assert await DecisionEngine._stale_entry_reason(
        eng, "t1", _intent(51000.00, "LONG", "LIMIT")) == ""


@pytest.mark.asyncio
async def test_stop_buy_above_price_is_fine():
    """STOP 买是「往上成交」，挂在现价上方是**正确**的，不许误判。"""
    eng = _engine_with_ref(51727.30)
    assert await DecisionEngine._stale_entry_reason(
        eng, "t1", _intent(53478.10, "LONG", "STOP")) == ""


@pytest.mark.asyncio
async def test_limit_sell_below_price_is_stale():
    """镜像方向：LIMIT 卖是「往上成交」，挂在现价下方同样失效。"""
    eng = _engine_with_ref(51727.30)
    why = await DecisionEngine._stale_entry_reason(
        eng, "t1", _intent(51000.00, "SHORT", "LIMIT"))
    assert why


@pytest.mark.asyncio
async def test_unknown_mark_price_never_kills_the_plan():
    """★ 查不到标记价 → 返回空串（不判死）。

    反证方式：如果这里改成"查不到就算失效"，一次 5xx / 限频就能
    把一条本来能成交的好计划作废掉，而且日志里看起来还很"正确"。
    """
    eng = _engine_with_ref(RuntimeError("网络挂"))
    assert await DecisionEngine._stale_entry_reason(
        eng, "t1", _intent(53478.10, "LONG", "LIMIT")) == ""


@pytest.mark.asyncio
async def test_zero_mark_price_never_kills_the_plan():
    eng = _engine_with_ref(0.0)
    assert await DecisionEngine._stale_entry_reason(
        eng, "t1", _intent(53478.10, "LONG", "LIMIT")) == ""


# ------------------------------------------------------------ 重试次数

def test_place_attempts_counts_only_place_orders():
    eng = SimpleNamespace(pending=SimpleNamespace(actions=lambda _t: [
        {"kind": "place_order"}, {"kind": "place_order"},
        {"kind": "cancel"}, {"kind": "close"},
    ]))
    assert DecisionEngine._place_attempts(eng, "t1") == 2


def test_place_attempts_returns_zero_when_store_blows_up():
    """★ 读不到历史 → 返回 0（放行）。存储抖动不能把正常计划判成僵尸。"""
    def _boom(_t):
        raise RuntimeError("库锁了")
    eng = SimpleNamespace(pending=SimpleNamespace(actions=_boom))
    assert DecisionEngine._place_attempts(eng, "t1") == 0


# ---------------------------------------------------------------- 顺序

def test_stale_check_runs_before_any_cancel():
    """★★ 本次事故的直接成因：撤单排在下单之前。

    只要 `_stale_entry_reason` 出现在 `_reclaim_margin` **之后**，
    就意味着系统又会「先撤用户的单、再去撞墙」——而这件事
    在生产里发生了两次（20:00:20、20:15:05），用户的单白丢。

    用源码顺序钉，因为调换这两段的先后不会有任何行为测试报警：
    两段各自都"正确"，错误只存在于它们的**相对位置**。
    """
    src = inspect.getsource(DecisionEngine._gate_pending_margin)
    i_stale = src.find("_stale_entry_reason")
    i_tries = src.find("_place_attempts")
    i_reclaim = src.find("_reclaim_margin")
    assert i_stale > 0, "保证金闸里找不到失效判定 —— 是不是被删了？"
    assert i_tries > 0, "保证金闸里找不到僵尸判定 —— 是不是被删了？"
    assert i_reclaim > 0, "保证金闸里找不到撤单调用 —— 测试需要更新"
    assert i_stale < i_reclaim, (
        "失效判定排到了撤单之后 —— 系统会先撤用户的单、再发现这单根本挂不出去")
    assert i_tries < i_reclaim, (
        "僵尸判定排到了撤单之后 —— 同一条僵尸计划会一直消耗用户的手工单")

    # ★★★ 2026-12-10（T220）：还必须排在「够就放行」那个提前 return **之前**。
    #
    #   旧实现里这两道判据在 `if avail >= need: return ok` 之后 —— 也就是
    #   **只有没钱的时候才生效**。生产实证：僵尸闸咬了 26 次，第 40 次
    #   保证金恰好够了 → 提前放行 → 压根没评估僵尸判据 → 一条 10 小时前、
    #   入场价比现价高 5.9% 的信号被真的挂了出去（用户当天看到的那张单）。
    #
    #   方向是反的：越有钱越该谨慎。这条顺序也必须钉住 —— 调回去不会有
    #   任何单条行为测试报警（两段各自都「正确」，错只存在于相对位置）。
    i_early = src.find("if avail + 1e-9 >= need:")
    assert i_early > 0, "保证金闸里找不到「够就放行」那一行 —— 测试需要更新"
    assert i_stale < i_early, (
        "失效判定排到了「够就放行」之后 —— 有钱时这条判据根本不跑")
    assert i_tries < i_early, (
        "僵尸判定排到了「够就放行」之后 —— 有钱时僵尸会被真的挂出去")


def test_zombie_cap_is_finite():
    from ai_trader.trading import engine as ENG
    assert 0 < ENG.MAX_PLACE_ATTEMPTS <= 24, (
        "重试上限必须是个有限的小整数（2026-12-17 S4 裁决 12→3，15m 节奏下≈45 分钟）")
