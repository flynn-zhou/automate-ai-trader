# -*- coding: utf-8 -*-
"""挂单游标的身份必须不随缓冲滚动而变（CURSOR-1，2026-12-02）。

要治的病
--------
`pending_theses.next_index` 记的是「在**当时那个** 15m 缓冲里的第几根」，
而缓冲是 `deque(maxlen=400)`：每来一根新 K 整体左移，**同一根 K 的下标
就小一格**。下标不是身份，时间戳才是。

生产实证（12-02 同一条计划，每 5 分钟一轮）：

    08:05 真实起点 399    08:10 真实起点 396    09:00 真实起点 395

每轮落库的都是 `next_index=400`（= 缓冲长度），于是：

  · 写入方认为 400 = 「缓冲内的都判完了」（合法终态）
  · 读取方认为 >= len = 「哨兵值泄漏」（脏数据，清回 0 重算）

两块补丁互相打 → 每 5 分钟一条 WARNING，然后从计划那根重扫。
漂移期间**中间那几根从来没被走到**，而 `pending_thesis_store` 开篇就写着
「跳过一根比重复一根危险得多」。

同一张表的 `armed_at_bar` 早已因完全相同的理由改成时间戳
（`armed_at_sub_ts` / `armed_bar_ts`），游标是漏项。

★ 两条纪律（都是被变异门禁当场抓出来的，别再犯）
------------------------------------------------
1. **必须调生产函数**。第一版测试自己写了一份 `bisect` 复算逻辑，
   4 条变异全部存活 —— 测试全绿，生产代码一行没被守。
   所以本文件只调 `DecisionEngine._resolve_pending_cursor` /
   `_pending_cursor_ts`，绝不在测试里重写游标算法。
2. **必须能证明旧口径是错的**。只断言「新代码算得对」证明不了治的是真病。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bisect                                            # noqa: E402

import pytest                                            # noqa: E402

from ai_trader.trading import pending_thesis_store as S   # noqa: E402
from ai_trader.trading.engine import DecisionEngine as E  # noqa: E402

STEP = 15 * 60 * 1000          # 一根 15m 的毫秒数
T0 = 1796000000000             # 任意起点
MAXLEN = 400                   # feed.history 的 deque maxlen


def bars(n, start=T0, step=STEP):
    """造 n 根连续的 15m bar（只要有 .ts 就够，判的是游标不是 OHLC）。"""

    class B(object):
        def __init__(self, ts):
            self.ts = ts

    return [B(start + i * step) for i in range(n)]


def roll(series, new_bars, maxlen=MAXLEN):
    """往滚动缓冲里推入新 K，保持 maxlen（deque 的真实行为）。"""
    out = list(series) + list(new_bars)
    return out[-maxlen:]


def prog(**kw):
    d = {"state": "EXPECTED", "next_index": 0, "next_bar_ts": 0}
    d.update(kw)
    return d


# ----------------------------------------------------------------------
# 一、下标会漂，时间戳不会 —— 必须证明旧口径是错的
# ----------------------------------------------------------------------

def test_same_bar_keeps_its_identity_while_the_buffer_rolls():
    """「已判到最后一根」记成下标 vs 记成时间戳，滚动 5 根后比对。

    ★ 反向对照：同一条测试里断言**旧口径确实错位**。否则这条只是
      证明「代码在跑」，证明不了「治的是真病」。
    """
    b = bars(MAXLEN)
    done_idx = MAXLEN - 1                 # 刚判完最后一根
    done_ts = b[done_idx].ts

    b = roll(b, bars(5, start=done_ts + STEP))     # 再滚进 5 根
    assert len(b) == MAXLEN

    # ---- 旧口径：把下标当身份 ----
    # 「下一根」当初记成 400（= 判完末尾），滚动后它 >= len → 被判成哨兵泄漏。
    # 就算不是末尾，同一个下标也已经指向了另一根 K：
    assert b[done_idx].ts != done_ts, (
        u"测试前提不成立：滚动后同一个下标应当指向另一根 K")

    # ---- 新口径（生产函数）----
    out = E._resolve_pending_cursor(b, prog(next_bar_ts=done_ts), 0)
    assert out["next_index"] == MAXLEN - 5, (
        u"按时间戳算出的下一根应当是 %d（已判过那根落到 index %d），"
        u"实际 %r" % (MAXLEN - 5, MAXLEN - 6, out["next_index"]))
    assert b[out["next_index"] - 1].ts == done_ts, (
        u"新口径没保住身份：算出来的「已判过那根」不是原来那根")
    assert out["lost_ts"] == 0, u"中间没丢 K，不该报 lost"


def test_the_drift_equals_the_number_of_new_bars():
    """漂移量 = 新来的 K 数。这是「静默跳根」的量化形式。"""
    b = bars(MAXLEN)
    done_ts = b[MAXLEN - 1].ts
    for n in (1, 3, 10):
        rb = roll(b, bars(n, start=done_ts + STEP))
        out = E._resolve_pending_cursor(rb, prog(next_bar_ts=done_ts), 0)
        drift = (MAXLEN - 1) - (out["next_index"] - 1)
        assert drift == n, (
            u"滚动 %d 根后漂移量应当是 %d，实际 %d" % (n, n, drift))


# ----------------------------------------------------------------------
# 二、判到末尾是合法状态，不是「哨兵泄漏」
# ----------------------------------------------------------------------

def test_cursor_at_the_end_is_legal_not_a_leaked_sentinel():
    """「缓冲内的都判完了」必须合法，不触发自愈、不刷 WARNING。

    旧口径下它被判成脏数据 → 每 5 分钟一条 WARNING → 从计划那根重扫。
    """
    b = bars(MAXLEN)
    done_ts = b[MAXLEN - 1].ts
    out = E._resolve_pending_cursor(b, prog(next_bar_ts=done_ts), 0)
    assert out["next_index"] == MAXLEN, (
        u"判到末尾时应当返回 len（本轮没新 K），实际 %r"
        % (out["next_index"],))
    assert out["healed"] is False, (
        u"判到末尾被当成「哨兵值泄漏」自愈了 —— 这正是每 5 分钟刷 WARNING 的病")
    assert out["persist_next"] is None, (
        u"判到末尾不该把游标锁回 0（那会强迫下一轮重扫）")


def test_new_bars_are_processed_exactly_once():
    """连续两轮之间推进：第二轮只能看到新的那几根。"""
    b = bars(MAXLEN)
    ts0 = b[MAXLEN - 1].ts
    b = roll(b, bars(5, start=ts0 + STEP))
    out = E._resolve_pending_cursor(b, prog(next_bar_ts=ts0), 0)
    assert MAXLEN - out["next_index"] == 5, (
        u"应当恰好剩 5 根没判，实际 %d" % (MAXLEN - out["next_index"],))
    # 判完最后一根之后
    ts1 = b[-1].ts
    out2 = E._resolve_pending_cursor(b, prog(next_bar_ts=ts1), 0)
    assert out2["next_index"] == MAXLEN, u"没有新 K 时应当返回 len"


# ----------------------------------------------------------------------
# 三、已判过那根掉出缓冲 —— 绝不重放
# ----------------------------------------------------------------------

def test_cursor_lost_never_replays_from_zero():
    """进程停机超过 400×15m≈4 天：已判过那根掉出缓冲。

    这时中间那些 K **已经不在缓冲里**，从 0 重放就是用 4 天前的结论
    平今天的真实持仓（11-24 事故）。必须空转 + 留痕 + 时间戳保持不动。
    """
    b = bars(MAXLEN)                       # 缓冲只覆盖最近 4 天
    long_ago = b[0].ts - 100 * STEP        # 已判过那根远早于缓冲
    out = E._resolve_pending_cursor(b, prog(next_bar_ts=long_ago), 0)
    assert out["next_index"] == MAXLEN, (
        u"掉出缓冲时本轮必须空转（返回 len），实际 %r —— 从 0 重放就是 11-24"
        % (out["next_index"],))
    assert out["lost_ts"] == long_ago, (
        u"必须报 lost（引擎据此打 ERROR + 风险事件），实际 %r"
        % (out["lost_ts"],))
    assert out["persist_bar_ts"] == long_ago, (
        u"时间戳必须**保持不动**：写成别的值等于把游标挪到别处，"
        u"下一轮就会跳过真正的缺口")


# ----------------------------------------------------------------------
# 四、老行（next_bar_ts=0）仍然可用，且第一次步进就迁移
# ----------------------------------------------------------------------

def test_legacy_row_still_works_and_heals():
    """老的 `next_index=400` 行仍然走自愈，不炸。"""
    b = bars(MAXLEN)
    plan_ts = b[MAXLEN - 10].ts
    out = E._resolve_pending_cursor(b, prog(next_index=400), plan_ts)
    assert out["healed"] is True, u"老行应当走自愈并打 WARNING"
    assert out["next_index"] < MAXLEN, (
        u"自愈后应当拿到合法下标，实际 %r" % (out["next_index"],))


def test_legacy_row_that_cannot_recompute_stays_frozen():
    """计划那根还没进缓冲 → 保持不动（本轮空转），不是瞎清 0。"""
    b = bars(MAXLEN)
    future = b[-1].ts + 100 * STEP
    out = E._resolve_pending_cursor(b, prog(next_index=400), future)
    assert out["healed"] is False, u"算不出合法下标时**不该**自愈"
    assert out["next_index"] == 400 or out["next_index"] == MAXLEN


def test_plan_bar_not_in_buffer_locks_cursor_to_zero():
    """计划那根比缓冲里所有 K 都新 → 空转但游标锁 0（防永久冻结）。"""
    b = bars(MAXLEN)
    future = b[-1].ts + 100 * STEP
    out = E._resolve_pending_cursor(b, prog(next_index=0), future)
    assert out["persist_next"] == 0, (
        u"必须把游标锁回 0 —— 落 len 的话下一轮不重算，就永久冻结")
    assert out["next_index"] == MAXLEN, u"本轮应当空转"


# ----------------------------------------------------------------------
# 五、落库时写的是「已判过那根」，不是「下一根」
# ----------------------------------------------------------------------

def test_persist_ts_is_the_last_processed_bar_not_the_next_one():
    """差一格就是**跳过一根** —— 本模块开篇写着这比重复一根危险得多。"""
    b = bars(MAXLEN)
    ts = E._pending_cursor_ts(b, 5)
    assert ts == b[4].ts, (
        u"next_index=5 表示「下一根判第 5 根」，所以已判过的是第 4 根；"
        u"写成了 %r" % (ts,))
    assert ts == b[5].ts - STEP, u"差了一根"


def test_persist_ts_at_zero_and_over_the_end():
    """0 = 一根没判过；越界 = 不知道，都写 0。"""
    b = bars(10)
    assert E._pending_cursor_ts(b, 0) == 0
    assert E._pending_cursor_ts(b, 10) == b[9].ts
    assert E._pending_cursor_ts(b, 11) == 0, u"越界必须写 0，不许取到垃圾"
    assert E._pending_cursor_ts([], 3) == 0, u"空缓冲必须写 0"


def test_persist_ts_explicit_override_wins():
    """掉出缓冲那一轮：时间戳已定，不许由下标反推。"""
    b = bars(MAXLEN)
    assert E._pending_cursor_ts(b, MAXLEN, 12345) == 12345


# ----------------------------------------------------------------------
# 六、存储层：DO UPDATE 的「没传 = 写成 0」陷阱
# ----------------------------------------------------------------------

def test_writing_without_next_bar_ts_wipes_it(tmp_path):
    """★ 反向钉住 `upsert_thesis` 是 DO UPDATE：**没传 = 写成 0**。

    `selfcheck.py` 的撤单路径正是踩了这个（它原来只传 next_index）。
    """
    store = S.PendingThesisStore(str(tmp_path / "p.db"))
    base = {
        "thesis_id": "t1", "kind": "k", "direction": "up", "family": "f",
        "order_price": 1.0, "stop_price": 0.9, "target_price": 1.2,
        "order_type": "LIMIT", "horizon_bars": 0, "stale_distance": 0,
        "surprise_pts": 0, "bar_ts": T0, "state": "EXPECTED",
        "next_index": 3, "next_bar_ts": T0 + 2 * STEP,
    }
    store.upsert_thesis(dict(base))
    assert S.progress_of(store.get("t1"))["next_bar_ts"] == T0 + 2 * STEP
    row2 = dict(base)
    row2.pop("next_bar_ts")
    row2["state"] = "ARMED"
    store.upsert_thesis(row2)
    assert S.progress_of(store.get("t1"))["next_bar_ts"] == 0, (
        u"DO UPDATE 的语义变了 —— 若这里不再是 0，说明 selfcheck 那条"
        u"「没传 = 写成 0」的注释已经过期，必须重新审一遍所有写点")


def test_legacy_row_reads_as_zero(tmp_path):
    """没给 next_bar_ts 的行必须读成 0（= 不知道判到哪），下标列照旧保留。"""
    store = S.PendingThesisStore(str(tmp_path / "p.db"))
    store.upsert_thesis({
        "thesis_id": "t1", "kind": "k", "direction": "up", "family": "f",
        "order_price": 1.0, "stop_price": 0.9, "target_price": 1.2,
        "order_type": "LIMIT", "horizon_bars": 0, "stale_distance": 0,
        "surprise_pts": 0, "bar_ts": T0, "state": "EXPECTED",
        "next_index": 400,
    })
    got = S.progress_of(store.get("t1"))
    assert got["next_bar_ts"] == 0
    assert got["next_index"] == 400, u"老的下标列要照旧保留（复盘用）"


def test_migration_adds_the_column_idempotently(tmp_path):
    """老库（没有这一列）在打开时补列，重复打开不出错、不丢行、不瞎回填。"""
    import sqlite3
    dbp = tmp_path / "old.db"
    c = sqlite3.connect(str(dbp))
    c.execute("CREATE TABLE pending_theses ("
              " thesis_id TEXT PRIMARY KEY, kind TEXT, direction TEXT,"
              " family TEXT, order_price REAL, stop_price REAL,"
              " target_price REAL, order_type TEXT, horizon_bars INTEGER,"
              " stale_distance REAL, surprise_pts REAL, bar_ts INTEGER,"
              " state TEXT, next_index INTEGER, armed_at_bar INTEGER,"
              " armed_ref_close REAL, armed_at_sub_ts INTEGER,"
              " armed_bar_ts INTEGER, fill_bar_ts INTEGER,"
              " filled_ts INTEGER, filled_price REAL, exit_ts INTEGER,"
              " exit_price REAL, net_r REAL, ambiguous INTEGER, note TEXT,"
              " updated_ts INTEGER)")
    c.execute(
        "INSERT INTO pending_theses (thesis_id, kind, direction, family,"
        " order_price, stop_price, target_price, order_type, horizon_bars,"
        " stale_distance, surprise_pts, bar_ts, state, next_index,"
        " armed_at_bar, fill_bar_ts, ambiguous, note) VALUES"
        " ('oldrow','k','up','f',1.0,0.9,1.2,'LIMIT',0,0,0,?,?,?,"
        "  NULL,0,0,'')",
        (T0, "EXPECTED", 400))
    c.commit()
    c.close()

    for _ in range(2):                        # 幂等：开两次
        store = S.PendingThesisStore(str(dbp))
    row = store.get("oldrow")
    assert row is not None, u"补列把历史行弄丢了"
    assert S.progress_of(row)["next_bar_ts"] == 0, (
        u"补出来的列必须是 0（不知道判到哪），不许瞎回填 —— "
        u"拿当前缓冲去套历史下标正好会把「已判过的」错算成「还没判到的」")
