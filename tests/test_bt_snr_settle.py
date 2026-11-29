# -*- coding: utf-8 -*-
"""`tools/bt_snr.py` 的**结算口径**测试（S2/S3 用的那一层）。

## 为什么结算要单独一个文件、逐条手工构造

结算错了，整套结论都废 —— 而且错法极其隐蔽：毛 R 仍然会是一个漂亮的数，
只是那个数**对应的是另一个策略**。没有一条测试会说"这不对"。

所以这里不测"函数能跑"，每一条口径都用手工构造的 K 线，把答案算死：

  · A 命中 +1R → 必然正好 +1.0R
  · A 打止损  → 必然正好 −1.0R
  · 同一根同时穿过止损和止盈 → 按止损（保守）
  · **入场那根自己的 high/low 绝不参与判断**（这是最容易偷未来的地方）
  · B/C 是收盘确认，A 是触及成交
  · 区间线必须 `line_ready_ms <= 决策时刻` 才可用
  · 净 R = 毛 R − 费，费不重复扣

## 两条口径的现实依据

1. **监控周期 5m**：入场在 5m 确认那根收盘，止损极值取 5m 的 high/low，
   所以出场必须看同一周期。用 15m 监控会出现「止损在 5m 上被打掉、
   15m 收盘却没碰到」的自相矛盾。

2. **止损窗口 0.67%~1.618%**：从成本（0.10% 往返 → 费/1R ≤0.15 需
   stop ≥0.67%）和 22x 爆仓距（4.045%，安全倍数 2.5 → 上限 1.618%）
   推出来的。不是调参 —— 换任何策略都是同一窗口。
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools import bt_snr as B          # noqa: E402

T0 = 1_700_000_000_000
IV15, IV5 = B.IV15, B.IV5
NO_LINES = {"up": ([], []), "dn": ([], [])}


def _sig(*, side="short", entry=100.0, stop=None, risk_pct=1.0,
         entry_ts=None, fee=0.10):
    """最小信号。默认做空、止损在入场上方 1 个 R。

    ★ `entry_ts` 默认 = 第 10 根 5m 的时间戳，与 `_bars5_from(10, ...)`
      铺出来的第一行对齐 —— 那一行就是"入场那根"（收盘即入场）。
      这两个下标对不上，测试会静默地测到别的东西（第一版就错在这里）。
    """
    """最小信号。默认做空、止损在入场上方 1 个 R。"""
    if stop is None:
        stop = entry + 1.0 if side == "short" else entry - 1.0
    return dict(setup="fakeout", side=side, entry=entry, stop=stop,
                risk=abs(entry - stop), risk_pct=risk_pct,
                entry_ts=entry_ts if entry_ts is not None else T0 + 10 * IV5,
                fee_over_r=fee, fee_rt=0.0010)


def _bars5_from(i0, rows):
    """从 5m 下标 i0 起铺一串 (o,h,l,c)。"""
    return [(T0 + (i0 + n) * IV5, o, h, l, c)
            for n, (o, h, l, c) in enumerate(rows)]


def _settle(sig, bars5, mode="A", lines=None):
    b5 = [B.Bar(*r) for r in bars5]
    return B.settle_one(sig, b5, [b.ts for b in b5], lines or NO_LINES,
                        mode=mode)


# ---------------------------------------------------------------- A 候选

def test_A_命中1R目标就是正1R():
    """规格 R8：A = +1R 全平，**触及成交**。"""
    sig = _sig(side="short", entry=100.0, stop=101.0)      # 1R = 1.0，目标 99
    bars5 = _bars5_from(10, [
        (100, 100.5, 99.6, 100.0),      # 入场根（收盘即入场，不可用）
        (100, 100.5, 99.6, 100.2),      # 第 1 根：没到 99
        (100.2, 100.3, 98.5, 98.8),     # 第 2 根：低点破 99 → 成交
    ])
    r = _settle(sig, bars5)
    assert r["gross_r"] == 1.0, r
    assert r["exit_reason"] == "target_1R"
    assert r["bars_held"] == 2, "持有根数按时间戳算，不是下标差"


def test_A_打止损就是负1R():
    sig = _sig(side="short", entry=100.0, stop=101.0)
    bars5 = _bars5_from(10, [
        (100, 100.5, 99.6, 100.0),
        (100, 101.4, 99.9, 101.2),      # 高点越过 101
    ])
    r = _settle(sig, bars5)
    assert r["gross_r"] == -1.0, r
    assert r["exit_reason"] == "stop"


def test_出场不看入场那根自己的高低():
    """★ 防偷未来：入场瞬间 = 确认那根的**收盘**，那根的 high/low 属于入场前。

    如果实现从入场根开始判，会把「确认时就已扫过止损」的单记成亏损，
    或者把「确认那根已经冲到目标」的单记成盈利 —— 两者都是偷未来。
    """
    sig = _sig(side="short", entry=100.0, stop=101.0)
    bars5 = _bars5_from(10, [
        (100, 101.4, 98.5, 100.0),      # 入场根：自身已越过止损和目标，但不可用
        (100, 100.4, 99.8, 100.0),      # 第 1 根：平静
    ])
    r = _settle(sig, bars5)
    assert r["exit_reason"] == "open", (
        "入场那根被拿来判出场了：%r" % (r,))


def test_同一根同时碰到止损和止盈按止损算():
    """5m 内先后不可知 → 挑对策略不利的那个（保守），报告里说明。"""
    sig = _sig(side="short", entry=100.0, stop=101.0)      # 目标 99
    bars5 = _bars5_from(10, [
        (100, 100.5, 99.6, 100.0),
        (100, 101.3, 98.3, 100.0),      # 一根里穿过 101 和 99
    ])
    r = _settle(sig, bars5)
    assert r["gross_r"] == -1.0, (
        "同一根双触发必须算止损，实际 %r" % (r,))


def test_净R_等于毛R减费():
    """费按信号自带的往返折算成 R，不许在结算里再乘一次。"""
    sig = _sig(side="short", entry=100.0, stop=101.0, fee=0.12)
    bars5 = _bars5_from(10, [
        (100, 100.5, 99.6, 100.0),
        (100.2, 100.3, 98.5, 98.8),
    ])
    trades = B.settle([sig], [B.Bar(*r) for r in bars5], NO_LINES)
    assert trades[0]["gross_r"] == 1.0
    assert abs(trades[0]["net_r"] - (1.0 - 0.12)) < 1e-9


# ---------------------------------------------------------------- C 候选

def test_C_前半段2点5R_后半段保本_共正1点25R():
    """规格 R8 的 C：+2.5R 平一半 + 剩余止损移到保本。"""
    sig = _sig(side="short", entry=100.0, stop=101.0)      # 1R = 1.0
    # C 的目标 = 100 − 2.5 = 97.5；之后回到 100 触发保本止损
    bars5 = _bars5_from(10, [
        (100, 100.5, 99.6, 100.0),      # 入场根
        (100, 100.2, 97.2, 97.6),       # 第 1 根：破 97.5 → 前半段平
        (97.6, 100.3, 97.5, 100.1),     # 第 2 根：回到 100 → 保本止损
    ])
    r = _settle(sig, bars5, mode="C")
    assert r["gross_r"] == 1.25, (
        "0.5×2.5 + 0.5×0 = 1.25，实际 %r" % (r,))
    assert r["exit_reason"] == "be_after_half"


# ---------------------------------------------------------------- B 候选

def test_B_收盘收不过去就在那根收盘价平():
    """规格 R8 的 B：收盘确认，不是触及成交。"""
    sig = _sig(side="short", entry=100.0, stop=101.0)
    # 做空的"反向位"取下方最近的软下线：96.0
    lines = {"up": ([], []), "dn": ([T0], [96.0])}
    bars5 = _bars5_from(10, [
        (100, 100.5, 99.6, 100.0),
        (100, 100.4, 95.8, 99.0),       # 低点 95.8 <= 96.0 触及，却收在 99
    ])
    r = _settle(sig, bars5, mode="B", lines=lines)
    assert r["exit_reason"] == "line_fail"
    # 毛 R = (入场 100 − 收盘 99) / 1R(1.0) = 1.0
    assert abs(r["gross_r"] - 1.0) < 1e-9, (
        "毛 R 应等于 (入场−收盘)/1R，实际 %r" % (r,))


def test_B_收盘站上去就不算收不过去():
    """收在 96 下方 = 这个位被破了，不该判成"收不过去"。"""
    sig = _sig(side="short", entry=100.0, stop=101.0)
    lines = {"up": ([], []), "dn": ([T0], [96.0])}
    bars5 = _bars5_from(10, [
        (100, 100.5, 99.6, 100.0),
        (100, 100.4, 95.0, 95.5),       # 收在 95.5，已穿过 96
    ])
    r = _settle(sig, bars5, mode="B", lines=lines)
    assert r["exit_reason"] in ("open", "timeout"), (
        "收盘站上去说明位被破了，不该算收不过去：%r" % (r,))


def test_线要已就绪才能用():
    """★ 防偷未来：`line_ready_ms` 晚于决策时刻的行不许用。"""
    series = ([1000, 2000], [96.0, 97.0])
    assert B.line_at(series, 1500) == 96.0, "1500 时只有 1000 那行就绪"
    assert B.line_at(series, 2000) == 97.0
    assert B.line_at(series, 500) is None, "还没任何一行就绪"


def test_反向位方向不对时不参与():
    """做多但上线在入场价**下方** = 那个位早被穿过去了。

    拿它当止盈目标会让第一根 K 线就"收不过去"平仓，等于给每笔单
    加一个假的立即出场。这种情况按规格 R8「退化为 A」。
    """
    sig = _sig(side="long", entry=100.0, stop=99.0)
    lines = {"up": ([T0], [95.0]), "dn": ([], [])}   # 上线 95 < 入场 100
    assert B._opposite_line(lines, sig) is None


# ---------------------------------------------------------------- 止损窗口

def test_止损窗口按规格第4节():
    """窗口 0.67%~1.618%：下界由成本定，上界由 22x 爆仓距定。"""
    sigs = [_sig(risk_pct=0.009), _sig(risk_pct=0.4), _sig(risk_pct=0.9),
            _sig(risk_pct=1.6), _sig(risk_pct=2.5)]
    kept = B.filter_by_stop_window(sigs)
    # 窗口 [0.67, 1.618]：0.9 与 1.6 在内；0.009 / 0.4 / 2.5 在外
    assert len(kept) == 2, "应留 2 个，实际 %d" % len(kept)
    assert all(B.MIN_RISK_PCT <= s["risk_pct"] <= B.MAX_RISK_PCT for s in kept)


def test_止损窗口的上下界必须来自成本和爆仓距而不是随手填的():
    """把两个边界算一遍，防止有人把它们改成"跑得好看"的值。"""
    fee_rt = 0.0010                      # 规格 §4：市价往返 0.10%
    # MIN_RISK_PCT 本身已经是百分数（0.67 表示 0.67%），不要再乘 100
    want_lo = fee_rt / 0.15 * 100.0      # = 0.667%
    assert abs(B.MIN_RISK_PCT - want_lo) < 0.01, (
        "下界必须满足 费/1R = 0.0010/stop_pct <= 0.15（应约 0.667%%）")
    liq_pct = (1.0 / 22.0 - 0.005) * 100.0      # 22x 爆仓距 4.045%
    assert abs(B.MAX_RISK_PCT - liq_pct / 2.5) < 0.01, (
        "上界必须是 爆仓距 / safety_multiple(2.5)")
