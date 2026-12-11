# -*- coding: utf-8 -*-
"""P2 验收：5m 的数据来源必须**说出真相**，而且降级要喊出来。

2026-12-10 审计发现（数据与引用一致性）：
    `tools/kbar_tick.sh` 的注释写着「5m 必须带 --from-1m」，与事实相反：
    `_load_bars` 的分支顺序是
        from_kbar_15m → native(>100 根) → from_1m → 原生
    所以 market.db 只要有超过 100 根原生 5m，**原生分支就赢**，
    `--from-1m` 根本不生效。生产实测原生 5m 8773 根。

这组测试钉住两件事：
  1. 原生 bar 够多时，传了 --from-1m 也不许改来源（注释与事实一致）
  2. 原生 bar 不够、真的降级到 1m 聚合时，必须出现「来源降级」告警

为什么值得钉：这条分支一旦静默切换，5m 的 h/l/量 口径就换了一套，
而日志里两种来源长得差不多 —— 事后对不上账时无从下手。
"""
import importlib.util
import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYMBOL = "BTCUSDT"
IV_1M = 60_000
IV_5M = 300_000
T0 = 1_700_000_000_000 - (1_700_000_000_000 % 3_600_000)


def _load_ingest():
    path = os.path.join(ROOT, "tools", "ingest_kbar.py")
    spec = importlib.util.spec_from_file_location("_ingest_kbar_p2", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ING = _load_ingest()


def _make_bars(path, spec):
    """spec = [(interval_ms, n), ...] —— 每层造 n 根连续 bar。"""
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS bars ("
            " symbol TEXT NOT NULL, interval_ms INTEGER NOT NULL,"
            " open_time INTEGER NOT NULL, o REAL, h REAL, l REAL, c REAL, v REAL,"
            " PRIMARY KEY (symbol, interval_ms, open_time))")
        for iv, n in spec:
            rows = []
            for i in range(n):
                ts = T0 + i * iv
                base = 80_000.0 + i
                rows.append((SYMBOL, iv, ts, base, base + 50.0,
                             base - 50.0, base + 10.0, 100.0 + i))
            con.executemany(
                "INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?)", rows)
        con.commit()
    finally:
        con.close()


def _args(market, kbar, **kw):
    import argparse
    ns = argparse.Namespace(
        market_db=market, kbar_db=kbar, range_db="/tmp/__no_such_range.db",
        symbol=SYMBOL, interval_ms=IV_5M)
    ns.from_1m = kw.get("from_1m", False)
    ns.from_kbar_15m = False
    ns.force = False
    ns.until = None
    ns.dry_run = True
    return ns


def _empty_kbar(path):
    sys.path.insert(0, ROOT)
    from ai_trader.kbar.store import KBarStore
    with KBarStore(path):
        pass


# ------------------------------------------------- 原生够多时不许换来源

def test_native_5m_wins_even_when_from_1m_is_passed(tmp_path):
    """★ 这条就是钉「注释与事实相反」的那个坑。

    200 根原生 5m > 100 的门槛，同时也有 1m —— 传了 --from-1m 也必须走原生。
    """
    market = str(tmp_path / "market.db")
    kbar = str(tmp_path / "kbar.db")
    _make_bars(market, [(IV_5M, 200), (IV_1M, 1000)])
    _empty_kbar(kbar)

    bars, _warm, note = ING._load_bars(_args(market, kbar, from_1m=True), 0)
    assert "原生" in note, "传了 --from-1m 却换了来源：%s" % note
    assert "1m 聚合" not in note, note
    assert len(bars) == 200, len(bars)


def test_source_note_names_the_real_source(tmp_path):
    """note 必须能让人一眼看出用的是哪条来源（运维唯一线索）。"""
    market = str(tmp_path / "market.db")
    kbar = str(tmp_path / "kbar.db")
    _make_bars(market, [(IV_5M, 200)])
    _empty_kbar(kbar)
    _b, _w, note = ING._load_bars(_args(market, kbar, from_1m=True), 0)
    assert "5m" in note and "根" in note, note


# ------------------------------------------------- 真降级时必须喊

def test_degradation_to_1m_is_announced(tmp_path, capsys):
    """原生 5m 只有 2 根（<=100）→ 走 1m 聚合，且必须打印「来源降级」。"""
    market = str(tmp_path / "market.db")
    kbar = str(tmp_path / "kbar.db")
    _make_bars(market, [(IV_5M, 2), (IV_1M, 600)])
    _empty_kbar(kbar)

    bars, _w, note = ING._load_bars(_args(market, kbar, from_1m=True), 0)
    out = capsys.readouterr().out
    assert "1m 聚合" in note, note
    assert "来源降级" in out, "真的降级了却没喊：%r" % out
    assert len(bars) >= 100, len(bars)


def test_no_degradation_warning_when_native_is_used(tmp_path, capsys):
    """原生够用时**不许**出现降级告警（否则告警变噪音，真降级没人看）。"""
    market = str(tmp_path / "market.db")
    kbar = str(tmp_path / "kbar.db")
    _make_bars(market, [(IV_5M, 200), (IV_1M, 1000)])
    _empty_kbar(kbar)
    ING._load_bars(_args(market, kbar, from_1m=True), 0)
    out = capsys.readouterr().out
    assert "来源降级" not in out, out


# ------------------------------------------------- gaps 要能传到调用方

def test_load_bars_fills_gaps_out_param(tmp_path):
    """降级路径里若有半根末桶，必须通过 gaps out-param 报给 main。"""
    market = str(tmp_path / "market.db")
    kbar = str(tmp_path / "kbar.db")
    # 600 根 1m = 120 个完整 5m 桶，没有半根 → 不该有 trailing
    _make_bars(market, [(IV_1M, 600)])
    _empty_kbar(kbar)
    gaps = []
    ING._load_bars(_args(market, kbar, from_1m=True), 0, gaps=gaps)
    assert not [g for g in gaps if g["kind"] == "trailing_dropped"], gaps


def test_load_bars_accepts_missing_gaps_arg(tmp_path):
    """gaps 是可选的 —— 老调用点不传也必须正常。"""
    market = str(tmp_path / "market.db")
    kbar = str(tmp_path / "kbar.db")
    _make_bars(market, [(IV_5M, 200)])
    _empty_kbar(kbar)
    bars, _w, _n = ING._load_bars(_args(market, kbar), 0)
    assert len(bars) == 200
