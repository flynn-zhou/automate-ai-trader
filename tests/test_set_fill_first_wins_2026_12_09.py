# -*- coding: utf-8 -*-
"""`set_fill` 必须是 first-wins（2026-12-09）。

事故重放：12-09 那笔 15m反包K 做空（thesis_id 含 bar_ts 1796748300000、
计划价 46287.7900）。它的 `filled_ts` 本来是 01:15:08，到 02:11 被一条
**过期的重复认领**改写成了 02:11:45，同一行还被写进了别人仓的出场价
（net_r -5.3185 就是这么来的）。

`filled_ts` 的语义是「这一笔成交于何时」，engine 里多处拿它当「落过账的
持久化证据」（engine.py:1355 附近）。它一旦可被改写，同一列就同时指代两件
不同的事 —— 这是「一个事实两个来源」的又一变种。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import pending_thesis_store as PTS   # noqa: E402

TID = "15m反包K|down|1796748300000|46287.7900"


def _store(tmp_path):
    return PTS.PendingThesisStore(str(tmp_path / "p.db"))


def _mk(st, tid=TID, filled_ts=None, filled_price=0.0):
    st._conn.execute(
        "INSERT INTO pending_theses (thesis_id, kind, direction,"
        " order_price, stop_price, target_price, state, filled_ts,"
        " filled_price) VALUES (?,?,?,?,?,?,?,?,?)",
        (tid, "15m反包K", "down", 46287.79, 46565.20, 46102.09,
         "ARMED", filled_ts, filled_price))
    st._conn.commit()


def _row(st, tid=TID):
    r = st._conn.execute(
        "SELECT filled_ts, filled_price FROM pending_theses WHERE thesis_id=?",
        (tid,)).fetchone()
    return (int(r[0] or 0), float(r[1] or 0))


def test_首次成交写入并返回True(tmp_path):
    st = _store(tmp_path)
    try:
        _mk(st, filled_ts=0)
        assert st.set_fill(TID, 1796750108189, 46291.50) is True
        ts, px = _row(st)
        assert ts == 1796750108189
        assert abs(px - 46291.50) < 1e-9
    finally:
        st.close()


def test_已有成交时刻时拒绝改写并返回False(tmp_path):
    st = _store(tmp_path)
    try:
        _mk(st, filled_ts=1796750108189, filled_price=46291.50)
        assert st.set_fill(TID, 1796750412000, 47723.0) is False, (
            "已有成交时刻却返回 True —— 覆盖逻辑没拦住")
        ts, px = _row(st)
        assert ts == 1796750108189, "filled_ts 被改写了：%r" % (ts,)
        assert abs(px - 46291.50) < 1e-9, (
            "filled_ts 没动但价格被换成了另一次成交的价 %r（自相矛盾）" % (px,))
    finally:
        st.close()


def test_重放0211那次覆盖(tmp_path):
    """事故原样重放：01:15:08 的成交事实不许被 02:11 的重复认领改掉。"""
    st = _store(tmp_path)
    try:
        _mk(st, filled_ts=1796750108189, filled_price=46287.79)  # 01:15:08
        ts_before, px_before = _row(st)
        assert st.set_fill(TID, 1796753505000, 46287.79) is False  # 02:11:45
        ts_after, px_after = _row(st)
        assert (ts_after, px_after) == (ts_before, px_before), (
            "02:11 那次重复认领把成交事实从 %r 改成了 %r —— 事故重演"
            % ((ts_before, px_before), (ts_after, px_after)))
    finally:
        st.close()


def test_老行的0可以补写(tmp_path):
    """历史行 filled_ts=0（B-1 之前从没写过）必须还能补上，不能被守卫误拦。"""
    st = _store(tmp_path)
    try:
        _mk(st, filled_ts=0)
        assert st.set_fill(TID, 1234567890, 100.0) is True
        assert _row(st)[0] == 1234567890
    finally:
        st.close()


def test_不存在的行不抛异常(tmp_path):
    st = _store(tmp_path)
    try:
        assert st.set_fill("no-such-thesis", 1, 1.0) is True
    finally:
        st.close()