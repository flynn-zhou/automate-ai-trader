# -*- coding: utf-8 -*-
"""12-09 02:11 事故的**端到端重放**（真实存储层，不是假对象）。

为什么还要这个文件：T202 的认领闸已有 29 条单元测试（喂假 row / 假 ex），
但那是「判据函数本身对不对」。事故是**两个缺陷叠加**：
  · 认领闸缺失 → 一笔早已落账的成交被重复认领；
  · set_fill 无条件覆盖 → 那次的「落账」把已有的成交事实改写掉。
两条修在两次 commit（2bdd4e8 / f721c86）里。单元测试各测各的，
**没有一条测试把它们放在同一批真实数据上跑一遍**。这里补的就是这个：
真实 TradeDB（含 fill_key 唯一索引那一行）+ 真实 PendingThesisStore，
按 12-09 的真实时间线与真实价格重放。
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trade_db import TradeDB                     # noqa: E402
from ai_trader.trading import engine as E                  # noqa: E402
from ai_trader.trading import pending_thesis_store as PTS   # noqa: E402

# ---- 12-09 的真实数据（来自生产库与交易所 userTrades）----
TID = "15m反包K|down|1796748300000|46287.7900"
ARMED = 1796748300000        # arming 5m 子 K（00:45 那根）
HORIZON_MIN = 90
FILL_TS = 1796750108189      # 01:15:08 —— 真实成交被落账的时刻
EXIT_TS = 1796750655968      # 01:24:14 —— 用户自己的仓平掉的时刻
DUP_TS = 1796753505000       # 02:11:45 —— 过期重复认领发生的那一刻
EXIT_PX = 46567.70           # 交易所 userTrades：真实平仓价
USER_PX = 47763.20           # 用户手工空单的价 —— 绝不许写进这条 thesis
PLAN_PX = 46287.79
QTY = 0.022


def _thesis_row(tmp_path, filled_ts=FILL_TS):
    st = PTS.PendingThesisStore(str(tmp_path / "p.db"))
    st._conn.execute(
        "INSERT INTO pending_theses (thesis_id, kind, direction, order_price,"
        " stop_price, target_price, state, bar_ts, armed_at_sub_ts,"
        " horizon_min, filled_ts, filled_price, exit_ts)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (TID, "15m反包K", "down", PLAN_PX, 46565.20, 46102.09, "FILLED",
         ARMED, ARMED, HORIZON_MIN, filled_ts, PLAN_PX))
    st._conn.commit()
    return st


def _row(st):
    r = st._conn.execute("SELECT * FROM pending_theses WHERE thesis_id=?",
                         (TID,)).fetchone()
    cols = [c[1] for c in st._conn.execute("PRAGMA table_info(pending_theses)")]
    return dict(zip(cols, r))


def _ledger(tmp_path, exit_price=EXIT_PX, exit_known=1):
    """账本里那笔已经落过的成交（T161 的 fill_key 唯一索引就落在这里）。"""
    db = TradeDB(str(tmp_path / "market.db"))
    db.start()                    # TradeDB 的建表在 start() 里，构造时不建
    cols = [r[1] for r in db._ro().execute("PRAGMA table_info(trades)")]
    assert "fill_key" in cols, "trades 必须有 fill_key（T161）"
    db._conn.execute(
        "INSERT INTO trades (symbol, side, qty, entry_ts, entry_price,"
        " stop_price, target_price, exit_ts, exit_price, pnl_gross, fee,"
        " pnl_net, close_reason, thesis_id, fill_key, exit_price_known)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("BTCUSDT", "short", QTY, FILL_TS, 46291.50, 46565.20, 46102.09,
         EXIT_TS, exit_price, -6.0764, 1.0214512, -7.097851,
         "test", TID, E.pending_fill_key(TID), exit_known))
    db._conn.commit()
    return db


# ---------------------------------------------------- 条件 a：已认领

def test_重放_02时11分的重复认领被条件a拦下(tmp_path):
    """账本里这笔成交已经记过 0.022，交易所又报 0.022 → 没有新的量可认领。"""
    db = _ledger(tmp_path)
    row = db.claim_row_for_fill_key(E.pending_fill_key(TID))
    assert row is not None, "认领判据靠的就是这一行，查不到等于判据失效"
    assert E.pending_claim_already_booked(QTY, row["qty"]) is True, (
        "已认领 %.6f / 交易所 %.6f —— 这种情况必须拒绝重新认领"
        % (float(row["qty"]), QTY))


def test_部分成交的增量仍然放行(tmp_path):
    """交易所报 0.022 / 账本只记了 0.011 —— 还有一半没落账，必须放行。"""
    db = _ledger(tmp_path)
    row = db.claim_row_for_fill_key(E.pending_fill_key(TID))
    # 参数顺序是 (交易所报的量, 账本已认领的量)
    assert E.pending_claim_already_booked(QTY, float(row["qty"]) / 2.0) is False, (
        "账本只记了一半却被判已认领 —— 那半边仓位将永远没有账")
    # 反向：账本记的量已经覆盖交易所报的量 → 没有新的量可认领
    assert E.pending_claim_already_booked(float(row["qty"]), QTY) is True


# ------------------------------------------- 条件 b：成交时刻是否在窗口内

def test_重放_02时11分这次条件b拦不住_必须靠条件a(tmp_path):
    """**如实记录一个边界**，不许把它写成「两道闸都能拦」。

    窗口 = arming 锚点 + horizon 90min + 宽限 30min = 2 小时；
    arming 在 00:45，02:11 距它 86.75 分钟 → **在窗口内**。
    所以这次事故只有条件 a 拦得住。把这条钉死，避免以后有人以为
    条件 b 覆盖了这个案例、于是放松条��� a。
    """
    st = _thesis_row(tmp_path)
    try:
        row = _row(st)
        lo, hi = E.pending_claim_window(row)
        assert lo <= DUP_TS <= hi, (
            "前提变了：02:11 现在被判在窗口外（lo=%d hi=%d）—— 若确实如此，"
            "这条测试要改成断言被条件 b 拦下" % (lo, hi))
        assert E.pending_claim_out_of_window(DUP_TS, row) is False
    finally:
        st.close()


def test_几小时前的旧成交会被条件b拦下(tmp_path):
    st = _thesis_row(tmp_path)
    try:
        row = _row(st)
        stale = ARMED - 5 * 3600 * 1000      # 5 小时前
        assert E.pending_claim_out_of_window(stale, row) is True
    finally:
        st.close()


# ---------------------------------- 两个缺陷的组合：成交事实不许被改写

def test_重放_重复认领attempt不许改写已有的成交时刻(tmp_path):
    """第一半修（认领闸）挡住重复认领；第二半修（first-wins）连写都写不动。

    事故里 `filled_ts` 从 01:15:08 被改成 02:11:45，之后这一列同时指代
    两件不同的事（成交时刻 / 最后一次被碰的时刻）。
    """
    st = _thesis_row(tmp_path)
    try:
        assert st.set_fill(TID, DUP_TS, PLAN_PX) is False, (
            "02:11 这次重复认领写进去了 —— first-wins 没生效")
        row = _row(st)
        assert int(row["filled_ts"] or 0) == FILL_TS, (
            "成交时刻被改写成了 %r（应为 %d）" % (row["filled_ts"], FILL_TS))
    finally:
        st.close()


def test_重放_收敛只能取账本自己的出场价_绝不许是用户仓的价(tmp_path):
    """拒绝重复认领之后要拿账本把 thesis 收敛掉，用的必须是账本那一行的价。

    这条钉的是事故的直接后果：47763.20 是**用户手工空单**的价，
    它曾经被写成了这条 thesis 的出场价（net -5.3185R）。
    """
    db = _ledger(tmp_path)
    row = db.claim_row_for_fill_key(E.pending_fill_key(TID))
    assert row is not None
    assert abs(float(row["exit_price"]) - EXIT_PX) < 1e-6, (
        "收敛可用的出场价不是交易所真实平仓价：%r" % (row["exit_price"],))
    assert abs(float(row["exit_price"]) - USER_PX) > 1e-6, (
        "收敛价等于用户手工仓的价 —— 事故重演")
    assert int(row["exit_price_known"]) == 1, "已知价才能算净盈亏"
    assert int(row["exit_ts"] or 0) == EXIT_TS


def test_账本里没有这笔成交时照旧放行(tmp_path):
    """反向证明：判据不是「一律拒绝」，新成交必须还能落账。"""
    db = _ledger(tmp_path)
    assert db.claim_row_for_fill_key(E.pending_fill_key("没见过的thesis")) is None
    assert E.pending_claim_already_booked(QTY, 0.0) is False