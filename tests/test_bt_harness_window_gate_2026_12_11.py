# -*- coding: utf-8 -*-
"""T226 验收：回测工具的窗口闸语义与成交数据源。

2026-12-11 实证的两个测量缺陷（都会让「净 R」结论变成假的）：

  1. **窗口闸套错对象**：旧工具对所有形态都套 `window_at` 过滤，而生产只在
     `window_gate_enabled(kind)` 为真时才查窗口（三引线是 False）。
     实测三引线信号 198 个被吞成 10 个。
  2. **成交序列太短**：`W.load_bars` 读 `kbar_evolution`，5m 只有 481 根
     /1.7 天；建窗用的 `bars_1h` 有 3077 根 / 128 天。于是任何量能/窗口口径
     的差异在成交层完全不可分辨（实测全表恒为同一组 2 笔）。

本组测试钉住 `W.window_ok`（唯一实现）与 `W.load_bars_best`（择优取长历史）。
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (ROOT, os.path.join(ROOT, "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ai_trader.trading.pending_plan as P            # noqa: E402
from tools import bt_wicks_ab as W                    # noqa: E402


def _ctx(windows):
    bars = [W._Bar(0, 100.0, 101.0, 99.0, 100.0, 10.0)]
    ctx = W.make_ctx(bars)
    ctx.windows = list(windows) if windows is not None else None
    return ctx


def _win(start, end, direction):
    return P.OpenWindow(int(start), int(end), direction, False)


# ---------------------------------------------------------------- 窗口闸语义

def test_exempt_kind_ignores_window_coverage():
    """三引线 `WINDOW_GATE=False`：窗口没盖住它也必须放行。

    这是那个「198 → 10」的缺陷本身：三引线根本不查窗口。
    """
    assert P.window_gate_enabled(P.KIND_WICKS) is False
    ctx = _ctx([_win(0, 1000, P.UP)])          # 完全不覆盖 ts_close
    assert W.window_ok(ctx, P.KIND_WICKS, 10 ** 9, P.DOWN) is True


def test_gated_kind_rejects_when_no_window_covers():
    """倒V 受闸：窗口不覆盖 → 必须拒绝。"""
    assert P.window_gate_enabled(P.KIND_INVERSE_V) is True
    ctx = _ctx([_win(0, 1000, P.UP)])
    assert W.window_ok(ctx, P.KIND_INVERSE_V, 10 ** 9, P.UP) is False


def test_gated_kind_rejects_wrong_direction_window():
    """倒V 在 UP 窗口里，但背景要求 DOWN → 必须拒绝（方向也要对）。"""
    ctx = _ctx([_win(0, 10 ** 12, P.UP)])
    assert W.window_ok(ctx, P.KIND_INVERSE_V, 500, P.DOWN) is False


def test_gated_kind_accepts_matching_window():
    """窗口覆盖且方向一致 → 放行。"""
    ctx = _ctx([_win(0, 10 ** 12, P.DOWN)])
    assert W.window_ok(ctx, P.KIND_INVERSE_V, 500, P.DOWN) is True


def test_none_windows_means_exempt_for_every_kind():
    """`ctx.windows is None` = 明确豁免（`bt_window_exempt` 就是这么用的）。"""
    ctx = _ctx(None)
    for kind in (P.KIND_WICKS, P.KIND_INVERSE_V, P.KIND_EMA_REJECT):
        assert W.window_ok(ctx, kind, 10 ** 9, P.DOWN) is True


def test_mirror_kind_name_still_resolves_to_base_exemption():
    """★ ZERO-8 陷阱：镜像版**全名**拿去查也必须得到 False（豁免）。

    `WINDOW_GATE` 的键是基准 kind；直接 `WINDOW_GATE.get(全名, True)` 会对
    镜像版取到默认值 True，于是三引线镜像版被悄悄加上了窗口闸。
    本测试钉住「必须走 `window_gate_enabled`」。
    """
    mirror = "上涨三引线假突破限价单"
    assert mirror != P.KIND_WICKS
    assert P.window_gate_enabled(mirror) is False
    ctx = _ctx([])                             # 一段窗口都没有
    assert W.window_ok(ctx, mirror, 10 ** 9, P.DOWN) is True


# ---------------------------------------------------------------- 数据源择优

def _make_market_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE bars (symbol TEXT, interval_ms INTEGER, "
                "open_time INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL)")
    con.executemany("INSERT INTO bars VALUES (?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def _make_kbar_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE kbar_evolution (interval_ms INTEGER, ts INTEGER, "
                "o REAL, h REAL, l REAL, c REAL, vol REAL)")
    con.executemany("INSERT INTO kbar_evolution VALUES (?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def test_prefers_market_db_when_it_has_bars(tmp_path):
    """market.db 有数据时**必须**用它 —— 它才有 31 天，kbar 只有 1.7 天。"""
    mk = str(tmp_path / "market.db")
    kb = str(tmp_path / "kbar.db")
    _make_market_db(mk, [("BTCUSDT", 300000, 1000 + i * 300000,
                          1.0, 2.0, 0.5, 1.5, 9.0) for i in range(4)])
    _make_kbar_db(kb, [(300000, 1000 + i * 300000, 1.0, 2.0, 0.5, 1.5, 9.0)
                       for i in range(2)])
    bars, src = W.load_bars_best(kb, mk, 300000)
    assert len(bars) == 4, "没优先用 market.db（拿到 %d 根）" % len(bars)
    assert "market.db" in src, src


def test_falls_back_to_kbar_when_market_empty(tmp_path):
    """market.db 没有该周期 → 退回 kbar_evolution，并如实报出来源。"""
    mk = str(tmp_path / "market.db")
    kb = str(tmp_path / "kbar.db")
    _make_market_db(mk, [])
    _make_kbar_db(kb, [(300000, 1000 + i * 300000, 1.0, 2.0, 0.5, 1.5, 9.0)
                       for i in range(3)])
    bars, src = W.load_bars_best(kb, mk, 300000)
    assert len(bars) == 3
    assert "kbar_evolution" in src, src


def test_falls_back_when_market_db_missing(tmp_path):
    kb = str(tmp_path / "kbar.db")
    _make_kbar_db(kb, [(300000, 1000, 1.0, 2.0, 0.5, 1.5, 9.0)])
    bars, src = W.load_bars_best(kb, str(tmp_path / "nope.db"), 300000)
    assert len(bars) == 1
    assert "kbar_evolution" in src


def test_market_loader_filters_symbol_and_interval(tmp_path):
    """不许把别的币或别的周期混进来（生产库里有 ETHUSDT 和 1h/4h）。"""
    mk = str(tmp_path / "market.db")
    _make_market_db(mk, [
        ("BTCUSDT", 300000, 1000, 1.0, 2.0, 0.5, 1.5, 9.0),
        ("BTCUSDT", 300000, 301000, 1.0, 2.0, 0.5, 1.5, 9.0),
        ("ETHUSDT", 300000, 1000, 1.0, 2.0, 0.5, 1.5, 9.0),
        ("BTCUSDT", 900000, 1000, 1.0, 2.0, 0.5, 1.5, 9.0),
    ])
    bars = W.load_bars_market(mk, 300000, "BTCUSDT")
    assert len(bars) == 2
    assert [b.ts for b in bars] == [1000, 301000], "没按 ts 升序或串了品种"


def test_coverage_days():
    assert W.coverage_days([]) == 0.0
    b = [W._Bar(0, 1, 1, 1, 1, 1), W._Bar(86400000, 1, 1, 1, 1, 1)]
    assert abs(W.coverage_days(b) - 1.0) < 1e-9

