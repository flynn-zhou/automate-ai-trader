# -*- coding: utf-8 -*-
"""「熊市1h反弹ema200做空」纯策略模块的守门测试（2026-12-16）。

钉住六件事：
  1. 身份：kind 字符串（用户指定）、只做空、公共止盈豁免；
  2. 参数**冻结**（`production_params()` 逐项钉死）；
  3. **纯计算**：无 I/O / 无时钟 / 无随机（AST 检查）；
  4. 信号口径：E1 phase / E2 touch 各一条合成序列，事件只在 1h 收盘成立；
  5. **因果性**：前缀一致（截断到任意一根 1h，已出现的事件逐条不变）——
     这就是 2026-12-16 删掉 15m 结构优化入场的那条前视的钉子；
  6. 门控：4h 枢轴高只认**已确认**的带（live 带在数据末端会被误当成已确认高，
     2026-12-16 线上实测会 dd≈0 → 门永远关），且 dd(t) 只用 t 之前已收盘的 4h。
"""
from __future__ import annotations

import ast
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import bear_1h_short as B  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MOD_PATH = os.path.join(ROOT, "ai_trader", "trading", "bear_1h_short.py")


# ---------------------------------------------------------------- 合成序列

def bars_from(closes, wicks=None, start_ts=0, step_ms=3_600_000):
    """把收盘序列变成 1h K（o=前收，h/l 包住 o/c，wicks 给某根加影线）。"""
    wicks = wicks or {}
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i > 0 else c
        h = max(o, c)
        l = min(o, c)
        if i in wicks:
            h = max(h, wicks[i])
        out.append((start_ts + i * step_ms, o, h, l, c))
    return out


def _base_closes():
    """120 根上涨(100→160) + 450 根下跌(160→100)：EMA 在下跌中交叉一次，
    末尾 e144<e169<e200，且距上次交叉 > 200 根（背景成立）。"""
    closes = []
    for k in range(120):
        closes.append(100.0 + 60.0 * k / 119.0)
    for k in range(1, 451):
        closes.append(160.0 - 60.0 * k / 450.0)
    return closes


def touch_series():
    """E2 touch 序列：反弹到 e200 下方，一根上影穿过 e200*(1+0.5%)、收盘 < e200，
    下一根继续收在 e200 下方 → 事件落在最后一根（i = len-1），kind=touch。"""
    closes = _base_closes()
    d = B.prep_1h(bars_from(closes))
    e200 = d["e200"][-1]
    c0 = closes[-1]
    for k in range(1, 31):
        closes.append(c0 + (e200 * 0.97 - c0) * k / 30.0)
    d = B.prep_1h(bars_from(closes))
    i = len(closes)
    wicks = {i: d["e200"][-1] * 1.005}
    closes.append(d["e200"][-1] * 0.985)
    closes.append(closes[-1] * 0.99)
    return bars_from(closes, wicks)


def phase_series():
    """E1 phase 序列：反弹收盘站上 e200 一段，随后一根收盘跌回 e200 下方
    → 事件落在最后一根（i = len-1），kind=phase。"""
    closes = _base_closes()
    d = B.prep_1h(bars_from(closes))
    e200 = d["e200"][-1]
    c0 = closes[-1]
    for k in range(1, 31):
        closes.append(c0 + (e200 * 0.99 - c0) * k / 30.0)
    closes.append(d["e200"][-1] * 0.985)
    return bars_from(closes)


# ---------------------------------------------------------------- 1. 身份

def test_kind_and_name():
    """kind 是用户指定的那个字符串；只做空；公共止盈豁免。"""
    assert B.KIND == "熊市1h反弹ema200做空"
    assert B.STRATEGY_NAME == "熊市1h反弹ema200做空"
    assert B.PUBLIC_TP_EXEMPT is True
    assert B.DIRECTION == "DOWN"
    assert B.production_params().direction == "DOWN"
    pending_plan = pytest.importorskip("ai_trader.trading.pending_plan")
    assert pending_plan.KIND_BEAR_1H_SHORT == B.KIND, (
        "pending_plan.KIND_BEAR_1H_SHORT 与 bear_1h_short.KIND 漂移了")
    # ★ 独立形态：不许混进 detect_all 的形态清单
    assert B.KIND not in pending_plan.KINDS
    assert B.KIND not in pending_plan.ENABLED_KINDS


# ---------------------------------------------------------------- 2. 参数冻结

def test_production_params_frozen():
    """冻结参数逐项钉死。**改这里 = 换一条策略，必须重跑回测并更新报告。**"""
    p = B.production_params()
    assert isinstance(p, B.BearShortParams)
    # ---- 1h 信号
    assert p.ema_trend_a == 144
    assert p.ema_trend_b == 169
    assert p.ema_slow == 200
    assert p.bg_no_cross_bars == 200
    assert p.touch_tau_pct == 0.3
    assert p.rebound_min_pct == 4.0
    # ---- 门控（4h 枢轴带）
    assert p.gate_tf_ms == 14_400_000
    assert p.gate_zigzag_th == 0.15
    assert p.gate_phase_T == 84
    assert p.gate_struct == "weekly10"
    assert p.gate_th_w == 0.10
    assert p.gate_dd_max_pct == 30.0
    # ---- 出场
    assert p.exit_tf_ms == 1_800_000
    assert p.exit_vol_window == 48
    assert p.exit_vol_rank == 1
    # ---- 成本/方向
    assert p.cost_pct == 0.07
    assert p.direction == "DOWN"
    # 冻结：不可变
    with pytest.raises(Exception):
        p.ema_slow = 100  # type: ignore[misc]


# ---------------------------------------------------------------- 3. 纯计算

def test_pure_module_no_io():
    """纯计算：不许 import I/O / 时钟 / 随机，不许 open()/网络/数据库。"""
    src = open(MOD_PATH, "r", encoding="utf-8").read()
    tree = ast.parse(src)
    banned = {"sqlite3", "requests", "urllib", "http", "socket", "random",
              "time", "os", "subprocess", "pathlib", "shutil", "json"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert a.name.split(".")[0] not in banned, "bear_1h_short 不许 import %s" % a.name
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned, "bear_1h_short 不许 import %s" % node.module
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "open", "bear_1h_short 不许 open()"


# ---------------------------------------------------------------- 4. 信号口径

def test_touch_event_on_last_bar():
    """E2 touch：上影穿过 e200*(1+TAU%)、收盘 < e200、下一根仍 < e200。"""
    bars = touch_series()
    ev = B.detect_events(bars)
    assert len(ev) == 1, ev
    e = ev[0]
    assert e["kind"] == "touch"
    assert e["i"] == len(bars) - 1
    assert e["stop"] > bars[-1][4], "止损必须在入场价上方（做空）"
    assert e["reb"] >= 4.0
    # 信号只在最后一根（事件根）成立；去掉最后一根就没有信号了
    assert B.signal_at_last_bar(bars) == e
    assert B.signal_at_last_bar(bars[:-1]) is None


def test_phase_event_on_last_bar():
    """E1 phase：收盘站上 e200 的一段，随后跌回 e200 下方。"""
    bars = phase_series()
    ev = B.detect_events(bars)
    assert len(ev) == 1, ev
    e = ev[0]
    assert e["kind"] == "phase"
    assert e["i"] == len(bars) - 1
    assert e["stop"] > bars[-1][4]
    assert B.signal_at_last_bar(bars) == e
    assert B.signal_at_last_bar(bars[:-1]) is None


def test_entry_is_signal_bar_close():
    """入场价 = 信号 1h 的收盘价（严格因果：不复用信号小时内的 15m 早入场）。"""
    bars = touch_series()
    r = B.evaluate(bars)
    assert r["signal"] is not None
    assert r["entry_price"] == pytest.approx(bars[-1][4])
    assert r["stop_price"] == pytest.approx(r["signal"]["stop"])
    assert r["direction"] == "DOWN"
    assert r["decision_ts"] == bars[-1][0] + 3_600_000


# ---------------------------------------------------------------- 5. 因果性

def test_event_prefix_invariance():
    """截断因果：把 1h 截到任意前缀，已出现的事件逐条不变（没有前视）。"""
    bars = touch_series() + phase_series()  # 只是让序列更长些
    full = B.detect_events(bars)
    assert full, "样本必须至少有一个事件"
    for k in range(1, len(bars) + 1, 13):
        part = B.detect_events(bars[:k])
        want = [e for e in full if e["i"] < k]
        assert part == want, "截断到 %d 根时事件变了" % k


def test_decision_ts_uses_cur15():
    """生产按 15m 桶声明（cur15 = 该 15m 的 open_time）：决策时刻取传入 t。"""
    bars = touch_series()
    cur15 = bars[-1][0] + 45 * 60 * 1000
    r = B.evaluate(bars, t=cur15)
    assert r["decision_ts"] == cur15


# ---------------------------------------------------------------- 6. 门控

def _zigzag_bars():
    """4h 序列：涨到 200（confirm 一个 UP 带）→ 跌到 150（确认下跌）→
    横盘在 170 附近（当前有 live 带）。"""
    bars = []
    px = 100.0
    ts = 0
    for k in range(10):          # 100 -> 200
        px = 100.0 + 10.0 * (k + 1)
        bars.append([ts, px - 10.0, px, px - 10.0, px]); ts += 14_400_000
    for k in range(10):          # 200 -> 150
        px = 200.0 - 5.0 * (k + 1)
        bars.append([ts, px + 5.0, px + 5.0, px, px]); ts += 14_400_000
    for k in range(6):           # 150 -> 162 回升（live 阶段）
        px = 150.0 + 2.0 * (k + 1)
        bars.append([ts, px - 2.0, px, px - 2.0, px]); ts += 14_400_000
    return bars


def test_gate_uses_confirmed_band_not_live():
    """★ 数据末端的那条 live 带（当前未确认相位）不算「已确认枢轴高」。

    2026-12-16 修：不跳过 live 带时，生产 t = 数据末端会让 live 带满足
    「conf_i 已收盘」，已确认高被换成最后收盘价、dd≈0、门控永远关闭。
    """
    bars = _zigzag_bars()
    st, info = B.run_machine(bars)
    bands = B.pivot_bands(bars, info, st)
    ups = [b for b in bands if b.get("dir") == 1 and not b.get("live")]
    assert ups, "样本必须有一个已确认的 UP 带"
    assert bands[-1].get("live") is True
    hi = ups[-1]["px1"]
    t = bars[-1][0] + 14_400_000
    dd = B.big_drawdown(bars, bands, t)
    want = min(x[3] for x in bars[ups[-1]["b"]:]) / float(hi) - 1.0
    assert dd == pytest.approx(want)
    assert dd < -0.20, "已确认高是 200、之后最低 150 → 回撤应约 -25%"
    # 与「不跳过 live 带」的错值明显不同（错值 ≈ 0）
    ok, dd2 = B.gate_open(bars, t)
    assert dd2 == pytest.approx(dd)
    assert ok is False, "该样本回调约 -25%，未到 -30% 门槛"


def test_gate_closed_without_confirmed_high():
    """还没有已确认的 4h 枢轴高 → dd None、门控关闭（fail-closed）。"""
    bars = []
    ts = 0
    for k in range(5):
        px = 100.0 + k
        bars.append([ts, px, px + 0.5, px - 0.5, px]); ts += 14_400_000
    ok, dd = B.gate_open(bars, bars[-1][0] + 14_400_000)
    assert dd is None
    assert ok is False


def test_gate_online_prefix_stable():
    """dd(t) 只用 t 之前已收盘的 4h：截断到 t 时刻的序列结果不变。"""
    bars = _zigzag_bars()
    t = bars[15][0] + 14_400_000     # 第 16 根收盘时
    st, info = B.run_machine(bars)
    bands = B.pivot_bands(bars, info, st)
    dd_full = B.big_drawdown(bars, bands, t)
    cut = [b for b in bars if b[0] + 14_400_000 <= t]
    st2, info2 = B.run_machine(cut)
    bands2 = B.pivot_bands(cut, info2, st2)
    dd_cut = B.big_drawdown(cut, bands2, t)
    assert dd_full == pytest.approx(dd_cut)


# ---------------------------------------------------------------- 7. 出场工具

def test_vol_thresholds_rank1():
    """thr[bi] = 前 window 根中第 rank 大；不足 window 根时用已有根数（rank 不够 → inf）。"""
    assert B.vol_thresholds([1.0, 2.0, 3.0, 4.0, 5.0], 3, 1) == [float("inf"), 1.0, 2.0, 3.0, 4.0]
    assert B.vol_thresholds([1.0, 5.0, 3.0, 4.0], 3, 2) == [float("inf"), float("inf"), 1.0, 3.0]


def test_resample_30m_sums_volume():
    """30m 桶 = 两根 15m：close 取后一根、volume 相加、按 30m 对齐。"""
    t0 = 1_800_000
    b15 = [(t0 + k * 900_000, 1.0, 1.0, 1.0, 100.0 + k, 10.0 + k) for k in range(4)]
    out = B.resample_close_vol(b15, 2)
    assert len(out) == 2
    assert out[0] == (1_800_000, 101.0, 21.0, 2_700_000)
    assert out[1] == (3_600_000, 103.0, 25.0, 4_500_000)
