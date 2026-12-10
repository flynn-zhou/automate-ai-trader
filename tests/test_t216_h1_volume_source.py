# -*- coding: utf-8 -*-
"""T216：1h 量能的来源必须是区间库 bars_1h.volume，不是 kbar_evolution 的 15m 聚合。

★ 为什么要有这个文件：2026-12-10 在生产库上发现 —— _h1_volumes() 原本聚合
  kbar.db 的 kbar_evolution，而那张表是**增量写入的派生表**，生产上只有
  最近约 24 小时（kbar_meta 的 source:BTCUSDT:15m:facts 写着 bars=22）。
  于是 build_open_windows 里 ref <= 0 对历史上几乎每个突破小时都成立，
  **开仓窗口只建出 1 个**（按 bars_1h 口径是 52 个），而且一声不响。

  两个来源核对过是同一份真值（重叠 24 小时里 22 小时比值精确 1.0000），
  所以这次换的是「覆盖」不是「口径」。

★ 这批测试的写法要点：**把两个来源写成不同的数**（bars_1h 给 99，15m 聚合给 30）。
  只断言「有量」抓不到回归 —— 必须让「读错来源」得到一个显眼的不同值。
"""
from __future__ import annotations

import logging
import sqlite3

from ai_trader.trading import plan_source as S
from ai_trader.trading import pending_plan as P

HOUR = 3_600_000
BASE = 1778212800000          # 2026-05-08 附近的真实整点毫秒


def _mk(path, sqls):
    con = sqlite3.connect(str(path))
    try:
        for sql in sqls:
            con.execute(sql)
        con.commit()
    finally:
        con.close()


def _build(tmp_path, n_hours=100, h1_vol=99.0, evo_hours=4, evo_vol=7.5):
    """造两个库：bars_1h 有 n_hours 小时（量=h1_vol），
    kbar_evolution 只有最近 evo_hours 小时（15m 量=evo_vol → 聚合 4*evo_vol）。

    两个来源的量**刻意不同**，读错来源会立刻看出来。
    """
    kbar = tmp_path / "kbar.db"
    rng = tmp_path / "range.db"
    _mk(kbar, ["create table kbar_evolution (ts integer, symbol text, "
               "interval_ms integer, o real, h real, l real, c real, vol real)"])
    con = sqlite3.connect(str(kbar))
    try:
        start = BASE + (n_hours - evo_hours) * HOUR
        for i in range(evo_hours * 4):
            con.execute("insert into kbar_evolution values (?,?,?,?,?,?,?,?)",
                        (start + i * 900_000, "BTCUSDT", 900_000,
                         100.0, 100.5, 99.5, 100.0, evo_vol))
        con.commit()
    finally:
        con.close()
    _mk(rng, ["create table bars_1h (symbol text, ts integer, open real, "
              "high real, low real, close real, volume real, src text)",
              # _windows() 要先读 tag；这里只要表存在，窗口几何不在本文件的
              # 关注范围（本条测的是「喂进去的量是哪一份」）
              "create table range_evolution (ts integer, symbol text, "
              "tag text, direction text)"])
    con = sqlite3.connect(str(rng))
    try:
        for i in range(n_hours):
            con.execute("insert into bars_1h values (?,?,?,?,?,?,?,?)",
                        ("BTCUSDT", BASE + i * HOUR, 100.0, 101.0, 99.0,
                         100.0, h1_vol, "official"))
        con.commit()
    finally:
        con.close()
    return str(kbar), str(rng)


def _src(kbar, rng):
    return S.PlanSource(kbar_db=kbar, range_db=rng, symbol="BTCUSDT")


# ------------------------------------------------------------------ 来源

def test_量能必须覆盖全历史而不是只有最近几小时(tmp_path) -> None:
    """核心回归：旧实现只有 4 桶（kbar_evolution 的覆盖），新实现 100 桶。

    这条直接钉住 T216 的现象：量能序列短 = 历史窗口全部 ref <= 0 = 窗口消失。
    """
    kbar, rng = _build(tmp_path, n_hours=100, evo_hours=4)
    vols = _src(kbar, rng)._h1_volumes()
    assert len(vols) == 100, (
        "量能只有 %d 个小时桶 —— 说明又回去读 kbar_evolution 了"
        "（那是增量表，历史全丢，窗口会静默消失）" % len(vols))
    assert min(vols) == BASE


def test_量值必须来自bars_1h而不是15m聚合(tmp_path) -> None:
    """两个来源刻意给不同数（99 vs 4*7.5=30）：读错来源立刻露。"""
    kbar, rng = _build(tmp_path, n_hours=100, h1_vol=99.0,
                       evo_hours=4, evo_vol=7.5)
    vols = _src(kbar, rng)._h1_volumes()
    vals = sorted(set(round(v, 6) for v in vols.values()))
    assert vals == [99.0], (
        "量值不是 bars_1h.volume：得到 %r。若看到 30.0，说明又在聚合 15m"
        "（4 根 * 7.5）" % (vals,))


def test_带量1h也用同一份量能(tmp_path) -> None:
    """_bars_1h_vol 与 _windows 必须同源，否则两个消费者口径分叉。"""
    kbar, rng = _build(tmp_path, n_hours=10, h1_vol=99.0, evo_hours=2)
    bars = _src(kbar, rng)._bars_1h_vol(None)
    assert len(bars) == 10
    assert all(abs(float(b.v) - 99.0) < 1e-9 for b in bars), [b.v for b in bars]


def test_键是整点时间戳而不是价格(tmp_path) -> None:
    """回归：量能字典的键必须是毫秒时间戳。

    旧实现有一条 group by h 的 SQL，h 同时也是「最高价」列 —— 某些
    SQLite 版本会绑到列上，键变成价格。现在没有 GROUP BY 了，但断言留着：
    以后谁把聚合写回来，这条仍然能抓。
    """
    kbar, rng = _build(tmp_path, n_hours=8, evo_hours=8)
    vols = _src(kbar, rng)._h1_volumes()
    assert vols
    for k in vols:
        assert k % HOUR == 0, "键不是整点：%r" % (k,)
        assert k > 10 ** 9, "键看起来像价格：%r" % (k,)


# ------------------------------------------------------------------ 接线

def test_窗口建窗时拿到的是bars_1h的量(tmp_path) -> None:
    """接线测试：_windows() 传给 build_open_windows 的量必须是 bars_1h 的。

    「判据对」不等于「接线通」—— 上一轮就吃过这个亏：改对了函数，
    但调用点还喂着旧数据，测试照样全绿。
    """
    kbar, rng = _build(tmp_path, n_hours=30, h1_vol=99.0, evo_hours=2)
    src = _src(kbar, rng)
    seen = {}
    real = P.build_open_windows

    def spy(h1, *a, **kw):
        seen["vols"] = [getattr(b, "v", None) for b in h1]
        seen["n"] = len(h1)
        return []

    P.build_open_windows = spy
    try:
        src._windows(src._bars_1h(None), None)
    finally:
        P.build_open_windows = real

    assert seen.get("n") == 30, seen
    assert all(abs(float(v) - 99.0) < 1e-9 for v in seen["vols"]), (
        "建窗时拿到的量不是 bars_1h.volume：%r" % (sorted(set(seen["vols"]))[:5],))


# ------------------------------------------------------------------ 缺量

def test_量能掉0要告警而且只喊一次(tmp_path, caplog) -> None:
    """缺量必须 fail-closed 且看得见。

    不回退到 15m 聚合（那会造出第二个真值来源），但要留一条 warning，
    否则「bars_1h 量能整体掉空」会再次变成静默失效。
    """
    kbar, rng = _build(tmp_path, n_hours=10, h1_vol=0.0, evo_hours=2)
    src = _src(kbar, rng)
    with caplog.at_level(logging.WARNING):
        v1 = src._h1_volumes()
        src._h1_volumes()
        src._h1_volumes()
    assert all(float(v) == 0.0 for v in v1.values()), v1
    warns = [r for r in caplog.records if "量能有" in r.getMessage()]
    assert len(warns) == 1, "应当只喊一次（计数没变不重复刷屏），实际 %d 条" % len(warns)
