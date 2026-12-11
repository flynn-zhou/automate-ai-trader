# -*- coding: utf-8 -*-
"""整点收盘闸（2026-12-11 用户裁决「第二条也直接上」）的回归测试。

依据（`tools/bt_consec_run.py`，31 天 / 214 笔成交）：
  距整点 0 根 24 笔 净 +0.121 t +0.40 胜率 42%
         ≤1 根 62 笔 净 +0.047 t +0.25 胜率 39%
         ≤2 根 103 笔 净 -0.015 t -0.10 胜率 37%
         ≤3 根 138 笔 净 -0.095 t -0.79 胜率 35%
         不限   214 笔 净 -0.125 t -1.28 胜率 34%
五档单调。但单档 t 都不显著 —— 本闸是「值得上、必须继续观察」的改动。

按形态分化（整点占比 vs 均匀基线）：三引线 1.33x、倒V 2.00x、EMA 0.40x，
所以 EMA **不套**（套了会砍掉它本来的信号分布）。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import pending_plan as P        # noqa: E402

SPACE = 300_000
HOUR = 3_600_000


class _B(object):
    """最小 K 线形状（detect_all 只取 `.ts`；不碰私有 `_Bar`）。"""

    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, ts, o, h, l, c, v=10.0):
        self.ts, self.o, self.h, self.l, self.c, self.v = ts, o, h, l, c, v


class _Ctx(object):
    """detect_all 只用到这四个成员；用它隔离形态形状，只测闸门。"""

    def __init__(self, seq, space_ms=SPACE):
        self._seq = seq
        self._space = space_ms
        self.windows = None

    def series_for(self, kind):
        return self._seq

    def space_ms_for(self, kind):
        return self._space

    def window_at(self, ts):
        return None


def _bars(n=12, space=SPACE):
    return [_B(i * space, 100.0, 101.0, 99.0, 100.0) for i in range(n)]


def _enable(monkeypatch, *kinds):
    """显式打开整点闸。

    ★ 2026-12-11：这道闸**生产上已整体停用**（`HOUR_CLOSE_GATE = {}`）。
      本文件验的是**机制**，所以自己打开 —— 绝不能依赖生产当前配置，
      否则生产一关闸，整份测试就集体静默失效。
    """
    for k in kinds:
        monkeypatch.setitem(P.HOUR_CLOSE_GATE, k, True)


def _run(monkeypatch, kind, space=SPACE, n=12, gated=True):
    """跑一遍 detect_all，返回 stats。形态恒不成立 —— 只数闸门拒绝。

    ★ 关掉 1h 间距闸（`GAP_GATE_PCT`）：它排在本闸之前，而本文件夹具没有
      1h 数据 —— 不关就只会看到 `no_h1_gap`。
    """
    monkeypatch.setattr(P, "GAP_GATE_PCT", {})
    if gated:
        _enable(monkeypatch, kind)
    monkeypatch.setitem(
        P.DETECTORS, kind, lambda i, ctx, params, d: (None, "fake_no_shape"))
    ctx = _Ctx(_bars(n, space), space)
    plans, stats = P.detect_all(ctx, kinds=(kind,), include_mirror=False)
    assert plans == []
    return stats


# ---------------------------------------------------------------- 开关本身

def test_gate_is_disabled_by_default():
    """★ 2026-12-11 用户裁决「整点闸去掉」→ 出厂配置必须是**全关**。

    停用理由见 `HOUR_CLOSE_GATE` 上方注释：它与 1h 间距闸对三引线串联，
    会把它压到 1 单/月；而证据强度（t=0.40）远弱于间距闸（t=2.86）。

    历史沿革（曾开过、又关掉）：三引线 1.33x、倒V 2.00x 的整点占比曾支持
    套闸；EMA 是 0.40x（低于基线）当时就没套。现在统一归零。
    """
    for k in (P.KIND_WICKS, P.KIND_INVERSE_V, P.KIND_EMA_REJECT):
        assert P.hour_close_gate_enabled(k) is False, k
    assert not P.HOUR_CLOSE_GATE


def test_mirror_name_resolves_to_base(monkeypatch):
    """★ ZERO-8 同款地雷：镜像版**全名**必须归一化到基准 kind。

    `HOUR_CLOSE_GATE.get(全名, False)` 会对镜像版取到默认值 False，
    于是「同一个形态，基准版受闸、镜像版免闸」—— 与声明相反且不报错。
    """
    _enable(monkeypatch, P.KIND_WICKS)
    mirror = "上涨三引线假突破限价单"
    assert mirror != P.KIND_WICKS
    assert P.hour_close_gate_enabled(mirror) is True


def test_unknown_kind_defaults_to_no_gate():
    """未登记的新形态**不设闸** —— 这条闸的证据只有 214 笔，不该默默拦新形态。"""
    assert P.hour_close_gate_enabled("还没出生的形态") is False


# ---------------------------------------------------------------- 运行时行为

def test_gated_kind_drops_non_hour_close_bars(monkeypatch):
    """12 根 5m 里只有 1 根踩整点（收盘 3_600_000），其余 11 根必须被挡。"""
    stats = _run(monkeypatch, P.KIND_WICKS)
    blocked = [k for k in stats if k.endswith(":not_hour_close")]
    assert blocked, "统计里没有 not_hour_close —— 闸门没生效（禁止静默过滤）"
    assert sum(stats[k] for k in blocked) == 11, stats


def test_hour_close_bar_passes_the_gate(monkeypatch):
    """只放 1 根、且它踩在整点收盘上 → 不该被整点闸挡。"""
    monkeypatch.setattr(P, "GAP_GATE_PCT", {})   # 本测试只验整点闸
    _enable(monkeypatch, P.KIND_WICKS)
    bars = [_B(3_300_000, 100.0, 101.0, 99.0, 100.0)]
    monkeypatch.setitem(
        P.DETECTORS, P.KIND_WICKS, lambda i, ctx, params, d: (None, "fake_no_shape"))
    ctx = _Ctx(bars)
    _plans, stats = P.detect_all(ctx, kinds=(P.KIND_WICKS,),
                                 include_mirror=False)
    assert not [k for k in stats if k.endswith(":not_hour_close")], stats


def test_ungated_kind_has_no_hour_close_stats(monkeypatch):
    """EMA 不套闸 → 统计里**不许**出现 not_hour_close（否则它在被静默砍单）。"""
    stats = _run(monkeypatch, P.KIND_EMA_REJECT, space=900_000, n=8,
                 gated=False)
    assert not [k for k in stats if k.endswith(":not_hour_close")], stats


def test_mirror_direction_is_gated_like_base(monkeypatch):
    """打开镜像后，镜像方向也必须同样受闸（不是只闸基准方向）。"""
    monkeypatch.setitem(
        P.DETECTORS, P.KIND_WICKS, lambda i, ctx, params, d: (None, "fake"))
    monkeypatch.setattr(P, "GAP_GATE_PCT", {})   # 本测试只验整点闸
    _enable(monkeypatch, P.KIND_WICKS)
    ctx = _Ctx(_bars())
    _plans, stats = P.detect_all(ctx, kinds=(P.KIND_WICKS,),
                                 include_mirror=True)
    keys = [k for k in stats if k.endswith(":not_hour_close")]
    assert len(keys) >= 1, stats
    # 基准版与镜像版各自一个键，总拒绝数 = 2 × 11
    assert sum(stats[k] for k in keys) == 22, stats

