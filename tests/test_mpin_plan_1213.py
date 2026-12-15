"""MPIN v2 生产模块的口径测试（2026-12-14，口径见 reports/mpin_v2_2026-12-13.md）。

用例对应本轮踩过的坑：
  1. 止损距离 = 候选取最远（无下限兜底），且做空是严格镜像（§1.5）
  2. 无未来函数：截断到成交根重算，信号必须逐位重现（§3.1）
  3. kind / 止盈豁免 / 启用集合三者不许漂移（§6.7、§9）
  4. 启用集合里的每个 kind 都必须真有探测器（T261 那个 KeyError 地雷）
  5. 弱化过滤器本身能判出形态，但在「成交价在 ema144 之上」的结构下
     结构性地不可能在成交前触发 —— 这条把结论钉在代码里，别下次又去调它

数据库缺失时整组跳过（与 tests/test_multipin_1212.py 一致）。
"""

import math
import os
import sqlite3
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading.multipin import Bar  # noqa: E402
from ai_trader.trading import multipin_plan as MP  # noqa: E402

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "data", "mp_klines.db")


def _bars():
    if not os.path.exists(DB):
        pytest.skip("mp_klines.db 不存在")
    con = sqlite3.connect(DB)
    try:
        rows = list(con.execute(
            "SELECT open_time, o, h, l, c FROM klines WHERE interval='15m' ORDER BY open_time"))
    finally:
        con.close()
    out = []
    for t, o, h, l, c in rows:
        kw = {f: 0.0 for f in Bar._fields}
        kw.update(o=o, h=h, l=l, c=c, ts=t)
        out.append(Bar(**kw))
    return out


def test_resolve_stop_takes_the_farthest():
    """§1.5：止损距离 = 候选取**最远**的那个，**没有下限兜底**。

    ★★ 2026-12-14 用户裁决：「DEFAULT_MIN_STOP_PCT 从全系统删除！！！！」
      本用例原来叫 `test_resolve_stop_floor_only_widens`，断言的是
      「max(结构振幅, 0.21%)，下限只会把止损推远」。那个下限把 0.21%~0.79%
      的结构止损全部顶平，杠杆因此恒等于 25x —— 已整个删除（不是改 0）。
      现在：结构说多宽就是多宽，窄止损**不会被拉宽**（杠杆随之变高）。
    """
    # 只有一个候选：原样使用（0.10 不会被任何下限顶宽）
    stop, src = MP.resolve_stop(100.0, "up", 0.10)
    assert src == "atr"
    assert abs(stop - 99.90) < 1e-9, stop
    # 更宽的振幅同样原样使用
    stop, src = MP.resolve_stop(100.0, "up", 1.00)
    assert src == "atr"
    assert abs(stop - 99.00) < 1e-9, stop
    # 上一次买点附近的极值更远 -> 取它（用户 2026-12-14 的二次入场口径）
    stop, src = MP.resolve_stop(100.0, "up", 0.10, prev_extreme=99.5)
    assert src == "prev_extreme"
    assert abs(stop - 99.50) < 1e-9, stop
    # 通道位更远 -> 取它
    stop, src = MP.resolve_stop(100.0, "up", 0.10, prev_extreme=99.5,
                                channel_level=99.0)
    assert src == "channel"
    assert abs(stop - 99.00) < 1e-9, stop
    # 三个候选都拿不到正距离 -> 明确报错，**不许**退回某个下限
    with pytest.raises(ValueError):
        MP.resolve_stop(100.0, "up", 0.0)
    with pytest.raises(ValueError):
        MP.resolve_stop(100.0, "up", None)


def test_resolve_stop_short_is_mirror():
    """做空必须与做多严格镜像（方向搞反是 §6.1 记过的坑）。"""
    stop, src = MP.resolve_stop(100.0, "down", 0.10)
    assert src == "atr"
    assert abs(stop - 100.10) < 1e-9, stop
    stop, src = MP.resolve_stop(100.0, "down", 1.00)
    assert src == "atr"
    assert abs(stop - 101.00) < 1e-9, stop
    stop, src = MP.resolve_stop(100.0, "down", 0.10, prev_extreme=100.5)
    assert src == "prev_extreme"
    assert abs(stop - 100.50) < 1e-9, stop


def test_no_lookahead_by_truncation():
    """截断到成交根重算，同一笔信号必须逐位重现。

    ★ 这条曾经 1/20 不一致：影线阈值原来用**全样本**中位数（拿未来样本校准），
      改成因果滚动中位数之后 0/20 不一致。谁把阈值改回全样本，这条会红。
    """
    bars = _bars()
    P = MP.MpinParams()
    series = MP.MpinSeries.build(bars, P)
    sigs = MP.detect(bars, "up", P, series) + MP.detect(bars, "down", P, series)
    sigs.sort(key=lambda s: s.fill_i)
    usable = [s for s in sigs if s.fill_i > P.warmup + P.wick_window]
    if len(usable) < 10:
        pytest.skip("信号太少，无法抽样")
    picks = [usable[int(k * (len(usable) - 1) / 9)] for k in range(10)]
    for s in picks:
        head = bars[: s.fill_i + 1]
        P2 = MP.MpinParams()
        S2 = MP.MpinSeries.build(head, P2)
        again = [x for x in MP.detect(head, s.side, P2, S2) if x.fill_i == s.fill_i]
        assert again, "截断后同一笔信号没有重现（存在未来函数）side=%s fill_i=%d" % (
            s.side, s.fill_i)
        got = again[0]
        assert _close(got.entry, s.entry)
        assert _close(got.stop, s.stop)
        assert _close(got.entry_line, s.entry_line)


def _close(a: float, b: float, tol: float = 1e-9) -> bool:
    return math.isclose(a, b, rel_tol=0.0, abs_tol=tol)


def test_kind_single_source():
    """kind 与止盈豁免集合必须是同一个字符串，多处不许漂移。"""
    pending_plan = pytest.importorskip("ai_trader.trading.pending_plan")
    policy = pytest.importorskip("ai_trader.trading.policy")
    assert MP.KIND_MPIN == pending_plan.KIND_MPIN
    assert policy.PUBLIC_TP_EXEMPT_KINDS == frozenset({pending_plan.KIND_MPIN})
    assert policy.is_public_tp_exempt(pending_plan.KIND_MPIN)
    assert not policy.is_public_tp_exempt(None)
    assert not policy.is_public_tp_exempt("")
    assert not policy.is_public_tp_exempt(pending_plan.KIND_WICKS)
    # MPIN 是双向独立形态，不能进 detect_all 的 KINDS（否则会造出假镜像）
    assert MP.KIND_MPIN not in pending_plan.KINDS


def test_enabled_kinds_all_have_detectors():
    """★ T261：启用集合里的每个 kind 都必须真有探测器/规格，否则计划源 KeyError。

    2026-12-14 实测：KIND_MPIN 曾在 ENABLED_KINDS 里但 PATTERN_SPEC / DETECTORS 都没有，
    detect_all 第一行就 KeyError，整条计划源异常，pending 全族停产。
    """
    pending_plan = pytest.importorskip("ai_trader.trading.pending_plan")
    for kind in pending_plan.ENABLED_KINDS:
        assert kind in pending_plan.PATTERN_SPEC, "PATTERN_SPEC 缺 %s" % kind
        assert kind in pending_plan.DETECTORS, "DETECTORS 缺 %s" % kind
        assert kind in pending_plan.BAR_SPACE, "BAR_SPACE 缺 %s" % kind


def test_weak_filter_detects_pattern():
    """§1.7 弱化过滤器本身能判出「先深踩、后浅踩」。"""
    bars = [
        Bar(o=10.0, h=11.0, l=9.6, c=10.0, ts=0, v=0.0),
        Bar(o=10.0, h=11.0, l=9.9, c=10.0, ts=1, v=0.0),
    ]
    stub = types.SimpleNamespace(e144=[10.0, 10.0], e169=[9.7, 9.7])
    assert MP.weak_blocked(bars, stub, 0, 1, MP.SIDE_UP)
    assert not MP.weak_blocked(bars, stub, 0, 0, MP.SIDE_UP)
    bars_s = [
        Bar(o=10.0, h=10.4, l=9.0, c=10.0, ts=0, v=0.0),
        Bar(o=10.0, h=10.2, l=9.0, c=10.0, ts=1, v=0.0),
    ]
    stub_s = types.SimpleNamespace(e144=[10.3, 10.3], e169=[10.1, 10.1])
    assert MP.weak_blocked(bars_s, stub_s, 0, 1, MP.SIDE_DOWN)


def test_weak_filter_cannot_fire_before_fill():
    """★ 结论钉死：弱化过滤器在成交前结构性地不可能触发。

    做多挂单价 = ema144 + 倍数*平均ATR，必然大于 ema144；
    任何 low <= ema144 的根，其 low 必然 <= 挂单价 —— 那一根就是成交根。
    所以「浅踩」只可能发生在成交根本身，弱化状态来不及在成交前形成。

    （唯一的理论例外：通道倒挂到 e169 > 挂单价时，深踩可以不成交。实测 0 笔。）

    实测：1323 笔里「成交前出现深踩」= 0 笔，weak_blocked 命中 = 0。
    要让这条真的生效，必须改口径（跨信号的环境状态 + 解除条件），那是新策略，
    要重新回测 —— 不要在这里偷偷改窗口宽度。
    """
    bars = _bars()
    P = MP.MpinParams()
    series = MP.MpinSeries.build(bars, P)
    sigs = MP.detect(bars, "up", P, series) + MP.detect(bars, "down", P, series)
    assert sigs, "没有信号，测试无意义"
    assert not any(s.weak_blocked for s in sigs), "弱化过滤器居然拦到了东西，说明入场结构变了，先复核口径"
    for s in sigs[:400]:
        line = MP.entry_line_at(series, s.fill_i, s.side, P, bars)
        assert line is not None
        # ★ 2026-12-14 口径变更：挂单价 = 第 fill_i-1 根的 ema144 本身（偏移 0）。
        #   旧断言是「line 必须高于 e144」，那是在偏移 = 1.0×平均ATR 时的契约；
        #   现在偏移归零，line 就等于前一根的 ema144，可能与成交根的 ema144 有
        #   微小先后差，所以断言改成对着**前一根**比。
        prev = s.fill_i - 1
        if s.is_long:
            assert abs(line - series.e144[prev]) < 1e-6, (line, series.e144[prev])
        else:
            assert abs(line - series.e169[prev]) < 1e-6, (line, series.e169[prev])

def test_consecutive_loss_pause_by_kind():
    """连亏暂停阈值按 kind 覆盖，且绝不许污染其它形态（v2 文档 §4 / §9）。

    文档要求 MPIN 8 笔、其它形态保持全局 3 笔。这条测试就是「某次重构
    把按 kind 的覆盖悄悄变成全局」的守门人。
    """
    pending_plan = pytest.importorskip("ai_trader.trading.pending_plan")
    policy = pytest.importorskip("ai_trader.trading.policy")
    assert policy.CONSECUTIVE_LOSS_PAUSE_OVERRIDE == {pending_plan.KIND_MPIN: 8}
    assert policy.consecutive_loss_pause(pending_plan.KIND_MPIN, 3) == 8
    for k in pending_plan.ENABLED_KINDS:
        assert policy.consecutive_loss_pause(k, 3) == 3, "%s 的连亏阈值被改动了" % k
    # 人工仓 / 接管仓没有 kind -> 一律用全局值
    assert policy.consecutive_loss_pause(None, 3) == 3
    assert policy.consecutive_loss_pause("", 3) == 3


def test_kind_survives_trade_row_roundtrip(tmp_path):
    """kind 必须能跟着 trades 行落库并读回 —— 否则重启后按 kind 的规则全部失忆。"""
    trade_db = pytest.importorskip("ai_trader.trade_db")
    pending_plan = pytest.importorskip("ai_trader.trading.pending_plan")
    import time as _t
    db = trade_db.TradeDB(str(tmp_path / "t.db"))
    db.start()
    try:
        db.log_trade({"symbol": "BTCUSDT", "side": "long", "qty": 0.01,
                      "entry_ts": 1_700_000_000_000, "entry_price": 50000.0,
                      "stop_price": 49000.0, "target_price": 52000.0,
                      "paper": 0, "open_reason": "test",
                      "kind": pending_plan.KIND_MPIN})
        rows = []
        for _ in range(100):                     # 写队列是异步的，最多等 2 秒
            rows = [r for r in db.open_trades(limit=5)
                    if r.get("entry_ts") == 1_700_000_000_000]
            if rows:
                break
            _t.sleep(0.02)
        assert rows, "写进去的行没读回来"
        assert rows[0].get("kind") == pending_plan.KIND_MPIN
    finally:
        try:
            db.close()
        except Exception:
            pass