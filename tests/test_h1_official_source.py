# -*- coding: utf-8 -*-
"""1h 权威源 + 数据质量闸的回归锁（2026-11-27）。

背景（为什么这些测试必须存在）
------------------------------
`bars_1h` 的 high/low 会被 `PlanContext.h1_prev2_amp()` 拿去当止损参照振幅，
再乘进 `target = 1h_amp × target_mult`。而 1h 一直来自本地逐笔聚合，
WS 断线就丢成交 —— 实测 2746 根里 24% 与交易所不一致、19.4% 的振幅不足
真值 80%（最坏一根 0.1 点 vs 官方 1334.7 点）。

修复由三块组成，每一块都有对应测试，缺一块就会静默退化：

  1. `market/official.py`  —— 唯一的官方 K 线取法 + 校验（1h 与 4h 共用）
  2. `range/store.py`      —— "本地永不可覆盖官方"的写入优先级
  3. `pending_plan`        —— 未对账的 1h 不许参与定价（fail-closed 闸门）

★ 特别注意第 3 块的**默认值陷阱**：`PlanContext(h1_src=None)` 表示"不启用闸门"
  （测试/回测构造不出来源信息）。所以有一条测试专门钉住
  "production 的 PlanSource 必须把 h1_src 带下去" —— 闸门失效的唯一方式
  就是这里漏传，那就把这个漏传本身变成用例。
"""
from __future__ import annotations

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.market import official as off                     # noqa: E402
from ai_trader.range.store import (SRC_LOCAL, SRC_OFFICIAL,      # noqa: E402
                                   RangeStore)
from ai_trader.trading import pending_plan as P                  # noqa: E402
from ai_trader.trading import thesis as T                        # noqa: E402

H1 = 3_600_000
#: 一个明显未来的时刻，保证 parse_ohlcv 的"未收盘"判据不受跑测试的时机影响
NOW_MS = 4_100_000_000_000


def _kline(ts, o, h, l, c, v=1.0, close_ms=None):
    """构造一行币安 kline：[ts,o,h,l,c,v,close_time,...]"""
    if close_ms is None:
        close_ms = ts + H1 - 1
    return [ts, str(o), str(h), str(l), str(c), str(v), close_ms]


# --------------------------------------------------------------- 1. 校验
def test_parse_ohlcv_accepts_good_bar():
    got = off.parse_ohlcv(_kline(1000, 100, 110, 90, 105, 7.5), H1,
                          now_ms=NOW_MS)
    assert got == (1000, 100.0, 110.0, 90.0, 105.0, 7.5)


def test_parse_ohlcv_rejects_unclosed_bar():
    """未收盘的 K 不能当已实现数据用 —— 否则收盘前就会拿"还在动"的值定价。"""
    ts = 1000
    raw = _kline(ts, 100, 110, 90, 105, close_ms=ts + H1 - 1)
    assert off.parse_ohlcv(raw, H1, now_ms=ts + 10) is None


def test_parse_ohlcv_rejects_zero_or_negative_price():
    """0 价是实测出现过的畸形报文（agg.py 的注释记着 732 条里 2 条）。"""
    assert off.parse_ohlcv(_kline(1000, 0, 110, 90, 105), H1,
                           now_ms=NOW_MS) is None
    assert off.parse_ohlcv(_kline(1000, 100, 110, 90, -5), H1,
                           now_ms=NOW_MS) is None


def test_parse_ohlcv_rejects_high_low_not_enclosing():
    """high 必须 >= max(open,close)，low 必须 <= min(open,close)。

    这条如果放过，画出来的蜡烛是"倒挂"的（影线穿过实体），
    而 ECharts 不会报错，只会画得莫名其妙。
    """
    assert off.parse_ohlcv(_kline(1000, 100, 104, 90, 105), H1,
                           now_ms=NOW_MS) is None   # high(104) < close(105)
    assert off.parse_ohlcv(_kline(1000, 100, 110, 102, 105), H1,
                           now_ms=NOW_MS) is None   # low(102) > open(100)


# ------------------------------------------------- 2. 写入优先级（结构性防线）
def _rows(ts, o, h, l, c, v=1.0):
    return (ts, "t", o, h, l, c, v)


def test_official_overwrites_local(tmp_path):
    st = RangeStore(str(tmp_path / "r.db"))
    try:
        st.upsert_bars_1h("X", [_rows(1000, 1, 2, 0.5, 1.5)], src=SRC_LOCAL)
        n = st.upsert_bars_1h("X", [_rows(1000, 10, 20, 5, 15)],
                              src=SRC_OFFICIAL)
        assert n == 1
        got = st.bars_1h("X")[0]
        assert got[2] == 10 and got[3] == 20 and got[4] == 5 and got[5] == 15
        assert got[7] == SRC_OFFICIAL
    finally:
        st.close()


def test_local_cannot_overwrite_official(tmp_path):
    """★ 这条是整个修复的地基：本地聚合值**永远**不能覆盖已对账的官方值。

    反过来说，如果哪天有人删掉 upsert 里的 WHERE 子句，这条会红。
    """
    st = RangeStore(str(tmp_path / "r.db"))
    try:
        st.upsert_bars_1h("X", [_rows(1000, 10, 20, 5, 15)],
                          src=SRC_OFFICIAL)
        # WS 断线后攒出的"窄 bar"（振幅 0.1）
        st.upsert_bars_1h("X", [_rows(1000, 15, 15.1, 15.0, 15.05)],
                          src=SRC_LOCAL)
        got = st.bars_1h("X")[0]
        assert (got[2], got[3], got[4], got[5]) == (10.0, 20.0, 5.0, 15.0), \
            "本地聚合覆盖了官方值 —— 优先级条款失效"
        assert got[7] == SRC_OFFICIAL, "src 被降级了，决策闸会失去依据"
    finally:
        st.close()


def test_upsert_without_src_keeps_existing_mark(tmp_path):
    """调用方不传 src 时**不许**把 official 降级成 NULL。

    `persist_run` 等老路径就是这种调用方式，降级会让闸门把所有计划都拦掉。
    """
    st = RangeStore(str(tmp_path / "r.db"))
    try:
        st.upsert_bars_1h("X", [_rows(1000, 10, 20, 5, 15)],
                          src=SRC_OFFICIAL)
        # 值不变、src 不传
        st.upsert_bars_1h("X", [_rows(1000, 10, 20, 5, 15)])
        assert st.bars_1h("X")[0][7] == SRC_OFFICIAL
    finally:
        st.close()


def test_src_column_is_migrated_into_old_db(tmp_path):
    """老库没有 src 列，`CREATE TABLE IF NOT EXISTS` 不会补 —— 必须显式 ALTER。

    不补的话 `bars_1h()` 的 SELECT 直接抛 "no such column: src"，
    整个区间演化页 500，而库本身是好的。
    """
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE bars_1h (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol VARCHAR(20) NOT NULL, ts INTEGER NOT NULL,
        ts_h VARCHAR(20) NOT NULL,
        open REAL, high REAL, low REAL, close REAL, volume REAL,
        created_at TEXT, UNIQUE(symbol, ts));
    """)
    con.execute("INSERT INTO bars_1h (symbol,ts,ts_h,open,high,low,close,volume)"
                " VALUES ('X',1000,'t',1,2,0.5,1.5,3)")
    con.commit()
    con.close()

    st = RangeStore(path)
    try:
        rows = st.bars_1h("X")
        assert len(rows) == 1
        assert rows[0][7] is None, "老行必须留 NULL（来源未知），不许猜成 official"
    finally:
        st.close()


# ------------------------------------------------ 3. 决策闸（fail-closed）
def _ctx(h1_src):
    bars = [P._Bar(1000, 100, 110, 90, 105),        # 振幅 20
            P._Bar(1000 + H1, 105, 160, 100, 155)]  # 振幅 60 ← 两根里较大
    return P.PlanContext(bars15=[], book=T.LineBook(),
                         bars_1h=bars, h1_src=h1_src)


def test_h1_amp_gate_blocks_unverified():
    """未对账的 1h 不许参与定价 —— 返回 None，并留下可区分的原因。"""
    ctx = _ctx({1000: SRC_LOCAL, 1000 + H1: SRC_LOCAL})
    assert ctx.h1_prev2_amp(1000 + 2 * H1) is None
    assert ctx.h1_reject == "h1_unverified"


def test_h1_amp_gate_blocks_when_only_one_of_two_is_unverified():
    """取的是"两根里较大那根"，所以**任一根**没对账都得拒。

    只查较大那根是不够的：两根都参与 max，坏的那根可能恰好是较大的那根，
    也可能恰好是较小的那根 —— 两种情况下定价基准本来就该不确定。
    """
    ctx = _ctx({1000: SRC_OFFICIAL, 1000 + H1: SRC_LOCAL})
    assert ctx.h1_prev2_amp(1000 + 2 * H1) is None
    assert ctx.h1_reject == "h1_unverified"


def test_h1_amp_gate_allows_official():
    ctx = _ctx({1000: SRC_OFFICIAL, 1000 + H1: SRC_OFFICIAL})
    amp = ctx.h1_prev2_amp(1000 + 2 * H1)
    assert amp == pytest.approx(60.0)
    assert ctx.h1_reject is None


def test_h1_amp_gate_off_when_src_not_provided():
    """不传 h1_src = 不启用闸门（测试/回测/离线回放的老路径）。

    这是**刻意**的向后兼容：那些路径构造不出来源信息，硬要求会让
    2800+ 条既有测试全部改一遍，而它们测的不是这件事。
    生产路径由下面的用例单独钉住。
    """
    ctx = _ctx(None)
    assert ctx.h1_prev2_amp(1000 + 2 * H1) == pytest.approx(60.0)


def test_plan_source_actually_passes_h1_src(tmp_path):
    """★ 闸门失效的唯一方式就是生产这里漏传 —— 所以把它变成用例。

    `PlanSource.context()` 是生产上**唯一**组装 PlanContext 的地方。
    """
    from ai_trader.trading.plan_source import PlanSource

    db = str(tmp_path / "market_range.db")
    st = RangeStore(db)
    try:
        st.upsert_bars_1h("X", [_rows(1000, 10, 20, 5, 15)],
                          src=SRC_OFFICIAL)
        st.upsert_bars_1h("X", [_rows(1000 + H1, 15, 16, 15, 15.5)],
                          src=SRC_LOCAL)
    finally:
        st.close()

    src = PlanSource(kbar_db=str(tmp_path / "kbar.db"), range_db=db,
                     symbol="X")
    got = src._h1_src_map()
    assert got == {1000: SRC_OFFICIAL, 1000 + H1: SRC_LOCAL}


def test_h1_src_map_is_empty_when_column_missing(tmp_path):
    """取不到 src 列时返回 {}（= 全部未验证），而不是 None。

    {} 与 None 的差别就是"拦"和"放"：None 会关掉闸门，
    那等于老库上线后继续拿坏数据定价。
    """
    from ai_trader.trading.plan_source import PlanSource

    db = str(tmp_path / "old.db")
    con = sqlite3.connect(db)
    con.executescript("""
    CREATE TABLE bars_1h (symbol VARCHAR(20), ts INTEGER, ts_h VARCHAR(20),
        open REAL, high REAL, low REAL, close REAL, volume REAL);
    """)
    con.commit()
    con.close()

    src = PlanSource(kbar_db=str(tmp_path / "kbar.db"), range_db=db,
                     symbol="X")
    assert src._h1_src_map() == {}


# ------------------------------------------- 4. 在线对账（不联网）
def test_reconcile_swaps_cached_official_into_closed(tmp_path):
    """缓存里有官方值时：内存序列被替换 + 库里落 official。

    必须同时修内存和库：四线是从 `closed` 算的，只修库等于"蜡烛对了四线错"。
    """
    from ai_trader.range import live as rl

    st = RangeStore(str(tmp_path / "r.db"))
    try:
        st.upsert_bars_1h("X", [_rows(2000, 15, 15.1, 15.0, 15.05)],
                          src=SRC_LOCAL)
        closed = [(2000, 15.0, 15.1, 15.0, 15.05, 1.0)]
        rl._off_cache.clear()
        rl._off_cache[2000] = (2000, 10.0, 20.0, 5.0, 15.0, 9.0)
        try:
            got = rl.reconcile_official(st, "X", closed)
        finally:
            rl._off_cache.clear()
        assert got[0] == (2000, 10.0, 20.0, 5.0, 15.0, 9.0), "内存序列没被替换"
        row = st.bars_1h("X")[0]
        assert (row[2], row[3], row[4], row[5]) == (10.0, 20.0, 5.0, 15.0)
        assert row[7] == SRC_OFFICIAL
    finally:
        st.close()


def test_reconcile_is_noop_without_cache(tmp_path):
    """缓存空 = 本轮不动。

    ★ 这里**不许**退化成"那就直接拉一次" —— 那会把 15s 的网络超时塞回
      交易主循环（`advance()` 是同步调的）。没缓存就继续用本地值，
      决策闸会拦住它，这是设计好的降级路径。
    """
    from ai_trader.range import live as rl

    st = RangeStore(str(tmp_path / "r.db"))
    try:
        st.upsert_bars_1h("X", [_rows(2000, 15, 15.1, 15.0, 15.05)],
                          src=SRC_LOCAL)
        closed = [(2000, 15.0, 15.1, 15.0, 15.05, 1.0)]
        rl._off_cache.clear()
        got = rl.reconcile_official(st, "X", closed)
        assert got == closed
        assert st.bars_1h("X")[0][7] == SRC_LOCAL, "无证据却改了来源标记"
    finally:
        st.close()


def test_official_enabled_defaults_on_and_can_be_disabled(monkeypatch):
    from ai_trader.range import live as rl

    monkeypatch.delenv("AI_OFFICIAL_1H", raising=False)
    assert rl._official_enabled() is True
    monkeypatch.setenv("AI_OFFICIAL_1H", "off")
    assert rl._official_enabled() is False


# ------------------------------------------- 5. 总览 K 线带成交量
def test_pack_bars_carry_volume():
    """`/api/live` 与 `/api/pack` 的 bars 第 6 位必须是成交量。

    前端量能副图读它。少了这个字段图照样能画（柱子全空），
    所以这条必须由测试盯住 —— 没有任何异常会提示"成交量没了"。
    """
    from ai_trader.web import live as live_mod

    raw = [_kline(1000 + i * 180_000, 100 + i, 101 + i, 99 + i, 100.5 + i,
                  v=10 + i) for i in range(8)]
    old = live_mod._fetch_klines
    live_mod._fetch_klines = lambda *a, **k: raw
    try:
        payload = live_mod._build("BTCUSDT", "3m")
    finally:
        live_mod._fetch_klines = old

    bars = payload["bars"]
    assert len(bars) == 8
    assert all(len(b) == 6 for b in bars), "bars 必须是 6 元组（第 6 位是量）"
    # 币安原始列序 [ts,o,h,l,c,v] 必须重排成 [ts,o,c,l,h,v]
    first = raw[0]
    assert bars[0] == [int(first[0]), float(first[1]), float(first[4]),
                       float(first[3]), float(first[2]), float(first[5])]
