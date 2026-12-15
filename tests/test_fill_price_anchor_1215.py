# -*- coding: utf-8 -*-
"""R 锚点必须是**实际成交价**（2026-12-15 用户裁决）。

守的是一个**会静默发生**的口径错位：

    一个 R 的价格宽度 = |入场 − 止损|

以前「入场」取的是 `thesis.order_price`（计划价）。F2（每根 15m 收盘按
通道重挂）坏着的时候成交价恒等于计划价，所以两个口径的值逐位相同 ——
错位不可见。2026-12-15 重挂修好之后它们分了家（实测成交 78115.69 /
计划 78115.12），R 宽度、「惊喜K线」的基准、保本棘轮的 1R 就同时锚歪了。

★ 这些断言故意都用「计划价比成交价**差得明显**」的数（100 vs 98），
  而不是真数据里那 0.57 点：差 0.57 点时两种口径的结论完全一样，
  测试会一直绿着，而生产里 0.18% 的偏差正好落在「1R 到了/没到」的边界上。

★ 变异验证（本轮实测）：把 `r_width()` 里的 `entry_anchor` 改回
  `thesis.order_price`，`test_1R宽度锚在实际成交价而不是计划价` 立刻红；
  还原后 thesis.py 的 sha256 与本轮改完时逐字节相同。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import pending_thesis_store as S       # noqa: E402
from ai_trader.trading import thesis as T                     # noqa: E402


def _th(**kw):
    """一条最小的做多预期。计划价 100 / 止损 95（计划口径 1R = 5）。"""
    base = dict(thesis_id="t", kind=T.CHAN_PB_KIND, direction=T.UP,
                order_price=100.0, stop_price=95.0, target_price=0.0)
    base.update(kw)
    return T.Thesis(**base)


# ══════════════════════════════════════════════ 1. 唯一实现

def test_入场锚点成交价优先且没有成交事实时回退挂单价():
    assert T.entry_anchor(_th(fill_price=98.0)) == pytest.approx(98.0)
    assert T.entry_anchor(_th(fill_price=0.0)) == pytest.approx(100.0)
    # 负数是非法值（构造时就被 validate() 拦住），这里只钉「0 是合法哨兵」
    with pytest.raises(ValueError, match="fill_price"):
        _th(fill_price=-1.0).validate()


def test_负的成交价在构造时就被拒():
    """0 = 没有成交事实（合法）；负数 = 脏数据，不许当「没有」处理。"""
    with pytest.raises(ValueError, match="fill_price 不能为负"):
        _th(fill_price=-0.5).validate()


# ══════════════════════════════════════════════ 2. R 宽度（变异靶点）

def test_1R宽度锚在实际成交价而不是计划价():
    """★ 变异验证的靶点。

    成交 98 / 止损 95 → 1R = 3 点；计划 100 / 止损 95 → 1R = 5 点。
    两者差 40%，任何一种「看起来差不多」的说法在这里都不成立。

    把 `r_width()` 改回读 `order_price`，本用例第一行就红（5.0 != 3.0）。
    """
    th = _th(fill_price=98.0)
    assert T.r_width(th) == pytest.approx(3.0), (
        "R 宽度还在锚计划价（100-95=5）—— 成交价 98 时真实 1R 是 3 点")
    # 没有成交事实（未成交 / 历史行 / 回放）→ 退回计划价，行为与改动前一致
    assert T.r_width(_th(fill_price=0.0)) == pytest.approx(5.0)


def test_保本棘轮的1R也走同一个锚点():
    """`breakeven_stop()` 没显式给 entry 时必须用 `r_width()`。

    成交 98、止损 95、k=1.0（判据是「顺向幅度 >= k × 1R」，边界包含等号）：
      · 锚对（1R=3）：100.9 → 顺向 2.9 < 3 → 不触发；101.0 → 顺向 3.0 → 触发；
      · 锚错（1R=5）：101.0 → 顺向 3.0 < 5 → **不触发**。
    所以「100.9 不触发 / 101.0 触发」这条界线把两个锚点分开，
    而且差的那 2 点正好是真实数据里 0.57 点被放大后的样子。
    """
    th = _th(fill_price=98.0, s5_breakeven_r=1.0)
    assert T.breakeven_stop(th, 100.9) is None, (
        "只赚了 2.9 点（1R=3）不该触发保本棘轮")
    got = T.breakeven_stop(th, 101.0)
    assert got is not None, "赚到 1R（3 点）后止损必须移到保本价"
    # 保本价 = 入场 − 往返成本（做多的不利侧）。成本只走唯一来源
    # `pending_plan.round_trip_costs()`（经 `_cost_points_for` 转成点数），
    # 不在这里另写一个 0.07% —— 那是第二份费率口径。
    assert got == pytest.approx(98.0 - T._cost_points_for(th, 98.0))
    assert 95.0 < got < 98.0


def test_显式传入的entry优先于字段():
    """`entry=` 是「这一根实际成交价」，调用方给了就用它（回放那条路径）。"""
    th = _th(fill_price=98.0, s5_breakeven_r=1.0)
    # 以 100 为入场：101.5 只赚 1.5 点 < 5 → 不触发
    assert T.breakeven_stop(th, 101.5, entry=100.0) is None


# ══════════════════════════════════════════════ 3. 惊喜K基准

def test_惊喜K基准用成交价而不是计划价():
    """`_entry_ref_price()` 是「成交那根到底在什么价位成交」。

    做多 LIMIT（往下成交）：计划 100、成交 98、那根 open=99。
      正确（成交价优先）→ min(98, 99) = 98
      错误（计划价）    → min(100, 99) = 99
    差 1 点：惊喜K线阈值附近的那些根会被判反。
    """
    class _Bar:
        o = 99.0
        h = 101.0
        l = 97.5
        c = 100.5

    th = _th(fill_price=98.0)
    assert T._entry_ref_price(th, _Bar()) == pytest.approx(98.0)
    # 没有成交事实时退回计划价（= 改动前的老行为）
    assert T._entry_ref_price(_th(fill_price=0.0), _Bar()) == pytest.approx(99.0)


# ══════════════════════════════════════════════ 4. 落库六处

def test_filled_price进了FIELDS并且新库有这一列():
    assert "filled_price" in S.FIELDS, (
        "filled_price 没进 FIELDS：row_of() → add_if_new() 这条插入路径不会带它")
    assert "filled_price" in S.SCHEMA


def test_成交价跨库往返():
    """row_of → 落库 → thesis_of / progress_of：成交价必须原样回来。"""
    import tempfile
    d = tempfile.mkdtemp()
    st = S.PendingThesisStore(os.path.join(d, "p.db"))
    try:
        th = _th(fill_price=98.0)
        st.add_if_new(S.row_of(th, state=T.FILLED, next_index=3, bar_ts=1000))
        row = st.get("t")
        assert row is not None
        assert float(row["filled_price"]) == pytest.approx(98.0), (
            "row_of() 没把 fill_price 写进库")
        assert S.thesis_of(row).fill_price == pytest.approx(98.0), (
            "thesis_of() 没把 filled_price 搬回 Thesis.fill_price ——"
            " 每根 K 重建之后 R 又锚回计划价了")
        assert S.progress_of(row)["filled_price"] == pytest.approx(98.0)
    finally:
        st.close()


def test_upsert_不许把已有成交价抹成0():
    """★ 这是加这一列最危险的一条路径，必须钉死。

    生产的顺序是：`set_fill()` 写下成交价 → 同一轮里引擎还会 `upsert_thesis()`
    一次，而那次用的 thesis 是**读到成交之前**那一版行重建的（fill_price=0）。
    如果 UPDATE 照抄 `excluded.filled_price`，成交价当场被抹成 0：
      不报错、不告警，只是 R 宽度悄悄退回计划价、记账 net_r 的分母也跟着变。
    """
    import tempfile
    d = tempfile.mkdtemp()
    st = S.PendingThesisStore(os.path.join(d, "p.db"))
    try:
        st.add_if_new(S.row_of(_th(), state=T.EXPECTED, next_index=0,
                               bar_ts=1000))
        assert st.set_fill("t", 1234, 98.0) is True
        # 同一轮：用**没有成交事实**的 thesis 再 upsert 一次（真实顺序）
        st.upsert_thesis(S.row_of(_th(), state=T.FILLED, next_index=3,
                                  bar_ts=1000))
        assert float(st.get("t")["filled_price"]) == pytest.approx(98.0), (
            "upsert 把成交价抹成 0 了 —— R 宽度会静默退回计划价")
        assert float(st.get("t")["filled_ts"]) == 1234
    finally:
        st.close()


def test_老库缺列时ALTER补上():
    """比 filled_price 更老的库没有这一列，而 upsert 的 INSERT 会引用它。

    缺列的后果是「表里没这列」直接抛错，而抛错发生在**下单路径**上
    = 每轮一条 ERROR。所以 SCHEMA / FIELDS / ALTER 必须三件套成对。
    """
    import sqlite3
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "old.db")
    old_schema = S.SCHEMA.replace(
        "    filled_price    REAL NOT NULL DEFAULT 0,\n", "")
    assert "filled_price" not in old_schema.split("CREATE TABLE IF NOT EXISTS")[1]
    con = sqlite3.connect(path)
    try:
        con.executescript(old_schema)
        cols = {r[1] for r in con.execute("PRAGMA table_info(pending_theses)")}
        assert "filled_price" not in cols, "构造老库失败（这一列还在）"
        con.commit()
    finally:
        con.close()
    st = S.PendingThesisStore(path)          # 构造时跑 _migrate
    try:
        have = {r[1] for r in st._conn.execute(
            "PRAGMA table_info(pending_theses)")}
        assert "filled_price" in have, "ALTER 没补上 filled_price"
        st.add_if_new(S.row_of(_th(), state=T.EXPECTED, next_index=0,
                               bar_ts=1000))
    finally:
        st.close()


# ══════════════════════════════════════════════ 5. 既有形态不许被改坏

def test_手搓Thesis不设fill_price时行为逐位不变():
    """★ 兼容面：`test_chan_pb_exec_1214.py` 那批手搓 Thesis 只设
    `invalid_close_price` / `order_price`，没有一个知道 fill_price。
    它们必须继续按「入场 = 挂单价」跑 —— 也就是改动之前的行为。
    """
    th = T.Thesis(thesis_id="c", kind=T.CHAN_PB_KIND, direction=T.UP,
                  order_price=100.0, stop_price=95.0, target_price=0.0,
                  chan_level=99.0)
    assert th.fill_price == 0.0
    assert T.entry_anchor(th) == pytest.approx(th.order_price)
    assert T.r_width(th) == pytest.approx(5.0)
    assert T.breakeven_stop(th, 110.0, entry=100.0) is not None
