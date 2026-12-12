# -*- coding: utf-8 -*-
"""多针吞没（MPIN）· 标准样本钉死测试（2026-12-12）。

这个文件存在的唯一理由：**用户口述的那个样本必须能被代码原样复现**。
它钉死的不是「函数能跑」，而是四个具体价格/时点——任何一个漂了，说明口径
被改坏了：

    起涨点  = 47555.90（本地 15:09 那根的开盘价）
    针A     = 本地 15:18，极值 47772.2（向上突出 144 点）
    针B     = 本地 17:12，极值 47832.8（吃掉针A），本地 17:15 确认
    静态单  = 本地 17:18 成交
    中间价单 = 本地 20:36 成交（EMA144/169 中间价 47564.4）

数据依赖：data/mp_klines.db（tools/mp_fetch_klines.py 抓的两年 3m/15m/1h）。
数据库不存在时整个文件 skip —— 不让 CI 因为没有行情数据而红。
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading.multipin import (  # noqa: E402
    Bar, Context, Params, align_closed, build_pairs, detect, ema, find_pins, leg_origin,
)

DB = os.path.join("data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)


def _ms(y, mo, d, h=0, mi=0):
    return int(dt.datetime(y, mo, d, h, mi, tzinfo=dt.timezone.utc).timestamp() * 1000)


def _load(iv):
    if not os.path.exists(DB):
        pytest.skip("缺少 %s（先跑 tools/mp_fetch_klines.py）" % DB)
    con = sqlite3.connect("file:%s?mode=ro" % DB.replace("\\", "/"), uri=True)
    try:
        return [Bar(*r) for r in con.execute(
            "select open_time,o,h,l,c,v from klines where interval=? order by open_time", (iv,))]
    finally:
        con.close()


@pytest.fixture(scope="module")
def data():
    b3 = _load("3m")
    if len(b3) < 5000:
        pytest.skip("3m 数据不足")
    return b3, _load("15m"), _load("1h")


@pytest.fixture(scope="module")
def ctx(data):
    b3, b15, b1 = data
    return Context(b3, b1, b15, Params())


# ---------------------------------------------------------------- 口径基础
def test_ema_seed_is_first_bar():
    """EMA 必须用「第一根」做种子（与 kbar/lines.py、web/live.py 同一套）。

    换成 SMA 种子会差几十点 —— 足够把 EMA144/169 的上下关系判反。
    """
    v = [10.0, 11.0, 12.0]
    out = ema(v, 3)     # α = 2/4 = 0.5
    assert out[0] == 10.0
    assert out[1] == pytest.approx(10.5)
    assert out[2] == pytest.approx(11.25)


def test_align_closed_never_uses_unfinished_bar():
    """粗周期对齐：细 K 收盘那一刻，只允许看到**已经收盘**的粗 K。"""
    h1_ts = [0, 3_600_000, 7_200_000]
    h1_vals = [100.0, 200.0, 300.0]
    dst_ts = [0, 180_000, 3_540_000, 3_600_000, 7_200_000]
    out = align_closed(h1_ts, h1_vals, 3_600_000, dst_ts, 180_000)
    # 3_540_000 那根 3m 在 3_720_000 收盘，此时 1h#0(1:00 收盘)已可用，1h#1(4:00 收盘)不可用
    assert out[0] is None            # 00:00 那根 3m 在 00:03 收盘，还没有任何 1h 收盘
    assert out[2] == 100.0
    assert out[3] == 100.0
    assert out[4] == 200.0


# ---------------------------------------------------------------- 标准样本
def test_standard_sample_pin_a_and_pin_b(data):
    """针A/针B 必须被认成「同向吞没对」，且极值分毫不差。"""
    b3, _, _ = data
    p = Params()
    pins = find_pins(b3, p)
    by_ts = {b3[pn.i].ts: pn for pn in pins}

    pin_a = by_ts.get(_ms(2026, 12, 12, 7, 18))
    assert pin_a is not None, "针A（UTC 07:18）没被认成针"
    assert pin_a.side == "up"
    assert pin_a.extreme == pytest.approx(47772.2, abs=0.01)
    assert pin_a.protrude == pytest.approx(144.0, abs=0.1)
    assert pin_a.confirm_i > pin_a.i

    pin_b = by_ts.get(_ms(2026, 12, 12, 9, 12))
    assert pin_b is not None, "针B（UTC 09:12）没被认成针"
    assert pin_b.side == "up"
    assert pin_b.extreme == pytest.approx(47832.8, abs=0.01)

    # 针B 吃掉针A = 吞没成立
    pairs = build_pairs(pins, p)
    hit = [pr for pr in pairs if pr.prev.i == pin_a.i and pr.cur.i == pin_b.i]
    assert len(hit) == 1, "针A->针B 的吞没对没建立"
    assert hit[0].side == "up"
    assert hit[0].depth == 2


def test_standard_sample_leg_origin_is_47555_9(data):
    """起涨点必须是本地 15:09 的开盘价 47555.90（用户口述的那一个数）。"""
    b3, _, _ = data
    p = Params()
    pins = {b3[pn.i].ts: pn for pn in find_pins(b3, p)}
    pin_a = pins[_ms(2026, 12, 12, 7, 18)]
    origin_i, price = leg_origin(b3, pin_a.i, "up", p)
    assert b3[origin_i].ts == _ms(2026, 12, 12, 7, 9)
    assert price == pytest.approx(47555.90, abs=0.01)


def test_standard_sample_both_entry_variants_fill(data, ctx):
    """两个入场变体的成交时点必须与实测一致。

    静态（起涨点）：UTC 09:18 = 本地 17:18
    中间价（EMA144/169）：UTC 12:36 = 本地 20:36   ← 用户口述的「我们会在 20:36 接到」
    """
    b3, _, _ = data
    p = Params()
    sigs = [s for s in detect(b3, ctx, p)
            if b3[s.confirm_i].ts == _ms(2026, 12, 12, 9, 15)]
    assert len(sigs) == 1, "标准样本事件没出来（确认时刻应是 UTC 09:15 / 本地 17:15）"
    s = sigs[0]
    assert s.side == "up"
    assert s.entry_static == pytest.approx(47555.90, abs=0.01)
    assert s.tp == pytest.approx(47832.8, abs=0.01)

    # 静态单
    fill_static = next(j for j in range(s.order_from_i, len(b3))
                       if b3[j].l <= s.entry_static)
    assert b3[fill_static].ts == _ms(2026, 12, 12, 9, 18)

    # 中间价单：挂单价用**上一根已收盘**的中间价
    fill_mid = next(j for j in range(s.order_from_i, len(b3))
                    if b3[j].l <= ctx.band_mid[j - 1])
    assert b3[fill_mid].ts == _ms(2026, 12, 12, 12, 36)
    assert ctx.band_mid[fill_mid - 1] == pytest.approx(47564.4, abs=0.5)


def test_standard_sample_gates(data, ctx):
    """标准样本必须通过全部闸门 —— 否则策略把自己的设计样本拒掉了。

    三条实测值（都不是估计）：
        3m ema20/50 间距 = +0.0459%（同向、弱，<1%）
        1h 间距          = -0.2251%（绝对值 <1%，所以「不是强趋势」成立）
        无量比值         = 0.817（阈值 0.90；若照第一版 0.80 会拒掉它）
    """
    b3, _, _ = data
    p = Params()
    i = next(k for k in range(len(b3)) if b3[k].ts == _ms(2026, 12, 12, 9, 15))
    ok, why = ctx.trend_gate(i, "up")
    assert ok, "趋势闸拒了标准样本: %s" % why
    assert ctx.trend_pct(i) == pytest.approx(0.0459, abs=0.01)

    ok_v, why_v, ratio = ctx.volume_gate(i)
    assert ok_v, "无量闸拒了标准样本: %s ratio=%.3f" % (why_v, ratio)
    assert ratio == pytest.approx(0.817, abs=0.05)


def test_ema200_is_close_below_entry(data, ctx):
    """钉死「EMA200 止损只有 0.09% 距离」这个事实。

    这不是测试通过与否的问题，是把标定结论写进断言：标准样本入场时
    EMA200 在入场价下方约 41 点（0.09%），而往返成本就是 0.09% ——
    即「成本 = 1R」。任何把止损口径改成 EMA200 的方案都必须面对这一点。
    """
    b3, _, _ = data
    i = next(k for k in range(len(b3)) if b3[k].ts == _ms(2026, 12, 12, 12, 36))
    entry = 47555.90
    dist_pct = (entry - ctx.ema_trail[i]) / entry * 100.0
    assert 0.05 < dist_pct < 0.15, "EMA200 距离标准样本入场 %.3f%%" % dist_pct
