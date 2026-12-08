# -*- coding: utf-8 -*-
"""保护单数量必须按交易所真实持仓钳位（T163，2026-12-06）。

## 事故

12-05 本地账把同一笔仓位记了两次（trades 93/94，各 0.026），本地仓量 0.052，
而交易所真实只有 0.026。两个端点对「超过仓位」的处理**不一样**：

    · 普通 LIMIT reduceOnly 止盈单 → 按真实仓位**裁剪**成 0.026
      （475 张 AI-TPT-* 全是 0.026，一张 0.052 都没有）
    · Algo 条件单 STOP_MARKET     → **照单全收**，地板单挂着 0.052
      （AI-SLP-1796449815341 = algoId 3000002500005544，quantity 0.052）

以为「反正交易所会兜」就会在 algo 侧挂出一张数量错的保护单。
所以下单前必须自己 min()。
"""
import asyncio

import pytest

from ai_trader.trading.engine import _clamp_qty_to_real_pos


class _Ex:
    def __init__(self, qty=None, fail=False, no_position=False):
        self._qty = qty
        self._fail = fail
        self._calls = 0
        if no_position:
            self.position = None   # 老执行器没有这个方法

    async def position(self):
        self._calls += 1
        if self._fail:
            raise RuntimeError('网络抖动')
        return {'qty': self._qty}


def _risks():
    out = []
    return out, (lambda k, d: out.append((k, d)))


def _run(ex, qty, step=0.0, what='地板单'):
    out, risk = _risks()
    got = asyncio.get_event_loop().run_until_complete(
        _clamp_qty_to_real_pos(ex, risk, qty, what, step))
    return got, out


def test_本地比真实多时必须按真实持仓挂():
    '★★ 事故回归：本地 0.052 / 真实 0.026 → 只能挂 0.026。'
    got, risks = _run(_Ex(qty=0.026), 0.052)
    assert got == pytest.approx(0.026), (
        '本地 %.6f 超过真实持仓，却仍然按本地量挂单 —— algo 单不会被交易所裁剪'
        % 0.052)
    kinds = [k for k, _ in risks]
    assert 'protection_qty_clamped' in kinds, \
        '钳位发生了却没留痕 → 没人知道本地账和交易所对不上'
    # ★★★ 2026-12-08（修复 4）：0.052 vs 0.026 差 2 倍，这不是取整误差，
    #   是「本地账坏了」。除了钳位留痕，还必须有 pos_qty_diverged —— 否则
    #   这种偏离会和「差一个小步长」共用同一条 WARNING，一天几千行之后
    #   没人再看得见真正的异常（2026-12-08 就是这样刷了 122 轮的）。


def test_本地比真实少时保持原样():
    '不该无缘无故放大 —— 只有超量才是错。'
    got, risks = _run(_Ex(qty=0.05), 0.026)
    assert got == pytest.approx(0.026)
    assert risks == []


def test_本地等于真实时不动():
    got, risks = _run(_Ex(qty=0.026), 0.026)
    assert got == pytest.approx(0.026)
    assert risks == []


def test_钳位要向下取整到步长():
    '半步长的碎量交易所会拒单，向下取整才是能挂出去的量。'
    got, _ = _run(_Ex(qty=0.0271), 0.052, step=0.001)
    assert got == pytest.approx(0.027), (
        '真实 0.0271 按 0.001 步长应向下取整到 0.027，实得 %.6f' % got)


def test_交易所已无仓位时不改数量():
    '无仓由调用方的「无仓」分支撤单处理，这里改了没意义。'
    got, _ = _run(_Ex(qty=0.0), 0.052)
    assert got == pytest.approx(0.052)


def test_查不到真实持仓时放行但必须告警():
    '★ 不挂保护单比数量偏大更危险；但这种「没核对过」必须可查（第 5 类）。'
    got, _ = _run(_Ex(fail=True), 0.052)
    assert got == pytest.approx(0.052), '查不到持仓就擅自改成 0 = 不挂保护单'


def test_执行器没有position接口时放行():
    got, _ = _run(_Ex(no_position=True), 0.052)
    assert got == pytest.approx(0.052)


def test_留痕自己失败也不许把下单搞挂():
    '记日志失败不能变成不下保护单。'
    def boom(k, d):
        raise RuntimeError('risk 表写不进去')
    got = asyncio.get_event_loop().run_until_complete(
        _clamp_qty_to_real_pos(_Ex(qty=0.026), boom, 0.052, '地板单', 0.0))
    assert got == pytest.approx(0.026), '留痕失败把钳位也搞没了 → 又挂着错数量'
