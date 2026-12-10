# -*- coding: utf-8 -*-
"""break_support 接入的**行为级**回归（T177）。

★ 为什么要有这个文件：`tests/test_break_support_wiring.py` 里有一批
  「读源码字符串看有没有写某个词」的测试。那类测试**抓不到 NameError** ——
  本轮就真踩了一次：`_bars_1h_vol` 引用了 `_windows()` 内部的局部类 `_H1`，
  源码里 `_H1(` 确实存在、字符串断言全绿，但一跑就 NameError。
  所以这里用临时 SQLite 真跑一遍。
"""
from __future__ import annotations

import sqlite3

from ai_trader.trading import plan_source as S

HOUR = 3_600_000


def _mk_db(path, sqls):
    con = sqlite3.connect(str(path))
    try:
        for sql in sqls:
            con.execute(sql)
        con.commit()
    finally:
        con.close()


BASE = 1778212800000        # 2026-05-08 附近的真实整点毫秒


def _src(tmp_path, n_hours=30, vol=7.5, base=BASE, h1_vol=99.0):
    kbar = tmp_path / "kbar.db"
    rng = tmp_path / "range.db"
    _mk_db(kbar, ["create table kbar_evolution (ts integer, symbol text, "
                  "interval_ms integer, o real, h real, l real, c real, "
                  "vol real)"])
    con = sqlite3.connect(str(kbar))
    try:
        for i in range(n_hours * 4):        # 每 15m 一行，凑出 n_hours 小时
            con.execute("insert into kbar_evolution values (?,?,?,?,?,?,?,?)",
                        (base + i * 900_000, "BTCUSDT", 900_000,
                         100.0, 100.5, 99.5, 100.0, vol))
        con.commit()
    finally:
        con.close()
    _mk_db(rng, ["create table bars_1h (symbol text, ts integer, open real, "
                 "high real, low real, close real, volume real, src text)"])
    con = sqlite3.connect(str(rng))
    try:
        for i in range(n_hours):
            # T216（2026-12-10）：量能来源已改为 bars_1h.volume（全历史）。
            # 这里写一个**与 15m 聚合不同**的真实量，读错来源就会露。
            con.execute("insert into bars_1h values (?,?,?,?,?,?,?,?)",
                        ("BTCUSDT", base + i * HOUR, 100.0, 101.0, 99.0, 100.0,
                         h1_vol, "official"))
        con.commit()
    finally:
        con.close()
    return str(kbar), str(rng)


def test_带量1h真的带上了量(tmp_path) -> None:
    """★ 核心回归：1h 量能必须被真的注入，不能颗粒无收。

    T216（2026-12-10）改了**来源**：从 15m 聚合改为 bars_1h.volume。
    这条仍然要验的是「量到底没没到形态判据里」。
    """
    kbar, rng = _src(tmp_path, n_hours=8, vol=7.5, h1_vol=99.0)
    src = S.PlanSource(kbar_db=kbar, range_db=rng, symbol="BTCUSDT")
    bars = src._bars_1h_vol(None)
    assert len(bars) == 8
    # 现在取 bars_1h.volume（99.0）；15m 聚合会得到 30.0，两者故意不同
    assert all(abs(float(b.v) - 99.0) < 1e-9 for b in bars), \
        [b.v for b in bars]
    assert all(float(b.v) > 0 for b in bars), \
        "量能恒为 0 = 量能判据静默失效"


def test_带量1h保留OHLC(tmp_path) -> None:
    kbar, rng = _src(tmp_path)
    src = S.PlanSource(kbar_db=kbar, range_db=rng, symbol="BTCUSDT")
    bars = src._bars_1h_vol(None)
    b = bars[0]
    assert (b.o, b.h, b.l, b.c) == (100.0, 101.0, 99.0, 100.0)
    assert int(b.ts) == BASE


def test_break_support_在无形态时返回空且不抛(tmp_path) -> None:
    """真实数据上没有突破形态时，必须安静返回 []，不能抛。"""
    kbar, rng = _src(tmp_path, n_hours=40)
    src = S.PlanSource(kbar_db=kbar, range_db=rng, symbol="BTCUSDT")
    stats = {}
    got = src._break_support_plans(stats)
    assert isinstance(got, list)
    assert any("扫描总数" in k for k in stats), stats


def test_模块级H1Bar可独立构造() -> None:
    """`_H1Bar` 必须在模块级可见（这正是上一轮的 NameError 来源）。"""
    class _B(object):
        ts, o, h, l, c, v = 0, 1.0, 2.0, 0.5, 1.5, 9.0
    bar = S._H1Bar(_B(), {0: 3.0})
    assert bar.v == 3.0, "字典里有值就必须优先用它"
    bar2 = S._H1Bar(_B(), {})
    assert bar2.v == 9.0, "字典里没有就回落到对象自己的 v"

def test_量能字典的键必须是时间戳不是价格(tmp_path) -> None:
    """★★ 回归：`group by h` 若绑定到「最高价」列，键会变成价格。

    本地 SQLite 3.35.5 就会这样绑定（生产服务器的版本不会）—— 也就是说
    这条 SQL 的正确性曾经取决于版本。绑定错时 `vols.get(ts)` 全部落空，
    1h 量能恒为 0，`ref <= 0` 直接 continue → **永远没有开仓窗口**，
    而且完全静默。这条测试在两种版本上都必须绿。
    """
    kbar, rng = _src(tmp_path, n_hours=8, vol=7.5)
    src = S.PlanSource(kbar_db=kbar, range_db=rng, symbol="BTCUSDT")
    vols = src._h1_volumes()
    assert vols, "量能字典为空 = 窗口闸永久失效"
    assert len(vols) == 8, ("应当按小时分成 8 桶，实际 %d 桶 —— "
                            "很可能是 group by 绑定到了价格列" % len(vols))
    for k in vols:
        assert k % 3_600_000 == 0, "键不是整点时间戳：%r" % (k,)
        assert k > 10 ** 9, "键看起来像价格而不是毫秒时间戳：%r" % (k,)
    # T216（2026-12-10）：量能现在直接取 bars_1h.volume（fixture 里是 99.0）。
    # 若看到 30.0，说明又在聚合 15m（4 根 * 7.5）—— 那正是被修掉的缺陷。
    assert all(abs(float(v) - 99.0) < 1e-9 for v in vols.values()), \
        sorted(vols.values())[:5]