# -*- coding: utf-8 -*-
"""「15m回调通道多」**专属出场**的守门测试（2026-12-15）。

用户原话（本文件的唯一口径来源）：

    「在 5m 入场后，如果 15m 收盘跌破了，我们要挂最低点价格触发出场，
      这个是原有的设计，我希望确保它生效！」

★ 本文件不是「再测一遍能不能跑」，是把上面那句话里的**每一个分句**
  钉到一行具体代码上。每条的 docstring 首行都写了 thesis.py:行号 ——
  改那一行，这一条就该红；不红说明这里钉的不是它。

    T1  thesis.py:2442-2443  成交当根破位 → 挂**该根最低价**（不是收盘）
    T2  thesis.py:3028       成交当根自己不许触发（同根触发 = 自欺）
    T3  thesis.py:3029-3042  从下一根起触到 → 平在**挂单价**
    T4  thesis.py:2425       没破位就不挂止损
    T5  thesis.py:2469-2473  非成交当根破位 → **只打标记**，不平
    T6  thesis.py:3044-3070  3 根 5m 连续收盘在外才平，价 = 确认那根收盘
    T7  thesis.py:3071-3074  中途收回通道内 → 计数清零，不平
    T8  thesis.py:3046-3049  没有 5m 序列 → 不判「有效跌破」（不拿 15m 顶替）
    T9  thesis.py:2442       AST 不变量：low_stop 的挂单价只能来自 bar.l / bar.h
    T10 thesis.py:222-235    三条专属出场互斥且穷尽，公共止盈一个都不许进

★ 数据：
  · 边界用**手搓 K 线**（钉行号要的是可控的 h/l/c，不是行情）；
  · 结论用**真实回放**（data/mp_klines.db，15m + 5m，只读打开）——
    手搓 K 线证明不了「产出来的价就是那条通道线」，也证明不了
    「真实候选里真的会走到 low_stop」（当前 47 条：14 low_stop /
     12 有效跌破 / 6 熔断 / 15 结构止损）。

★ 这是**守门**测试，所以两条约束写死：
  1. 不许 sleep、不许联网、**不许写库**（行情库以 mode=ro 打开）；
  2. 真实回放里的每个价位都用原始 K 线**独立复算**一遍，
     不拿状态机自己的结论给自己作证。
"""
import ast
import os
import sqlite3
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import pending_plan as PP          # noqa: E402
from ai_trader.trading import policy                      # noqa: E402
from ai_trader.trading import thesis as T                 # noqa: E402

THESIS_PY = os.path.join(ROOT, "ai_trader", "trading", "thesis.py")

#: 15m 网格起点。必须对齐到 15m 边界（状态机用 floor(ts/900000) 归桶）。
BASE = 1_699_999_200_000
assert BASE % 900_000 == 0
BAR_MS = 900_000
SUB_MS = 300_000

#: 手搓序列的价位：挂 100、结构止损 95、通道下沿 99（做多，收盘 < 99 = 破位）。
ENTRY = 100.0
STOP = 95.0
CHAN = 99.0


# ════════════════════════════════════════════════════════════════════
# 造 K 线 / 造预期（只在钉边界时用）
# ════════════════════════════════════════════════════════════════════

def _bar(ts, o, h, l, c):
    return types.SimpleNamespace(ts=int(ts), o=float(o), h=float(h),
                                 l=float(l), c=float(c))


def _b15(i, o, h, l, c):
    return _bar(BASE + i * BAR_MS, o, h, l, c)


def _subs(i, o, h, l, closes):
    """一根 15m 里的 3 根 5m。h/l 全桶共用（不引入额外触发）。"""
    out = []
    prev = float(o)
    for k, cc in enumerate(closes):
        out.append(_bar(BASE + i * BAR_MS + k * SUB_MS, prev, h, l, cc))
        prev = float(cc)
    return out


def _chan_thesis(**kw):
    """一条 chan_pb 的**持仓前**预期。

    ★ 通道线走 chan_level（生产载体，thesis.py:1766-1768），
      invalid_close_price 显式置 0 —— 那个键执行的是「单根 15m 收盘越界
      即平」，与本策略的「3 根 5m 确认」不是一回事（thesis.py:3207-3212）。
    """
    base = dict(thesis_id="chan-guard", kind=T.CHAN_PB_KIND, direction=T.UP,
                order_price=ENTRY, stop_price=STOP, target_price=0.0,
                order_type=T.ORDER_LIMIT, family=T.FAMILY_TREND,
                chan_level=CHAN, invalid_close_price=0.0, horizon_min=90)
    base.update(kw)
    th = T.Thesis(**base)
    th.validate()
    return th


def _run(bars, fine=None, **kw):
    return T.run(_chan_thesis(**kw), bars, T.LineBook(), None,
                 entry_bars=fine)


def _reasons(res):
    return [str(getattr(a, "reason", "")) for a in res.actions]


def _closes(res):
    return [a for a in res.actions if str(getattr(a, "kind", "")) == "close"]


def _trans(res, to_state, **match):
    out = []
    for t in res.transitions:
        if t.to_state != to_state:
            continue
        if all(t.evidence.get(k) == v for k, v in match.items()):
            out.append(t)
    return out


#: 「成交当根收盘就破位」的最小序列：bar0 挂单，bar1 成交且收盘破位，
#: bar2 不触止损价，bar3 才触到。
def _broken_on_fill_bars():
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 98.5, 98.8),    # low 98.5 <= 100 → 成交；收盘 98.8 < 99
        _b15(2, 98.8, 99.0, 98.6, 98.9),      # 最低 98.6 > 98.5 → 不许平
        _b15(3, 98.9, 99.0, 98.4, 98.6),      # 最低 98.4 <= 98.5 → 触价平在 98.5
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.0, 101.2, 98.5, [100.2, 99.5, 98.8])
    fine += _subs(2, 98.8, 99.0, 98.6, [98.9, 98.8, 98.9])
    fine += _subs(3, 98.9, 99.0, 98.4, [98.8, 98.6, 98.6])
    return bars, fine


#: 「成交当根没破位，第二根才破位」的序列：用来钉 T5/T6/T7/T8。
def _break_after_fill_bars(closes_of_bar3):
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),    # low 99.9 <= 100 → 成交；收盘 100.6 > 99
        _b15(2, 100.6, 100.7, 98.7, 98.8),     # 收盘 98.8 < 99 → 只打标记
        _b15(3, 98.8, 98.9, 97.9, closes_of_bar3[-1]),
    ]
    fine = [
        _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5]),
        _subs(1, 101.0, 101.2, 99.9, [100.1, 100.4, 100.6]),
        _subs(2, 100.6, 100.7, 98.7, [99.8, 99.2, 98.8]),
        _subs(3, 98.8, 98.9, 97.9, closes_of_bar3),
    ]
    return bars, [b for group in fine for b in group]


# ════════════════════════════════════════════════════════════════════
# T1 · 成交当根收盘跌破 → 不平仓，改挂**该根最低价**
#     thesis.py:2420-2455
# ════════════════════════════════════════════════════════════════════

def test_T1_fill_bar_break_arms_the_low_not_the_close():
    """thesis.py:2442-2443 _chan_stop = (float(bar.l) if UP else float(bar.h))。

    断言（三条，缺一条就不能证明「挂的是最低价」）：
      · 成交当根**没有任何 close 动作**（不砸收盘）；
      · 那条 FILLED 事件的 evidence 里 chan_stop_price == 该根 low；
      · 挂单价既不是该根 close、也不是该根 open（排除「刚好相等」）。
    """
    bars, fine = _broken_on_fill_bars()
    res = _run(bars[:2], [b for b in fine if b.ts < BASE + 2 * BAR_MS])

    assert _closes(res) == [], (
        "成交当根收盘 %.2f 已跌破通道 %.2f，但出现 close 动作：%s —— "
        "「破位不砸收盘」被改回「按收盘平」了（thesis.py:2426-2440 那一支）"
        % (bars[1].c, CHAN, _reasons(res)))
    assert res.state == T.FILLED

    armed = _trans(res, T.FILLED, chan_stop_price=98.5)
    assert len(armed) == 1, (
        "没有一条 FILLED 事件带 chan_stop_price=98.5（成交当根最低价）：%s"
        % [(t.to_state, sorted(t.evidence)) for t in res.transitions])
    ev = armed[0].evidence
    assert float(ev["chan_stop_price"]) == pytest.approx(bars[1].l) == 98.5
    # 排除「挂的是收盘 / 开盘」这两种看起来也说得通的值
    assert float(ev["chan_stop_price"]) != pytest.approx(float(bars[1].c))
    assert float(ev["chan_stop_price"]) != pytest.approx(float(bars[1].o))
    # thesis.py:2453-2454：事件里必须带成交根与离场口径，事后能复盘
    assert int(ev["fill_15m_ts"]) == int(bars[1].ts)
    assert ev["exit_mode"] == T.CHAN_EXIT_LOW_STOP
    # 状态也要交出去（不落库的话重启就丢，thesis.py:2541）
    assert float(res.chan_stop_price) == pytest.approx(98.5)
    assert int(res.chan_break_ts) == 0, "low_stop 模式不该再打「待确认」标记"
    # 口径前提：chan_exit_mode 空串按 low_stop 解释（thesis.py:841）
    assert T.chan_exit_mode_of(_chan_thesis()) == T.CHAN_EXIT_LOW_STOP


# ════════════════════════════════════════════════════════════════════
# T2 · 成交当根自己不许触发止损（同根不自欺）
#     thesis.py:3023-3028
# ════════════════════════════════════════════════════════════════════

def test_T2_low_stop_cannot_fire_on_the_fill_bucket_itself():
    """thesis.py:3028 sb_ts >= int(fill_15m_ts) + bar_ms15。

    ★ 为什么必须单测这一行：run() 里这张止损是在**成交当根的 15m 收盘**
      才挂上的，所以正常推进中同一桶的 5m 天然排在它之前 —— 光靠端到端
      回放**打不死**这行判据。这里直接把「已挂上止损 + 子根时刻还在成交桶
      里」这一状态喂进去，才是这行的真实使用场景（引擎重启后按库里的
      chan_stop_price 重建、5m 缓冲里还留着当桶的尾巴）。
    """
    th = _chan_thesis()
    fill_ts = BASE + BAR_MS
    events = []

    def emit(to_state, verdict, reason, evidence, bar_ts, action=None):
        events.append((to_state, reason, dict(evidence), int(bar_ts)))

    # 成交桶里的 5m 子根：最低价正好 = 挂单价（这就是「同根」）
    sub_in_fill_bucket = _bar(fill_ts, 101.0, 101.2, 98.5, 98.8)
    out = T._chan_hold_5m(th, sub_in_fill_bucket, fill_ts, emit,
                          stop_px=98.5, level=CHAN, break_ts=0, confirm_ts=0,
                          fill_15m_ts=fill_ts, has_5m=True,
                          interval_ms=BAR_MS, sub_ms=SUB_MS)
    assert out["closed"] is False, (
        "成交当根（sb_ts=%d）自己触发了 low_stop —— 那一根的最低价就是这个"
        "止损价，同根触发等于用刚写下的价再成交一次" % fill_ts)
    assert events == [], "同根不许有任何出场事件：%r" % (events,)

    # 成交桶的最后那根 5m 也不行（它的收盘就是 15m 收盘）
    out = T._chan_hold_5m(th, _bar(fill_ts + 2 * SUB_MS, 99.5, 99.6, 98.5,
                                   99.6),
                          fill_ts + 2 * SUB_MS, emit,
                          stop_px=98.5, level=CHAN, break_ts=0, confirm_ts=0,
                          fill_15m_ts=fill_ts, has_5m=True,
                          interval_ms=BAR_MS, sub_ms=SUB_MS)
    assert out["closed"] is False and events == []

    # 下一根 15m 的第一个 5m（sb_ts 正好 = fill + 15m）→ 必须触发
    out = T._chan_hold_5m(th, _bar(fill_ts + BAR_MS, 98.8, 99.0, 98.4, 98.6),
                          fill_ts + BAR_MS, emit,
                          stop_px=98.5, level=CHAN, break_ts=0, confirm_ts=0,
                          fill_15m_ts=fill_ts, has_5m=True,
                          interval_ms=BAR_MS, sub_ms=SUB_MS)
    assert out["closed"] is True, "下一根 15m 起触到挂单价却没平 —— 止损挂上就等于白挂"
    assert [e[0] for e in events] == [T.CLOSED_THESIS]
    assert events[0][2]["close_reason"] == T.CHAN_BREAK_STOP_REASON

    # ---- 端到端：整条 run 里，同一桶内探到挂单价也一次都不许平 ----
    bars, fine = _broken_on_fill_bars()
    res = _run(bars[:2], [b for b in fine if b.ts < BASE + 2 * BAR_MS])
    assert T.CHAN_BREAK_STOP_REASON not in _reasons(res)
    assert res.state == T.FILLED


# ════════════════════════════════════════════════════════════════════
# T3 · 从下一根起触到最低价 → 平，price == 挂单价
#     thesis.py:3029-3042
# ════════════════════════════════════════════════════════════════════

def test_T3_touch_prices_out_at_the_armed_stop():
    """thesis.py:3030 _px = float(out["stop_px"]) + 3039 price=_px。

    ★ 关键在**不被重新取值**：触发那根的最低价是 98.4、收盘是 98.6，
      而挂单价是 98.5 —— 三个数互不相等，所以「price 用了哪一个」一目了然。
    """
    bars, fine = _broken_on_fill_bars()
    res = _run(bars, fine)

    assert res.state == T.CLOSED_THESIS
    closes = _closes(res)
    assert len(closes) == 1, "平仓动作数量不是 1：%s" % _reasons(res)
    act = closes[0]
    assert act.reason == T.CHAN_BREAK_STOP_REASON == "chan_break_low_stop"
    assert float(act.price) == pytest.approx(98.5), (
        "出场价 %.4f != 挂单价 98.5（触发根 l=98.4 / c=98.6）" % act.price)
    assert float(act.price) != pytest.approx(float(bars[3].l)), "按触发根最低价重新取值了"
    assert float(act.price) != pytest.approx(float(bars[3].c)), "按触发根收盘落地了"
    # 只平一次：low_stop 平掉之后同一根不许再来一条
    assert [a.reason for a in closes] == [T.CHAN_BREAK_STOP_REASON]
    # 出场那根是**下一根起**（thesis.py:3028）
    term = [t for t in res.transitions if t.to_state in T.TERMINAL_STATES]
    assert term and int(term[-1].bar_ts) >= BASE + 2 * BAR_MS
    # 事件里的 close_reason 是归因主键（thesis.py:3036）
    assert term[-1].evidence.get("close_reason") == T.CHAN_BREAK_STOP_REASON


# ════════════════════════════════════════════════════════════════════
# T4 · 没跌破就不挂止损
#     thesis.py:2425（分支入口 if _chan_broken(float(bar.c))）
# ════════════════════════════════════════════════════════════════════

def test_T4_no_break_means_no_stop_armed():
    """thesis.py:2422-2425 —— 挂 low_stop 的**前置条件**是收盘真破位。

    反证方向：如果这一支无条件执行，成交当根的最低价就会被当成止损价，
    后续任何一次正常回踩都会把仓位平掉（等于给策略装了一个看不见的
    紧止损，出场分布全换且不报错）。
    """
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),   # low 99.9 <= 100 → 成交；收盘 100.6 > 99
        _b15(2, 100.6, 100.8, 99.85, 100.2),  # 走到成交当根最低价 99.9 之下
        _b15(3, 100.2, 100.4, 99.7, 100.1),   # 再往下碰 99.7
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.0, 101.2, 99.9, [100.1, 100.4, 100.6])
    fine += _subs(2, 100.6, 100.8, 99.85, [100.4, 100.3, 100.2])
    fine += _subs(3, 100.2, 100.4, 99.7, [100.3, 100.2, 100.1])

    res = _run(bars, fine)

    assert float(res.chan_stop_price) == 0.0, (
        "收盘 100.6 没跌破通道 99，却挂上了 chan_stop_price=%.4f —— "
        "挂单前提（thesis.py:2425）被旁路了" % res.chan_stop_price)
    assert not _trans(res, T.FILLED, chan_stop_price=99.9), (
        "把成交当根最低价 99.9 当成止损挂上了")
    assert T.CHAN_BREAK_STOP_REASON not in _reasons(res), (
        "价格只是碰到成交当根最低价（99.85/99.7），却按 low_stop 平了")
    assert res.state == T.FILLED, "还在持仓"


# ════════════════════════════════════════════════════════════════════
# T5 · 非成交当根破位 → 只打标记，不许立刻平
#     thesis.py:2456-2483（尤其 2469-2473）
# ════════════════════════════════════════════════════════════════════

def test_T5_break_after_fill_only_marks_it():
    """thesis.py:2473 _chan_break_ts = int(ts) —— **只打标记**。

    ★ 这一条就是用户口述设计与代码的**分叉点**（见报告「待用户裁决的偏离」）：
      用户说「15m 收盘跌破就挂最低点止损」，而代码在**非成交当根**上不挂
      止损，只置 chan_break_ts 等 3 根 5m 确认（T6）。这里钉的是**当前
      实现**：破位那根一个 close 动作都没有、也不挂 low_stop。
    """
    bars, fine = _break_after_fill_bars([98.5, 98.3, 98.1])
    # 只跑到破位那根：确认还没机会发生
    res = _run(bars[:3], [b for b in fine if b.ts < BASE + 3 * BAR_MS])

    assert _closes(res) == [], (
        "非成交当根破位（收盘 98.8 < 通道 99）当场平了：%s —— "
        "单根 15m 越界只是「标记待确认」，不是平仓信号" % _reasons(res))
    assert int(res.chan_break_ts) == int(bars[2].ts), (
        "破位锚点没打上（chan_break_ts=%r，应为 %d）—— 没有锚点，"
        "后面的 3 根 5m 确认永远不会启动" % (res.chan_break_ts, bars[2].ts))
    assert int(res.chan_confirm_ts) == 0, "还没开始数 5m 根数"
    assert float(res.chan_stop_price) == 0.0, (
        "非成交当根破位也挂了最低价止损 —— 那是 T5 要钉住的**设计偏离**，"
        "若这是有意的，必须同时改 thesis.py:2469-2483 与用户口径")
    # 标记事件本身必须带上锚点与需要的根数（thesis.py:2478-2482）
    mark = _trans(res, T.FILLED, chan_break_ts=int(bars[2].ts))
    assert mark, "没有「标记已破位待确认」的事件"
    assert int(mark[0].evidence["need_bars"]) == T.CHAN_CONFIRM_BARS


# ════════════════════════════════════════════════════════════════════
# T6 · 3 根 5m 连续收盘在外才平，价 = 确认那根 5m 收盘
#     thesis.py:3044-3070
# ════════════════════════════════════════════════════════════════════

def test_T6_three_5m_closes_confirm_and_price_is_the_third_close():
    """thesis.py:3054-3056 —— _n = (sb_ts - confirm_ts)//sub_ms + 1，
    >= CHAN_CONFIRM_BARS 才平，_px = float(bar.c) 是**那根 5m 的收盘**。

    反证：把 CHAN_CONFIRM_BARS 改成 2（thesis.py:222），这条必须红。
    """
    bars, fine = _break_after_fill_bars([98.5, 98.3, 98.1])
    res = _run(bars, fine)

    assert res.state == T.CLOSED_THESIS
    closes = _closes(res)
    assert len(closes) == 1
    assert closes[0].reason == T.CHAN_BREAK_REASON == "chan_effective_break"
    third_5m_ts = bars[3].ts + 2 * SUB_MS
    assert float(closes[0].price) == pytest.approx(98.1), (
        "出场价 %.4f != 第 3 根 5m 的收盘 98.1" % closes[0].price)
    assert int(res.chan_confirm_ts) == int(bars[3].ts), (
        "确认窗口起点不是第一根在外的 5m：%r" % res.chan_confirm_ts)
    term = [t for t in res.transitions if t.to_state in T.TERMINAL_STATES]
    assert int(term[-1].bar_ts) == third_5m_ts, (
        "平在 %d，不是第 3 根 5m（%d）—— 确认根数不是 3"
        % (term[-1].bar_ts, third_5m_ts))
    assert int(term[-1].evidence["confirm_bars"]) == T.CHAN_CONFIRM_BARS == 3
    # 5m 时钟必须**严格晚于破位那根 15m**（thesis.py:3048-3050）
    assert int(res.chan_break_ts) == int(bars[2].ts)
    assert int(res.chan_confirm_ts) >= int(res.chan_break_ts) + BAR_MS


# ════════════════════════════════════════════════════════════════════
# T7 · 中途收回通道内 → 计数清零，不平
#     thesis.py:3071-3074
# ════════════════════════════════════════════════════════════════════

def test_T7_one_reclaim_resets_the_count_and_nothing_closes_early():
    """thesis.py:3071-3074 else: out["confirm_ts"] = 0。

    构造：2 根在外 + 1 根收回 + 再 3 根在外。
    断言：前面的计数**清零**（不平），只有最后那组触发，而且只平一次。
    """
    # ★ 5m 的收回根不能是桶里**最后**那根：那根的收盘就是 15m 收盘，
    #   一收回就把「已破位」整个关窗（thesis.py:2456-2468，另一条规则）。
    #   这里让第 2 根 5m 收回、第 3 根又跑到外面 —— 15m 收盘仍在通道外。
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),   # 成交
        _b15(2, 100.6, 100.7, 98.7, 98.8),    # 破位 → 打标记
        _b15(3, 98.8, 99.6, 97.8, 98.3),      # 5m: 98.5 在外 → 99.5 收回 → 98.3 又在外
        _b15(4, 98.3, 98.4, 96.8, 97.0),      # 5m: 98.0, 97.5, 97.0
    ]
    fine = []
    fine += _subs(0, 101.0, 102.0, 100.5, [101.2, 101.4, 101.5])
    fine += _subs(1, 101.0, 101.2, 99.9, [100.1, 100.4, 100.6])
    fine += _subs(2, 100.6, 100.7, 98.7, [99.8, 99.2, 98.8])
    fine += _subs(3, 98.8, 99.6, 97.8, [98.5, 99.5, 98.3])
    fine += _subs(4, 98.3, 98.4, 96.8, [98.0, 97.5, 97.0])

    res = _run(bars, fine)

    assert res.state == T.CLOSED_THESIS
    closes = _closes(res)
    assert len(closes) == 1, (
        "平了 %d 次：%s —— 收回那根必须清零重新数，不是累计 3 根"
        % (len(closes), [a.reason for a in closes]))
    assert closes[0].reason == T.CHAN_BREAK_REASON
    # 收回之后从 98.3 重新数：98.3(1) → 98.0(2) → 97.5(3) = 确认根
    assert float(closes[0].price) == pytest.approx(97.5), (
        "出场价 %.4f != 97.5 —— 计数没有从收回之后重新开始"
        "（把 98.5 也算进来的话，会提前在 98.3 就平）" % closes[0].price)
    assert int(res.chan_confirm_ts) == int(bars[3].ts) + 2 * SUB_MS, (
        "确认起点 %r 不是收回之后的下一根 5m" % res.chan_confirm_ts)
    term = [t for t in res.transitions if t.to_state in T.TERMINAL_STATES]
    assert int(term[-1].bar_ts) == bars[4].ts + SUB_MS
    # 收回只清**计数**，不动破位锚点（thesis.py:3072-3073：
    # 「锚点保留，下一根 5m 重新开始数」）
    assert int(res.chan_break_ts) == int(bars[2].ts), (
        "5m 收回把破位锚点也清掉了：%r —— 那样这条破位就再也不会被确认"
        % res.chan_break_ts)
    # ★ 记录当前行为（2026-12-15 实测）：5m 级收回**一个事件都不发**
    #   （thesis.py:3071-3074 只有一句赋值），而 15m 级收回会发
    #   「认错窗口关闭」（thesis.py:2459-2466）。两者不对称，见报告「发现」。
    assert not [t for t in res.transitions if "收回通道" in t.reason], (
        "5m 级收回开始发事件了 —— 那是好事，但请同步更新这条"
        "「记录当前行为」的断言与报告")


# ════════════════════════════════════════════════════════════════════
# T8 · 没有 5m 序列时不判「有效跌破」
#     thesis.py:3044-3049
# ════════════════════════════════════════════════════════════════════

def test_T8_without_5m_there_is_no_effective_break():
    """thesis.py:3046-3049 —— and has_5m：**不拿 3 根 15m 顶替 3 根 5m**。

    两条规则（3 根 5m 确认 vs 3 根 15m）在回测里的出场分布完全不同，
    顶替会静默变成另一条策略。
    """
    bars = [
        _b15(0, 101.0, 102.0, 100.5, 101.5),
        _b15(1, 101.0, 101.2, 99.9, 100.6),    # 成交
        _b15(2, 100.6, 100.7, 98.7, 98.8),     # 破位 → 标记
        _b15(3, 98.8, 98.9, 97.9, 97.5),       # 收盘仍在 99 外
        _b15(4, 97.5, 97.6, 96.9, 96.5),
        _b15(5, 96.5, 96.6, 95.4, 96.0),       # 连续 3 根 15m 在外（97.5/96.5/96.0）
    ]
    res = _run(bars)          # ★ 不给 entry_bars

    assert T.CHAN_BREAK_REASON not in _reasons(res), (
        "没有 5m 序列却判了「有效跌破」：%s —— 那是拿 3 根 15m 顶替了"
        " 3 根 5m，等于换了一条规则" % _reasons(res))
    assert res.state == T.FILLED
    assert int(res.chan_break_ts) == int(bars[2].ts), "标记照打，只是不确认"
    assert int(res.chan_confirm_ts) == 0
    # 结构止损没被走到（最低 95.4 > 95），所以「没平」不是被别的规则盖住了
    assert T.CHAN_BREAK_STOP_REASON not in _reasons(res)


# ════════════════════════════════════════════════════════════════════
# T9 · AST 不变量：low_stop 的挂单价只能来自 bar.l / bar.h
#     thesis.py:2442-2443
# ════════════════════════════════════════════════════════════════════

def _px_sources(node):
    """表达式里出现的 bar.<attr> 属性集合。"""
    out = set()
    for n in ast.walk(node):
        if (isinstance(n, ast.Attribute) and isinstance(n.attr, str)
                and isinstance(n.value, ast.Name) and n.value.id == "bar"):
            out.add(n.attr)
    return out


def test_T9_ast_the_stop_price_can_only_come_from_the_bar_extremes():
    """AST 扫 thesis.py：**全文件只有一处**把「破位当根极值」写成止损，
    而且那一处只许读 bar.l / bar.h，**不许**读 bar.c。

    ★ 为什么用 AST 而不是 grep：_chan_stop = 在本文件里还有另外 3 处
      （1769 从 thesis 接、1778 从 resume 接、2217 从返回值接）——
      字符串匹配分不清「接线」和「定价」。
    """
    with open(THESIS_PY, "r", encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)

    priced = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if "_chan_stop" not in names:
            continue
        srcs = _px_sources(node.value)
        if srcs & {"l", "h", "c", "o"}:
            priced.append((node.lineno, sorted(srcs)))

    assert len(priced) == 1, (
        "thesis.py 里有 %d 处用 K 线价给 _chan_stop 定价：%s —— "
        "low_stop 的挂单价必须只有一个来源" % (len(priced), priced))
    lineno, srcs = priced[0]
    # 2026-12-16：上面插入了「熊市1h反弹ema200做空」的持仓期分支（18 行），
    #   定价行 2442 → 2460；语义断言（只住 h/l、不含 c）一字没改。
    # 2026-12-17：`_touch_price()` 补做空侧修复注释（+10 行），2460 → 2470；
    #   语义断言一字没改。
    # 2026-12-17 S4：thesis.py 新增 `entry_stale_reason()`（+36 行），2470 → 2506；
    #   语义断言仍一字没改。
    assert lineno == 2506, (
        "定价那行挪到了 %d（原 2506）—— 这份测试的行号锚点要跟着更新" % lineno)
    assert "c" not in srcs, (
        "thesis.py:%d 的 _chan_stop 读了 bar.c（收盘）—— 用户要的是"
        "「挂最低点价格」，读收盘就变成「按收盘平」：%s" % (lineno, srcs))
    assert srcs == ["h", "l"], (
        "定价没有同时覆盖 l/h（做多用 l、做空用 h）：%s" % (srcs,))


# ════════════════════════════════════════════════════════════════════
# T10 · 三条出场互斥且穷尽（结构 + 真实回放）
#     thesis.py:222-235（常量）· 2988-3075（_chan_hold_5m）· 2420-2506
# ════════════════════════════════════════════════════════════════════

#: chan_pb 允许出现的**全部**出场原因（结构止损也算：它是唯一保留的价格事实闸）。
CHAN_ALLOWED_REASONS = frozenset({
    T.CHAN_BREAK_STOP_REASON,      # chan_break_low_stop
    T.CHAN_BREAK_REASON,           # chan_effective_break
    T.CHAN_HORIZON_REASON,         # chan_time_horizon
    "stop",                        # 结构止损
})

#: 公共止盈类 reason —— 本策略按 kind 豁免，一个都不许出现。
PUBLIC_TP_REASON_SAMPLES = ("surge_tp", "trail_tp", "_erm_protect",
                            "surge_amplitude", "erm_protect")


def test_T10a_ast_chan_exit_helper_emits_only_the_two_break_reasons():
    """_chan_hold_5m() 里所有 Action(reason=...) 只能是那两条。

    ★ 运行时样本只能证明「跑到的没越界」，AST 才能证明「没跑到的也不会」。
      第三条（48h 熔断）在粗周期那段，不归它管 —— 所以这里是**恰好两条**。
    """
    with open(THESIS_PY, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read())
    fn = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_chan_hold_5m":
            fn = node
    assert fn is not None, "thesis.py 里找不到 _chan_hold_5m()"

    reasons = set()
    for n in ast.walk(fn):
        if not isinstance(n, ast.Call):
            continue
        if not (isinstance(n.func, ast.Name) and n.func.id == "Action"):
            continue
        for kw in n.keywords:
            if kw.arg == "reason" and isinstance(kw.value, ast.Name):
                # 常量名 → 常量的**值**（归因主键是那个字符串本身）
                reasons.add(str(getattr(T, kw.value.id)))
    assert reasons <= {T.CHAN_BREAK_STOP_REASON, T.CHAN_BREAK_REASON}, (
        "_chan_hold_5m 里出现了策略外的出场 reason：%s" % sorted(reasons))
    assert reasons == {T.CHAN_BREAK_STOP_REASON, T.CHAN_BREAK_REASON}, (
        "_chan_hold_5m 应当只负责 low_stop 与有效跌破两条，实际：%s"
        % sorted(reasons))


# ---------------------------------------------------------------- 真实回放

DB = os.path.join(ROOT, "data", "mp_klines.db")
_HAS_DB = os.path.exists(DB)


def _load_klines(iv):
    """只读打开行情库（mode=ro）。**绝不**以可写方式打开。"""
    from ai_trader.trading.multipin import Bar
    uri = "file:%s?mode=ro" % DB.replace("\\", "/")
    con = sqlite3.connect(uri, uri=True)
    try:
        rows = con.execute(
            "select open_time,o,h,l,c,v from klines where interval=?"
            " order by open_time", (iv,)).fetchall()
    finally:
        con.close()
    return [Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                float(r[4]), float(r[5])) for r in rows]


@pytest.fixture(scope="module")
def real():
    """真实回放：探测器给出的**全部**候选，逐条跑完整状态机。

    ★ 走的是**生产同一条链**：
        chan_pb_long.detect_long → plan（与 plan_source._chan_pb_plans 同形）
          → pending_plan.to_thesis（通道线 → chan_level）
          → thesis.run（entry_bars=5m、chan_band=engine 自己那个回调）
      唯一被替换的是「交易所 IO」，那本来就不在状态机里。
    """
    if not _HAS_DB:
        pytest.skip("没有 data/mp_klines.db，真实回放跑不起来")
    import datetime as dt

    from ai_trader.trading import chan_pb_long as CH
    from ai_trader.trading.engine import DecisionEngine

    b15 = _load_klines("15m")
    b5 = _load_klines("5m")
    if len(b15) < 1000 or len(b5) < 3000:
        pytest.skip("行情太少（15m=%d / 5m=%d）" % (len(b15), len(b5)))
    i15 = {b.ts: i for i, b in enumerate(b15)}
    local = dt.timedelta(hours=8)

    def fmt(ms):
        return (dt.datetime.utcfromtimestamp(ms / 1000.0) + local
                ).strftime("%Y-%m-%d %H:%M")

    # ★ 不过滤「成交根 == 确认根」：那个偏移是**探测器口径**（2026-12-15 起
    #   挂单在确认根收盘之后才存在，所以 fill_i > confirm_i 是常态）。本文件
    #   守的是**出场**，出场逻辑在成交之后才开始，与成交落在哪一根无关 ——
    #   钉死偏移反而会让这份守门测试跟着探测器一起漂。
    sigs = list(CH.detect_long(b15, fine5=b5))
    assert sigs, "真实行情里一条「15m回调通道多」候选都没有：数据或探测器坏了"

    params = PP.PendingParams()
    prm = CH.production_params()
    recs = []
    for s in sigs:
        ci = int(s.confirm_i)
        plan = PP.Plan(
            kind=CH.KIND, direction=PP.UP, order_type=T.ORDER_LIMIT,
            bar_index=ci, bar_ts=int(b15[ci].ts),
            order_price=float(s.entry), stop_price=float(s.stop),
            target_price=0.0, bar_space="15m",
            # 与 plan_source._chan_pb_plans 同一组键（通道线只走 invalid_price）
            evidence=s.evidence({
                "detector": "chan_pb_long.detect_long",
                "invalid_price": round(float(s.invalid_price), 4),
                "chan_exit_mode": str(prm.chan_exit_mode),
                "horizon_bars": int(prm.horizon),
            }),
            claim_ts=int(b15[ci].ts), claim_on_entry=False,
            family=T.FAMILY_TREND)
        plan.validate(ref_price=None)
        th = PP.to_thesis(plan, thesis_id="real-%d" % ci, params=params)
        end = min(len(b15), ci + 261)
        lo = int(b15[ci].ts) - BAR_MS
        hi = int(b15[end - 1].ts) + BAR_MS
        subs = [b for b in b5 if lo <= b.ts < hi]
        band = DecisionEngine._pending_chan_band_fn(b15[:end])
        res = T.run(th, b15[ci:end], T.LineBook(), None,
                    entry_bars=subs, chan_band=band)
        closes = _closes(res)
        term = [t for t in res.transitions if t.to_state in T.TERMINAL_STATES]
        fill_bucket = ((int(res.fill_bar_ts) // BAR_MS) * BAR_MS
                       if res.fill_bar_ts else 0)
        recs.append(dict(
            at=fmt(int(b15[ci].ts)), ci=ci, plan=plan, th=th, res=res,
            reason=(closes[0].reason if closes else ""),
            price=(float(closes[0].price) if closes else 0.0),
            n_closes=len(closes),
            fill_bucket=fill_bucket,
            exit_ts=(int(term[-1].bar_ts) if term else 0),
            b15=b15, b5=b5, i15=i15,
        ))
    return recs


def _by_reason(recs, reason):
    return [r for r in recs if r["reason"] == reason]


def test_T10b_real_sample_reasons_are_exhaustive_and_exclusive(real):
    """真实回放样本里，出场原因只能是那四条，公共止盈一个都不许进。"""
    assert policy.is_public_tp_exempt(T.CHAN_PB_KIND) is True, (
        "本策略没有按 kind 豁免公共止盈 —— surge_tp / ERM 保护位会在"
        "通道规则之前把仓位平掉，出场分布被截断")
    for r in real:
        if not r["reason"]:
            continue
        assert r["reason"] in CHAN_ALLOWED_REASONS, (
            "%s 的出场原因 %r 不在允许集合内（%s）"
            % (r["at"], r["reason"], sorted(CHAN_ALLOWED_REASONS)))
        assert r["reason"] not in PUBLIC_TP_REASON_SAMPLES, (
            "%s 被公共止盈平掉了：%r" % (r["at"], r["reason"]))
        assert r["n_closes"] == 1, (
            "%s 平了 %d 次（出场必须互斥、只留一个结果）"
            % (r["at"], r["n_closes"]))
    # 样本必须真的覆盖到专属出场，否则这条测试会靠「止损兜底」一直绿
    assert _by_reason(real, T.CHAN_BREAK_STOP_REASON), "样本里没有一笔走 low_stop"
    assert _by_reason(real, T.CHAN_BREAK_REASON), "样本里没有一笔走有效跌破"


def test_T10c_real_low_stop_price_is_the_fill_bar_low(real):
    """真实数据上的 T1/T2/T3：挂单价 == 成交那根 15m 的 low，出场价 == 它，
    且出场**严格晚于**成交桶（同桶不自欺）。"""
    cases = _by_reason(real, T.CHAN_BREAK_STOP_REASON)
    assert cases, "真实回放里没有 low_stop 样本"
    for r in cases:
        i = r["i15"][r["fill_bucket"]]
        fb = r["b15"][i]
        assert float(r["res"].chan_stop_price) == pytest.approx(float(fb.l)), (
            "%s：挂单价 %.4f != 成交根最低价 %.4f"
            % (r["at"], r["res"].chan_stop_price, fb.l))
        assert float(r["price"]) == pytest.approx(float(fb.l)), (
            "%s：出场价 %.4f != 挂单价（成交根最低价 %.4f）"
            % (r["at"], r["price"], fb.l))
        assert r["exit_ts"] >= r["fill_bucket"] + BAR_MS, (
            "%s：出场时刻 %d 落在成交桶 [%d, %d) 里 —— 成交当根自己触发了"
            "「它自己的最低价」" % (r["at"], r["exit_ts"], r["fill_bucket"],
                                r["fill_bucket"] + BAR_MS))
        # 该笔的 15m 收盘确实跌破通道线（挂止损的前提）
        assert float(fb.c) < float(r["th"].chan_level), (
            "%s：成交根收盘 %.4f 没有跌破通道 %.4f，却挂上了 low_stop"
            % (r["at"], fb.c, r["th"].chan_level))


def test_T10d_real_effective_break_closes_on_the_third_5m(real):
    """真实数据上的 T6：出场价 == 确认起点 + 2 根 5m 那根的**收盘**。"""
    cases = _by_reason(real, T.CHAN_BREAK_REASON)
    assert cases, "真实回放里没有有效跌破样本"
    for r in cases:
        cts = int(r["res"].chan_confirm_ts)
        bts = int(r["res"].chan_break_ts)
        assert cts > 0 and bts > 0
        assert cts >= bts + BAR_MS, (
            "%s：确认起点 %d 落在破位那根 15m（%d）内 —— 拿破位之前发生的事"
            "确认破位" % (r["at"], cts, bts))
        assert r["exit_ts"] == cts + 2 * SUB_MS, (
            "%s：出场那根 5m 是 %d，不是确认起点的第 3 根（%d）"
            % (r["at"], r["exit_ts"], cts + 2 * SUB_MS))
        five = [b for b in r["b5"] if int(b.ts) == int(r["exit_ts"])]
        assert five, "%s：行情里找不到出场那根 5m" % r["at"]
        assert float(r["price"]) == pytest.approx(float(five[0].c)), (
            "%s：出场价 %.4f != 第 3 根 5m 的收盘 %.4f"
            % (r["at"], r["price"], five[0].c))
        # 破位那根 15m 的收盘必须在通道外
        i = r["i15"][bts]
        assert float(r["b15"][i].c) < float(r["th"].chan_level)


def test_T10e_real_horizon_and_structure_stop(real):
    """真实数据上的第三条与「结构止损」：价与根数都要对得上。"""
    for r in _by_reason(real, T.CHAN_HORIZON_REASON):
        held = (r["exit_ts"] - r["fill_bucket"]) // BAR_MS
        assert held == T.CHAN_HORIZON_BARS, (
            "%s：48h 熔断在第 %d 根，应为 %d" % (r["at"], held,
                                            T.CHAN_HORIZON_BARS))
        bar = [b for b in r["b15"] if int(b.ts) == int(r["exit_ts"])][0]
        assert float(r["price"]) == pytest.approx(float(bar.c))
    for r in _by_reason(real, "stop"):
        assert float(r["price"]) == pytest.approx(float(r["th"].stop_price)), (
            "%s：结构止损出场价 %.4f != thesis.stop_price %.4f"
            % (r["at"], r["price"], r["th"].stop_price))


def test_T10f_real_sample_covers_every_chan_exit_kind(real):
    """样本必须把三条专属出场**都**走到 —— 否则「全部合规」是空话。"""
    got = {r["reason"] for r in real if r["reason"]}
    for want in (T.CHAN_BREAK_STOP_REASON, T.CHAN_BREAK_REASON,
                 T.CHAN_HORIZON_REASON):
        assert want in got, (
            "真实样本里一次 %r 都没出现（实际：%s）—— 这条出场在真实数据上"
            "是死的，别拿「没有就是没触发」当结论" % (want, sorted(got)))
