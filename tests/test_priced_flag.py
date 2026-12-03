# -*- coding: utf-8 -*-
"""PRICED-1：`exit_price` 是「真价」还是「占位」，必须在存储层可区分。

## 为什么要这组测试（T113 的真实结论）

用户问的是「让 CLOSED_TP/SL 的 net_r 不再为 0」。查生产库后**前提被推翻了**：

    平仓记录 22 条，net_r=0 的 19 条
    其中 19 条 **filled_ts=0 —— 从没成交过**
    真正「成交过但平仓价未知」的：**0 条**

那些 `net_r=0` 的记录是「计划挂出去了、价格触达止盈/止损位、状态机按
价格判 CLOSED_TP/CLOSED_SL 关闭」，但没有仓位，**本来就没有盈亏**。
`net_r=0` 在那个语义下是正确记录，不是 bug。

## 但反证过程中挖出一个真缺陷：同一字段两个语义

生产库 12-01 10:15 那条 thesis：

    order_price = 59640.00
    exit_price  = 59640.00   ← 一模一样
    net_r       = 0.0
    note        = 「平仓价未知，按入场价占位、净R记0」

`exit_price` 混着两种东西：**真平仓价**，和 **"看起来像平仓价的入场价"**。
拿它复盘「先盈后止损」的人会读到一条假价格；拿 `net_r` 算胜率的人
会把「未定价」当成「打平」——两个都是静默的错。

修法：新增 `priced` 列（0/1）。价未知时 `exit_price` 写 **0**，
`priced=0`。「未定价」从此是可查询的状态。
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading.pending_thesis_store import PendingThesisStore  # noqa: E402


def _store():
    d = tempfile.mkdtemp()
    return PendingThesisStore(os.path.join(d, "p.db"))


def _row(tid="t1", **over):
    r = {"thesis_id": tid, "kind": "下跌三引线假突破限价单",
         "direction": "up", "family": "", "order_price": 59640.0,
         "stop_price": 59000.0, "target_price": 60600.0,
         "order_type": "LIMIT", "horizon_bars": 12, "stale_distance": 0,
         "surprise_pts": 0, "bar_ts": 1795140000000, "state": "FILLED"}
    r.update(over)
    return r


def test_priced_列存在且默认未定价():
    st = _store()
    try:
        st.upsert_thesis(_row())
        got = st.get("t1")
        assert "priced" in got, "建表必须有 priced 列（否则真价/占位不可区分）"
        assert int(got["priced"]) == 0, "没出场就是未定价，默认必须是 0"
    finally:
        st._conn.close()


def test_价未知时不许把入场价写进_exit_price():
    """这是本组测试的核心：占位价不许伪装成真价。"""
    st = _store()
    try:
        st.upsert_thesis(_row())
        st.set_exit("t1", 1795143000000, 0.0, 0.0,
                    note="平仓价未知，未定价、净R记0", priced=False)
        got = st.get("t1")
        assert float(got["exit_price"]) == 0.0, (
            "未定价时 exit_price 必须为 0，实际 %r —— 写成入场价会让下游"
            "无法区分'真平在入场价'和'没查到价'" % (got["exit_price"],))
        assert int(got["priced"]) == 0, "未定价必须落 priced=0"
        assert "未知" in str(got["note"])
    finally:
        st._conn.close()


def test_真价落_priced_1():
    st = _store()
    try:
        st.upsert_thesis(_row())
        st.set_exit("t1", 1795143000000, 60500.0, 1.34,
                    note="R = 净盈亏 ÷ (手数 × 入场到止损的距离)", priced=True)
        got = st.get("t1")
        assert float(got["exit_price"]) == 60500.0
        assert int(got["priced"]) == 1, "真价必须落 priced=1"
        assert abs(float(got["net_r"]) - 1.34) < 1e-9
    finally:
        st._conn.close()


def test_缺省_priced_按价与净R推断且偏保守():
    """兼容旧调用方：不传 priced 时按 `价>0 且 净R!=0` 推断。

    ★ 方向是**保守**的：真价但恰好打平（净R=0）会被判成未定价。
      把真价标成"不知道"是可接受的（少算一笔），
      把占位标成真价是不可接受的（伪造一笔价格）—— 两者不对称。
    """
    st = _store()
    try:
        st.upsert_thesis(_row("a"))
        st.set_exit("a", 1, 60500.0, 1.0)          # 有价有R → 真价
        assert int(st.get("a")["priced"]) == 1

        st.upsert_thesis(_row("b"))
        st.set_exit("b", 1, 59640.0, 0.0)          # 有价无R → 疑似占位
        assert int(st.get("b")["priced"]) == 0, (
            "价有值但净R为0，按旧口径无法区分占位与打平 → 判未定价（保守）")

        st.upsert_thesis(_row("c"))
        st.set_exit("c", 1, 0.0, 0.0)              # 没价
        assert int(st.get("c")["priced"]) == 0
    finally:
        st._conn.close()


def test_未定价的历史行会被回填判据识别():
    """`_migrate` 的 `_backfill_priced` 要认得 note 里的中文措辞。

    生产里那批老行的 note 是「平仓价未知，按入场价占位、净R记0」，
    `exit_price` 却是入场价 —— 光看数字分不出来，必须靠 note。
    """
    st = _store()
    try:
        # 模拟一条老行：exit_ts 已写、exit_price 是入场价占位、note 说未知
        st.upsert_thesis(_row("old"))
        st._conn.execute(
            "UPDATE pending_theses SET exit_ts=?, exit_price=?, net_r=0.0, "
            "priced=0, note=? WHERE thesis_id=?",
            (1795143000000, 59640.0,
             "实盘对账：交易所已无此仓（价未知，按入场价占位）", "old"))
        st._conn.commit()
        n = st._backfill_priced()
        assert n == 0, "note 说「未知/占位」的行必须判成未定价，实际判了 %d 条真价" % n
        assert int(st.get("old")["priced"]) == 0
    finally:
        st._conn.close()


def test_回填把真价行判为已定价():
    st = _store()
    try:
        st.upsert_thesis(_row("real"))
        st._conn.execute(
            "UPDATE pending_theses SET exit_ts=?, exit_price=?, net_r=? "
            "WHERE thesis_id=?",
            (1795143000000, 60200.0, 0.87, "real"))
        st._conn.commit()
        n = st._backfill_priced()
        assert n == 1, "真价行必须被判为已定价（有据就该认，不能一律留 0）"
        assert int(st.get("real")["priced"]) == 1
    finally:
        st._conn.close()
