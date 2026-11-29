# -*- coding: utf-8 -*-
"""安慰剂对照的测试。

## 为什么安慰剂本身必须被测

安慰剂是「已知答案为 0 的对照组」。它一旦坏了，**永远不会报错** ——
它只会安静地给出一个非零的数，然后被当成"这个位有效果"的证据。

所以这里测三类东西：

1. **数学恒等式**：`flip`（同时刻反向）在赔付对称、且没有"同根双触发"时，
   毛 R 必须**精确**等于真实信号取负。这是管道正确性的硬证明 ——
   不是统计接近，是恒等。
2. **不偷未来**：`shift` 必须按**时间戳**往后挪，入场价取挪后那根的收盘。
3. **成本同口径**：安慰剂的 `fee_over_r` 必须和 `snr_level._signal` 用同一个
   公式算出来，否则"对照"连成本都不一致。
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools import bt_snr as B          # noqa: E402
from ai_trader.trading import snr_level as S   # noqa: E402

T0 = 1_700_000_000_000
IV5 = B.IV5


def _bars5(i0, rows):
    return [B.Bar(T0 + (i0 + n) * IV5, o, h, l, c)
            for n, (o, h, l, c) in enumerate(rows)]


def _sig(*, side="short", entry=100.0, risk_pct=1.0, entry_ts=None):
    risk = entry * risk_pct / 100.0
    stop = entry + risk if side == S.SHORT else entry - risk
    return dict(setup="fakeout", side=side, entry=entry, stop=stop,
                risk=risk, risk_pct=risk_pct,
                entry_ts=entry_ts if entry_ts is not None else T0 + 10 * IV5,
                fee_rt=0.0010,
                fee_over_r=0.0010 * entry / risk)


# ---------------------------------------------------------------- 恒等式

def test_同时刻反向在无同根双触发时毛R精确取负():
    """★ 数学恒等式，不是统计接近。

    赔付是 1R : −1R 的对称结构，且每笔只触发一个档（没有一根 K 线同时
    穿过止损和止盈），那么把方向反过来，每笔的结局必然正好互换：
    赢的变输、输的变赢。于是毛 R 精确取负、胜率精确互补。

    这条一旦不成立，说明结算里某处对多空不对称（比如只给做空算了
    目标位、或者费只扣了一边）。
    """
    # risk_pct=1.0 → 1R = 1.0：做多止损 99 / 目标 101，做空止损 101 / 目标 99。
    # 第 1 根低点 98.5 只打穿下方那一档 → 做多止损(−1R)、做空目标(+1R)，
    # 两边各自只触发一个档，没有"同根双触发"，所以是严格的镜像。
    bars5 = _bars5(10, [
        (100, 100.4, 99.6, 100.0),      # 入场根
        (100.0, 100.2, 98.5, 99.0),     # 打穿下方档，未及上方档
    ])
    long_sig = _sig(side="long", entry=100.0, risk_pct=1.0)
    short_sig = _sig(side="short", entry=100.0, risk_pct=1.0)
    lines = {"up": ([], []), "dn": ([], [])}

    r_long = B.settle_one(long_sig, bars5, [b.ts for b in bars5], lines)
    r_short = B.settle_one(short_sig, bars5, [b.ts for b in bars5], lines)
    assert r_long["gross_r"] == -1.0, "做多：低点 98.5 打穿 99 的止损"
    assert r_short["gross_r"] == 1.0, "做空：低点 98.5 触及 99 的目标"
    # 两者之和 = 0 就是这个恒等式的形状
    assert r_long["gross_r"] + r_short["gross_r"] == 0.0


def test_同根双触发会打破反向恒等式_这是保守规则的代价():
    """同一根 K 线同时穿过止损和止盈时，「按止损」对多空**都是坏结果**。

    于是真实做空 −1R、反向做多也 −1R —— 两者不是镜像。
    这不是 bug，是"5m 内先后不可知"必然的代价，必须写进报告：
    flip 对照只能当统计证据读，不能当恒等式读。
    """
    bars5 = _bars5(10, [
        (100, 100.4, 99.6, 100.0),
        (100, 101.5, 98.5, 100.0),      # 一根里同时穿过 ±1R
    ])
    lines = {"up": ([], []), "dn": ([], [])}
    ts = [b.ts for b in bars5]
    r_long = B.settle_one(_sig(side="long", risk_pct=1.0), bars5, ts, lines)
    r_short = B.settle_one(_sig(side="short", risk_pct=1.0), bars5, ts, lines)
    assert r_long["gross_r"] == -1.0
    assert r_short["gross_r"] == -1.0, (
        "同根双触发时两边都应算止损；若这里出现 +1 说明某一边算了目标")


# ---------------------------------------------------------------- 不偷未来

def test_后挪模式按时间戳挪_入场价取挪后那根收盘():
    bars5 = _bars5(10, [(100, 100.4, 99.6, 100.0)] +
                   [(100 + n, 100.5 + n, 99.5 + n, 100.3 + n) for n in range(20)])
    sigs = [_sig(entry_ts=T0 + 10 * IV5)]
    out = B.placebo_signals(sigs, bars5, mode="shift", shift_bars=12)
    assert len(out) == 1
    want_ts = T0 + 10 * IV5 + 12 * IV5
    assert out[0]["entry_ts"] == want_ts, "必须按时间戳挪，不能按下标挪"
    idx = [b.ts for b in bars5].index(want_ts)
    assert out[0]["entry"] == bars5[idx].c, "入场价必须是挪后那根的收盘"


def test_后挪越界就丢弃而不是回绕():
    bars5 = _bars5(10, [(100, 100.4, 99.6, 100.0)] * 3)
    sigs = [_sig(entry_ts=T0 + 10 * IV5)]
    out = B.placebo_signals(sigs, bars5, mode="shift", shift_bars=100)
    assert out == [], "挪出样本外应丢弃，不能回绕到序列开头"


def test_随机时刻落在样本范围内():
    bars5 = _bars5(10, [(100, 100.4, 99.6, 100.0)] * 50)
    sigs = [_sig() for _ in range(30)]
    out = B.placebo_signals(sigs, bars5, mode="random_time", seed=7)
    lo, hi = bars5[0].ts, bars5[-1].ts
    assert len(out) == 30, "同样本量"
    assert all(lo <= r["entry_ts"] <= hi for r in out)
    assert {r["side"] for r in out} == {S.LONG, S.SHORT}, "方向必须随机且两边都有"


# ---------------------------------------------------------------- 成本与复现

def test_安慰剂的费与生产公式同口径():
    """必须与 `snr_level._signal` 的 `fee_rt * entry / risk` 完全一致。"""
    bars5 = _bars5(10, [(100, 100.4, 99.6, 100.0)] * 5)
    sigs = [_sig(entry=100.0, risk_pct=0.8), _sig(entry=200.0, risk_pct=1.5)]
    for mode in ("flip", "shift", "random_time"):
        for r in B.placebo_signals(sigs, bars5, mode=mode, seed=3):
            assert abs(r["fee_over_r"]
                       - r["fee_rt"] * r["entry"] / r["risk"]) < 1e-12
            # 恒等变形：fee_over_r = 0.0010 * 100 / risk_pct
            assert abs(r["fee_over_r"] - 0.0010 * 100.0 / r["risk_pct"]) < 1e-12


def test_同一种子可复现_不同种子不同():
    bars5 = _bars5(10, [(100, 100.4, 99.6, 100.0)] * 60)
    sigs = [_sig() for _ in range(20)]
    a = B.placebo_signals(sigs, bars5, mode="random_time", seed=11)
    b = B.placebo_signals(sigs, bars5, mode="random_time", seed=11)
    c = B.placebo_signals(sigs, bars5, mode="random_time", seed=12)
    assert [x["entry_ts"] for x in a] == [x["entry_ts"] for x in b], (
        "同种子必须完全可复现，否则报告里的数无法重跑")
    assert [x["entry_ts"] for x in a] != [x["entry_ts"] for x in c]


def test_flip模式的止损方向跟着翻():
    bars5 = _bars5(10, [(100, 100.4, 99.6, 100.0)] * 3)
    out = B.placebo_signals([_sig(side="short", risk_pct=1.0)], bars5,
                            mode="flip")
    assert out[0]["side"] == S.LONG
    assert out[0]["stop"] < out[0]["entry"], "做多的止损必须在下方"


# ---------------------------------------------------------------- CI 工具

def test_mean_ci_基本性质():
    st = B.mean_ci([1.0, -1.0, 1.0, -1.0])
    assert st["n"] == 4
    assert abs(st["mean"]) < 1e-12
    assert st["lo"] <= 0 <= st["hi"], "均值为 0 时区间必须跨 0"
    assert abs((st["hi"] - st["lo"]) - 3.92 * st["se"]) < 1e-12
    assert B.mean_ci([1.0])["n"] == 1, "n<2 不应崩"


def test_毛R与净R的区间必须各算一次():
    """★ 第一版把净 R 的区间当毛 R 的区间印出来了，两行数值完全相同。

    区间印错比不印更糟：它看起来像证据。
    """
    trades = [dict(gross_r=1.0, net_r=0.9, fee_r=0.1, exit_reason="x",
                   entry_ts=T0, setup="a", side="short", entry=1.0,
                   risk_pct=1.0, bars_held=1, degraded=False),
              dict(gross_r=-1.0, net_r=-1.1, fee_r=0.1, exit_reason="y",
                   entry_ts=T0, setup="a", side="short", entry=1.0,
                   risk_pct=1.0, bars_held=1, degraded=False)]
    g = B.mean_ci([t["gross_r"] for t in trades])
    n = B.mean_ci([t["net_r"] for t in trades])
    assert abs(g["mean"]) < 1e-12 and abs(n["mean"] + 0.1) < 1e-12
    assert g["lo"] != n["lo"], "两个区间不可能相同（除非实现复用了同一个）"
